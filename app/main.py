from contextlib import asynccontextmanager
import asyncio

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.exc import SQLAlchemyError
from pydantic import BaseModel

from app.auth import CurrentUser
from app.config import get_settings
from app.cors import ConfiguredCORSMiddleware
from app.diagnostics import log_infrastructure_error
from app.uploads import router, cleanup_expired


async def maintain_uploads():
    while True:
        try:
            await asyncio.to_thread(cleanup_expired)
        except Exception as exc:
            log_infrastructure_error("upload_cleanup", exc)
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    task = asyncio.create_task(maintain_uploads()) if all((settings.database_url, settings.b2_bucket, settings.b2_endpoint_url, settings.b2_region, settings.b2_key_id, settings.b2_application_key)) else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


class CurrentUserResponse(BaseModel):
    user_id: str


def create_app() -> FastAPI:
    app = FastAPI(
        title="Clio API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(ConfiguredCORSMiddleware)
    app.include_router(router)

    async def infrastructure_unavailable(request, exc):
        route = request.scope.get("route")
        log_infrastructure_error(getattr(route, "path", "upload_request"), exc)
        return JSONResponse(status_code=503, content={"detail": "Upload service is unavailable. Check backend database migration and B2 configuration/permissions, then retry."})

    for error_type in (SQLAlchemyError, BotoCoreError, ClientError):
        app.add_exception_handler(error_type, infrastructure_unavailable)

    @app.get("/health")
    async def health_check():
        return {"status": "ok"}

    @app.get("/auth/me")
    async def current_user(user: CurrentUser) -> CurrentUserResponse:
        return CurrentUserResponse(user_id=user.user_id)

    return app


app = create_app()
