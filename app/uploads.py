"""Authenticated direct-to-B2 intake, durable groups, and expiry maintenance."""
import hashlib
import json
import math
import uuid
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from typing import Literal
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import JSON, Column, DateTime, MetaData, String, Table, UniqueConstraint, create_engine, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.auth import CurrentUser
from app.config import get_settings

router = APIRouter(tags=["Submissions"])
metadata = MetaData()
submissions = Table(
    "clio_submissions", metadata,
    Column("id", String(36), primary_key=True),
    Column("owner", String(255), nullable=False, index=True),
    Column("request_key", String(128), nullable=False),
    Column("fingerprint", String(64), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("status", String(16), nullable=False, index=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("activity_at", DateTime(timezone=True), nullable=False, index=True),
    Column("payload", JSON, nullable=False),
    UniqueConstraint("owner", "request_key", name="clio_submission_request_key"),
)
DOCS = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "md", "csv"}
VIDEOS = {"mp4", "mov", "mkv", "webm"}


def now():
    return datetime.now(timezone.utc)


class FileDeclaration(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(gt=0, strict=True)

    @field_validator("filename")
    @classmethod
    def safe_filename(cls, value):
        if any(ord(c) < 32 for c in value) or "/" in value or "\\" in value:
            raise ValueError("Provide a filename, not a path")
        return value


class Manifest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    captured_on: date | None = None
    files: list[FileDeclaration] = Field(min_length=1, max_length=100)

    @field_validator("title")
    @classmethod
    def title_not_blank(cls, value):
        if not value.strip():
            raise ValueError("Title is required")
        return value.strip()


@lru_cache
def engine():
    value = get_settings().database_url
    if not value:
        raise HTTPException(503, "Upload storage is not configured. Set backend DATABASE_URL and B2 settings.")
    url = value.get_secret_value()
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    if not url.startswith("postgresql+psycopg://"):
        raise HTTPException(503, "DATABASE_URL must use PostgreSQL")
    # Supabase's transaction pooler does not support automatic prepared statements.
    return create_engine(url, pool_pre_ping=True, hide_parameters=True,
                         connect_args={"connect_timeout": 10, "prepare_threshold": None})


@lru_cache
def storage():
    s = get_settings()
    if not all((s.b2_endpoint_url, s.b2_region, s.b2_bucket, s.b2_key_id, s.b2_application_key)):
        raise HTTPException(503, "Backblaze storage is not configured. Set backend B2 settings.")
    return boto3.client("s3", endpoint_url=s.b2_endpoint_url, region_name=s.b2_region,
                        aws_access_key_id=s.b2_key_id.get_secret_value(),
                        aws_secret_access_key=s.b2_application_key.get_secret_value(),
                        config=Config(signature_version="s3v4", connect_timeout=10, read_timeout=60,
                                      retries={"max_attempts": 2}, request_checksum_calculation="when_required",
                                      response_checksum_validation="when_required"))


def policy(kind):
    s = get_settings()
    return ((DOCS, s.document_max_bytes, s.document_max_files, s.document_total_bytes)
            if kind == "documents" else (VIDEOS, s.video_max_bytes, s.video_max_files, s.video_total_bytes))


def validate_manifest(kind, manifest):
    extensions, size, count, total = policy(kind)
    if kind == "videos" and not manifest.captured_on:
        raise HTTPException(422, "Date taken is required for videos")
    if len(manifest.files) > count or sum(f.size_bytes for f in manifest.files) > total:
        raise HTTPException(422, "Submission exceeds its file-count or total-size limit")
    for f in manifest.files:
        if f.filename.rsplit(".", 1)[-1].lower() not in extensions:
            raise HTTPException(422, f"Unsupported {kind} file extension")
        if f.size_bytes > size:
            raise HTTPException(422, "File exceeds the per-file size limit")


def public(row):
    p = row["payload"]
    return {"id": row["id"], "uploader_id": row["owner"], "kind": row["kind"], "status": row["status"],
            "created_at": row["created_at"].isoformat(), "title": p["title"],
            "source": p.get("source", "upload"),
            "source_recording_id": p.get("fathom", {}).get("recording_id"),
            "description": p.get("description"), "captured_on": p.get("captured_on"),
            "files": [{k: f[k] for k in ("id", "filename", "size_bytes", "stored")} for f in p["files"]]}


def locked(conn, sid, owner=None):
    row = conn.execute(select(submissions).where(submissions.c.id == sid).with_for_update()).mappings().first()
    if row is None:
        raise HTTPException(404, "Submission not found")
    if owner is not None and row["owner"] != owner:
        raise HTTPException(403, "Only the uploader can change this upload")
    activity_at = row["activity_at"].replace(tzinfo=timezone.utc) if row["activity_at"].tzinfo is None else row["activity_at"]
    if owner is not None and (row["status"] == "Expired" or (row["status"] != "Saved" and activity_at < now() - timedelta(hours=24))):
        raise HTTPException(409, "This upload expired. Start a new submission.")
    return dict(row)


def persist(conn, row, status=None, touch=True):
    conn.execute(update(submissions).where(submissions.c.id == row["id"]).values(
        payload=row["payload"], status=status or row["status"], activity_at=now() if touch else row["activity_at"]))


def file_for(row, fid):
    for f in row["payload"]["files"]:
        if f["id"] == fid:
            return f
    raise HTTPException(404, "File not found")


def existing_uploads(s3, key):
    # Reconcile uncertain multipart initialization instead of blindly creating duplicates.
    found = []
    for page in s3.get_paginator("list_multipart_uploads").paginate(Bucket=get_settings().b2_bucket, Prefix=key):
        found.extend(u for u in page.get("Uploads", []) if u["Key"] == key)
    return found


def create_submission(kind, manifest, user, request_key):
    validate_manifest(kind, manifest)
    if not request_key or len(request_key) > 128:
        raise HTTPException(422, "Provide an Idempotency-Key of 1–128 characters")
    storage()  # Validate configuration before creating any records.
    data = manifest.model_dump(mode="json")
    fingerprint = hashlib.sha256(json.dumps([kind, data], sort_keys=True).encode()).hexdigest()
    sid = str(uuid.uuid4())
    payload = {**data, "files": [{**f, "id": str(uuid.uuid4()), "stored": False} for f in data["files"]]}
    for f in payload["files"]:
        f["key"] = get_settings().b2_prefix.rstrip("/") + f"/{sid}/{f['id']}." + f["filename"].rsplit(".", 1)[-1].lower()
    try:
        with engine().begin() as conn:
            conn.execute(insert(submissions).values(id=sid, owner=user.user_id, request_key=request_key,
                         fingerprint=fingerprint, kind=kind, status="Uploading", created_at=now(), activity_at=now(), payload=payload))
    except IntegrityError:
        with engine().connect() as conn:
            row = conn.execute(select(submissions).where(submissions.c.owner == user.user_id,
                               submissions.c.request_key == request_key)).mappings().first()
            if row is None or row["fingerprint"] != fingerprint:
                raise HTTPException(409, "Idempotency-Key was used with different metadata/files") from None
            return public(row)
    with engine().connect() as conn:
        return public(conn.execute(select(submissions).where(submissions.c.id == sid)).mappings().one())


@router.post("/submissions/documents", status_code=201)
def documents(manifest: Manifest, user: CurrentUser, idempotency_key: str = Header()):
    return create_submission("documents", manifest, user, idempotency_key)


@router.post("/submissions/videos", status_code=201)
def videos(manifest: Manifest, user: CurrentUser, idempotency_key: str = Header()):
    return create_submission("videos", manifest, user, idempotency_key)


@router.post("/submissions/{sid}/files/{fid}/parts")
def parts(sid: str, fid: str, user: CurrentUser, start: int = Query(default=1, ge=1)):
    s3, s = storage(), get_settings()
    with engine().begin() as conn:
        row = locked(conn, sid, user.user_id)
        f = file_for(row, fid)
        if f["stored"]:
            return {"stored": True, "parts": []}
        if not f.get("upload_id"):
            found = existing_uploads(s3, f["key"])
            f["upload_id"] = (found[0]["UploadId"] if found else s3.create_multipart_upload(
                Bucket=s.b2_bucket, Key=f["key"], ContentType="application/octet-stream",
                Metadata={"clio-file-id": f["id"]})["UploadId"])
            f["part_bytes"] = s.upload_part_bytes
        count = math.ceil(f["size_bytes"] / f["part_bytes"])
        if start > count:
            raise HTTPException(422, "Invalid part number")
        urls = [{"number": n, "url": s3.generate_presigned_url("upload_part", Params={
            "Bucket": s.b2_bucket, "Key": f["key"], "UploadId": f["upload_id"], "PartNumber": n}, ExpiresIn=900)}
            for n in range(start, min(start + 16, count + 1))]
        persist(conn, row, "Uploading")
        return {"stored": False, "part_bytes": f["part_bytes"], "part_count": count, "parts": urls}


def verify_file(s3, f, bucket):
    try:
        head = s3.head_object(Bucket=bucket, Key=f["key"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in {"404", "NoSuchKey", "NotFound"}:
            raise
        return False
    if head["ContentLength"] != f["size_bytes"] or head.get("Metadata", {}).get("clio-file-id") != f["id"]:
        raise HTTPException(422, "Stored object does not match this file declaration")
    f.update(stored=True, version_id=head.get("VersionId"), etag=head["ETag"])
    return True


@router.post("/submissions/{sid}/files/{fid}/complete")
def complete(sid: str, fid: str, user: CurrentUser):
    s3, s = storage(), get_settings()
    with engine().begin() as conn:
        row = locked(conn, sid, user.user_id)
        f = file_for(row, fid)
        if not f["stored"] and not verify_file(s3, f, s.b2_bucket):
            if not f.get("upload_id"):
                raise HTTPException(409, "Start the file upload first")
            actual = []
            for page in s3.get_paginator("list_parts").paginate(Bucket=s.b2_bucket, Key=f["key"], UploadId=f["upload_id"]):
                actual.extend(page.get("Parts", []))
            count = math.ceil(f["size_bytes"] / f["part_bytes"])
            if len(actual) != count:
                raise HTTPException(409, "Some file parts have not arrived")
            for n, part in enumerate(sorted(actual, key=lambda x: x["PartNumber"]), 1):
                expected = min(f["part_bytes"], f["size_bytes"] - (n - 1) * f["part_bytes"])
                if part["PartNumber"] != n or part["Size"] != expected:
                    raise HTTPException(422, "Uploaded parts do not match the declared file size")
            s3.complete_multipart_upload(Bucket=s.b2_bucket, Key=f["key"], UploadId=f["upload_id"],
                MultipartUpload={"Parts": [{"PartNumber": a["PartNumber"], "ETag": a["ETag"]} for a in sorted(actual, key=lambda x: x["PartNumber"])]})
            if not verify_file(s3, f, s.b2_bucket):
                raise HTTPException(503, "Storage confirmation is not available yet; retry confirmation")
        status = "Saved" if all(x["stored"] for x in row["payload"]["files"]) else "Uploading"
        newly_saved = status == "Saved" and row["status"] != "Saved"
        persist(conn, row, status)
        row["status"] = status
        if newly_saved and get_settings().transcription_enabled:
            from app.processing import enqueue
            enqueue(conn, row)
        return public(row)


class Activity(BaseModel):
    failed: bool = False


@router.post("/submissions/{sid}/activity")
def activity(sid: str, body: Activity, user: CurrentUser):
    with engine().begin() as conn:
        row = locked(conn, sid, user.user_id)
        if row["status"] != "Saved":
            persist(conn, row, "Incomplete" if body.failed else "Uploading")
        return {"ok": True}


@router.get("/submissions")
def history(user: CurrentUser, scope: Literal["mine", "all"] = "mine", offset: int = Query(0, ge=0)):
    query = select(submissions)
    if scope == "mine":
        query = query.where(submissions.c.owner == user.user_id)
    with engine().connect() as conn:
        rows = conn.execute(query.order_by(submissions.c.created_at.desc(), submissions.c.id).offset(offset).limit(26)).mappings().all()
        return {"items": [public(r) for r in rows[:25]], "has_more": len(rows) > 25}


@router.get("/submissions/{sid}")
def detail(sid: str, user: CurrentUser):
    with engine().connect() as conn:
        return public(locked(conn, sid))


@router.get("/submissions/{sid}/files/{fid}/access")
def access(sid: str, fid: str, user: CurrentUser, download: bool = True):
    with engine().connect() as conn:
        row = locked(conn, sid)
        if row["status"] != "Saved":
            raise HTTPException(409, "Files are available when the submission is Saved")
        f = file_for(row, fid)
        params = {"Bucket": get_settings().b2_bucket, "Key": f["key"],
                  "ResponseContentDisposition": ("attachment" if download else "inline") + "; filename*=UTF-8''" + quote(f["filename"], safe="")}
        # Text and browser-supported media can open safely; Office files use download.
        ext = f["filename"].rsplit(".", 1)[-1].lower()
        params["ResponseContentType"] = {"pdf": "application/pdf", "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav", "ogg": "audio/ogg", "txt": "text/plain", "md": "text/plain", "csv": "text/plain"}.get(ext, "application/octet-stream")
        if f.get("version_id"):
            params["VersionId"] = f["version_id"]
        return {"url": storage().generate_presigned_url("get_object", Params=params, ExpiresIn=300)}


def cleanup_expired(at=None):
    deadline = (at or now()) - timedelta(hours=24)
    s3, s = storage(), get_settings()
    with engine().begin() as conn:
        rows = conn.execute(select(submissions).where(submissions.c.status.in_(["Uploading", "Incomplete"]), submissions.c.activity_at < deadline)
                            .with_for_update(skip_locked=True)).mappings().all()
        for row in rows:
            # Unique keys belong solely to this incomplete group. Reconcile lost initialization/completion responses too.
            for f in row["payload"]["files"]:
                for u in existing_uploads(s3, f["key"]):
                    s3.abort_multipart_upload(Bucket=s.b2_bucket, Key=f["key"], UploadId=u["UploadId"])
                for page in s3.get_paginator("list_object_versions").paginate(Bucket=s.b2_bucket, Prefix=f["key"]):
                    for version in page.get("Versions", []) + page.get("DeleteMarkers", []):
                        if version["Key"] == f["key"]:
                            s3.delete_object(Bucket=s.b2_bucket, Key=f["key"], VersionId=version["VersionId"])
            conn.execute(update(submissions).where(submissions.c.id == row["id"]).values(status="Expired"))


def migrate():
    from app import processing  # Register additive processing tables.
    from app import webhooks  # Register additive webhook tables.
    from app import integration_transcripts  # Register additive read-key table.
    # Initial additive migration, safe to repeat; never drops or alters unrelated tables.
    processing.runs.metadata.create_all(engine())


@router.get("/upload-policy")
def upload_policy(user: CurrentUser):
    return {kind: {"extensions": sorted(p[0]), "max_file_bytes": p[1], "max_files": p[2], "max_total_bytes": p[3]}
            for kind in ("documents", "videos") for p in [policy(kind)]}


if __name__ == "__main__":
    import sys
    if "cleanup" in sys.argv:
        cleanup_expired()
    else:
        migrate()
