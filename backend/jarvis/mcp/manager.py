"""Runs the configured MCP servers over stdio and keeps one ClientSession each (ADR-0011).

- Lazy: a server starts on the first tool listing that needs it (a file question), never
  at Bridge startup and never on other turns.
- One runner task per server owns the stdio_client and ClientSession contexts (anyio needs
  them entered and left in one task). Calls from any task go through that session.
- Health: the runner watches the child process and pings it every HEALTH_EVERY_S; if the
  child exits or a ping fails, it restarts with backoff (1, 2, 4 s), at most
  MAX_RESTARTS times in RESTART_WINDOW_S; then the server is marked failed.
- The child gets a minimal environment (CHILD_ENV) plus its secret_env entries from the
  Credential Manager, the sandbox folder as its working directory, and its stderr goes to
  a rotating log file (never to the model).
- The SDK spawns the child in a Windows Job Object with KILL_ON_JOB_CLOSE, so the child
  dies with the Bridge even when the Bridge is killed.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import shutil
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import mcp.client.stdio as _stdio
from mcp import ClientSession, StdioServerParameters

from jarvis.config import app_data_dir
from jarvis.mcp.config import McpConfig, McpServerConfig

log = logging.getLogger(__name__)

# The only variables a server child inherits (never the Bridge's whole environment).
CHILD_ENV = ("PATH", "SYSTEMROOT", "TEMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
START_TIMEOUT_S = 20.0
HEALTH_EVERY_S = 30.0
PING_TIMEOUT_S = 5.0
MAX_RESTARTS = 3
RESTART_WINDOW_S = 300.0
BACKOFF_S = (1.0, 2.0, 4.0)
ERRLOG_MAX_BYTES = 1_000_000
ERRLOG_KEEP = 3


def child_environment() -> dict[str, str]:
    """The allowlisted variables that are set (what the SDK's default env becomes)."""
    return {k: os.environ[k] for k in CHILD_ENV if os.environ.get(k)}


# The SDK merges its own, longer default list under any overrides; replace it with ours.
# Pinned mcp==2.4.1; tests check the child sees only CHILD_ENV.
_stdio.get_default_environment = child_environment

# The SDK doesn't expose the child process; record it as it is spawned (per runner task).
_spawned: contextvars.ContextVar[Callable[[Any], None] | None] = contextvars.ContextVar(
    "jarvis_mcp_spawned", default=None
)
_original_spawn = _stdio._create_platform_compatible_process


async def _recording_spawn(*args: Any, **kwargs: Any) -> Any:
    proc = await _original_spawn(*args, **kwargs)
    hook = _spawned.get()
    if hook is not None:
        hook(proc)
    return proc


_stdio._create_platform_compatible_process = _recording_spawn


class McpUnavailable(RuntimeError):
    """The server isn't running (disabled, failed, or it couldn't start)."""


class McpCallTimeout(TimeoutError):
    pass


@dataclass
class ServerState:
    cfg: McpServerConfig
    status: str = "stopped"  # stopped | starting | running | restarting | failed | disabled
    pid: int | None = None
    restarts: int = 0
    last_error: str | None = None
    server_version: str | None = None
    tools: list[Any] = field(default_factory=list)  # mcp_types.Tool, as listed
    started_at: float | None = None
    session: ClientSession | None = None
    proc: Any = None
    task: asyncio.Task[None] | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    kick: asyncio.Event = field(default_factory=asyncio.Event)  # a call failed: check now
    restart_times: deque[float] = field(default_factory=deque)
    hidden_logged: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def resolve_command(command: str) -> str:
    """`node` -> its full path (on PATH); an explicit path is kept."""
    if os.path.dirname(command):
        return command
    return shutil.which(command) or command


def _open_errlog(path: Path) -> TextIO:
    """The child's stderr: append to `path`, rotated (.1 .. .3) when over 1 MB."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size > ERRLOG_MAX_BYTES:
            for i in range(ERRLOG_KEEP, 0, -1):
                src = path.with_suffix(f".log.{i - 1}") if i > 1 else path
                dst = path.with_suffix(f".log.{i}")
                if src.exists():
                    src.replace(dst)
    except OSError:
        pass
    return open(path, "a", encoding="utf-8", errors="replace")


class McpManager:
    def __init__(
        self,
        cfg: McpConfig,
        *,
        log_dir: Path | None = None,
        secret_lookup: Callable[[str], str | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        backoff_s: tuple[float, ...] = BACKOFF_S,
        health_every_s: float = HEALTH_EVERY_S,
    ) -> None:
        self.cfg = cfg
        self.log_dir = log_dir or app_data_dir() / "logs"
        self._secret_lookup = secret_lookup
        self._clock = clock
        self._backoff = backoff_s
        self._health_every = health_every_s
        self.servers: dict[str, ServerState] = {
            name: ServerState(c, status="stopped" if c.enabled else "disabled")
            for name, c in cfg.servers.items()
        }
        self._closed = False

    # ---- lifecycle -------------------------------------------------------------------

    async def ensure_started(self, name: str) -> ServerState:
        """Start the server if needed and wait until it has listed its tools."""
        st = self.servers.get(name)
        if st is None:
            raise McpUnavailable(f"no MCP server {name!r}")
        if not st.cfg.enabled or st.status == "disabled":
            raise McpUnavailable(f"{name} is switched off")
        if st.status == "failed":
            raise McpUnavailable(f"{name} failed: {st.last_error or 'it kept stopping'}")
        async with st.lock:
            if st.task is None or st.task.done():
                st.ready.clear()
                st.stop.clear()
                st.status = "starting"
                st.task = asyncio.create_task(self._supervise(st), name=f"mcp-{name}")
        try:
            await asyncio.wait_for(asyncio.shield(st.ready.wait()), START_TIMEOUT_S)
        except TimeoutError:
            raise McpUnavailable(f"{name} didn't start within {START_TIMEOUT_S:.0f} s") from None
        if st.session is None:
            raise McpUnavailable(f"{name} isn't running ({st.last_error or st.status})")
        return st

    async def set_enabled(self, name: str, enabled: bool) -> None:
        """The Capabilities panel's switch: off stops it now; on lets it start lazily."""
        st = self.servers[name]
        st.cfg = st.cfg.model_copy(update={"enabled": enabled})
        if enabled:
            if st.status in ("disabled", "failed"):
                st.status = "stopped"
                st.restart_times.clear()
                st.last_error = None
        else:
            await self._stop(st)
            st.status = "disabled"

    async def close(self) -> None:
        self._closed = True
        await asyncio.gather(*(self._stop(st) for st in self.servers.values()))

    async def _stop(self, st: ServerState) -> None:
        st.stop.set()
        st.kick.set()
        if st.task is not None and not st.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(st.task), 10)
            except (TimeoutError, asyncio.CancelledError):
                st.task.cancel()
        st.task = None
        st.session = None
        st.pid = None
        if st.status not in ("failed", "disabled"):
            st.status = "stopped"

    async def _supervise(self, st: ServerState) -> None:
        """Run the server; restart it with backoff when it stops unasked."""
        while not st.stop.is_set():
            st.ready.clear()
            try:
                await self._run_once(st)
            except asyncio.CancelledError:
                raise
            except BaseException as e:  # spawn failure, init failure, a broken pipe
                st.last_error = _short(e)
                log.warning("mcp %s stopped: %s", st.cfg.name, st.last_error)
            st.session = None
            st.ready.set()  # a waiting call gets "isn't running" now, not after the backoff
            st.pid = None
            if st.stop.is_set() or self._closed:
                break
            now = self._clock()
            while st.restart_times and now - st.restart_times[0] > RESTART_WINDOW_S:
                st.restart_times.popleft()
            if len(st.restart_times) >= MAX_RESTARTS:
                st.status = "failed"
                st.ready.set()  # waiters see it isn't running
                log.warning(
                    "mcp %s: %d restarts in 5 min; marked failed", st.cfg.name, MAX_RESTARTS
                )
                return
            delay = self._backoff[min(len(st.restart_times), len(self._backoff) - 1)]
            st.restart_times.append(now)
            st.restarts += 1
            st.status = "restarting"
            try:
                await asyncio.wait_for(st.stop.wait(), delay)
                break
            except TimeoutError:
                pass
        if st.status not in ("failed", "disabled"):
            st.status = "stopped"
        st.ready.set()

    def _params(self, st: ServerState) -> StdioServerParameters:
        c = st.cfg
        env: dict[str, str] = {}
        for var, cred in c.secret_env.items():
            secret = self._secret_lookup(cred) if self._secret_lookup else _keyring(cred)
            if not secret:
                raise McpUnavailable(f"{c.name}: Credential Manager entry {cred!r} is missing")
            env[var] = secret
        box = c.resolved_sandbox()
        if box is not None:
            box.mkdir(parents=True, exist_ok=True)
        return StdioServerParameters(
            command=resolve_command(os.path.expandvars(c.command)),
            args=c.resolved_args(),
            env=env or None,
            cwd=str(box) if box is not None else None,
        )

    async def _run_once(self, st: ServerState) -> None:
        params = self._params(st)
        errlog = _open_errlog(self.log_dir / f"mcp-{st.cfg.name}.log")

        def spawned(proc: Any) -> None:
            st.proc = proc
            st.pid = getattr(proc, "pid", None)

        token = _spawned.set(spawned)
        try:
            async with (
                _stdio.stdio_client(params, errlog=errlog) as (read, write),
                ClientSession(read, write) as session,
            ):
                init = await asyncio.wait_for(session.initialize(), START_TIMEOUT_S)
                listing = await asyncio.wait_for(session.list_tools(), START_TIMEOUT_S)
                st.server_version = getattr(init.server_info, "version", None)
                st.tools = list(listing.tools)
                self._log_hidden(st)
                st.session = session
                st.status = "running"
                st.started_at = time.time()
                st.last_error = None
                st.ready.set()
                await self._watch(st, session)
        finally:
            _spawned.reset(token)
            st.session = None
            try:
                errlog.close()
            except OSError:
                pass

    async def _watch(self, st: ServerState, session: ClientSession) -> None:
        """Until asked to stop: return when the child exits or stops answering pings."""
        last_ping = self._clock()
        while not st.stop.is_set():
            st.kick.clear()
            try:
                await asyncio.wait_for(st.kick.wait(), 1.0)
            except TimeoutError:
                pass
            if st.stop.is_set():
                return
            if st.proc is not None and getattr(st.proc, "returncode", None) is not None:
                raise ConnectionError(f"the server exited ({st.proc.returncode})")
            if st.kick.is_set() or self._clock() - last_ping >= self._health_every:
                last_ping = self._clock()
                try:
                    await asyncio.wait_for(session.send_ping(), PING_TIMEOUT_S)
                except Exception as e:
                    raise ConnectionError(f"the server stopped answering ({_short(e)})") from e

    def _log_hidden(self, st: ServerState) -> None:
        for t in st.tools:
            if st.cfg.level_of(t.name) is None and t.name not in st.hidden_logged:
                st.hidden_logged.add(t.name)
                log.info("mcp %s: tool %s isn't in mcp.toml; hidden", st.cfg.name, t.name)

    # ---- calls -----------------------------------------------------------------------

    async def call(self, name: str, tool: str, arguments: dict[str, Any]) -> Any:
        """call_tool with the server's call_timeout_s; mcp_types.CallToolResult."""
        st = await self.ensure_started(name)
        session = st.session
        if session is None:
            raise McpUnavailable(f"{name} isn't running")
        timeout = st.cfg.call_timeout_s
        try:
            return await asyncio.wait_for(
                session.call_tool(tool, arguments, read_timeout_seconds=timeout), timeout + 1.0
            )
        except TimeoutError:
            raise McpCallTimeout(f"{tool} took longer than {timeout:.0f} s") from None
        except Exception as e:
            if type(e).__name__ in ("RequestTimeoutError",):
                raise McpCallTimeout(f"{tool} took longer than {timeout:.0f} s") from None
            st.kick.set()  # maybe the server died: let the runner check now
            raise

    def status(self) -> list[dict[str, Any]]:
        """For GET /capabilities (levels and exposure are added by the bridge)."""
        out = []
        for name, st in self.servers.items():
            out.append(
                {
                    "name": name,
                    "status": st.status,
                    "enabled": st.cfg.enabled,
                    "transport": st.cfg.transport,
                    "package": st.cfg.package,
                    "version": st.cfg.version,
                    "server_version": st.server_version,
                    "pid": st.pid,
                    "restarts": st.restarts,
                    "last_error": st.last_error,
                    "sandbox": str(st.cfg.resolved_sandbox() or "") or None,
                }
            )
        return out


def _keyring(cred: str) -> str | None:
    import keyring  # only a server with secret_env needs it

    return keyring.get_password("JARVIS", cred)


def _short(e: BaseException) -> str:
    if isinstance(e, BaseExceptionGroup) and e.exceptions:
        return _short(e.exceptions[0])
    text = str(e).strip().splitlines()[0][:160] if str(e).strip() else ""
    return f"{type(e).__name__}: {text}" if text else type(e).__name__
