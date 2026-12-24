"""Low-memory protection (Phase 5c, ADR-0012).

During the 5a.1 evals, llama-server's prompt cache (default limit 8192 MiB) grew
committed memory to 91-98 % of the commit limit. The owner chose not to change Ollama's
own settings, so the Bridge watches committed memory instead: every `check_s` seconds,
above `unload_pct` and only while no reply is streaming, it unloads the model through
Ollama's documented API (an empty generate request with keep_alive 0), tells the Face
(`system_notice`) and audits `system.memory_unload` (numbers only). It then waits at
least `cooldown_s` before unloading again. Ollama's settings and environment are never
touched; the next reply loads the model again.

Start-up (5c follow-up): loading the model, Whisper and Kokoro pushes committed memory
past 97 % for a moment on a 16 GB laptop, so the guard ignores that peak. It is armed
only once the Bridge's warm-up finishes, waits `startup_grace_s` after that, and unloads
only when `sustain_checks` checks in a row are above the threshold.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from ctypes import wintypes
from typing import Any

log = logging.getLogger(__name__)

NOTICE = "Freed memory by unloading the model. The next reply will be a bit slower."


class _PerformanceInformation(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", wintypes.DWORD),
        ("ProcessCount", wintypes.DWORD),
        ("ThreadCount", wintypes.DWORD),
    ]


def committed_pct() -> float | None:
    """Committed memory as a percentage of the commit limit (Windows
    `GetPerformanceInfo`, the same figure as "% Committed Bytes In Use"); None elsewhere
    or if the call fails."""
    if sys.platform != "win32":
        return None
    info = _PerformanceInformation()
    info.cb = ctypes.sizeof(info)
    try:
        ok = ctypes.WinDLL("psapi").GetPerformanceInfo(ctypes.byref(info), info.cb)
    except OSError:
        return None
    if not ok or not info.CommitLimit:
        return None
    return info.CommitTotal / info.CommitLimit * 100


class MemoryGuard:
    def __init__(
        self,
        *,
        read: Callable[[], float | None],
        unload: Callable[[], Awaitable[None]],
        busy: Callable[[], bool],
        notify: Callable[[dict[str, Any]], Awaitable[None]],
        audit: Any,
        unload_pct: float = 85.0,
        check_s: float = 15.0,
        cooldown_s: float = 300.0,
        startup_grace_s: float = 120.0,
        sustain_checks: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.read = read
        self.unload = unload
        self.busy = busy
        self.notify = notify
        self.audit = audit
        self.unload_pct = unload_pct
        self.check_s = check_s
        self.cooldown_s = cooldown_s
        self.startup_grace_s = startup_grace_s
        self.sustain_checks = max(1, sustain_checks)
        self.clock = clock
        self.last_unload: float | None = None
        self.unloads = 0
        self.armed_at: float | None = None  # set when the warm-up has finished
        self.streak = 0  # checks in a row above the threshold

    def arm(self) -> None:
        """The warm-up finished: start the grace period."""
        self.armed_at = self.clock()
        self.streak = 0
        pct = self.read()
        log.info(
            "memory guard: armed (committed %s %%, grace %.0f s, %d checks in a row)",
            f"{pct:.1f}" if pct is not None else "?",
            self.startup_grace_s,
            self.sustain_checks,
        )

    def in_grace(self) -> bool:
        return self.armed_at is None or self.clock() - self.armed_at < self.startup_grace_s

    async def tick(self) -> bool:
        """One check. True if it unloaded the model."""
        pct = self.read()
        if self.in_grace():  # warm-up not finished, or the grace period after it
            self.streak = 0
            return False
        if pct is None or pct <= self.unload_pct:
            self.streak = 0
            return False
        self.streak += 1
        if self.streak < self.sustain_checks:  # a short spike is not low memory
            return False
        if self.busy():  # never mid-reply: the next check tries again
            return False
        now = self.clock()
        if self.last_unload is not None and now - self.last_unload < self.cooldown_s:
            return False
        try:
            await self.unload()
        except Exception as e:  # Ollama down: nothing loaded to free
            log.warning("memory guard: unload failed: %s", type(e).__name__)
            return False
        self.last_unload = now
        self.unloads += 1
        self.streak = 0
        after = self.read()
        self.audit.write(
            "system.memory_unload",
            committed_pct=round(pct, 1),
            after_pct=round(after, 1) if after is not None else None,
            threshold_pct=self.unload_pct,
            count=self.unloads,
        )
        await self.notify({"type": "system_notice", "code": "memory_unload", "message": NOTICE})
        return True

    async def run_forever(self, warming: list[asyncio.Task[None]] | None = None) -> None:
        if warming:  # the warm-up tasks log their own failures
            await asyncio.gather(*warming, return_exceptions=True)
        self.arm()
        while True:
            await asyncio.sleep(self.check_s)
            try:
                await self.tick()
            except Exception:
                log.exception("memory guard check failed")
