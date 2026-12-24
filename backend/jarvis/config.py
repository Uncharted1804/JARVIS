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
import re
import tomllib
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def app_data_dir() -> Path:
    """%LOCALAPPDATA%\\JARVIS: the per-user folder for the token file and memory.db."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "JARVIS"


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
    # While the mic is open, run a small GPU pass each second so a laptop GPU doesn't
    # clock down while you speak (~180 ms faster transcription after release).
    keep_gpu_warm: bool = True


class TTSConfig(BaseModel):
    voice: str = "bm_george"
    speed: float = Field(default=1.15, ge=0.5, le=2.0)  # kokoro-onnx accepts 0.5-2.0
    # ONNX Runtime threads for synthesis. 0 = half the logical CPUs (the physical cores
    # here), which keeps RTF ~0.4 and leaves CPU for the audio thread and the Bridge.
    cpu_threads: int = Field(default=0, ge=0, le=64)


class WakeConfig(BaseModel):
    """Hands-free "Hey JARVIS" (Phase 2b, ADR-0007). The mic stays open while it is on."""

    # Always-listening at startup. Off by default: turn it on here, in the Face, or with
    # the toggle hotkey. The runtime switch is not written back to this file.
    enabled: bool = False
    model: Literal["hey_jarvis"] = "hey_jarvis"  # openWakeWord pretrained model
    threshold: float = Field(default=0.5, gt=0, lt=1)
    # While JARVIS speaks, its own voice reaches the mic: demand a higher score then.
    threshold_while_speaking: float = Field(default=0.8, gt=0, lt=1)
    cooldown_s: float = Field(default=2.0, ge=0, le=30)
    # Ignore detections this soon after a spoken chunk starts (onsets reach the mic first).
    ignore_after_chunk_ms: int = Field(default=300, ge=0, le=2000)
    # After the wake word: record until this much silence, at most max_utterance_s.
    end_silence_ms: int = Field(default=700, ge=200, le=3000)
    max_utterance_s: float = Field(default=15.0, gt=1, le=60)
    wait_for_speech_s: float = Field(default=5.0, gt=0.5, le=30)  # give up if nothing said
    vad_threshold: float = Field(default=0.5, gt=0, lt=1)
    # Audio from just before the detection kept with the command (words said while the
    # detector caught up). The ring buffer never holds more than 2 s.
    preroll_s: float = Field(default=1.0, ge=0, le=2.0)
    acknowledge: Literal["tone", "none"] = "tone"  # soft chime when the wake word is heard


class HotkeyConfig(BaseModel):
    """System-wide hotkeys (work while the browser is unfocused; no admin rights)."""

    enabled: bool = True
    push_to_talk: str = "ctrl+alt+j"  # hold
    stop: str = "ctrl+alt+k"  # stop speaking / cancel the reply
    toggle_listening: str = "ctrl+alt+m"  # always-listening on/off

    @field_validator("push_to_talk", "stop", "toggle_listening")
    @classmethod
    def _valid_combo(cls, v: str) -> str:
        from jarvis.voice.hotkeys import parse_combo

        return parse_combo(v).text

    @model_validator(mode="after")
    def _distinct(self) -> HotkeyConfig:
        combos = [self.push_to_talk, self.stop, self.toggle_listening]
        if len(set(combos)) != len(combos):
            raise ValueError("hotkeys must be different from each other")
        return self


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
    wake: WakeConfig = Field(default_factory=WakeConfig)
    hotkeys: HotkeyConfig = Field(default_factory=HotkeyConfig)
    # Spoken filler ("One sec.") while a web search or page read runs and nothing has been
    # said yet (voice replies only). It starts filler_delay_ms after the tool starts, and
    # never before filler_min_step_ms after the message arrived; a tool that finishes
    # first cancels it. The fillers are synthesised once at startup.
    search_filler: bool = True
    filler_delay_ms: int = Field(default=300, ge=0, le=5000)
    filler_min_step_ms: int = Field(default=700, ge=0, le=10_000)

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


KNOWN_TOOLS = (
    "web_search",
    "web_fetch",
    "get_time",
    "open_url",
    "memory_search",
)


class WebToolsConfig(BaseModel):
    # Characters of a search result list / page text given to the model (per result).
    max_chars: int = Field(default=6000, ge=500, le=50_000)
    region: str = Field(default="us-en", pattern=r"^[a-z]{2}-[a-z]{2}$")  # ddgs region
    search_timeout_s: float = Field(default=5.0, gt=0, le=60)
    # Once one of the parallel searches (news, web) returns, the other gets this long.
    search_grace_s: float = Field(default=1.0, ge=0, le=30)
    fetch_timeout_s: float = Field(default=10.0, gt=0, le=60)
    max_download_bytes: int = Field(default=2_000_000, ge=10_000, le=20_000_000)
    max_redirects: int = Field(default=3, ge=0, le=10)
    # Search-then-read: web_search reads this many of the top results itself (0 = off),
    # giving each page up to read_chars of text, all within read_budget_s.
    read_pages: int = Field(default=2, ge=0, le=4)
    read_chars: int = Field(default=2500, ge=200, le=20_000)
    read_budget_s: float = Field(default=4.0, gt=0, le=30)
    # Sites whose pages give no readable text to a plain fetch (domain or its subdomains):
    # listed as snippets, never read.
    read_skip_domains: list[str] = Field(default_factory=lambda: ["msn.com"])
    # Needs-data queries (a temperature, price, score, date or time): when no page read
    # and no snippet holds that kind of figure, read up to extra_reads more results within
    # extra_budget_s, as long as the whole search stays under step_cap_s. Results on
    # data_domains for that kind of query are read first.
    extra_reads: int = Field(default=2, ge=0, le=4)
    extra_budget_s: float = Field(default=3.0, gt=0, le=30)
    step_cap_s: float = Field(default=8.0, gt=0, le=60)
    data_domains: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "weather": ["holiday-weather.com", "accuweather.com"],
            "price": ["xe.com", "coinmarketcap.com"],
            "score": ["espn.in", "espn.com", "bbc.com"],
            "time": ["railyatri.in"],
        }
    )
    # "Latest" queries: news from the last month, newest first; results older than this
    # are dropped when at least 2 newer ones exist.
    recent_days: int = Field(default=30, ge=1, le=365)

    @field_validator("read_skip_domains")
    @classmethod
    def _domains(cls, v: list[str]) -> list[str]:
        out = [d.strip().lower().removeprefix("www.") for d in v]
        if any(not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d) for d in out):
            raise ValueError("tools.web.read_skip_domains must be plain domains like msn.com")
        return out

    @field_validator("data_domains")
    @classmethod
    def _data_domains(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        out = {k: [d.strip().lower().removeprefix("www.") for d in ds] for k, ds in v.items()}
        for ds in out.values():
            if any(not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d) for d in ds):
                raise ValueError("tools.web.data_domains must list plain domains like xe.com")
        return out


class ToolsConfig(BaseModel):
    enabled: list[str] = Field(default_factory=lambda: list(KNOWN_TOOLS))
    max_rounds: int = Field(default=4, ge=1, le=10)  # tool rounds per user turn
    # Tools the model sees in one turn (the 8B model gets worse with many): the built-ins
    # always, then MCP tools picked by a code-side intent match (ADR-0011).
    max_exposed: int = Field(default=12, ge=1, le=64)
    # Let the model think (qwen3 think=true) on the turn that answers from tool results;
    # tool decisions and no-tool replies stay fast. The thinking text is never shown.
    think_after_tools: bool = False
    # Check each sentence of an answer built from web results against those results;
    # hold back claims that aren't there (ADR-0009).
    grounding_guard: bool = True
    web: WebToolsConfig = Field(default_factory=WebToolsConfig)

    @field_validator("enabled")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - set(KNOWN_TOOLS))
        if unknown:
            raise ValueError(f"tools.enabled: unknown tools {unknown}; known: {KNOWN_TOOLS}")
        return v


class PermissionsConfig(BaseModel):
    # L2 (approval) requests: no answer within this time = deny.
    approval_timeout_s: float = Field(default=60.0, ge=5, le=600)


class MemoryConfig(BaseModel):
    """Persistent sessions and long-term memory (Phase 4, ADR-0010)."""

    enabled: bool = True
    db_path: Path | None = None  # default: %LOCALAPPDATA%\JARVIS\memory.db
    # Sessions not touched for this many days are deleted (0 = keep forever).
    history_days: int = Field(default=0, ge=0, le=36500)
    # Memories that match the message (FTS) are the last to be left out on overflow.
    recall_k: int = Field(default=5, ge=0, le=20)
    # Minimum relevance (-bm25) for an FTS match to be recalled; 0 = any match.
    recall_min_score: float = Field(default=0.0, ge=0)
    recall_tokens: int = Field(default=600, ge=50, le=2000)  # size of the <memory> block
    # A new memory supersedes an old one of the same kind when their content words
    # overlap at least this much (Jaccard), or when the model names it in `replaces`.
    supersede_overlap: float = Field(default=0.5, gt=0, le=1)
    episodes: bool = True  # summarise finished conversations
    episode_idle_min: float = Field(default=15, gt=0, le=1440)
    episode_min_user_turns: int = Field(default=4, ge=1, le=100)

    def resolved_db_path(self) -> Path:
        return self.db_path if self.db_path is not None else app_data_dir() / "memory.db"


class SystemConfig(BaseModel):
    """Low-memory protection (Phase 5c, jarvis.memory_guard): above `memory_unload_pct`
    of the commit limit, and only between replies, the Bridge unloads the Ollama model."""

    memory_guard: bool = True
    memory_unload_pct: float = Field(default=90.0, ge=50.0, le=99.0)
    memory_check_s: float = Field(default=15.0, ge=1.0)
    memory_unload_cooldown_s: float = Field(default=300.0, ge=0.0)
    # The start-up peak (model + Whisper + Kokoro loading) is not low memory: wait this
    # long after the warm-up finishes, then require this many checks in a row above.
    memory_startup_grace_s: float = Field(default=120.0, ge=0.0)
    memory_sustain_checks: int = Field(default=3, ge=1, le=20)


class PersonaConfig(BaseModel):
    # Substituted for {user_name} in the system prompt and the style examples.
    user_name: str = Field(default="", max_length=60)
    examples_path: Path = REPO_ROOT / "config" / "persona_examples.toml"

    @field_validator("user_name")
    @classmethod
    def _plain_name(cls, v: str) -> str:
        v = v.strip()
        if any(c in v for c in "{}\n\r"):
            raise ValueError("persona.user_name must be a plain name")
        return v

    @field_validator("examples_path", mode="after")
    @classmethod
    def _resolve_examples_path(cls, v: Path) -> Path:
        return v if v.is_absolute() else REPO_ROOT / v


def personalise(text: str, user_name: str) -> str:
    """Fill {user_name}; without a name, drop a vocative ", {user_name}" and say "the user"."""
    if not user_name:
        text = re.sub(r", \{user_name\}(?=[.!?,])", "", text)  # "Evening, {user_name}."
    return text.replace("{user_name}", user_name or "the user")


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
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://tauri.localhost",  # the desktop app (Tauri 2, Windows, ADR-0012)
        ]
    )
    max_input_chars: int = 20000
    max_history_messages: int = 40
    token_file: Path | None = None  # default: %LOCALAPPDATA%\JARVIS\session.token
    audit: AuditConfig = Field(default_factory=AuditConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    persona: PersonaConfig = Field(default_factory=PersonaConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    system: SystemConfig = Field(default_factory=SystemConfig)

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
        return self.token_file if self.token_file is not None else app_data_dir() / "session.token"

    def load_system_prompt(self) -> str:
        text = self.system_prompt_path.read_text(encoding="utf-8").strip()
        return personalise(text, self.persona.user_name)

    def load_persona_examples(self) -> list[dict[str, str]]:
        """Style examples as alternating user/assistant messages ([] if the file is absent).

        Raises ValueError if the file exists but is malformed.
        """
        path = self.persona.examples_path
        if not path.is_file():
            return []
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ValueError(f"{path.name}: {e}") from e
        out: list[dict[str, str]] = []
        for i, ex in enumerate(data.get("example", []), 1):
            user, reply = ex.get("user"), ex.get("assistant")
            if not (
                isinstance(user, str) and isinstance(reply, str) and user.strip() and reply.strip()
            ):
                raise ValueError(f"{path.name}: example {i} needs non-empty 'user' and 'assistant'")
            name = self.persona.user_name
            out.append({"role": "user", "content": personalise(user.strip(), name)})
            out.append({"role": "assistant", "content": personalise(reply.strip(), name)})
        return out
