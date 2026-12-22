"""Durable recording jobs. Provider implementations are loaded only by the worker."""
import uuid
from datetime import timedelta

from fastapi import APIRouter, Header, HTTPException
from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Table, UniqueConstraint, delete, insert, select, update

from app.auth import CurrentUser
from app import uploads

router = APIRouter(tags=["Transcription"])
runs = Table(
    "clio_transcriptions", uploads.metadata,
    Column("id", String(36), primary_key=True),
    Column("submission_id", String(36), ForeignKey("clio_submissions.id"), nullable=False),
    Column("file_id", String(36), nullable=False),
    Column("pipeline", String(32), nullable=False),
    Column("status", String(32), nullable=False, index=True),
    Column("stage", String(32)),
    Column("source", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("available_at", DateTime(timezone=True), nullable=False, index=True),
    Column("lease_until", DateTime(timezone=True)),
    Column("token", String(36)),
    Column("attempts", Integer, nullable=False, default=0),
    Column("payload", JSON, nullable=False),
    UniqueConstraint("submission_id", "file_id", "pipeline"),
)
PIPELINE = "audio-v1"
outbox = Table(
    "clio_processing_outbox", uploads.metadata,
    Column("run_id", String(36), ForeignKey("clio_transcriptions.id"), primary_key=True),
    Column("publish_after", DateTime(timezone=True), nullable=False, index=True),
    Column("token", String(36)),
)


def eligible(at):
    return ((runs.c.status.in_(["Queued", "RetryScheduled"])) & (runs.c.available_at <= at)) | ((runs.c.status == "Processing") & (runs.c.lease_until < at))


def enqueue(conn, row):
    """Caller holds submission lock; insert in the Saved transaction."""
    if row["kind"] != "videos":
        return
    for f in row["payload"]["files"]:
        found = conn.execute(select(runs.c.id).where(runs.c.submission_id == row["id"], runs.c.file_id == f["id"], runs.c.pipeline == PIPELINE)).first()
        if found:
            continue
        source = {"bucket": uploads.get_settings().b2_bucket, "key": f["key"], "version_id": f.get("version_id"), "etag": f.get("etag")}
        at = uploads.now()
        conn.execute(insert(runs).values(id=str(uuid.uuid4()), submission_id=row["id"], file_id=f["id"], pipeline=PIPELINE, status="Queued", source=source, created_at=at, updated_at=at, available_at=at, attempts=0, payload={"chunks": [], "retry_keys": [], "chunk_seconds": uploads.get_settings().transcription_chunk_seconds}))
        run_id = conn.execute(select(runs.c.id).where(runs.c.submission_id == row["id"], runs.c.file_id == f["id"], runs.c.pipeline == PIPELINE)).scalar_one()
        conn.execute(insert(outbox).values(run_id=run_id, publish_after=at))


def summary(run):
    p = run["payload"]
    return {"file_id": run["file_id"], "run_id": run["id"], "status": run["status"], "stage": run["stage"], "completed_chunks": len(p.get("chunks", [])), "total_chunks": p.get("total_chunks"), "error": p.get("error")}


@router.get("/submissions/{sid}/processing")
def processing(sid: str, user: CurrentUser):
    with uploads.engine().connect() as conn:
        row = uploads.locked(conn, sid)
        existing = {r["file_id"]: summary(r) for r in conn.execute(select(runs).where(runs.c.submission_id == sid)).mappings()}
        return {"enabled": uploads.get_settings().transcription_enabled, "files": [existing.get(f["id"], {"file_id": f["id"], "status": "NotStarted"}) for f in row["payload"]["files"]]}


@router.post("/submissions/{sid}/files/{fid}/transcription", status_code=202)
def start(sid: str, fid: str, user: CurrentUser, idempotency_key: str = Header(min_length=1, max_length=128)):
    if not uploads.get_settings().transcription_enabled:
        raise HTTPException(503, "Transcription is awaiting provider configuration.")
    with uploads.engine().begin() as conn:
        row = uploads.locked(conn, sid, user.user_id)
        uploads.file_for(row, fid)
        if row["kind"] != "videos" or row["status"] != "Saved":
            raise HTTPException(409, "Only Saved videos can be transcribed")
        # Enqueue only the requested legacy file.
        selected = {**row, "payload": {**row["payload"], "files": [uploads.file_for(row, fid)]}}
        enqueue(conn, selected)
        run = conn.execute(select(runs).where(runs.c.submission_id == sid, runs.c.file_id == fid, runs.c.pipeline == PIPELINE).with_for_update()).mappings().one()
        p = dict(run["payload"])
        if run["status"] == "Failed" and idempotency_key not in p.get("retry_keys", []):
            p["retry_keys"] = [*p.get("retry_keys", []), idempotency_key]
            p.pop("error", None)
            conn.execute(update(runs).where(runs.c.id == run["id"]).values(status="Queued", attempts=0, available_at=uploads.now(), payload=p, updated_at=uploads.now()))
        elif idempotency_key not in p.get("retry_keys", []):
            p["retry_keys"] = [*p.get("retry_keys", []), idempotency_key]
            conn.execute(update(runs).where(runs.c.id == run["id"]).values(payload=p))
        return summary(conn.execute(select(runs).where(runs.c.id == run["id"])).mappings().one())


@router.get("/submissions/{sid}/files/{fid}/transcript/access")
def transcript_access(sid: str, fid: str, user: CurrentUser, format: str = "json"):
    if format not in {"json", "txt"}:
        raise HTTPException(422, "Choose json or txt")
    with uploads.engine().connect() as conn:
        row = uploads.locked(conn, sid)
        uploads.file_for(row, fid)
        run = conn.execute(select(runs).where(runs.c.submission_id == sid, runs.c.file_id == fid, runs.c.pipeline == PIPELINE)).mappings().first()
        if not run or run["status"] != "Ready":
            raise HTTPException(409, "Transcript is not ready")
        return {"url": uploads.storage().generate_presigned_url("get_object", Params={"Bucket": run["source"]["bucket"], "Key": run["payload"]["artifacts"][format], "ResponseContentDisposition": f'attachment; filename="transcript.{format}"'}, ExpiresIn=300)}


@router.get("/submissions/{sid}/files/{fid}/transcript")
def transcript(sid: str, fid: str, user: CurrentUser):
    with uploads.engine().connect() as conn:
        row = uploads.locked(conn, sid)
        uploads.file_for(row, fid)
        run = conn.execute(select(runs).where(runs.c.submission_id == sid, runs.c.file_id == fid, runs.c.pipeline == PIPELINE)).mappings().first()
        if not run or run["status"] != "Ready":
            raise HTTPException(409, "Transcript is not ready")
        import json
        body = uploads.storage().get_object(Bucket=run["source"]["bucket"], Key=run["payload"]["artifacts"]["json"])["Body"]
        try:
            return json.loads(body.read())
        finally:
            body.close()


def claim(run_id=None):
    at = uploads.now()
    with uploads.engine().begin() as conn:
        query = select(runs).where(eligible(at))
        if run_id is not None:
            query = query.where(runs.c.id == run_id)
        run = conn.execute(query.order_by(runs.c.available_at, runs.c.id).with_for_update(skip_locked=True).limit(1)).mappings().first()
        if not run:
            return None
        conn.execute(delete(outbox).where(outbox.c.run_id == run["id"]))
        if run["attempts"] >= 3:
            p = dict(run["payload"])
            p["error"] = "Processing repeatedly stopped before completion. Retry to resume completed chunks."
            conn.execute(update(runs).where(runs.c.id == run["id"]).values(status="Failed", payload=p, updated_at=at, lease_until=None))
            if run["source"].get("provider") == "fathom" and not run["source"].get("key"):
                conn.execute(update(uploads.submissions).where(uploads.submissions.c.id == run["submission_id"]).values(status="ImportFailed"))
            return None
        token = str(uuid.uuid4())
        conn.execute(update(runs).where(runs.c.id == run["id"]).values(status="Processing", token=token, lease_until=at + timedelta(seconds=90), updated_at=at, attempts=run["attempts"] + 1))
        return dict(conn.execute(select(runs).where(runs.c.id == run["id"])).mappings().one())


def checkpoint(run, **values):
    with uploads.engine().begin() as conn:
        changed = conn.execute(update(runs).where(runs.c.id == run["id"], runs.c.token == run["token"], runs.c.status == "Processing", runs.c.lease_until > uploads.now()).values(updated_at=uploads.now(), **values))
        if changed.rowcount != 1:
            raise RuntimeError("Processing lease lost")
        if values.get("status") == "Failed":
            source = conn.execute(select(runs.c.source).where(runs.c.id == run["id"])).scalar_one()
            if source.get("provider") == "fathom" and not source.get("key"):
                conn.execute(update(uploads.submissions).where(uploads.submissions.c.id == run["submission_id"]).values(status="ImportFailed"))
        if values.get("status") == "Ready":
            from app.webhooks import record_ready
            completed = conn.execute(select(runs).where(runs.c.id == run["id"])).mappings().one()
            record_ready(conn, completed)
