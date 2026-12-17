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
from jarvis.brain.claude import ClaudeProvider
from jarvis.brain.provider import Done, Error, LLMProvider, TextDelta
from jarvis.config import Settings
from jarvis.cost import CostTracker, response_cost
from jarvis.security import bearer_token, new_token, origin_allowed, token_matches
from jarvis.security import write_token_file as _write_token_file
from jarvis.sessions import Session, SessionStore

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


ClientMessage = Annotated[ChatSend | ChatCancel, Field(discriminator="type")]
_client_adapter: TypeAdapter[ChatSend | ChatCancel] = TypeAdapter(ClientMessage)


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
) -> FastAPI:
    token = token or new_token()
    if provider is None:
        provider = ClaudeProvider(
            model=settings.model,
            effort=settings.effort,
            max_tokens=settings.max_tokens,
            system_prompt=settings.load_system_prompt(),
        )
    store = SessionStore(settings.max_history_messages)
    audit = AuditLog(settings.audit.dir, log_content=settings.audit.log_content)
    costs = CostTracker(settings.daily_spend_cap_usd)
    started = time.monotonic()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if write_token_file:
            _write_token_file(settings.resolved_token_file(), token, restrict=restrict_token_file)
        costs.load_from_audit(settings.audit.dir)
        yield
        for s in store.list():
            if s.task and not s.task.done():
                s.cancel.set()
                s.task.cancel()

    app = FastAPI(title="JARVIS Bridge", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.store = store
    app.state.costs = costs
    app.state.audit = audit
    app.state.provider = provider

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

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "uptime_s": round(time.monotonic() - started, 1),
            "model": provider.model,
            "credential_present": provider.credential_present(),
        }

    @app.get("/api/sessions", dependencies=auth)
    async def list_sessions() -> dict[str, Any]:
        return {
            "sessions": [s.summary() for s in store.list()],
            "today_cost_usd": round(costs.today_usd, 6),
            "daily_cap_usd": costs.cap_usd,
            "model": provider.model,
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
                "today_cost_usd": round(costs.today_usd, 6),
                "daily_cap_usd": costs.cap_usd,
            }
        )
        await conn.send({"type": "state", "state": "idle"})
        my_tasks: set[asyncio.Task[Any]] = set()
        try:
            while True:
                raw = await ws.receive_text()
                await _handle(raw, conn, my_tasks)
        except WebSocketDisconnect:
            pass
        finally:
            conn.closed = True
            for t in my_tasks:
                if not t.done():
                    t.cancel()

    async def _handle(raw: str, conn: _Connection, my_tasks: set[asyncio.Task[Any]]) -> None:
        try:
            msg = _client_adapter.validate_python(json.loads(raw))
        except (json.JSONDecodeError, ValidationError):
            await conn.error(None, "bad_message", "Malformed message.")
            return

        s = store.get(msg.session_id)
        if s is None:
            await conn.error(msg.session_id, "not_found", "No such session.")
            return

        if isinstance(msg, ChatCancel):
            if s.busy and s.task is not None:
                s.cancel.set()
                s.task.cancel()
            return

        text = msg.text
        if len(text) > settings.max_input_chars:
            await conn.error(
                s.id,
                "too_long",
                f"Message is too long ({len(text)} > {settings.max_input_chars} characters).",
            )
            return
        if s.busy:
            await conn.error(s.id, "busy", "JARVIS is still answering in this session.")
            return
        if costs.over_cap():
            await conn.error(
                s.id,
                "daily_cap",
                f"Daily spend cap of ${costs.cap_usd:.2f} reached "
                f"(today: ${costs.today_usd:.4f}). Raise daily_spend_cap_usd to continue.",
            )
            return

        s.busy = True
        s.cancel = asyncio.Event()
        s.task = asyncio.create_task(_run_chat(conn, s, text))
        my_tasks.add(s.task)
        s.task.add_done_callback(my_tasks.discard)

    async def _run_chat(conn: _Connection, s: Session, text: str) -> None:
        sid = s.id
        parts: list[str] = []
        finished = False
        store.add_user(s, text)
        audit.write(
            "chat.request",
            session_id=sid,
            model=provider.model,
            input_chars=len(text),
            content=text,
        )
        await conn.send({"type": "state", "state": "thinking", "session_id": sid})
        try:
            async for ev in provider.stream_chat(list(s.messages), cancel=s.cancel):
                if isinstance(ev, TextDelta):
                    if not parts:
                        await conn.send({"type": "state", "state": "speaking", "session_id": sid})
                    parts.append(ev.text)
                    await conn.send({"type": "chat.delta", "session_id": sid, "text": ev.text})
                elif isinstance(ev, Error):
                    finished = True
                    store.drop_last_user(s)
                    audit.write("chat.error", session_id=sid, model=provider.model, code=ev.code)
                    await conn.error(sid, ev.code, ev.message)
                    await conn.send({"type": "state", "state": "error", "session_id": sid})
                    return
                elif isinstance(ev, Done):
                    finished = True
                    await _finish(conn, s, ev, "".join(parts))
                    return
        except asyncio.CancelledError:
            pass
        finally:
            if not finished:
                await _cancelled(conn, s, "".join(parts))
            s.busy = False
            s.task = None

    async def _finish(conn: _Connection, s: Session, ev: Done, text: str) -> None:
        usd, estimated = response_cost(ev.usage, ev.model, settings.prices, settings.model)
        today = costs.add(usd)
        if ev.stop_reason == "refusal":
            # Discard any partial output; the conversation continues without this turn.
            store.drop_last_user(s)
        else:
            store.add_assistant(s, ev.content or text)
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
        await conn.send(
            {
                "type": "chat.done",
                "session_id": s.id,
                "stop_reason": ev.stop_reason,
                "model": ev.model,
                "usage": ev.usage.as_dict(),
                "cost_usd": round(usd, 6),
                "today_cost_usd": round(today, 6),
                "detail": ev.detail or _stop_detail(ev.stop_reason),
            }
        )
        await conn.send({"type": "state", "state": "idle", "session_id": s.id})

    async def _cancelled(conn: _Connection, s: Session, text: str) -> None:
        if text:
            store.add_assistant(s, text + "\n\n[interrupted]")
        else:
            store.drop_last_user(s)
        audit.write("chat.cancel", session_id=s.id, model=provider.model, output_chars=len(text))
        await conn.send(
            {
                "type": "chat.done",
                "session_id": s.id,
                "stop_reason": "cancelled",
                "model": provider.model,
                "usage": None,
                "cost_usd": None,
                "today_cost_usd": round(costs.today_usd, 6),
                "detail": "Stopped. Tokens already generated are still billed but not counted.",
            }
        )
        await conn.send({"type": "state", "state": "idle", "session_id": s.id})

    return app


def _stop_detail(stop_reason: str | None) -> str | None:
    if stop_reason == "max_tokens":
        return "Reply cut off at the max_tokens limit."
    if stop_reason in (None, "end_turn", "stop_sequence"):
        return None
    return f"Stopped for reason: {stop_reason}."


class _Connection:
    """Serialises sends on one WebSocket and tolerates a closed socket."""

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.closed = False
        self._lock = asyncio.Lock()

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
