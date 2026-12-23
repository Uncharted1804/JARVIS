"""config/mcp.toml: which MCP servers to run, and what each of their tools may do (ADR-0011).

- Only tools listed under [servers.<name>.tools] reach the model (an allowlist), at the
  level config gives them. A server's annotations (readOnlyHint ...) never lower it.
- No secrets in this file, ever. A later server that needs a token names it in
  [servers.<name>.secret_env] as a Windows Credential Manager entry (read with keyring when
  the server starts). A literal token anywhere in the file is refused at load.
- Runtime overrides (the Capabilities panel's on/off switch) live in
  %LOCALAPPDATA%\\JARVIS\\capabilities.json, never in the repo config.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from jarvis.config import app_data_dir, config_dir
from jarvis.tools.base import Level


class McpConfigError(ValueError):
    """mcp.toml can't be used (never echoes a secret value)."""


# A token-looking string: provider prefixes, private keys, JWTs, AWS keys, a Bearer header.
_SECRET_VALUE = re.compile(
    r"sk-ant-|\bsk-[A-Za-z0-9]{16,}|\bgh[pousr]_[A-Za-z0-9]{20,}|github_pat_|xox[abpors]-"
    r"|-----BEGIN|\beyJ[A-Za-z0-9_-]{10,}\.eyJ|\bAKIA[0-9A-Z]{16}\b|\bBearer\s+\S{8,}"
    r"|\bya29\.[A-Za-z0-9_-]{20,}|\bAIza[0-9A-Za-z_-]{30,}",
)
# A key that would hold a secret. Its value must be a credential name in secret_env.
_SECRET_KEY = re.compile(r"(?:^|_)(?:token|secret|password|passwd|api_?key|apikey|auth)$", re.I)
_CRED_NAME = re.compile(r"^[A-Za-z0-9 ._:/-]{1,128}$")
# Ollama / OpenAI function names: letters, digits, _ and -, at most 64.
TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _scan_for_secrets(node: Any, path: str = "") -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            in_secret_env = ".secret_env." in f".{here}" and here.count(".") >= 3
            if _SECRET_KEY.search(str(k)) and not in_secret_env and isinstance(v, str):
                raise McpConfigError(
                    f"{here}: secrets don't go in mcp.toml; name a Credential Manager entry "
                    "under [servers.<name>.secret_env] instead"
                )
            _scan_for_secrets(v, here)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _scan_for_secrets(v, f"{path}[{i}]")
    elif isinstance(node, str) and _SECRET_VALUE.search(node):
        raise McpConfigError(
            f"{path}: looks like a literal token; secrets don't go in mcp.toml "
            "(name a Credential Manager entry under secret_env)"
        )


def expand(value: str, **extra: str) -> str:
    """%VAR% (Windows) and $VAR expanded; {sandbox} replaced."""
    for k, v in extra.items():
        value = value.replace("{" + k + "}", v)
    return os.path.expandvars(value)


class McpServerConfig(BaseModel):
    name: str
    enabled: bool = True
    transport: Literal["stdio"] = "stdio"  # HTTP / remote servers: later, after a review
    command: str
    args: list[str] = Field(default_factory=list)
    # The one folder a filesystem-style server may touch; the executor's path guard
    # refuses any path argument that resolves outside it.
    sandbox: str | None = None
    package: str = ""  # what was installed, e.g. "@modelcontextprotocol/server-filesystem"
    version: str = ""  # the pinned version (shown in the registry)
    default_level: Level = Level.L2  # for a listed tool given as "default"
    call_timeout_s: float = Field(default=15.0, gt=0, le=300)
    max_result_chars: int = Field(default=8000, ge=200, le=100_000)
    # Allowlist: tool name (exactly as in tools/list) -> level, or "default".
    tools: dict[str, str] = Field(default_factory=dict)
    # Arguments that hold paths (checked by the path guard when sandbox is set).
    path_args: list[str] = Field(default_factory=lambda: ["path", "paths", "source", "destination"])
    # Environment variable -> Credential Manager entry name (keyring). None in 5a.
    secret_env: dict[str, str] = Field(default_factory=dict)
    # Which turns get this server's tools: "read" / "write" -> tool names (the per-turn
    # tool budget; see tools.intent.file_intent).
    groups: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9]{0,15}", v):
            raise ValueError("server names are 1-16 lowercase letters or digits")
        return v

    @field_validator("tools")
    @classmethod
    def _levels(cls, v: dict[str, str]) -> dict[str, str]:
        for tool, level in v.items():
            if level != "default" and level not in {"L1", "L2", "L3"}:
                raise ValueError(f"{tool}: level must be L1, L2, L3 or default")
        return v

    @field_validator("secret_env")
    @classmethod
    def _creds(cls, v: dict[str, str]) -> dict[str, str]:
        for env, cred in v.items():
            if not _CRED_NAME.fullmatch(cred):
                raise ValueError(f"secret_env.{env}: give a Credential Manager entry name")
        return v

    def level_of(self, tool: str) -> Level | None:
        """The configured level, or None: not listed, so hidden from the model."""
        lv = self.tools.get(tool)
        if lv is None:
            return None
        return self.default_level if lv == "default" else Level(lv)

    def resolved_sandbox(self) -> Path | None:
        return Path(expand(self.sandbox)) if self.sandbox else None

    def resolved_args(self) -> list[str]:
        box = str(self.resolved_sandbox() or "")
        return [expand(a, sandbox=box) for a in self.args]


class McpConfig(BaseModel):
    servers: dict[str, McpServerConfig] = Field(default_factory=dict)


def overrides_path() -> Path:
    return app_data_dir() / "capabilities.json"


def read_overrides(path: Path | None = None) -> dict[str, bool]:
    """Server on/off switches set in the Capabilities panel: {server: enabled}."""
    p = path or overrides_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    servers = data.get("servers", {}) if isinstance(data, dict) else {}
    return {
        k: bool(v.get("enabled"))
        for k, v in servers.items()
        if isinstance(v, dict) and isinstance(v.get("enabled"), bool)
    }


def write_override(server: str, enabled: bool, path: Path | None = None) -> None:
    p = path or overrides_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data.setdefault("servers", {})[server] = {"enabled": enabled}
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def load_mcp_config(
    path: Path | None = None, *, overrides: dict[str, bool] | None = None
) -> McpConfig:
    """Read mcp.toml (missing file: no servers). Refuses literal secrets. Applies the
    runtime on/off overrides."""
    p = path or config_dir() / "mcp.toml"
    if not p.exists():
        return McpConfig()
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise McpConfigError(f"{p.name}: {e}") from None
    _scan_for_secrets(raw)
    servers: dict[str, McpServerConfig] = {}
    for name, body in (raw.get("servers") or {}).items():
        if not isinstance(body, dict):
            raise McpConfigError(f"servers.{name}: expected a table")
        try:
            servers[name] = McpServerConfig(name=name, **body)
        except ValidationError as e:
            first = e.errors()[0]
            loc = ".".join(str(x) for x in first["loc"])
            raise McpConfigError(f"servers.{name}.{loc}: {first['msg']}") from None
    for name, on in (read_overrides() if overrides is None else overrides).items():
        if name in servers:
            servers[name] = servers[name].model_copy(update={"enabled": on})
    return McpConfig(servers=servers)
