"""Subscription-scoped read credentials; never accept these as Clerk sessions."""
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import Column, DateTime, ForeignKey, String, Table, insert, select, update

from app import uploads, processing, webhooks
from app.auth import CurrentUser

router = APIRouter(tags=["Integration transcripts"])
keys = Table(
    "clio_transcript_read_keys", uploads.metadata,
    Column("subscription_id", String(36), ForeignKey(webhooks.subscriptions.c.id), primary_key=True),
    Column("id", String(36), nullable=False, unique=True),
    Column("digest", String(64), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
)
bearer = HTTPBearer(auto_error=False, scheme_name="TranscriptReadKey")


def key_metadata(row):
    return {"id": row["id"], "created_at": row["created_at"], "revoked": row["revoked_at"] is not None}


@router.post("/webhooks/subscriptions/{sid}/transcript-key")
def generate(sid: str, user: CurrentUser, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with uploads.engine().begin() as conn:
        sub = webhooks.owned(conn, sid, user.user_id)
        if not sub["active"]:
            raise HTTPException(409, "Reactivate the subscription before generating a read key")
        kid = str(uuid.uuid4())
        token = f"clio_tr_{kid}.{secrets.token_urlsafe(32)}"
        values = dict(id=kid, digest=hashlib.sha256(token.encode()).hexdigest(), created_at=uploads.now(), revoked_at=None)
        existing = conn.execute(select(keys.c.id).where(keys.c.subscription_id == sid)).first()
        if existing:
            conn.execute(update(keys).where(keys.c.subscription_id == sid).values(**values))
        else:
            conn.execute(insert(keys).values(subscription_id=sid, **values))
        return {"api_key": token, "transcript_key": key_metadata(values)}


@router.delete("/webhooks/subscriptions/{sid}/transcript-key", status_code=204)
def revoke(sid: str, user: CurrentUser):
    with uploads.engine().begin() as conn:
        webhooks.owned(conn, sid, user.user_id)
        revoke_for_subscription(conn, sid)


def revoke_for_subscription(conn, sid):
    conn.execute(update(keys).where(keys.c.subscription_id == sid, keys.c.revoked_at.is_(None)).values(revoked_at=uploads.now()))


def require_read_key(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    unauthorized = HTTPException(401, "Valid transcript read key required", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        raise unauthorized
    token = credentials.credentials
    if not token.startswith("clio_tr_") or len(token) > 200:
        raise unauthorized
    kid = token[8:].split(".", 1)[0]
    with uploads.engine().connect() as conn:
        row = conn.execute(select(keys).join(webhooks.subscriptions).where(keys.c.id == kid, keys.c.revoked_at.is_(None), webhooks.subscriptions.c.active.is_(True))).mappings().first()
    if not row or not hmac.compare_digest(row["digest"], hashlib.sha256(token.encode()).hexdigest()):
        raise unauthorized
    return row["subscription_id"]


def authorized_run(conn, tid, sid):
    assigned = conn.execute(select(webhooks.events.c.id).join(webhooks.deliveries).where(webhooks.events.c.run_id == tid, webhooks.deliveries.c.subscription_id == sid)).first()
    if not assigned:
        raise HTTPException(404, "Transcript not found")
    run = conn.execute(select(processing.runs).where(processing.runs.c.id == tid)).mappings().first()
    if not run:
        raise HTTPException(404, "Transcript not found")
    if run["status"] != "Ready":
        raise HTTPException(409, "Transcript is not ready")
    return run


ReadSubscription = Annotated[str, Depends(require_read_key)]


@router.get("/integrations/transcripts/{transcript_id}")
def transcript(transcript_id: uuid.UUID, subscription: ReadSubscription, response: Response):
    response.headers["Cache-Control"] = "no-store"
    with uploads.engine().connect() as conn:
        run = authorized_run(conn, str(transcript_id), subscription)
    try:
        body = uploads.storage().get_object(Bucket=run["source"]["bucket"], Key=run["payload"]["artifacts"]["json"])["Body"]
        try:
            document = json.loads(body.read())
        finally:
            body.close()
        if not isinstance(document, dict) or document.get("run_id") != str(transcript_id):
            raise ValueError("Invalid transcript artifact")
        return document
    except (ValueError, KeyError):
        raise HTTPException(503, "Transcript artifact is temporarily unavailable") from None


@router.get("/integrations/transcripts/{transcript_id}/access")
def access(transcript_id: uuid.UUID, subscription: ReadSubscription, response: Response, format: Literal["json", "txt"] = "json"):
    response.headers["Cache-Control"] = "no-store"
    with uploads.engine().connect() as conn:
        run = authorized_run(conn, str(transcript_id), subscription)
    try:
        url = uploads.storage().generate_presigned_url("get_object", Params={"Bucket": run["source"]["bucket"], "Key": run["payload"]["artifacts"][format], "ResponseContentDisposition": f'attachment; filename="transcript-{transcript_id}.{format}"'}, ExpiresIn=300)
    except KeyError:
        raise HTTPException(503, "Transcript artifact is temporarily unavailable") from None
    return {"transcript_id": str(transcript_id), "format": format, "url": url, "expires_at": uploads.now() + timedelta(seconds=300)}
