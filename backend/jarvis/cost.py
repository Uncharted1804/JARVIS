"""Per-response cost and the daily spend cap."""

from __future__ import annotations

import datetime as dt
import json
import logging
from collections.abc import Callable
from pathlib import Path

from jarvis.brain.provider import Usage
from jarvis.config import ModelPrice

log = logging.getLogger(__name__)

PER_TOKEN = 1_000_000


def _cost(u: Usage, p: ModelPrice) -> float:
    return (
        u.input_tokens * p.input
        + u.output_tokens * p.output
        + u.cache_read_input_tokens * p.cache_read
        + u.cache_creation_input_tokens * p.cache_write_rate
    ) / PER_TOKEN


def response_cost(
    usage: Usage, model: str, prices: dict[str, ModelPrice], default_model: str
) -> tuple[float, bool]:
    """Return (usd, estimated). ``estimated`` is True if a model had no price entry."""
    estimated = False

    def price_for(m: str | None) -> ModelPrice:
        nonlocal estimated
        if m and m in prices:
            return prices[m]
        estimated = True
        return prices[default_model]

    if usage.iterations:
        total = sum(_cost(u, price_for(m or model)) for m, u in usage.iterations)
    else:
        total = _cost(usage, price_for(model))
    return total, estimated


class CostTracker:
    """Tracks today's spend (local date) and enforces the daily cap."""

    def __init__(
        self,
        cap_usd: float,
        *,
        today: Callable[[], dt.date] = dt.date.today,
    ) -> None:
        self.cap_usd = cap_usd
        self._today = today
        self._day = today()
        self._total = 0.0

    def _roll(self) -> None:
        d = self._today()
        if d != self._day:
            self._day = d
            self._total = 0.0

    @property
    def today_usd(self) -> float:
        self._roll()
        return self._total

    def add(self, usd: float) -> float:
        self._roll()
        self._total += usd
        return self._total

    def over_cap(self) -> bool:
        return self.today_usd >= self.cap_usd

    def load_from_audit(self, audit_dir: Path) -> None:
        """Rebuild today's total from today's audit log so a restart can't reset the cap."""
        self._roll()
        path = audit_dir / f"audit-{self._day:%Y%m%d}.jsonl"
        if not path.exists():
            return
        total = 0.0
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("event") == "chat.done":
                    total += float(rec.get("cost_usd") or 0.0)
        self._total = total
        log.info("restored today's spend from audit log: $%.4f", total)
