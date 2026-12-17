"""Append-only JSONL audit log: logs/audit-YYYYMMDD.jsonl.

Message content is not logged unless ``audit.log_content`` is true. Every line passes
through the secret redaction filter before it is written.
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path
from typing import Any

from jarvis.redact import redact


class AuditLog:
    def __init__(self, directory: Path, *, log_content: bool = False) -> None:
        self.directory = directory
        self.log_content = log_content
        self._lock = threading.Lock()

    def path_for(self, day: dt.date) -> Path:
        return self.directory / f"audit-{day:%Y%m%d}.jsonl"

    def write(self, event: str, *, content: str | None = None, **fields: Any) -> None:
        now = dt.datetime.now().astimezone()
        rec: dict[str, Any] = {"ts": now.isoformat(timespec="milliseconds"), "event": event}
        rec.update({k: v for k, v in fields.items() if v is not None})
        if self.log_content and content is not None:
            rec["content"] = content
        line = redact(json.dumps(rec, ensure_ascii=False))
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path_for(now.date()).open("a", encoding="utf-8") as f:
            f.write(line + "\n")
