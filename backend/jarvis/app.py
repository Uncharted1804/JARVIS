"""FastAPI app: health, session REST API, and the chat WebSocket."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from jarvis import __version__
from jarvis.audit import AuditLog
from jarvis.brain.agent import Agent, ToolFinished, ToolStarted
from jarvis.brain.factory import make_provider
from jarvis.brain.provider import Done, Error, LLMProvider, TextDelta
from jarvis.config import Settings
from jarvis.cost import CostTracker, response_cost
from jarvis.integrations import Integration, load_catalog
from jarvis.mcp.bridge import McpToolset
from jarvis.mcp.config import McpConfig, McpConfigError, load_mcp_config, write_override
from jarvis.mcp.manager import McpManager
from jarvis.memory.api import memory_router
from jarvis.memory.db import Database
from jarvis.memory.episodes import EpisodeWriter
from jarvis.memory.judge import (
    PAUSED_NOTE,
    PERSONAL_NOTE,
    MemoryJudge,
    asks_about_user,
    is_secret_request,
    not_saved_reason,
)
from jarvis.memory.service import MemoryService
from jarvis.memory.sessions import SessionRepo
from jarvis.memory.store import MemoryStore
from jarvis.memory.tools import MemoryForgetTool, MemorySearchTool
from jarvis.memory_guard import MemoryGuard, committed_pct
from jarvis.security import bearer_token, new_token, origin_allowed, token_matches
from jarvis.security import write_token_file as _write_token_file
from jarvis.sessions import Session, SessionStore
from jarvis.tools.base import ApprovalRequest, Tool, TurnContext
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.factory import build_tools
from jarvis.tools.intent import search_intent, typed_urls
from jarvis.tools.permissions import PermissionEngine
from jarvis.tools.registry import ToolRegistry
from jarvis.tools.turn import plan_turn
from jarvis.voice.manager import VoiceManager, build_voice

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
CLOSE_UNAUTHORIZED = 4401
# The WebSocket's first message must be {"type": "auth", "token": ...} within this long
# (Phase 5c: the token is never in the URL, where proxies, logs and history keep it).
AUTH_TIMEOUT_S = 5.0
CLOSE_FORBIDDEN_ORIGIN = 4403


# ---- client -> server messages -------------------------------------------------------


class ChatSend(BaseModel):
    type: Literal["chat.send"]
    session_id: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1)


class ChatCancel(BaseModel):
    type: Literal["chat.cancel"]
    session_id: str = Field(min_length=1, max_length=64)


class VoicePttStart(BaseModel):
    type: Literal["voice.ptt_start"]
    session_id: str = Field(min_length=1, max_length=64)


class VoicePttStop(BaseModel):
    type: Literal["voice.ptt_stop"]
    session_id: str = Field(min_length=1, max_length=64)


class VoiceStopSpeaking(BaseModel):
    type: Literal["voice.stop_speaking"]


class VoiceMode(BaseModel):
    type: Literal["voice.mode"]
    mode: Literal["voice", "text"]


class VoiceSetListening(BaseModel):
    type: Literal["voice.set_listening"]
    always_on: bool


class ServerToggle(BaseModel):
    """The Capabilities panel's per-server switch."""

    enabled: bool


class ApprovalResponse(BaseModel):
    """The user's answer to an approval_request (must match one pending on this socket)."""

    type: Literal["approval_response"]
    id: str = Field(min_length=1, max_length=64)
    approve: bool


class SessionFocus(BaseModel):
    """The session this Face shows: hands-free and hotkey turns go there."""

    type: Literal["session.focus"]
    session_id: str = Field(min_length=1, max_length=64)


_Msg = (
    ChatSend
    | ChatCancel
    | VoicePttStart
    | VoicePttStop
    | VoiceStopSpeaking
    | VoiceMode
    | VoiceSetListening
    | SessionFocus
    | ApprovalResponse
)
ClientMessage = Annotated[_Msg, Field(discriminator="type")]
_client_adapter: TypeAdapter[_Msg] = TypeAdapter(ClientMessage)


class CreateSession(BaseModel):
    title: str | None = Field(default=None, max_length=100)


class RenameSession(BaseModel):
    title: str = Field(min_length=1, max_length=100)


# ---- app factory ---------------------------------------------------------------------


def create_app(
    settings: Settings,
    *,
    provider: LLMProvider | None = None,
    token: str | None = None,
    write_token_file: bool = True,
    restrict_token_file: bool = True,
    voice: VoiceManager | None = None,
    tools: list[Tool] | None = None,
    memory_tools: bool | None = None,
    mcp_config: McpConfig | None = None,
    catalog: list[Integration] | None = None,
    overrides_file: Path | None = None,
    memory_reader: Callable[[], float | None] | None = None,
) -> FastAPI:
    """`memory_tools`: register memory_save/search/forget (default: yes, unless `tools`
    is given, as tests do)."""
    token = token or new_token()
    if provider is None:
        provider = make_provider(settings)
    paid = provider.paid  # cost meter + daily cap only for a paid provider (ADR-0005)
    audit = AuditLog(settings.audit.dir, log_content=settings.audit.log_content)
    if getattr(provider, "name", "") == "ollama" and hasattr(provider, "audit"):
        provider.audit = audit  # brain.load_retry (counts only)
    # Sessions and memories on disk (ADR-0010); off: in-memory sessions, no memory.
    mcfg = settings.memory
    db = Database(mcfg.resolved_db_path()) if mcfg.enabled else None
    repo = SessionRepo(db) if db is not None else None
    store = SessionStore(settings.max_history_messages, repo)
    loaded = store.load()
    memory: MemoryService | None = None
    if db is not None:
        memory = MemoryService(
            MemoryStore(db, supersede_overlap=mcfg.supersede_overlap),
            mcfg,
            audit=audit,
            user_name=settings.persona.user_name,
        )
        log.info("memory: %s (%d sessions, fts5=%s)", mcfg.resolved_db_path(), loaded, db.fts)
    costs = CostTracker(settings.daily_spend_cap_usd)
    started = time.monotonic()
    if voice is None:
        voice = build_voice(settings.voice, audit)  # loads nothing, opens no device
    # Tools (ADR-0008): every call goes through the permission engine in the executor.
    all_tools: list[Tool] = list(tools if tools is not None else build_tools(settings.tools))
    # Saving and forgetting are not chat tools: the extractor decides them from the user's
    # own words (ADR-0010). The model can still search memory.
    if memory is not None and (memory_tools if memory_tools is not None else tools is None):
        all_tools += [MemorySearchTool(memory)]
    judge: MemoryJudge | None = None
    forget_exec: ToolExecutor | None = None
    if memory is not None and callable(getattr(provider, "structured", None)):
        judge = MemoryJudge(provider, memory, settings.persona.user_name)  # type: ignore[arg-type]
        # A forget from the extractor goes through the same L2 approval card as any tool.
        forget_exec = ToolExecutor(
            ToolRegistry([MemoryForgetTool(memory)], ["memory_forget"]),
            PermissionEngine(settings.permissions.approval_timeout_s),
            audit,
        )
    elif memory is not None:
        log.info("memory: this provider has no structured calls; nothing is saved from chat")
    side_tasks: set[asyncio.Task[Any]] = set()
    # Extractor calls still running; the next turn waits for them so recall is never stale.
    extracting: set[asyncio.Task[Any]] = set()
    names = {t.name for t in all_tools}
    registry = ToolRegistry(all_tools, [n for n in settings.tools.enabled if n in names])
    executor = ToolExecutor(
        registry, PermissionEngine(settings.permissions.approval_timeout_s), audit
    )
    # MCP servers as tool providers (ADR-0011): started lazily on the first file question.
    # Tests pass mcp_config (default: none, unless the real tool set is built).
    mcp_error: str | None = None
    if mcp_config is None:
        if tools is None:
            try:
                mcp_config = load_mcp_config()
            except McpConfigError as e:
                mcp_error = str(e)
                log.error("mcp.toml refused, no MCP servers: %s", e)
                mcp_config = McpConfig()
        else:
            mcp_config = McpConfig()
    mcp = McpManager(mcp_config, log_dir=settings.audit.dir)  # stderr beside the audit log
    toolset = McpToolset(mcp)
    registry.dynamic = toolset.get
    if catalog is None:
        catalog = load_catalog() if tools is None else []

    def _connected() -> set[str]:
        return {n for n, st in mcp.servers.items() if st.cfg.enabled}

    for entry in catalog:
        entry.connected = entry.server in _connected()

    async def _warm_brain() -> None:
        t0 = time.monotonic()
        try:
            await provider.warmup(registry.schemas())  # type: ignore[attr-defined]
            log.info("ollama warm-up: %s ready in %.1f s", provider.model, time.monotonic() - t0)
        except Exception as e:  # Ollama down: chat reports it when used
            log.warning("ollama warm-up failed: %s", type(e).__name__)

    conns: set[_Connection] = set()

    async def broadcast(msg: dict[str, Any]) -> None:
        for c in list(conns):
            await c.send(msg)

    def _busy() -> bool:
        """A reply streaming or the voice in use: background model work waits."""
        return any(s.busy for s in store.list()) or voice.listening or voice.speaker.speaking

    # Low-memory protection (Phase 5c): unload the model between replies when committed
    # memory passes system.memory_unload_pct. Only a provider that can unload (Ollama).
    guard: MemoryGuard | None = None
    sysc = settings.system
    if sysc.memory_guard and callable(getattr(provider, "unload", None)):
        guard = MemoryGuard(
            read=memory_reader or committed_pct,
            unload=provider.unload,  # type: ignore[attr-defined]
            busy=lambda: any(s.busy for s in store.list()),
            notify=broadcast,
            audit=audit,
            unload_pct=sysc.memory_unload_pct,
            check_s=sysc.memory_check_s,
            cooldown_s=sysc.memory_unload_cooldown_s,
            startup_grace_s=sysc.memory_startup_grace_s,
            sustain_checks=sysc.memory_sustain_checks,
        )

    episodes: EpisodeWriter | None = None
    if memory is not None and repo is not None:
        episodes = EpisodeWriter(
            mcfg,
            memory,
            store,
            repo,
            provider,
            busy=_busy,
            user_name=settings.persona.user_name,
        )

    async def _prune_forever() -> None:
        """Retention (memory.history_days): drop chats not touched for that long."""
        while True:
            if repo is not None and mcfg.history_days > 0:
                try:
                    ids = await repo.prune(time.time() - mcfg.history_days * 86400)
                    for sid in ids:
                        store.forget_loaded(sid)
                    if ids:
                        audit.write("session.pruned", count=len(ids))
                except Exception:
                    log.exception("session prune failed")
            await asyncio.sleep(3600)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if write_token_file:
            _write_token_file(settings.resolved_token_file(), token, restrict=restrict_token_file)
        costs.load_from_audit(settings.audit.dir)
        warming: list[asyncio.Task[None]] = []
        if settings.voice.enabled and settings.voice.warmup:
            # Voice turns should never wait for a model to load: Whisper, Kokoro, and
            # the local LLM (loaded and its fixed prompt prefix pre-filled).
            warming.append(asyncio.create_task(voice.warmup()))
            if callable(getattr(provider, "warmup", None)):
                warming.append(asyncio.create_task(_warm_brain()))
        voice.start_hotkeys()  # system-wide keys (voice.hotkeys); no admin rights needed
        background: list[asyncio.Task[None]] = []
        if episodes is not None:
            background.append(asyncio.create_task(episodes.run_forever()))
        if repo is not None:
            background.append(asyncio.create_task(_prune_forever()))
        if guard is not None:
            background.append(asyncio.create_task(guard.run_forever(list(warming))))
        yield
        for s in store.list():
            if s.task and not s.task.done():
                s.cancel.set()
                s.task.cancel()
        for t in warming + background + list(side_tasks):
            if not t.done():
                t.cancel()
        if episodes is not None:
            episodes.preempt()
            await episodes.close()
        await mcp.close()  # the children also die with the process (Job Object)
        await voice.close()
        if db is not None:
            db.close()  # pending writes are flushed first (FIFO on the db thread)

    app = FastAPI(title="JARVIS Bridge", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.memory_guard = guard
    app.state.store = store
    app.state.costs = costs
    app.state.audit = audit
    app.state.provider = provider
    app.state.voice = voice
    app.state.tools = registry
    app.state.memory = memory
    app.state.episodes = episodes
    app.state.db = db

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if not token_matches(token, bearer_token(authorization)):
            raise HTTPException(status_code=401, detail="missing or invalid token")

    auth = [Depends(require_token)]
    if memory is not None:
        app.include_router(memory_router(memory, auth, broadcast))

    # ---- HTTP ------------------------------------------------------------------------

    def _cost_fields() -> dict[str, Any]:
        if not paid:
            return {}
        return {"today_cost_usd": round(costs.today_usd, 6), "daily_cap_usd": costs.cap_usd}

    @app.get("/health")
    async def health() -> dict[str, Any]:
        h = await provider.health()
        return {
            "status": "ok",
            "version": __version__,
            "uptime_s": round(time.monotonic() - started, 1),
            "llm": h.as_dict(),
            "voice": voice.health(),
        }

    @app.get("/capabilities", dependencies=auth)
    async def capabilities() -> dict[str, Any]:
        """What JARVIS can and can't do: built-in tools, MCP servers and their tools,
        and the integration catalog (connected or not)."""
        return {
            "tools": registry.capabilities(),
            "mcp": {"servers": toolset.capabilities(), "config_error": mcp_error},
            "integrations": [e.as_dict() for e in catalog],
            "max_rounds": settings.tools.max_rounds,
            "max_exposed": settings.tools.max_exposed,
        }

    @app.post("/capabilities/servers/{name}", dependencies=auth)
    async def toggle_server(name: str, body: ServerToggle) -> dict[str, Any]:
        """The Capabilities panel's switch: a runtime override in
        %LOCALAPPDATA%\\JARVIS\\capabilities.json, never the repo config. Audited."""
        if name not in mcp.servers:
            raise HTTPException(status_code=404, detail="no such MCP server")
        write_override(name, body.enabled, overrides_file)
        await mcp.set_enabled(name, body.enabled)
        for entry in catalog:
            entry.connected = entry.server in _connected()
        audit.write("capabilities.toggle", server=name, enabled=body.enabled)
        return next(s for s in toolset.capabilities() if s["name"] == name)

    @app.get("/api/sessions", dependencies=auth)
    async def list_sessions() -> dict[str, Any]:
        return {
            "sessions": [s.summary() for s in store.list()],
            "model": provider.model,
            "provider": provider.name,
            "paid": paid,
            **_cost_fields(),
        }

    @app.post("/api/sessions", dependencies=auth, status_code=201)
    async def create_session(body: CreateSession | None = None) -> dict[str, Any]:
        s = store.create(body.title if body else None)
        return s.summary()

    @app.patch("/api/sessions/{sid}", dependencies=auth)
    async def rename_session(sid: str, body: RenameSession) -> dict[str, Any]:
        s = store.rename(sid, " ".join(body.title.split()))
        if s is None:
            raise HTTPException(status_code=404, detail="no such session")
        return s.summary()

    @app.get("/api/sessions/{sid}/messages", dependencies=auth)
    async def session_messages(sid: str) -> dict[str, Any]:
        """The stored transcript, so the Face can show a chat after a restart."""
        s = store.get(sid)
        if s is None:
            raise HTTPException(status_code=404, detail="no such session")
        msgs = await repo.messages(sid) if repo is not None else list(s.messages)
        return {"session": s.summary(), "messages": [_shown(m) for m in msgs]}

    @app.delete("/api/sessions/{sid}", dependencies=auth, status_code=204)
    async def delete_session(sid: str) -> None:
        s = store.get(sid)
        if s is None:
            raise HTTPException(status_code=404, detail="no such session")
        # Its messages go; a summary of it (episode memory) is kept, and written now if
        # it had enough turns that no summary covers yet.
        if episodes is not None and repo is not None:
            msgs = await repo.messages(sid)
            await episodes.on_delete(
                sid, msgs, s.user_turns, s.summarized_turns, private=s.private_data
            )
        store.delete(sid)
        audit.write("session.deleted", session_id=sid)

    # ---- WebSocket -------------------------------------------------------------------

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        origin = ws.headers.get("origin")
        # Accept first so the client receives the application close code.
        await ws.accept()
        if not origin_allowed(origin, settings.allowed_origins):
            await ws.close(code=CLOSE_FORBIDDEN_ORIGIN, reason="origin not allowed")
            return
        supplied: str | None = None
        try:
            first = json.loads(await asyncio.wait_for(ws.receive_text(), AUTH_TIMEOUT_S))
            if isinstance(first, dict) and first.get("type") == "auth":
                value = first.get("token")
                supplied = value if isinstance(value, str) else None
        except (TimeoutError, ValueError, KeyError, WebSocketDisconnect):
            supplied = None
        if not token_matches(token, supplied):
            with contextlib.suppress(Exception):
                await ws.close(code=CLOSE_UNAUTHORIZED, reason="unauthorized")
            return

        conn = _Connection(ws)
        conns.add(conn)
        await conn.send(
            {
                "type": "hello",
                "model": provider.model,
                "provider": provider.name,
                "paid": paid,
                "memory": {
                    "enabled": memory is not None,
                    "paused": await memory.store.paused() if memory is not None else False,
                },
                **_cost_fields(),
            }
        )
        await conn.send({"type": "state", "state": "idle"})
        await voice.attach(conn, conn.send)  # sends voice.listening_mode
        try:
            while True:
                raw = await ws.receive_text()
                await _handle(raw, conn)
        except WebSocketDisconnect:
            pass
        finally:
            conn.closed = True
            conns.discard(conn)
            conn.deny_pending()  # an open approval request on a closed socket = deny
            # Shielded: if the server cancels this handler (shutdown, a test client closing)
            # while the cleanup awaits, the mic must still be closed.
            with anyio.CancelScope(shield=True):
                await voice.disconnect(conn)  # closes the mic if it was listening for us
            for t in conn.tasks:
                if not t.done():
                    t.cancel()

    async def _handle(raw: str, conn: _Connection) -> None:
        try:
            msg = _client_adapter.validate_python(json.loads(raw))
        except (json.JSONDecodeError, ValidationError):
            await conn.error(None, "bad_message", "Malformed message.")
            return

        if isinstance(msg, VoiceStopSpeaking):
            await voice.stop_speaking(reason="user")  # audio only; the text keeps streaming
            return
        if isinstance(msg, VoiceMode):
            conn.voice_mode = msg.mode
            if msg.mode == "text" and voice.speaker.owner is conn:
                await voice.stop_speaking(reason="text_mode")
            return
        if isinstance(msg, VoiceSetListening):
            await voice.set_always_on(msg.always_on, source="ui")
            return
        if isinstance(msg, ApprovalResponse):
            if not conn.resolve(msg.id, msg.approve):
                # Unknown, expired, or another connection's request: ignore, but record it.
                audit.write("tool.approval_ignored", reason="no_pending_request")
            return

        s = store.get(msg.session_id)
        if s is None:
            await conn.error(msg.session_id, "not_found", "No such session.")
            return

        if isinstance(msg, SessionFocus):
            await voice.focus(conn, s)
            return
        if isinstance(msg, ChatCancel):
            if s.busy and s.task is not None:
                s.cancel.set()
                s.task.cancel()
            await voice.stop_speaking(reason="cancel")
            return
        if isinstance(msg, VoicePttStart):
            if s.busy and s.task is not None:  # talking over a reply interrupts it
                s.cancel.set()
                s.task.cancel()
            await voice.ptt_start(conn, s, conn.send)
            return
        if isinstance(msg, VoicePttStop):
            await voice.ptt_stop(conn, s.id)
            return

        await _start_chat(conn, s, msg.text, None)

    async def _start_chat(
        conn: _Connection, s: Session, text: str, mark: float | None, hands_free: bool = False
    ) -> str | None:
        """Start a chat turn; returns an error code if it was refused. `mark` is the
        monotonic time push-to-talk was released (voice turns only). Hands-free turns
        (wake word, global hotkey) are spoken even when the Face is in text mode."""
        if len(text) > settings.max_input_chars:
            await conn.error(
                s.id,
                "too_long",
                f"Message is too long ({len(text)} > {settings.max_input_chars} characters).",
            )
            return "too_long"
        if s.busy:
            await conn.error(s.id, "busy", "JARVIS is still answering in this session.")
            return "busy"
        if paid and costs.over_cap():
            await conn.error(
                s.id,
                "daily_cap",
                f"Daily spend cap of ${costs.cap_usd:.2f} reached "
                f"(today: ${costs.today_usd:.4f}). Raise daily_spend_cap_usd to continue.",
            )
            return "daily_cap"

        s.busy = True
        if episodes is not None:
            episodes.preempt()  # a summary in progress gives way to the user
        s.cancel = asyncio.Event()
        s.task = asyncio.create_task(_run_chat(conn, s, text, mark, hands_free))
        conn.tasks.add(s.task)
        s.task.add_done_callback(conn.tasks.discard)
        return None

    async def _voice_start_chat(
        conn: Any, s: Any, text: str, mark: float, hands_free: bool
    ) -> str | None:
        return await _start_chat(conn, s, text, mark, hands_free)

    async def _cancel_chat(sid: str) -> None:
        """Barge-in: cancel a session's running reply and let it wind down."""
        s = store.get(sid)
        if s is not None and s.busy and s.task is not None:
            s.cancel.set()
            s.task.cancel()
            await asyncio.wait({s.task}, timeout=2)

    voice.start_chat = _voice_start_chat
    voice.cancel_chat = _cancel_chat

    async def _run_chat(
        conn: _Connection, s: Session, text: str, mark: float | None, hands_free: bool = False
    ) -> None:
        sid = s.id
        received = time.monotonic()
        parts: list[str] = []
        finished = False
        # Voice mode: speak the reply as it streams (sentence by sentence).
        speak = (conn.voice_mode == "voice" or hands_free) and voice.enabled
        speaking = False
        # Search filler ("One sec."): a task waiting to speak while a web tool runs.
        filler: asyncio.Task[None] | None = None
        filler_fired = False
        filler_used = False

        async def _filler(early: bool = False) -> None:
            nonlocal speaking, filler_fired
            vc = voice.cfg
            if early:  # a search-like question: filler_delay_ms after the turn ends
                wait = received + vc.filler_delay_ms / 1000 - time.monotonic()
            else:  # a web tool started: filler_delay_ms later, not within min_step_ms
                wait = max(
                    vc.filler_delay_ms / 1000,
                    received + vc.filler_min_step_ms / 1000 - time.monotonic(),
                )
            await asyncio.sleep(max(0.0, wait))
            if parts:
                return
            filler_fired = True
            if not speaking:
                speaking = await voice.speak_begin(conn, conn.send, sid, mark)
            if speaking and voice.speaker.owner is conn:
                await voice.speak_filler(voice.next_filler())

        store.add_user(s, text)
        audit.write(
            "chat.request",
            session_id=sid,
            model=provider.model,
            input_chars=len(text),
            content=text,
        )
        await conn.send({"type": "state", "state": "thinking", "session_id": sid})

        async def approve(req: ApprovalRequest) -> bool:
            return await conn.ask(req)

        async def notify(msg: dict[str, Any]) -> None:
            await conn.send({**msg, "session_id": sid})

        # Automatic recall (ADR-0010): what the user has told JARVIS before, for this turn.
        # A previous turn's extractor may still be saving: wait for it first.
        if extracting:
            await asyncio.gather(*list(extracting), return_exceptions=True)
        context = None
        recalled = ""  # the <memory> block, for the outbound checks on web calls
        paused = False
        if memory is not None:
            try:
                context = (await memory.recall(text, session_id=sid)).text
                recalled = context or ""
                paused = await memory.store.paused()
            except Exception:
                log.exception("memory recall failed")  # answer without it
        if paused:
            context = f"{context}\n{PAUSED_NOTE}" if context else PAUSED_NOTE
        # Private data (ADR-0011): once file contents are in this session, web calls need
        # approval, except web_fetch of a URL typed in this message.
        ctx = TurnContext(
            session_id=sid,
            cancel=s.cancel,
            approve=approve,
            notify=notify,
            private=s.private_data,
            on_private=lambda: store.mark_private(s),
            user_urls=typed_urls(text),
            user_text=text,
            memory_text=recalled,
        )
        # A question about the user: a fixed note, and the answer is checked against
        # <memory> and this conversation (ADR-0010).
        personal: str | None = None
        # Which tools this turn gets (ADR-0011, jarvis.tools.turn): none and a fixed note
        # for an unconnected integration ("check my Gmail"), the built-ins plus MCP tools
        # for a file question (within tools.max_exposed). Other turns never touch MCP.
        plan = await plan_turn(
            text,
            catalog=catalog,
            toolset=toolset,
            base=registry.schemas(),
            max_exposed=settings.tools.max_exposed,
            after_files=s.last_turn_files,
        )
        integration = plan.integration
        turn_tools = plan.schemas
        if plan.note:
            context = f"{context}\n{plan.note}" if context else plan.note
        if integration is not None:
            audit.write("integration.missing", session_id=sid, integration=integration.key)
        if memory is not None and integration is None and asks_about_user(text):
            note = PERSONAL_NOTE.format(user=settings.persona.user_name or "the user")
            context = f"{context}\n{note}" if context else note
            personal = f"{context}\n{settings.persona.user_name}\nJARVIS"

        def _start_extractor() -> None:
            """After the reply's last token (Ollama runs one request at a time, so beside
            the reply it would delay the first token). Sees only the user's message."""
            if judge is None:
                return

            async def _forget(ids: tuple[int, ...]) -> None:
                if forget_exec is not None:  # the L2 card; the next turn doesn't wait on it
                    await forget_exec.execute("memory_forget", {"ids": list(ids)}, ctx)

            async def _extract() -> None:
                ex = await judge.extract(text, session_id=sid)
                if ex.forget:
                    f = asyncio.create_task(_forget(ex.forget))
                    side_tasks.add(f)
                    f.add_done_callback(side_tasks.discard)
                reason = not_saved_reason(text, ex)
                if reason:  # "remember ..." that wasn't kept: say so in the Face
                    await notify({"type": "memory.not_saved", "reason": reason})
                if ex.saved is not None:
                    await notify(
                        {
                            "type": "memory.saved",
                            "memory": ex.saved.memory.as_dict(),
                            "superseded": ex.saved.superseded,
                        }
                    )

            t = asyncio.create_task(_extract())
            for group in (side_tasks, extracting):
                group.add(t)
                t.add_done_callback(group.discard)

        agent = Agent(
            provider,
            executor if (registry.enabled or turn_tools) else None,
            max_rounds=settings.tools.max_rounds,
            max_chars=settings.tools.web.max_chars,
            think_after_tools=settings.tools.think_after_tools,
            grounding_guard=settings.tools.grounding_guard,
            context=context,
            personal=personal,
            paused=paused,
            secret=memory is not None and is_secret_request(text),
            tools=turn_tools,
            integration=integration,
            earlier_actions=s.actions_done,
        )
        used_files = False
        gen = agent.run(list(s.messages), ctx)
        if speak and voice.filler_ready and integration is None and search_intent(text):
            # Before the model's tool decision (which takes 1-3 s): one filler per turn.
            filler_used = True
            filler = asyncio.create_task(_filler(early=True))
        try:
            async for ev in gen:
                if isinstance(ev, ToolStarted):
                    used_files = used_files or ev.name.startswith("mcp_")
                    if (
                        speak
                        and not parts
                        and not filler_used
                        and ev.name in ("web_search", "web_fetch")
                        and voice.filler_ready
                    ):
                        filler_used = True
                        filler = asyncio.create_task(_filler())
                    await conn.send(
                        {
                            "type": "tool_started",
                            "session_id": sid,
                            "call_id": ev.call_id,
                            "tool": ev.name,
                            "label": ev.label,
                        }
                    )
                    await conn.send({"type": "state", "state": "executing", "session_id": sid})
                    continue
                if isinstance(ev, ToolFinished):
                    if filler is not None and not filler_fired:
                        filler.cancel()  # the tool finished first: no filler
                    await conn.send(
                        {
                            "type": "tool_finished",
                            "session_id": sid,
                            "call_id": ev.call_id,
                            "tool": ev.name,
                            "decision": ev.decision,
                            "summary": ev.summary,
                            "error": ev.error,
                            "duration_ms": ev.duration_ms,
                        }
                    )
                    await conn.send({"type": "state", "state": "thinking", "session_id": sid})
                    continue
                if isinstance(ev, TextDelta):
                    if not parts:
                        await conn.send({"type": "state", "state": "speaking", "session_id": sid})
                        if filler is not None and not filler_fired:
                            filler.cancel()  # the reply came first: no filler
                        if filler is not None and filler_fired:
                            await asyncio.wait({filler})  # let it finish queueing its audio
                        if speak and not speaking:
                            speaking = await voice.speak_begin(conn, conn.send, sid, mark)
                    parts.append(ev.text)
                    await conn.send({"type": "chat.delta", "session_id": sid, "text": ev.text})
                    if speaking and voice.speaker.owner is conn:
                        voice.speaker.feed(ev.text)
                elif isinstance(ev, Error):
                    finished = True
                    if speaking and voice.speaker.owner is conn:
                        await voice.stop_speaking(reason="error")
                    store.drop_last_user(s)
                    audit.write("chat.error", session_id=sid, model=provider.model, code=ev.code)
                    await conn.error(sid, ev.code, ev.message)
                    await conn.send({"type": "state", "state": "error", "session_id": sid})
                    return
                elif isinstance(ev, Done):
                    finished = True
                    _start_extractor()
                    if speaking and voice.speaker.owner is conn:
                        if ev.stop_reason == "refusal":
                            await voice.stop_speaking(reason="refusal")
                        else:
                            voice.speaker.end()
                    g = agent.grounding
                    if g.active:  # counts only: never the claims (they're web text)
                        audit.write(
                            "tool.grounding",
                            session_id=sid,
                            guard_triggered=g.triggered,
                            retry=g.retry,
                            dropped_count=g.dropped,
                            hold_ms=g.hold_ms,
                            retry_ms=g.retry_ms if g.retry else None,
                            thin=g.thin,  # None, "replaced" or "sourced"
                            dated=g.dated,  # a "latest" answer got its source's date
                        )
                    if integration is not None:  # counts only
                        audit.write(
                            "integration.claims",
                            session_id=sid,
                            integration=integration.key,
                            dropped=agent.integration_dropped,
                        )
                    if plan.mcp_tools:  # counts and names only
                        audit.write(
                            "mcp.turn",
                            session_id=sid,
                            exposed=len(plan.mcp_tools),
                            tools=plan.mcp_tools,
                            select_ms=round(plan.select_ms, 1),
                        )
                    ac = agent.action_claims
                    if ac.replaced:  # kinds only, never the text
                        audit.write(
                            "reply.action_claim",
                            session_id=sid,
                            replaced=len(ac.replaced),
                            kinds=sorted(set(ac.replaced)),
                        )
                    if agent.tool_text_reprompted:  # counts only, never the text
                        audit.write(
                            "chat.tool_text",
                            session_id=sid,
                            reprompted=True,
                            failed=agent.tool_text_failed,
                        )
                    pg = agent.personal_stats
                    if personal is not None:  # counts only
                        audit.write(
                            "memory.personal_guard",
                            session_id=sid,
                            active=pg.active,
                            triggered=pg.triggered,
                            retry=pg.retry,
                            fallback=pg.fallback,
                            hold_ms=pg.hold_ms,
                            retry_ms=pg.retry_ms if pg.retry else None,
                        )
                    if agent.sources and ev.stop_reason != "refusal":
                        await conn.send(
                            {
                                "type": "sources",
                                "session_id": sid,
                                "sources": [x.as_dict() for x in agent.sources],
                            }
                        )
                    await _finish(conn, s, ev, "".join(parts))
                    return
        except asyncio.CancelledError:
            pass
        finally:
            if filler is not None and not filler.done():
                filler.cancel()
            # Close the provider stream now (not at GC) so generation stops promptly.
            with contextlib.suppress(Exception):
                await gen.aclose()  # type: ignore[attr-defined]
            if not finished:
                _start_extractor()  # cancelled or failed: the user's words still count
                if speaking and voice.speaker.owner is conn:
                    await voice.stop_speaking(reason="cancel")
                await _cancelled(conn, s, "".join(parts))
            # For the next turn (Phase 5a.1): what really worked, and whether files were used.
            s.actions_done |= agent.action_claims.done - {"web"}
            s.last_turn_files = used_files or bool(plan.mcp_tools)  # used, or offered
            s.busy = False
            s.task = None

    async def _finish(conn: _Connection, s: Session, ev: Done, text: str) -> None:
        if ev.stop_reason == "refusal":
            # Discard any partial output; the conversation continues without this turn.
            store.drop_last_user(s)
        else:
            store.add_assistant(s, ev.content or text)
        msg: dict[str, Any] = {
            "type": "chat.done",
            "session_id": s.id,
            "stop_reason": ev.stop_reason,  # normalised: end_turn | max_tokens | refusal | ...
            "model": ev.model,
            "prompt_tokens": ev.usage.input_tokens,
            "output_tokens": ev.usage.output_tokens,
            "detail": ev.detail or _stop_detail(ev.stop_reason),
        }
        if paid:
            usd, estimated = response_cost(ev.usage, ev.model, settings.prices, settings.llm.model)
            today = costs.add(usd)
            audit.write(
                "chat.done",
                session_id=s.id,
                model=ev.model,
                stop_reason=ev.stop_reason,
                **ev.usage.as_dict(),
                cost_usd=round(usd, 6),
                cost_estimated=estimated or None,
                content=text,
            )
            msg |= {
                "usage": ev.usage.as_dict(),
                "cost_usd": round(usd, 6),
                "today_cost_usd": round(today, 6),
            }
        else:
            audit.write(
                "chat.done",
                session_id=s.id,
                model=ev.model,
                stop_reason=ev.stop_reason,
                done_reason=ev.done_reason,
                prompt_tokens=ev.usage.input_tokens,
                output_tokens=ev.usage.output_tokens,
                tokens_per_s=ev.tokens_per_s,
                content=text,
            )
            msg |= {"tokens_per_s": ev.tokens_per_s, "done_reason": ev.done_reason}
        await conn.send(msg)
        await conn.send({"type": "state", "state": "idle", "session_id": s.id})

    async def _cancelled(conn: _Connection, s: Session, text: str) -> None:
        if text:
            store.add_assistant(s, text + "\n\n[interrupted]")
        else:
            store.drop_last_user(s)
        audit.write("chat.cancel", session_id=s.id, model=provider.model, output_chars=len(text))
        msg: dict[str, Any] = {
            "type": "chat.done",
            "session_id": s.id,
            "stop_reason": "cancelled",
            "model": provider.model,
            "prompt_tokens": None,
            "output_tokens": None,
            "detail": "Stopped.",
        }
        if paid:
            msg |= {
                "usage": None,
                "cost_usd": None,
                "today_cost_usd": round(costs.today_usd, 6),
                "detail": "Stopped. Tokens already generated are still billed but not counted.",
            }
        else:
            msg |= {"tokens_per_s": None, "done_reason": None}
        await conn.send(msg)
        await conn.send({"type": "state", "state": "idle", "session_id": s.id})

    return app


def _shown(m: dict[str, Any]) -> dict[str, Any]:
    """A stored message as the Face shows it: role and plain text."""
    c = m["content"]
    if not isinstance(c, str):
        c = "".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    return {"role": m["role"], "text": c}


def _stop_detail(stop_reason: str | None) -> str | None:
    if stop_reason == "max_tokens":
        return "Reply cut off at the length limit (max_tokens / num_ctx)."
    if stop_reason in (None, "end_turn", "stop_sequence"):
        return None
    return f"Stopped for reason: {stop_reason}."


class _Connection:
    """Serialises sends on one WebSocket and tolerates a closed socket."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.closed = False
        self._lock = asyncio.Lock()
        self.tasks: set[asyncio.Task[Any]] = set()
        # Replies are spoken only in voice mode; the UI sends voice.mode on connect.
        self.voice_mode: Literal["voice", "text"] = "text"
        # Approval requests waiting for this socket's answer: id -> future.
        self.pending: dict[str, asyncio.Future[bool]] = {}

    async def ask(self, req: ApprovalRequest) -> bool:
        """Show an approval card on this Face and wait (the caller applies the timeout)."""
        if self.closed:
            return False
        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.pending[req.id] = fut
        try:
            await self.send(
                {
                    "type": "approval_request",
                    "id": req.id,
                    "session_id": req.session_id,
                    "tool": req.tool,
                    "level": str(req.level),
                    "args": req.args,
                    "after_untrusted": req.after_untrusted,
                    "private_data": req.private_data,
                    "reason": req.reason,
                    "timeout_s": req.timeout_s,
                }
            )
            if self.closed:
                return False
            return await fut
        finally:
            self.pending.pop(req.id, None)

    def resolve(self, approval_id: str, approve: bool) -> bool:
        fut = self.pending.get(approval_id)
        if fut is None or fut.done():
            return False
        fut.set_result(approve is True)
        return True

    def deny_pending(self) -> None:
        for fut in self.pending.values():
            if not fut.done():
                fut.set_result(False)

    async def send(self, msg: dict[str, Any]) -> None:
        if self.closed:
            return
        msg = {"v": PROTOCOL_VERSION, **msg}
        async with self._lock:
            try:
                await self.ws.send_json(msg)
            except (WebSocketDisconnect, RuntimeError):
                self.closed = True
            except Exception:  # e.g. connection reset mid-send
                self.closed = True
                with contextlib.suppress(Exception):
                    log.debug("send failed on closed websocket")

    async def error(self, session_id: str | None, code: str, message: str) -> None:
        await self.send(
            {"type": "chat.error", "session_id": session_id, "code": code, "message": message}
        )
