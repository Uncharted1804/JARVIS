"""Secret redaction for anything JARVIS writes to logs."""

from __future__ import annotations

import logging
import re

_PATTERNS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]+"), "sk-ant-[REDACTED]"),
    # Safeguards for future providers (Phase 1 spec): generic sk- keys and GitHub tokens.
    (re.compile(r"sk-(?!ant-\[REDACTED\])[A-Za-z0-9_\-]{16,}"), "sk-[REDACTED]"),
    (re.compile(r"ghp_\w+"), "ghp_[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [REDACTED]"),
    # The per-launch WebSocket token travels in the query string; keep it out of access logs.
    (re.compile(r"(?i)([?&]token=)[^&\s\"']+"), r"\1[REDACTED]"),
]


def redact(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


class RedactingFilter(logging.Filter):
    """Rewrites each record's final message with secrets removed."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        cleaned = redact(msg)
        if cleaned != msg or record.args:
            record.msg = cleaned
            record.args = None
        return True


def install_log_redaction() -> None:
    """Attach the redaction filter to every handler of the root and uvicorn loggers."""
    flt = RedactingFilter()
    names = ["", "uvicorn", "uvicorn.error", "uvicorn.access", "jarvis"]
    for name in names:
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            if not any(isinstance(f, RedactingFilter) for f in handler.filters):
                handler.addFilter(flt)
