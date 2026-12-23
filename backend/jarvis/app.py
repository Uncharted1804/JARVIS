"""FastAPI app: health, session REST API, and the chat WebSocket."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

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
from jarvis.security import bearer_token, new_token, origin_allowed, token_matches
from jarvis.security import write_token_file as _write_token_file
from jarvis.sessions import Session, SessionStore
from jarvis.tools.base import ApprovalRequest, Tool, TurnContext
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.factory import build_tools
from jarvis.tools.permissions import PermissionEngine
from jarvis.tools.registry import ToolRegistry
from jarvis.voice.manager import VoiceManager, build_voice

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
CLOSE_UNAUTHORIZED = 4401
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
) -> FastAPI:
    token = token or new_token()
    if provider is None:
        provider = make_provider(settings)
    paid = provider.paid  # cost meter + daily cap only for a paid provider (ADR-0005)
    store = SessionStore(settings.max_history_messages)
    audit = AuditLog(settings.audit.dir, log_content=settings.audit.log_content)
    costs = CostTracker(settings.daily_spend_cap_usd)
    started = time.monotonic()
    if voice is None:
        voice = build_voice(settings.voice, audit)  # loads nothing, opens no device
    # Tools (ADR-0008): every call goes through the permission engine in the executor.
    registry = ToolRegistry(
        tools if tools is not None else build_tools(settings.tools),
        [n for n in settings.tools.enabled if tools is None or n in {t.name for t in tools}],
    )
    executor = ToolExecutor(
        registry, PermissionEngine(settings.permissions.approval_timeout_s), audit
    )

    async def _warm_brain() -> None:
        t0 = time.monotonic()
        try:
            await provider.warmup(registry.schemas())  # type: ignore[attr-defined]
            log.info("ollama warm-up: %s ready in %.1f s", provider.model, time.monotonic() - t0)
        except Exception as e:  # Ollama down: chat reports it when used
            log.warning("ollama warm-up failed: %s", type(e).__name__)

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
        yield
        for s in store.list():
            if s.task and not s.task.done():
                s.cancel.set()
                s.task.cancel()
        for t in warming:
            if not t.done():
                t.cancel()
        await voice.close()

    app = FastAPI(title="JARVIS Bridge", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.costs = costs
    app.state.audit = audit
    app.state.provider = provider
    app.state.voice = voice
    app.state.tools = registry

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        if not token_matches(token, bearer_token(authorization)):
            raise HTTPException(status_code=401, detail="missing or invalid token")

    auth = [Depends(require_token)]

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
        return {"tools": registry.capabilities(), "max_rounds": settings.tools.max_rounds}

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

    @app.delete("/api/sessions/{sid}", dependencies=auth, status_code=204)
    async def delete_session(sid: str) -> None:
        if not store.delete(sid):
            raise HTTPException(status_code=404, detail="no such session")

    # ---- WebSocket -------------------------------------------------------------------

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        origin = ws.headers.get("origin")
        supplied = ws.query_params.get("token")
        # Accept first so the client receives the application close code.
        await ws.accept()
        if not token_matches(token, supplied):
            await ws.close(code=CLOSE_UNAUTHORIZED, reason="unauthorized")
            return
        if not origin_allowed(origin, settings.allowed_origins):
            await ws.close(code=CLOSE_FORBIDDEN_ORIGIN, reason="origin not allowed")
            return

        conn = _Connection(ws)
        await conn.send(
            {
                "type": "hello",
                "model": provider.model,
                "provider": provider.name,
                "paid": paid,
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
            conn.deny_pending()  # an open approval request on a closed socket = deny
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
        parts: list[str] = []
        finished = False
        # Voice mode: speak the reply as it streams (sentence by sentence).
        speak = (conn.voice_mode == "voice" or hands_free) and voice.enabled
        speaking = False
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

        ctx = TurnContext(session_id=sid, cancel=s.cancel, approve=approve)
        agent = Agent(
            provider,
            executor if registry.enabled else None,
            max_rounds=settings.tools.max_rounds,
            max_chars=settings.tools.web.max_chars,
            think_after_tools=settings.tools.think_after_tools,
            grounding_guard=settings.tools.grounding_guard,
        )
        gen = agent.run(list(s.messages), ctx)
        try:
            async for ev in gen:
                if isinstance(ev, ToolStarted):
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
                        if speak:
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
            # Close the provider stream now (not at GC) so generation stops promptly.
            with contextlib.suppress(Exception):
                await gen.aclose()  # type: ignore[attr-defined]
            if not finished:
                if speaking and voice.speaker.owner is conn:
                    await voice.stop_speaking(reason="cancel")
                await _cancelled(conn, s, "".join(parts))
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
