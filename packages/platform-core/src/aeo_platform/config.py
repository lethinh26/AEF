from functools import lru_cache
from typing import Literal
from urllib.parse import quote, unquote, urlsplit

from aeo_contracts.redaction import Redactor
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AEO_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: str = "local"
    log_level: str = "INFO"
    database_url: str = "postgresql+asyncpg://aeo:aeo_local_only_change_me@127.0.0.1:5432/aeo"
    cors_origins: list[str] = ["http://localhost:3000", "http://127.0.0.1:3000"]
    s3_endpoint_url: str = "http://127.0.0.1:9000"
    s3_access_key: str = "aeo-local"
    s3_secret_key: str = "aeo_local_object_store_change_me"
    s3_bucket: str = "aeo-artifacts"
    github_token: SecretStr | None = None
    github_repositories: list[str] = ["lethinh26/Clucky", "lethinh26/Llms-System"]
    github_public_repositories: list[str] = ["lethinh26/Clucky"]
    github_sync_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    auth_mode: Literal["local_observer", "oidc"] = "local_observer"
    oidc_issuer: str | None = None
    oidc_introspection_url: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_audience: str | None = None
    # Optional flat filename mounted under /run/secrets, never a client path.
    provider_manifest_name: str | None = None
    mission_worker_manifest_name: str | None = None
    world_event_manifest_name: str | None = None

    @property
    def github_token_value(self) -> str | None:
        if self.github_token is None:
            return None
        value = self.github_token.get_secret_value().strip()
        return value or None


@lru_cache
def get_settings() -> Settings:
    return Settings()


def runtime_redactor(settings: Settings | None = None) -> Redactor:
    """Use configured secret values internally without exposing them in diagnostics."""
    settings = settings or get_settings()
    db_password = urlsplit(settings.database_url).password
    values = (
        settings.github_token_value,
        settings.s3_secret_key,
        unquote(db_password) if db_password else None,
        settings.oidc_client_secret.get_secret_value() if settings.oidc_client_secret else None,
    )
    variants = {variant for value in values if value for variant in (value, quote(value, safe=""))}
    return Redactor(tuple(variants))
