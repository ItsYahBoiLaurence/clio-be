from contextlib import asynccontextmanager

from fastapi import FastAPI
from pydantic import BaseModel

from app.auth import CurrentUser
from app.config import get_settings
from app.cors import ConfiguredCORSMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_settings()
    yield


class CurrentUserResponse(BaseModel):
    user_id: str


def create_app() -> FastAPI:
    app = FastAPI(
        title="Clio API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.add_middleware(ConfiguredCORSMiddleware)

    @app.get("/health")
    async def health_check():
        return {"status": "ok"}

    @app.get("/auth/me")
    async def current_user(user: CurrentUser) -> CurrentUserResponse:
        return CurrentUserResponse(user_id=user.user_id)

    return app


app = create_app()
