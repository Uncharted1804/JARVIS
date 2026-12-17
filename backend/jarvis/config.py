"""Configuration: config/jarvis.toml, then config/jarvis.local.toml, then JARVIS_* env vars.

Later sources override earlier ones. Nested fields use a double underscore in env
vars, e.g. ``JARVIS_AUDIT__LOG_CONTENT=true``. Secrets never live here: the Claude
credential is resolved by the ``anthropic`` SDK itself (``ant auth login`` profile or
``ANTHROPIC_API_KEY``).
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def config_dir() -> Path:
    return Path(os.environ.get("JARVIS_CONFIG_DIR", REPO_ROOT / "config"))


class ModelPrice(BaseModel):
    """USD per 1M tokens."""

    input: float
    output: float
    cache_read: float
    # Cache writes (5-minute TTL) cost 1.25x input unless set explicitly.
    cache_write: float | None = None

    @property
    def cache_write_rate(self) -> float:
        return self.cache_write if self.cache_write is not None else self.input * 1.25


def _default_prices() -> dict[str, ModelPrice]:
    return {
        "claude-opus-5-5": ModelPrice(input=4.0, output=20.0, cache_read=0.20),
        "claude-sonnet-5-5": ModelPrice(input=2.0, output=10.0, cache_read=0.10),
        "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_read=0.01),
        # Possible server-side refusal-fallback targets.
        "claude-opus-5": ModelPrice(input=5.0, output=25.0, cache_read=0.50),
        "claude-opus-4-8": ModelPrice(input=5.0, output=25.0, cache_read=0.50),
    }


class AuditConfig(BaseModel):
    log_content: bool = False
    dir: Path = REPO_ROOT / "logs"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JARVIS_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 8765
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    max_tokens: int = 16000
    system_prompt_path: Path = REPO_ROOT / "config" / "system_prompt.md"
    prices: dict[str, ModelPrice] = Field(default_factory=_default_prices)
    daily_spend_cap_usd: float = 5.00
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    max_input_chars: int = 20000
    max_history_messages: int = 40
    token_file: Path | None = None  # default: %LOCALAPPDATA%\JARVIS\session.token
    audit: AuditConfig = Field(default_factory=AuditConfig)

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        if v == "localhost":
            return v
        try:
            ip = ipaddress.ip_address(v)
        except ValueError as e:
            raise ValueError(f"host must be a loopback address, got {v!r}") from e
        if not ip.is_loopback:
            raise ValueError(
                f"host must be a loopback address (127.0.0.1 or ::1), got {v!r}; "
                "JARVIS never listens on the network"
            )
        return v

    @field_validator("max_history_messages")
    @classmethod
    def _even_history(cls, v: int) -> int:
        if v < 2:
            raise ValueError("max_history_messages must be at least 2")
        return v

    @field_validator("system_prompt_path", mode="after")
    @classmethod
    def _resolve_prompt_path(cls, v: Path) -> Path:
        return v if v.is_absolute() else REPO_ROOT / v

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        cdir = config_dir()
        # Earlier sources win.
        return (
            init_settings,
            env_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=cdir / "jarvis.local.toml"),
            TomlConfigSettingsSource(settings_cls, toml_file=cdir / "jarvis.toml"),
        )

    def resolved_token_file(self) -> Path:
        if self.token_file is not None:
            return self.token_file
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "JARVIS" / "session.token"

    def load_system_prompt(self) -> str:
        return self.system_prompt_path.read_text(encoding="utf-8").strip()
