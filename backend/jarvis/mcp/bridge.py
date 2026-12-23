"""MCP tools as JARVIS tools (ADR-0011).

Each allowlisted tool of a running server becomes a `McpTool`:
- name `mcp_<server>_<tool>` (Ollama function names: [A-Za-z0-9_-], at most 64);
- the description sanitised (it's the server's text, so untrusted) and cut to 300 chars;
- the server's input schema passed to the model and checked (jsonschema) before a call;
- the level from config, never lowered by the server's annotations;
- results flattened to text, capped at max_result_chars, always untrusted (taint);
- for a server with a sandbox, every path argument resolved and checked by the executor
  (`guard`) before the server sees the call; the server gets the resolved path.
"""

from __future__ import annotations

import copy
import re
from typing import Any, ClassVar

import jsonschema
from pydantic import BaseModel, ConfigDict, model_validator

from jarvis.mcp.config import McpServerConfig
from jarvis.mcp.manager import McpCallTimeout, McpManager, McpUnavailable
from jarvis.mcp.pathguard import PathRefused, relative, resolve_inside
from jarvis.tools.base import Level, ToolResult, TurnContext
from jarvis.tools.untrusted import truncate

DESCRIPTION_CHARS = 300
PROPERTY_DESCRIPTION_CHARS = 200
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Markup that could pose as JARVIS's own wrappers or instructions.
_MARKUP = re.compile(r"</?\s*[A-Za-z_][\w:-]*[^>]*>")
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_-]")


def tool_name(server: str, tool: str) -> str:
    """mcp_<server>_<tool>, in Ollama's function-name alphabet, at most 64 chars."""
    return f"mcp_{server}_{_UNSAFE_NAME.sub('_', tool)}"[:64]


def sanitize(text: str | None, limit: int = DESCRIPTION_CHARS) -> str:
    t = _MARKUP.sub(" ", _CONTROL.sub(" ", text or ""))
    t = " ".join(t.split())
    if len(t) > limit:
        t = t[: limit - 3].rsplit(" ", 1)[0].rstrip(" .,;:") + "..."
    return t


def clean_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The schema the model sees: no $schema, descriptions sanitised and cut."""
    s = copy.deepcopy(schema) if isinstance(schema, dict) else {}
    s.pop("$schema", None)
    s.setdefault("type", "object")
    s.setdefault("properties", {})

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if isinstance(node.get("description"), str):
                node["description"] = sanitize(node["description"], PROPERTY_DESCRIPTION_CHARS)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(s)
    return s


def make_params(schema: dict[str, Any], name: str) -> type[BaseModel]:
    """A pydantic model whose validation is the server's JSON schema."""
    shown = clean_schema(schema)
    raw = {k: v for k, v in (schema or {}).items() if k != "$schema"}
    validator = jsonschema.Draft202012Validator(raw or {"type": "object"})

    class McpArgs(BaseModel):
        model_config = ConfigDict(extra="allow")

        @model_validator(mode="before")
        @classmethod
        def _check(cls, data: Any) -> Any:
            errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
            if errors:
                e = errors[0]
                where = ".".join(str(p) for p in e.path) or "arguments"
                raise ValueError(f"{where}: {e.message[:160]}")
            return data

        @classmethod
        def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
            return copy.deepcopy(shown)

    McpArgs.__name__ = f"Args_{name}"
    return McpArgs


_GLOB = re.compile(r"[*?\[\]{}]")

# search_files matches names only (server-filesystem 2.5.0: a case-sensitive minimatch
# glob against each entry's path relative to the search folder). The result says so, so
# JARVIS doesn't say no file mentions something when no file NAME matched.
NAMES_ONLY_NOTE = (
    "(search_files matched file and folder names against {pattern!r}, not what's inside "
    "the files. If nothing matched, say no file name matched; don't say no file mentions "
    "it. Read a likely file to check its contents.)"
)


def name_pattern(pattern: str) -> str:
    """The pattern a search_files call means. The server reads it as a glob against the
    whole relative path, so a bare word ("pasta") matches only an entry named exactly
    that at the top, and "*.csv" only the top folder. A bare word becomes "name contains
    it, at any depth, any case"; a pattern with no folder part is matched at any depth."""
    p = pattern.strip().replace("\\", "/")
    if not p:
        return pattern
    if not _GLOB.search(p) and "/" not in p:
        letters = "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in p)
        return f"**/*{letters}*"
    if "/" not in p and not p.startswith("**"):
        return f"**/{p}"
    return p


def flatten(result: Any, limit: int) -> str:
    """CallToolResult content as text for the model: text as is, other blocks as a note."""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        kind = getattr(block, "type", "")
        if kind == "text":
            parts.append(block.text)
        elif kind == "image":
            parts.append(f"[an image, {getattr(block, 'mime_type', '?')}: not shown]")
        elif kind == "audio":
            parts.append(f"[audio, {getattr(block, 'mime_type', '?')}: not shown]")
        elif kind == "resource":
            res = getattr(block, "resource", None)
            text = getattr(res, "text", None)
            parts.append(
                text if isinstance(text, str) else f"[a resource: {getattr(res, 'uri', '')}]"
            )
        elif kind == "resource_link":
            parts.append(f"[a link: {getattr(block, 'name', '')} {getattr(block, 'uri', '')}]")
    if not parts and getattr(result, "structured_content", None) is not None:
        parts.append(str(result.structured_content))
    return truncate("\n".join(parts).strip() or "(no output)", limit)


_VERBS = {
    "list_directory": "Listing",
    "directory_tree": "Listing",
    "search_files": "Searching",
    "get_file_info": "Checking",
    "read_text_file": "Reading",
    "write_file": "Writing",
    "edit_file": "Editing",
    "append_file": "Adding to",
    "create_directory": "Creating folder",
    "move_file": "Moving",
}


class McpTool:
    """One allowlisted MCP tool (instance attributes stand in for the ClassVars)."""

    network: ClassVar[str] = "none (a local MCP server over stdio)"
    # What it returns is the user's private data (file contents): once one has run, web
    # calls in the session need approval (permissions.private_applies). Every MCP tool,
    # not only sandboxed ones: an authenticated server (mail, Phase 5b) is private too.
    returns_private: ClassVar[bool] = True

    def __init__(self, manager: McpManager, cfg: McpServerConfig, tool: Any, level: Level) -> None:
        self.manager = manager
        self.cfg = cfg
        self.server = cfg.name
        self.remote = tool.name
        self.name = tool_name(cfg.name, tool.name)  # type: ignore[misc]
        self.description = sanitize(tool.description)  # type: ignore[misc]
        self.params = make_params(tool.input_schema or {}, self.name)  # type: ignore[misc]
        self.level = level  # type: ignore[misc]
        self.timeout_s = cfg.call_timeout_s + 3.0  # the manager times out first
        self.data_sent = f"its arguments, to the local {cfg.name} server"  # type: ignore[misc]
        ann = getattr(tool, "annotations", None)
        self.annotations = (
            {k: v for k, v in ann.model_dump().items() if v is not None} if ann else {}
        )
        self._shown_paths: dict[str, str] = {}

    # ---- the executor's hooks --------------------------------------------------------

    def guard(self, args: BaseModel) -> tuple[BaseModel, dict[str, Any]]:
        """Resolve and check every path argument (PathRefused if any is outside the
        sandbox). Returns the arguments for the server (resolved paths) and the ones to
        show on the approval card (sandbox-relative)."""
        box = self.cfg.resolved_sandbox()
        data = args.model_dump()
        if self.remote == "search_files" and isinstance(data.get("pattern"), str):
            data["pattern"] = name_pattern(data["pattern"])
            args = self.params.model_validate(data)
        if box is None:
            return args, data
        sent, shown = dict(data), dict(data)
        for key in self.cfg.path_args:
            if key not in data:
                continue
            value = data[key]
            if isinstance(value, list):
                real = [resolve_inside(str(v), box) for v in value]
                sent[key] = real
                shown[key] = [relative(r, box) for r in real]
            else:
                real1 = resolve_inside(str(value), box)
                sent[key] = real1
                shown[key] = relative(real1, box)
        return self.params.model_validate(sent), shown

    def audit_fields(self, shown: dict[str, Any]) -> dict[str, Any]:
        """Server and sandbox-relative paths only: never contents."""
        paths = [
            p
            for k in self.cfg.path_args
            if k in shown
            for p in (shown[k] if isinstance(shown[k], list) else [shown[k]])
        ]
        return {"server": self.server, "paths": paths or None}

    def describe(self, args: BaseModel) -> str:
        data = args.model_dump()
        target = next(
            (str(data[k]) for k in self.cfg.path_args if isinstance(data.get(k), str)), ""
        )
        verb = _VERBS.get(self.remote, f"Using {self.remote} on")
        where = target.replace("\\", "/").rsplit("/", 1)[-1] if target else ""
        return f"Files: {verb} {where}".rstrip() if self.server == "files" else f"{verb} {where}"

    async def run(self, args: BaseModel, ctx: TurnContext) -> ToolResult:
        summary = self.describe(args)
        try:
            result = await self.manager.call(self.server, self.remote, args.model_dump())
        except McpCallTimeout as e:
            return ToolResult.fail(f"{e}; it was stopped. Tell the user.", summary)
        except McpUnavailable as e:
            return ToolResult.fail(f"the {self.server} server isn't available ({e}).", summary)
        except Exception as e:  # a crash mid-call: the manager restarts it
            return ToolResult.fail(
                f"the {self.server} server stopped during the call ({type(e).__name__}); "
                "it is being restarted. Tell the user it failed.",
                summary,
            )
        text = flatten(result, self.cfg.max_result_chars)
        if self.remote == "search_files":
            pattern = args.model_dump().get("pattern", "")
            text = f"{text}\n{NAMES_ONLY_NOTE.format(pattern=pattern)}"
        source = f"mcp:{self.server}/{self.remote}"
        if getattr(result, "is_error", False):
            return ToolResult(
                content=f"Error: {text}",
                summary=summary,
                error=True,
                untrusted=True,
                source_url=source,
            )
        return ToolResult(content=text, untrusted=True, summary=summary, source_url=source)


class McpToolset:
    """The allowlisted tools of the configured servers, and which ones a turn gets."""

    def __init__(self, manager: McpManager) -> None:
        self.manager = manager
        self._tools: dict[str, McpTool] = {}

    def _build(self, server: str) -> list[McpTool]:
        st = self.manager.servers[server]
        out = []
        for t in st.tools:
            level = st.cfg.level_of(t.name)
            if level is None:
                continue  # not in the allowlist: hidden
            name = tool_name(server, t.name)
            cached = self._tools.get(name)
            if cached is None or cached.cfg is not st.cfg:
                cached = McpTool(self.manager, st.cfg, t, level)
                self._tools[name] = cached
            out.append(cached)
        return out

    def get(self, name: str) -> McpTool | None:
        tool = self._tools.get(name)
        if tool is None:
            return None
        st = self.manager.servers.get(tool.server)
        return tool if st is not None and st.cfg.enabled else None

    async def for_turn(self, groups: list[str]) -> list[McpTool]:
        """The tools for these intent groups ("write" first), starting servers lazily.
        A server that can't start adds nothing (the turn goes on without it)."""
        out: list[McpTool] = []
        for name, st in self.manager.servers.items():
            if not st.cfg.enabled:
                continue
            wanted = [t for g in groups for t in st.cfg.groups.get(g, [])]
            if not wanted:
                continue
            try:
                await self.manager.ensure_started(name)
            except McpUnavailable:
                continue
            by_remote = {t.remote: t for t in self._build(name)}
            for remote in wanted:
                t = by_remote.get(remote)
                if t is not None and t not in out:
                    out.append(t)
        return out

    def capabilities(self) -> list[dict[str, Any]]:
        """Servers with their tools: level, annotations, exposed or hidden."""
        out = []
        for s in self.manager.status():
            st = self.manager.servers[s["name"]]
            tools = []
            seen = set()
            for t in st.tools:
                level = st.cfg.level_of(t.name)
                ann = getattr(t, "annotations", None)
                tools.append(
                    {
                        "name": t.name,
                        "jarvis_name": tool_name(s["name"], t.name),
                        "level": str(level) if level else None,
                        "exposed": level is not None,
                        "annotations": (
                            {k: v for k, v in ann.model_dump().items() if v is not None}
                            if ann
                            else {}
                        ),
                    }
                )
                seen.add(t.name)
            for name in st.cfg.tools:  # listed in config, not (yet) seen from the server
                if name not in seen:
                    level = st.cfg.level_of(name)
                    tools.append(
                        {
                            "name": name,
                            "jarvis_name": tool_name(s["name"], name),
                            "level": str(level) if level else None,
                            "exposed": True,
                            "annotations": {},
                            "listed": False,
                        }
                    )
            out.append({**s, "tools": tools})
        return out


__all__ = ["McpTool", "McpToolset", "PathRefused", "clean_schema", "flatten", "tool_name"]
