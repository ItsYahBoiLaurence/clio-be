"""Sanitized infrastructure logging: never include exception messages or DSNs."""
import logging
import re

from botocore.exceptions import ClientError

logger = logging.getLogger("clio.infrastructure")


def log_infrastructure_error(operation: str, exc: Exception) -> None:
    code = "unknown"
    if isinstance(exc, ClientError):
        candidate = exc.response.get("Error", {}).get("Code", "")
        if candidate in {"AccessDenied", "NoSuchBucket", "NoSuchKey", "NoSuchUpload",
                         "InvalidAccessKeyId", "SignatureDoesNotMatch", "RequestTimeout",
                         "ServiceUnavailable", "InternalError", "403", "404", "500", "503"}:
            code = candidate
    else:
        candidate = getattr(getattr(exc, "orig", None), "sqlstate", None)
        if isinstance(candidate, str) and re.fullmatch(r"[0-9A-Z]{5}", candidate):
            code = candidate
    logger.warning("Infrastructure failure operation=%s exception=%s code=%s",
                   operation, type(exc).__name__, code)
