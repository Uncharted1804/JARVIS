"""REST for the Memory panel (token auth): list, search, add, edit, pin, delete, export,
pause. User edits here need no approval: the user is acting directly."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from jarvis.memory.service import MemoryService, Refused


class NewMemory(BaseModel):
    text: str = Field(min_length=2, max_length=500)
    kind: Literal["fact", "preference", "person"] = "fact"


class MemoryPatch(BaseModel):
    text: str | None = Field(default=None, min_length=2, max_length=500)
    pinned: bool | None = None


class PauseBody(BaseModel):
    paused: bool = True


def memory_router(
    memory: MemoryService,
    dependencies: list[Any],
    broadcast: Callable[[dict[str, Any]], Awaitable[None]],
) -> APIRouter:
    r = APIRouter(prefix="/memories", dependencies=dependencies)

    @r.get("")
    async def list_memories(q: str = "", kind: str | None = None) -> dict[str, Any]:
        if kind is not None and kind not in ("fact", "preference", "person", "episode"):
            raise HTTPException(status_code=422, detail="unknown kind")
        items = await memory.store.list(q[:200], kind)
        return {
            "memories": [m.as_dict() for m in items],
            "paused": await memory.store.paused(),
        }

    # Declared before /{mid} so "export" is never read as an id.
    @r.get("/export")
    async def export() -> Response:
        body = json.dumps(await memory.store.export(), indent=2, ensure_ascii=False)
        memory._audit("memory.exported")
        return Response(
            body,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="jarvis-memories.json"'},
        )

    @r.post("/pause")
    async def pause(body: PauseBody | None = None) -> dict[str, Any]:
        paused = body.paused if body else True
        await memory.set_paused(paused)
        await broadcast({"type": "memory.paused", "paused": paused})
        return {"paused": paused}

    @r.post("", status_code=201)
    async def add(body: NewMemory) -> dict[str, Any]:
        try:
            saved = await memory.save(body.text, body.kind, source="user_edited")
        except Refused as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        return {"memory": saved.memory.as_dict(), "superseded": saved.superseded}

    @r.patch("/{mid}")
    async def patch(mid: int, body: MemoryPatch) -> dict[str, Any]:
        if body.text is None and body.pinned is None:
            raise HTTPException(status_code=422, detail="nothing to change")
        try:
            m = await memory.edit(mid, text=body.text, pinned=body.pinned)
        except Refused as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        if m is None:
            raise HTTPException(status_code=404, detail="no such memory")
        return {"memory": m.as_dict()}

    @r.delete("/{mid}", status_code=204)
    async def delete(mid: int) -> None:
        if not await memory.delete([mid], via="rest"):
            raise HTTPException(status_code=404, detail="no such memory")
        await broadcast({"type": "memory.deleted", "ids": [mid]})

    return r
