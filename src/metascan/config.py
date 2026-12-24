"""All configuration comes from environment variables (12-factor style).

That way the same container image runs locally (docker compose / .env),
in CI, and in Kubernetes (ConfigMap + Secret) without code changes.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

SYSTEM_SCHEMAS = {"information_schema", "mysql", "performance_schema", "sys"}


def _env(name: str, default: str | None = None, required: bool = False) -> str:
    value = os.getenv(name, default)
    if required and not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value or ""


def _bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _csv(name: str) -> set[str]:
    return {s.strip() for s in _env(name, "").split(",") if s.strip()}


@dataclass(frozen=True)
class DBConfig:
    host: str
    port: int
    user: str
    password: str
    database: str | None = None
    ssl_ca: str | None = None

    @classmethod
    def from_env(cls, prefix: str, database_required: bool = False) -> "DBConfig":
        return cls(
            host=_env(f"{prefix}_HOST", required=True),
            port=int(_env(f"{prefix}_PORT", "3306")),
            user=_env(f"{prefix}_USER", required=True),
            password=_env(f"{prefix}_PASSWORD", required=True),
            database=_env(f"{prefix}_DATABASE", required=database_required) or None,
            ssl_ca=_env(f"{prefix}_SSL_CA") or None,
        )


@dataclass(frozen=True)
class SLMConfig:
    enabled: bool
    url: str
    model: str
    timeout: int
    auto_pull: bool


@dataclass(frozen=True)
class Settings:
    source_name: str
    source: DBConfig
    catalog: DBConfig
    slm: SLMConfig
    include_schemas: set[str] = field(default_factory=set)
    exclude_schemas: set[str] = field(default_factory=set)
    sample_values: bool = False
    sample_limit: int = 3
    force_enrich: bool = False
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            source_name=_env("SOURCE_NAME", required=True),
            source=DBConfig.from_env("SOURCE_DB"),
            catalog=DBConfig.from_env("CATALOG_DB", database_required=True),
            slm=SLMConfig(
                enabled=_bool("SLM_ENABLED", True),
                url=_env("SLM_URL", "http://localhost:11434").rstrip("/"),
                model=_env("SLM_MODEL", "qwen2.5:1.5b"),
                timeout=int(_env("SLM_TIMEOUT", "120")),
                auto_pull=_bool("SLM_AUTO_PULL", True),
            ),
            include_schemas=_csv("INCLUDE_SCHEMAS"),
            exclude_schemas=_csv("EXCLUDE_SCHEMAS") | SYSTEM_SCHEMAS,
            sample_values=_bool("SAMPLE_VALUES", False),
            sample_limit=int(_env("SAMPLE_LIMIT", "3")),
            force_enrich=_bool("FORCE_ENRICH", False),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
        )
