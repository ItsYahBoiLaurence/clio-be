from fastapi.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp

from app.config import get_settings


class ConfiguredCORSMiddleware(CORSMiddleware):
    def __init__(self, app: ASGIApp) -> None:
        # Load configuration when the middleware stack starts, rather than on import.
        settings = get_settings()
        super().__init__(
            app,
            allow_origins=(settings.cors_allowed_origins
                           if settings.cors_allowed_origins is not None
                           else settings.clerk_authorized_parties),
            allow_credentials=False,
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
        )
