"""The sandbox path guard (ADR-0011): run by the executor before an MCP server sees a call.

A path argument is resolved the way Windows would open it, then refused unless it is the
sandbox folder or inside it. The server's own check is the second layer, not the first.

Refused outright, before any resolving:
- device and long-path prefixes (\\\\?\\, \\\\.\\, //?/), UNC paths (\\\\host\\share), and
  NT object paths (\\??\\);
- alternate data streams ("notes.txt:hidden") and other ':' after the drive;
- NUL bytes.
Then, relative to the sandbox, `..` is collapsed, and os.path.realpath follows symlinks and
junctions and expands 8.3 short names (GetFinalPathNameByHandle on the longest existing
part), so a junction inside the sandbox that points outside resolves outside and is
refused.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath

from jarvis.tools.base import ArgumentRefused

_DEVICE = re.compile(r"^(?:[\\/]{2}[?.][\\/]|\\\?\?\\)")  # \\?\  \\.\  //?/  \??\
_UNC = re.compile(r"^[\\/]{2}[^\\/]")
_DRIVE = re.compile(r"^[A-Za-z]:")


class PathRefused(ArgumentRefused):
    """The path is outside the sandbox (the message never shows the resolved path)."""


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def resolve_inside(raw: str, sandbox: Path) -> str:
    """The real path `raw` refers to, if it is inside the sandbox; else PathRefused."""
    if not isinstance(raw, str) or not raw.strip():
        raise PathRefused("an empty path")
    if "\x00" in raw:
        raise PathRefused("a path with a NUL byte")
    s = raw.strip()
    if _DEVICE.match(s):
        raise PathRefused("a device or long-path prefix (\\\\?\\ or \\\\.\\)")
    if _UNC.match(s):
        raise PathRefused("a network (UNC) path")
    rest = s[2:] if _DRIVE.match(s) else s
    if ":" in rest:
        raise PathRefused("an alternate data stream or a ':' in the path")
    root = os.path.realpath(sandbox)
    pure = PureWindowsPath(s)
    if pure.drive or pure.root:  # absolute, or rooted on the current drive ("\\Windows")
        candidate = s if pure.drive else os.path.splitdrive(root)[0] + s
    else:
        candidate = os.path.join(root, s)
    real = os.path.realpath(candidate)
    base, target = _norm(root), _norm(real)
    try:
        inside = os.path.commonpath([base, target]) == base
    except ValueError:  # different drives
        inside = False
    if not inside:
        raise PathRefused("a path outside the sandbox folder")
    return real


def relative(real: str, sandbox: Path) -> str:
    """The sandbox-relative form of an already-checked path (for audits and the UI)."""
    rel = os.path.relpath(real, os.path.realpath(sandbox))
    return "." if rel in ("", ".") else rel.replace("\\", "/")
