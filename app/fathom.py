"""Temporary Fathom intake: authenticate and log meeting JSON only."""
import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Mapping

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.config import get_settings


router = APIRouter(prefix="/integrations/fathom", tags=["Fathom"])
# Inherit Uvicorn's console handler and INFO level for native and Compose startup.
logger = logging.getLogger("uvicorn.error.fathom")


class FathomWebhookReceipt(BaseModel):
    status: str = "received"


def verify_signature(secret: str, headers: Mapping[str, str], body: bytes) -> str:
    """Verify Fathom's Standard Webhooks signature over the original bytes."""
    invalid = HTTPException(401, "Invalid Fathom webhook signature")
    webhook_id = headers.get("webhook-id")
    timestamp = headers.get("webhook-timestamp")
    signatures = headers.get("webhook-signature")
    if not webhook_id or not timestamp or not signatures:
        raise invalid
    try:
        stamp = int(timestamp)
    except ValueError:
        raise invalid from None
    if abs(int(time.time()) - stamp) > 300:
        raise invalid

    key = base64.b64decode(secret[6:], validate=True)
    message = f"{webhook_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.digest(key, message, hashlib.sha256))
    for signature in signatures.split():
        version, separator, candidate = signature.partition(",")
        if version == "v1" and separator and hmac.compare_digest(expected, candidate.encode()):
            return webhook_id
    raise invalid


@router.post(
    "/webhook",
    response_model=FathomWebhookReceipt,
    summary="Verify and log a Fathom webhook for testing",
    description=(
        "Requires Fathom's webhook-id, webhook-timestamp and webhook-signature headers. "
        "Logs the complete verified JSON object; does not persist or process a recording."
    ),
    responses={
        400: {"description": "Body must be a UTF-8 JSON object"},
        401: {"description": "Missing, invalid or expired webhook signature"},
        413: {"description": "Body exceeds FATHOM_WEBHOOK_MAX_BYTES"},
        503: {"description": "FATHOM_WEBHOOK_SECRET is not configured"},
    },
)
async def receive_webhook(request: Request) -> FathomWebhookReceipt:
    settings = get_settings()
    if settings.fathom_webhook_secret is None:
        raise HTTPException(503, "Fathom webhook receiver is not configured")

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > settings.fathom_webhook_max_bytes:
            raise HTTPException(413, "Fathom webhook payload is too large")
        body.extend(chunk)
    webhook_id = verify_signature(
        settings.fathom_webhook_secret.get_secret_value(), request.headers, bytes(body)
    )
    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(400, "Fathom webhook body must be a UTF-8 JSON object") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Fathom webhook body must be a UTF-8 JSON object")

    logger.info("Fathom webhook received webhook_id=%s payload=%s",
                json.dumps(webhook_id), json.dumps(payload, separators=(",", ":")))
    return FathomWebhookReceipt()
