"""Per-launch token and Origin checks (ADR-0004)."""

from __future__ import annotations

import getpass
import hmac
import logging
import os
import secrets
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)


def new_token() -> str:
    return secrets.token_urlsafe(32)


def write_token_file(path: Path, token: str, *, restrict: bool = True) -> None:
    """Write the token where only the current user can read it (best effort)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token, encoding="utf-8")
    if not restrict:
        return
    if os.name == "nt":
        # %LOCALAPPDATA% is already per-user; additionally drop inherited ACEs and grant
        # only the current user. Failure is logged, not fatal.
        user = os.environ.get("USERNAME") or getpass.getuser()
        try:
            subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],  # noqa: S607
                check=True,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("could not restrict token file ACL: %s", type(e).__name__)
    else:
        os.chmod(path, 0o600)


def token_matches(expected: str, supplied: str | None) -> bool:
    if not supplied:
        return False
    return hmac.compare_digest(expected.encode(), supplied.encode())


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def origin_allowed(origin: str | None, allowed: list[str]) -> bool:
    """WebSocket Origin must be present and exactly match the allowlist."""
    if not origin:
        return False
    return origin.rstrip("/") in {a.rstrip("/") for a in allowed}
