from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    clerk_secret_key: SecretStr
    clerk_issuer_url: str
    clerk_authorized_parties: Annotated[list[str], Field(min_length=1)]
    cors_allowed_origins: Annotated[list[str], Field(min_length=1)] | None = None
    database_url: SecretStr | None = None
    b2_endpoint_url: str | None = None
    b2_region: str | None = None
    b2_bucket: str | None = None
    b2_key_id: SecretStr | None = None
    b2_application_key: SecretStr | None = None
    b2_prefix: str = "clio/"
    transcription_enabled: bool = False
    webhook_testing: bool = False
    webhooks_enabled: bool = False
    webhook_encryption_key: SecretStr | None = None
    webhook_allowed_hosts: list[str] = Field(default_factory=list)
    webhook_timeout_seconds: int = Field(default=10, ge=1, le=30)
    webhook_max_attempts: int = Field(default=5, ge=1, le=20)
    fathom_webhook_secret: SecretStr | None = None
    fathom_webhook_max_bytes: int = Field(default=10_485_760, gt=0)
    fathom_api_key: SecretStr | None = None
    fathom_download_wait_seconds: int = Field(default=1800, ge=60, le=86400)
    fathom_media_timeout_seconds: int = Field(default=1800, ge=30, le=7200)

    @field_validator("fathom_webhook_secret")
    @classmethod
    def validate_fathom_secret(cls, value: SecretStr | None) -> SecretStr | None:
        import base64
        import binascii

        if value is None or not value.get_secret_value().strip():
            return None
        secret = value.get_secret_value().strip()
        try:
            if not secret.startswith("whsec_") or not base64.b64decode(secret[6:], validate=True):
                raise ValueError
        except (ValueError, binascii.Error):
            raise ValueError("Fathom webhook secret must use Fathom's signing-key format") from None
        return SecretStr(secret)

    @model_validator(mode="after")
    def validate_webhooks(self):
        from cryptography.fernet import Fernet
        from urllib.parse import urlsplit

        for host in self.webhook_allowed_hosts:
            if host == "::1":
                continue
            parsed = urlsplit("https://" + host)
            if not host or parsed.hostname != host or parsed.netloc != host or parsed.path or "*" in host:
                raise ValueError("Webhook hosts must be lowercase exact hostnames without ports")
        if self.webhooks_enabled:
            if not self.webhook_encryption_key or not self.webhook_allowed_hosts:
                raise ValueError("Enabled webhooks require an encryption key and allowed hosts")
            try:
                Fernet(self.webhook_encryption_key.get_secret_value().encode())
            except (ValueError, TypeError):
                raise ValueError("Webhook encryption key must be a Fernet key") from None
        return self
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    transcription_adapter: str | None = None
    transcription_chunk_seconds: int = Field(default=300, ge=30, le=600)
    openrouter_api_key: SecretStr | None = None
    transcription_style: Literal["clean", "verbatim"] = "clean"
    transcription_phrases: list[str] = Field(default_factory=list, max_length=10000)
    upload_part_bytes: int = Field(default=16_777_216, ge=5_242_880, le=104_857_600)
    document_max_bytes: int = Field(default=100_000_000, gt=0)
    document_max_files: int = Field(default=20, ge=1, le=100)
    document_total_bytes: int = Field(default=2_000_000_000, gt=0)
    video_max_bytes: int = Field(default=2_000_000_000, gt=0)
    video_max_files: int = Field(default=5, ge=1, le=100)
    video_total_bytes: int = Field(default=10_000_000_000, gt=0)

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
