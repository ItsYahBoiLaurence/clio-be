"""Owner-managed subscriptions and durable, signed, app-wide notifications."""
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import random
import secrets
import socket
import ssl
import time
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
import dns.resolver
import dns.exception
from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, JSON, String, Table, UniqueConstraint, insert, select, update

from app import uploads
from app.auth import CurrentUser

EVENT_TYPE = "clio.transcript.ready.v1"
router = APIRouter(prefix="/webhooks", tags=["Webhooks"])
subscriptions = Table(
    "clio_webhook_subscriptions", uploads.metadata,
    Column("id", String(36), primary_key=True),
    Column("owner", String(255), nullable=False, index=True),
    Column("event_type", String(100), nullable=False),
    Column("callback_url", String(2048), nullable=False),
    Column("secret", String(512), nullable=False),
    Column("active", Boolean, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("owner", "event_type", "callback_url"),
)
events = Table(
    "clio_webhook_events", uploads.metadata,
    Column("id", String(36), primary_key=True),
    Column("run_id", String(36), ForeignKey("clio_transcriptions.id"), nullable=False, unique=True),
    Column("payload", JSON, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
deliveries = Table(
    "clio_webhook_deliveries", uploads.metadata,
    Column("id", String(36), primary_key=True),
    Column("subscription_id", String(36), ForeignKey(subscriptions.c.id), nullable=False),
    Column("event_id", String(36), ForeignKey(events.c.id), nullable=False),
    Column("status", String(20), nullable=False, index=True),
    Column("attempts", Integer, nullable=False),
    Column("available_at", DateTime(timezone=True), nullable=False, index=True),
    Column("lease_until", DateTime(timezone=True)),
    Column("token", String(36)),
    Column("http_status", Integer),
    Column("error", String(100)),
    UniqueConstraint("subscription_id", "event_id"),
)


def enabled():
    if not uploads.get_settings().webhooks_enabled:
        raise HTTPException(503, "Webhooks are disabled")


def cipher():
    return Fernet(uploads.get_settings().webhook_encryption_key.get_secret_value().encode())


class CallbackDNSUnavailable(OSError):
    """Missing or temporarily unavailable DNS can recover on a later attempt."""


def public_address(address):
    ip = ipaddress.ip_address(address)
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def local_testing_host(host):
    if host in {"localhost", "host.docker.internal"}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def destination(url, resolve=True):
    """Validate syntax on registration; resolve and pin destinations on delivery."""
    p = urlsplit(url)
    settings = uploads.get_settings()
    local = settings.webhook_testing and local_testing_host(p.hostname)
    if (len(url) > 2048 or not p.hostname
            or p.hostname not in settings.webhook_allowed_hosts
            or p.username is not None or p.password is not None or p.fragment
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            or (local and (p.scheme not in {"http", "https"} or p.port == 0))
            or (not local and (p.scheme != "https" or p.port not in (None, 443)))):
        raise ValueError("Callback URL does not match the configured destination policy")
    try:
        literal = ipaddress.ip_address(p.hostname)
    except ValueError:
        literal = None
    if not local and literal is not None and not public_address(str(literal)):
        raise ValueError("Callback must use a public address")
    if not resolve:
        return p, None
    addresses = {"127.0.0.1"} if local and p.hostname == "localhost" else resolve_addresses(p.hostname)
    if not addresses:
        raise CallbackDNSUnavailable("Callback hostname could not be resolved")
    if not local and any(not public_address(a) for a in addresses):
        raise ValueError("Callback must resolve only to public addresses")
    return p, sorted(addresses)[0]


def resolve_addresses(host):
    try:
        return {str(ipaddress.ip_address(host))}
    except ValueError:
        pass
    addresses = set()
    deadline = time.monotonic() + uploads.get_settings().webhook_timeout_seconds
    for family in ("A", "AAAA"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CallbackDNSUnavailable("Callback hostname could not be resolved")
        try:
            addresses.update(str(a) for a in dns.resolver.resolve(host, family, lifetime=remaining))
        except dns.resolver.NoAnswer:
            continue
        except dns.exception.DNSException:
            raise CallbackDNSUnavailable("Callback hostname could not be resolved") from None
    if not addresses:
        raise CallbackDNSUnavailable("Callback hostname could not be resolved")
    return addresses


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: str
    callback_url: str


def owned(conn, sid, owner):
    row = conn.execute(select(subscriptions).where(subscriptions.c.id == sid, subscriptions.c.owner == owner).with_for_update()).mappings().first()
    if not row:
        raise HTTPException(404, "Subscription not found")
    return row


def public(row):
    return {k: row[k] for k in ("id", "event_type", "callback_url", "active", "created_at")}


@router.get("/options")
def options(user: CurrentUser):
    settings = uploads.get_settings()
    return {"enabled": settings.webhooks_enabled, "testing": settings.webhook_testing, "event_types": [EVENT_TYPE], "allowed_hosts": settings.webhook_allowed_hosts}


@router.post("/subscriptions", status_code=201)
def register(body: Registration, user: CurrentUser, response: Response):
    enabled()
    response.headers["Cache-Control"] = "no-store"
    if body.event_type != EVENT_TYPE:
        raise HTTPException(422, "Unsupported event type")
    try:
        destination(body.callback_url, resolve=False)
    except ValueError:
        raise HTTPException(422, "Callback URL must match the allowed host and configured HTTP/HTTPS port policy") from None
    # Serialize registration by owner using a PostgreSQL transaction advisory lock.
    with uploads.engine().begin() as conn:
        if conn.dialect.name == "postgresql":
            from sqlalchemy import text
            lock_id = int.from_bytes(hashlib.sha256(user.user_id.encode()).digest()[:8], "big", signed=True)
            conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
        row = conn.execute(select(subscriptions).where(subscriptions.c.owner == user.user_id, subscriptions.c.event_type == body.event_type, subscriptions.c.callback_url == body.callback_url).with_for_update()).mappings().first()
        if row and row["active"]:
            response.status_code = 200
            return public(row)
        secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
        values = dict(active=True, secret=cipher().encrypt(secret.encode()).decode(), created_at=uploads.now())
        sid = row["id"] if row else str(uuid.uuid4())
        if row:
            conn.execute(update(subscriptions).where(subscriptions.c.id == sid).values(**values))
        else:
            conn.execute(insert(subscriptions).values(id=sid, owner=user.user_id, event_type=body.event_type, callback_url=body.callback_url, **values))
        result = public(conn.execute(select(subscriptions).where(subscriptions.c.id == sid)).mappings().one())
        return {**result, "signing_secret": secret}


@router.get("/subscriptions")
def list_subscriptions(user: CurrentUser, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    enabled()
    with uploads.engine().connect() as conn:
        rows = conn.execute(select(subscriptions).where(subscriptions.c.owner == user.user_id).order_by(subscriptions.c.created_at, subscriptions.c.id).offset(offset).limit(limit + 1)).mappings().all()
        from app.integration_transcripts import keys, key_metadata
        metadata = {r["subscription_id"]: key_metadata(r) for r in conn.execute(select(keys).where(keys.c.subscription_id.in_([r["id"] for r in rows[:limit]]))).mappings()}
        return {"items": [{**public(r), "transcript_key": metadata.get(r["id"])} for r in rows[:limit]], "has_more": len(rows) > limit}


@router.delete("/subscriptions/{sid}", status_code=204)
def disable(sid: str, user: CurrentUser):
    enabled()
    with uploads.engine().begin() as conn:
        owned(conn, sid, user.user_id)
        from app.integration_transcripts import revoke_for_subscription
        revoke_for_subscription(conn, sid)
        conn.execute(update(subscriptions).where(subscriptions.c.id == sid).values(active=False))
        conn.execute(update(deliveries).where(deliveries.c.subscription_id == sid, deliveries.c.status.in_(["Pending", "Sending"])).values(status="Cancelled", token=None, lease_until=None))


@router.get("/subscriptions/{sid}/deliveries")
def list_deliveries(sid: str, user: CurrentUser, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100)):
    enabled()
    with uploads.engine().begin() as conn:
        owned(conn, sid, user.user_id)
        columns = [deliveries.c[k] for k in ("id", "event_id", "status", "attempts", "available_at", "http_status", "error")]
        rows = conn.execute(select(*columns, events.c.payload.label("event")).join(events, events.c.id == deliveries.c.event_id).where(deliveries.c.subscription_id == sid).order_by(events.c.created_at.desc(), deliveries.c.id).offset(offset).limit(limit + 1)).mappings().all()
        return {"items": [dict(r) for r in rows[:limit]], "has_more": len(rows) > limit}


@router.post("/subscriptions/{sid}/deliveries/{did}/retry", status_code=202)
def retry(sid: str, did: str, user: CurrentUser):
    enabled()
    with uploads.engine().begin() as conn:
        sub = owned(conn, sid, user.user_id)
        row = conn.execute(select(deliveries).where(deliveries.c.id == did, deliveries.c.subscription_id == sid).with_for_update()).mappings().first()
        if not row:
            raise HTTPException(404, "Delivery not found")
        if not sub["active"] or row["status"] != "Failed":
            raise HTTPException(409, "Only failed deliveries for active subscriptions can be retried")
        conn.execute(update(deliveries).where(deliveries.c.id == did).values(status="Pending", attempts=0, available_at=uploads.now(), token=None, lease_until=None, error=None, http_status=None))
        return {"id": did, "event_id": row["event_id"], "status": "Pending"}


def record_ready(conn, run):
    """Called inside the lease-fenced Ready transaction, after artifact storage."""
    if not uploads.get_settings().webhooks_enabled:
        return
    if not all(run["payload"].get("artifacts", {}).get(f) for f in ("json", "txt")):
        raise ValueError("Ready webhook requires final transcript artifacts")
    if conn.execute(select(events.c.id).where(events.c.run_id == run["id"])).first():
        return
    at, eid = uploads.now(), str(uuid.uuid4())
    payload = {"event_id": eid, "event_type": EVENT_TYPE, "occurred_at": at.isoformat(), "data": {"transcript_id": run["id"], "file_id": run["file_id"], "submission_id": run["submission_id"]}}
    conn.execute(insert(events).values(id=eid, run_id=run["id"], payload=payload, created_at=at))
    for sid in conn.execute(select(subscriptions.c.id).where(subscriptions.c.active.is_(True), subscriptions.c.event_type == EVENT_TYPE)).scalars():
        conn.execute(insert(deliveries).values(id=str(uuid.uuid4()), subscription_id=sid, event_id=eid, status="Pending", attempts=0, available_at=at))


def signed_headers(secret, payload, timestamp=None):
    stamp = str(int(time.time()) if timestamp is None else timestamp)
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    message = payload["event_id"].encode() + b"." + stamp.encode() + b"." + body
    signature = base64.b64encode(hmac.digest(base64.b64decode(secret.removeprefix("whsec_")), message, "sha256")).decode()
    return body, {"Content-Type": "application/json", "webhook-id": payload["event_id"], "webhook-timestamp": stamp, "webhook-signature": "v1," + signature}


def send(url, secret, payload):
    deadline = time.monotonic() + uploads.get_settings().webhook_timeout_seconds
    parsed, address = destination(url)
    body, headers = signed_headers(secret, payload)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    kwargs = {"context": ssl.create_default_context()} if parsed.scheme == "https" else {}
    factory = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = factory(parsed.hostname, port=port, timeout=uploads.get_settings().webhook_timeout_seconds, **kwargs)
    # Pin the vetted destination while retaining hostname verification and TLS SNI.
    connection._create_connection = lambda target, timeout, source_address: socket.create_connection((address, port), timeout, source_address)
    def expire():
        if connection.sock:
            try:
                connection.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        connection.close()

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Callback deadline exceeded")
    connection.timeout = remaining
    timer = threading.Timer(remaining, expire)
    timer.daemon = True
    timer.start()
    try:
        connection.request("POST", (parsed.path or "/") + ("?" + parsed.query if parsed.query else ""), body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.getheader("Retry-After")
    finally:
        timer.cancel()
        connection.close()


def claim():
    at = uploads.now()
    with uploads.engine().begin() as conn:
        due = ((deliveries.c.status == "Pending") & (deliveries.c.available_at <= at)) | ((deliveries.c.status == "Sending") & (deliveries.c.lease_until < at))
        row = conn.execute(select(deliveries).where(due).order_by(deliveries.c.available_at, deliveries.c.id).with_for_update(skip_locked=True).limit(1)).mappings().first()
        if not row:
            return None
        sub = conn.execute(select(subscriptions).where(subscriptions.c.id == row["subscription_id"])).mappings().one()
        if not sub["active"] or row["attempts"] >= uploads.get_settings().webhook_max_attempts:
            conn.execute(update(deliveries).where(deliveries.c.id == row["id"]).values(status="Failed" if sub["active"] else "Cancelled", lease_until=None, token=None))
            return None
        token = str(uuid.uuid4())
        conn.execute(update(deliveries).where(deliveries.c.id == row["id"]).values(status="Sending", token=token, attempts=row["attempts"] + 1, lease_until=at + timedelta(seconds=120)))
        payload = conn.execute(select(events.c.payload).where(events.c.id == row["event_id"])).scalar_one()
        return {**dict(row), "token": token, "attempts": row["attempts"] + 1, "url": sub["callback_url"], "secret": sub["secret"], "payload": payload}


def deliver(job, sender=send):
    code, error, after = None, None, None
    try:
        code, after = sender(job["url"], cipher().decrypt(job["secret"].encode()).decode(), job["payload"])
        transient = code in (408, 429) or code >= 500
    except CallbackDNSUnavailable:
        transient, error = True, "Callback hostname could not be resolved"
    except ValueError:
        transient, error = False, "Callback destination rejected"
    except Exception:
        transient, error = True, "Callback request failed"
    accepted = code is not None and 200 <= code < 300
    state = "Delivered" if accepted else "Pending" if transient and job["attempts"] < uploads.get_settings().webhook_max_attempts else "Failed"
    delay = min(3600, 30 * 2 ** (job["attempts"] - 1)) + random.uniform(0, 10)
    if after and transient:
        try:
            delay = max(delay, float(after) if after.isdigit() else (parsedate_to_datetime(after) - uploads.now()).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
    delay = min(delay, 86400) if math.isfinite(delay) else 86400
    with uploads.engine().begin() as conn:
        conn.execute(update(deliveries).where(deliveries.c.id == job["id"], deliveries.c.token == job["token"], deliveries.c.status == "Sending", deliveries.c.lease_until > uploads.now()).values(status=state, token=None, lease_until=None, available_at=uploads.now() + timedelta(seconds=delay), http_status=code, error=error))


def dispatch_once(sender=send):
    if not uploads.get_settings().webhooks_enabled:
        return
    jobs = [job for _ in range(5) if (job := claim()) is not None]
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda job: deliver(job, sender), jobs))
