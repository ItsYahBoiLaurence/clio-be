"""Source-specific intake and media storage; transcription uses the shared worker."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError

from app import processing, uploads
from app.remote_media import ExpiredMediaURL, download
from app.transcription_errors import PermanentProviderError, RetryableProviderError

OWNER = "integration:fathom"
API = "https://api.fathom.ai/external/v1"
MEDIA_TYPES = {"video/mp4": "mp4", "video/webm": "webm", "audio/mpeg": "mp3",
               "audio/mp4": "m4a", "audio/wav": "wav", "audio/x-wav": "wav", "audio/ogg": "ogg"}


class Meeting(BaseModel):
    recording_id: int = Field(gt=0, le=9_223_372_036_854_775_807, strict=True)
    title: str = Field(min_length=1, strict=True)
    recording_start_time: AwareDatetime
    recording_end_time: AwareDatetime

    @field_validator("title")
    @classmethod
    def title_required(cls, value):
        if not value.strip():
            raise ValueError("Title is required")
        return value.strip()

    @model_validator(mode="after")
    def ordered_times(self):
        if self.recording_end_time < self.recording_start_time:
            raise ValueError("Recording end precedes start")
        return self


def accept(payload, webhook_id):
    try:
        meeting = Meeting.model_validate(payload)
    except ValidationError:
        # Do not echo meeting text or participant data in errors/logs.
        raise HTTPException(422, "Fathom requires a positive recording_id, title, and valid recording start/end times") from None
    settings = uploads.get_settings()
    key = f"fathom:{meeting.recording_id}"

    def existing(conn):
        row = conn.execute(select(uploads.submissions.c.id).where(
            uploads.submissions.c.owner == OWNER, uploads.submissions.c.request_key == key)).first()
        if row is None:
            return None
        run_id = conn.execute(select(processing.runs.c.id).where(
            processing.runs.c.submission_id == row.id, processing.runs.c.pipeline == processing.PIPELINE)).scalar_one()
        return {"submission_id": row.id, "run_id": run_id}

    # Already committed receipts can still be acknowledged during a configuration outage.
    with uploads.engine().connect() as conn:
        receipt = existing(conn)
    if receipt:
        return receipt
    if (not settings.fathom_api_key or not settings.fathom_api_key.get_secret_value().strip()
            or not settings.transcription_enabled or not settings.transcription_adapter):
        raise HTTPException(503, "Fathom ingestion requires FATHOM_API_KEY and enabled transcription with an adapter")
    uploads.storage()  # Validate B2 settings before accepting durable work; no network I/O.
    sid, fid, rid = (str(uuid.uuid4()) for _ in range(3))
    at = uploads.now()
    data = {"title": meeting.title[:200], "captured_on": meeting.recording_start_time.date().isoformat(),
            "source": "fathom", "fathom": payload, "webhook_id": webhook_id,
            "files": [{"id": fid, "filename": f"fathom-{meeting.recording_id}", "size_bytes": 0, "stored": False}]}
    source = {"provider": "fathom", "recording_id": meeting.recording_id, "bucket": settings.b2_bucket}
    try:
        with uploads.engine().begin() as conn:
            conn.execute(insert(uploads.submissions).values(id=sid, owner=OWNER, request_key=key,
                fingerprint=hashlib.sha256(str(meeting.recording_id).encode()).hexdigest(), kind="videos",
                status="Importing", created_at=at, activity_at=at, payload=data))
            conn.execute(insert(processing.runs).values(id=rid, submission_id=sid, file_id=fid,
                pipeline=processing.PIPELINE, status="Queued", stage="Importing", source=source,
                created_at=at, updated_at=at, available_at=at, attempts=0,
                payload={"chunks": [], "retry_keys": [], "chunk_seconds": settings.transcription_chunk_seconds}))
            conn.execute(insert(processing.outbox).values(run_id=rid, publish_after=at))
    except IntegrityError:
        # The unique owner/request_key constraint also serializes concurrent deliveries.
        with uploads.engine().connect() as conn:
            receipt = existing(conn)
        if receipt is None:
            raise
        return receipt
    return {"submission_id": sid, "run_id": rid}


def api_request(method, path):
    settings = uploads.get_settings()
    if not settings.fathom_api_key or not settings.fathom_api_key.get_secret_value().strip():
        raise PermanentProviderError("Configure FATHOM_API_KEY in the worker, then retry the Fathom import.")
    with httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=False, trust_env=False) as client:
        with client.stream(method, API + path, headers={"X-Api-Key": settings.fathom_api_key.get_secret_value()}) as response:
            if response.status_code in {401, 403, 404, 422}:
                raise PermanentProviderError("Fathom denied recording access or no downloadable recording exists. Check the API key and recording permissions.")
            if response.status_code in {408, 429} or response.status_code >= 500:
                retry_after = response.headers.get("Retry-After", "30")
                try:
                    delay = float(retry_after)
                except ValueError:
                    try:
                        delay = (parsedate_to_datetime(retry_after) - uploads.now()).total_seconds()
                    except (ValueError, TypeError, OverflowError):
                        delay = 30
                raise RetryableProviderError(retry_after=min(max(delay, 1), 86400))
            if response.status_code not in {200, 202}:
                raise PermanentProviderError("Fathom rejected the recording download request.")
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > 1024 * 1024:
                    raise PermanentProviderError("Fathom returned an invalid recording download response.")
                body.extend(chunk)
    try:
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError
        return result
    except (ValueError, RecursionError):
        raise RetryableProviderError() from None


def prepare(run, payload, s3, directory, save):
    """Poll once per claim; publish Saved/source atomically only after B2 confirmation."""
    settings = uploads.get_settings()
    recording_id = run["source"]["recording_id"]
    began = payload.setdefault("fathom_download_started_at", uploads.now().isoformat())
    if (uploads.now() - datetime.fromisoformat(began)).total_seconds() > settings.fathom_download_wait_seconds:
        raise PermanentProviderError("Fathom recording generation timed out. An operator can retry this import.")
    download_id = payload.get("fathom_download_id")
    save("RequestingRecording")
    if download_id:
        result = api_request("GET", f"/recordings/{recording_id}/downloads/{quote(download_id, safe='')}")
    else:
        result = api_request("POST", f"/recordings/{recording_id}/download")
    if (type(result.get("recording_id")) is not int or result["recording_id"] != recording_id
            or not isinstance(result.get("download_id"), str) or not result["download_id"]
            or len(result["download_id"]) > 255
            or download_id is not None and result["download_id"] != download_id):
        raise PermanentProviderError("Fathom returned an invalid recording download response.")
    payload["fathom_download_id"] = result["download_id"]
    status = result.get("status")
    if status == "expired":
        payload.pop("fathom_download_id", None)
    if status in {"processing", "expired"}:
        save("WaitingForRecording", status="RetryScheduled", available_at=uploads.now() + timedelta(seconds=15),
             lease_until=None, attempts=max(0, run["attempts"] - 1))
        return None
    if status == "failed":
        payload.pop("fathom_download_id", None)
        raise RetryableProviderError()
    media = result.get("video") or result.get("audio")
    if status != "completed" or not isinstance(media, dict):
        raise PermanentProviderError("Fathom returned an invalid recording download response.")
    size, content_type = media.get("file_size_bytes"), media.get("content_type")
    if type(size) is not int or size <= 0 or size > settings.video_max_bytes:
        raise PermanentProviderError("Fathom recording is empty or exceeds VIDEO_MAX_BYTES.")
    if not isinstance(content_type, str) or content_type not in MEDIA_TYPES or not isinstance(media.get("url"), str) or not media["url"]:
        raise PermanentProviderError("Fathom returned an unsupported recording format.")
    save("Importing")  # Persist only the opaque download ID, never the signed URL.
    original = directory / "fathom-original"
    try:
        download(media["url"], original, size, settings.fathom_media_timeout_seconds)
    except ExpiredMediaURL:
        payload.pop("fathom_download_id", None)
        raise
    save("SavingRecording")
    prefix = settings.b2_prefix.rstrip("/") + f"/{run['submission_id']}/{run['file_id']}/{run['token']}"
    key = f"{prefix}/recording.{MEDIA_TYPES[content_type]}"
    metadata_key = f"{prefix}/meeting.json"
    s3.upload_file(str(original), run["source"]["bucket"], key,
                   ExtraArgs={"ContentType": content_type, "Metadata": {"clio-file-id": run["file_id"]}})
    head = s3.head_object(Bucket=run["source"]["bucket"], Key=key)
    if head.get("ContentLength") != size or head.get("Metadata", {}).get("clio-file-id") != run["file_id"]:
        raise RetryableProviderError()
    with uploads.engine().connect() as conn:
        row = uploads.locked(conn, run["submission_id"])
    s3.put_object(Bucket=run["source"]["bucket"], Key=metadata_key,
                  Body=json.dumps(row["payload"]["fathom"], ensure_ascii=False).encode(), ContentType="application/json")
    source = {**run["source"], "key": key, "version_id": head.get("VersionId"), "etag": head["ETag"], "metadata_key": metadata_key}
    with uploads.engine().begin() as conn:
        changed = conn.execute(update(processing.runs).where(processing.runs.c.id == run["id"],
            processing.runs.c.token == run["token"], processing.runs.c.status == "Processing",
            processing.runs.c.lease_until > uploads.now()).values(source=source, updated_at=uploads.now()))
        if changed.rowcount != 1:
            raise RuntimeError("Processing lease lost")
        row = uploads.locked(conn, run["submission_id"])
        file = uploads.file_for(row, run["file_id"])
        file.update(key=key, filename=f"fathom-{recording_id}.{MEDIA_TYPES[content_type]}", size_bytes=size,
                    content_type=content_type, stored=True, version_id=source["version_id"], etag=source["etag"])
        uploads.persist(conn, row, "Saved")
    run["source"] = source
    return source


def retry(recording_id):
    """Operator-only CLI; duplicate webhook deliveries never reset failed/paid work."""
    with uploads.engine().begin() as conn:
        row = conn.execute(select(uploads.submissions).where(uploads.submissions.c.owner == OWNER,
            uploads.submissions.c.request_key == f"fathom:{recording_id}")).mappings().first()
        if row is None:
            raise SystemExit("Fathom meeting not found")
        run = conn.execute(select(processing.runs).where(processing.runs.c.submission_id == row["id"]).with_for_update()).mappings().one()
        if run["status"] != "Failed":
            return run["id"]
        payload = dict(run["payload"])
        for name in ("error", "fathom_download_started_at", "fathom_download_id"):
            payload.pop(name, None)
        conn.execute(update(processing.runs).where(processing.runs.c.id == run["id"]).values(
            status="Queued", attempts=0, available_at=uploads.now(), updated_at=uploads.now(), payload=payload))
        if not run["source"].get("key"):
            uploads.persist(conn, dict(row), "Importing")
        return run["id"]


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Retry a Failed shared Fathom import/transcription")
    parser.add_argument("action", choices=["retry"])
    parser.add_argument("recording_id", type=int)
    args = parser.parse_args()
    print(retry(args.recording_id))
