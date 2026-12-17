"""Configuration: config/jarvis.toml, then config/jarvis.local.toml, then JARVIS_* env vars.

Later sources override earlier ones. Nested fields use a double underscore in env
vars, e.g. ``JARVIS_LLM__MODEL=qwen3:4b`` or ``JARVIS_AUDIT__LOG_CONTENT=true``.
Secrets never live here. The default brain is a local Ollama model (ADR-0005) and needs
none; the optional Claude provider's credential is resolved by the ``anthropic`` SDK
itself (``ant auth login`` profile or ``ANTHROPIC_API_KEY``).
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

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


class STTConfig(BaseModel):
    model: Literal["base", "small", "medium"] = "small"
    # auto: try the GPU, fall back to the CPU if CUDA libraries are missing (ADR-0006).
    device: Literal["auto", "cuda", "cpu"] = "auto"
    # auto: float16 on the GPU, int8 on the CPU.
    compute_type: Literal["auto", "float16", "int8_float16", "int8", "float32"] = "auto"
    language: str = "en"  # an ISO code, or "auto" to detect
    beam_size: int = Field(default=5, ge=1, le=10)


class TTSConfig(BaseModel):
    voice: str = "bm_george"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    # ONNX Runtime threads for synthesis. 0 = half the logical CPUs (the physical cores
    # here), which keeps RTF ~0.4 and leaves CPU for the audio thread and the Bridge.
    cpu_threads: int = Field(default=0, ge=0, le=64)


class VoiceConfig(BaseModel):
    enabled: bool = True
    max_record_s: float = Field(default=30.0, gt=0, le=120)
    # Device name substrings as `python -m sounddevice` lists them; "" = Windows default.
    input_device: str = ""
    output_device: str = ""
    # Load STT and TTS in the background at startup so the first press is fast.
    warmup: bool = True
    models_dir: Path = REPO_ROOT / "models"
    stt: STTConfig = Field(default_factory=STTConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)

    @field_validator("models_dir")
    @classmethod
    def _resolve_models_dir(cls, v: Path) -> Path:
        return v if v.is_absolute() else REPO_ROOT / v


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class LLMConfig(BaseModel):
    """The brain. ``provider`` picks the implementation at startup (ADR-0005)."""

    provider: Literal["ollama", "claude"] = "ollama"
    # Model for the active provider, e.g. "qwen3:8b" (ollama) or "claude-opus-5-5" (claude).
    model: str = "qwen3:8b"
    # --- ollama ---
    base_url: str = "http://127.0.0.1:11434"
    think: bool = False
    num_ctx: int = 8192
    keep_alive: str = "10m"
    request_timeout_s: float = 120.0
    # --- claude (optional, dormant) ---
    effort: str = "medium"
    max_tokens: int = 16000

    @field_validator("base_url")
    @classmethod
    def _loopback_base_url(cls, v: str) -> str:
        u = urlparse(v)
        if u.scheme not in ("http", "https") or not _is_loopback_host(u.hostname):
            raise ValueError(
                f"llm.base_url must be an http URL on a loopback address, got {v!r}; "
                "JARVIS does not send chats to a remote model server"
            )
        return v.rstrip("/")

    @property
    def paid(self) -> bool:
        return self.provider == "claude"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JARVIS_",
        env_nested_delimiter="__",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 8765
    llm: LLMConfig = Field(default_factory=LLMConfig)
    system_prompt_path: Path = REPO_ROOT / "config" / "system_prompt.md"
    # Cost meter and daily cap apply only to a paid provider (llm.provider = "claude").
    prices: dict[str, ModelPrice] = Field(default_factory=_default_prices)
    daily_spend_cap_usd: float = 5.00
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"]
    )
    max_input_chars: int = 20000
    max_history_messages: int = 40
    token_file: Path | None = None  # default: %LOCALAPPDATA%\JARVIS\session.token
    audit: AuditConfig = Field(default_factory=AuditConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)

    @field_validator("host")
    @classmethod
    def _loopback_only(cls, v: str) -> str:
        if not _is_loopback_host(v):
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
