from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    clerk_secret_key: SecretStr
    clerk_issuer_url: str
    clerk_authorized_parties: Annotated[list[str], Field(min_length=1)]
    cors_allowed_origins: Annotated[list[str], Field(min_length=1)] | None = None

    @field_validator("clerk_secret_key")
    @classmethod
    def validate_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("Clerk secret key must not be empty")
        return value

    @field_validator("clerk_issuer_url")
    @classmethod
    def validate_issuer(cls, value: str) -> str:
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
            raise ValueError("Clerk issuer must be an HTTPS URL")
        return value

    @field_validator("clerk_authorized_parties", "cors_allowed_origins")
    @classmethod
    def validate_origins(cls, values: list[str] | None) -> list[str] | None:
        from urllib.parse import urlsplit

        if values is None:
            return values
        for value in values:
            parsed = urlsplit(value)
            if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                    or parsed.path or parsed.query or parsed.fragment or parsed.username
                    or value != value.strip()):
                raise ValueError("Allowed origins must be exact HTTP(S) origins")
        return values


@lru_cache
def get_settings() -> Settings:
    return Settings()
