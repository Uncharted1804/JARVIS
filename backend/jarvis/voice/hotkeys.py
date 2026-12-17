"""System-wide hotkeys (Phase 2b): work while the browser is not focused.

    hold  ctrl+alt+j  push-to-talk
          ctrl+alt+k  stop speaking / cancel the reply
          ctrl+alt+m  always-listening on/off

pynput installs a low-level keyboard hook (no admin rights needed). Its callbacks run
on the hook thread and must return quickly, or every key press on the machine lags, so
they only update `HotkeyState` and hand actions to the event loop. Keys are matched by
virtual-key code (with Ctrl held, the "char" of J is a control character). Key events are
never logged or stored: only the configured combinations are acted on.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

MODIFIERS = ("ctrl", "alt", "shift")
# Combinations Windows (or every app) already owns; refused in config.
RESERVED = {
    frozenset({"ctrl", "alt"}): {"delete", "del"},
    frozenset({"alt"}): {"tab", "f4", "esc", "space"},
    frozenset({"ctrl"}): {"esc"},
    frozenset({"ctrl", "shift"}): {"esc"},
}
_NAMED_VK = {
    **{f"f{i}": 0x6F + i for i in range(1, 13)},  # F1 = 0x70
    "space": 0x20,
    "tab": 0x09,
    "esc": 0x1B,
    "delete": 0x2E,
    "del": 0x2E,
}


@dataclass(frozen=True)
class Combo:
    mods: frozenset[str]
    vk: int
    text: str  # normalised, e.g. "ctrl+alt+j"


def parse_combo(spec: str) -> Combo:
    """'Ctrl+Alt+J' -> Combo. Needs Ctrl or Alt (plain keys would swallow typing)."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"hotkey {spec!r}: use modifiers + one key, e.g. ctrl+alt+j")
    *mods, key = parts
    if "win" in mods or "cmd" in mods:
        raise ValueError(f"hotkey {spec!r}: Windows reserves Win+ combinations")
    bad = [m for m in mods if m not in MODIFIERS]
    if bad or len(set(mods)) != len(mods):
        raise ValueError(f"hotkey {spec!r}: modifiers are ctrl, alt, shift")
    mset = frozenset(mods)
    if not mset & {"ctrl", "alt"}:
        raise ValueError(f"hotkey {spec!r}: needs ctrl or alt")
    if key in RESERVED.get(mset, set()):
        raise ValueError(f"hotkey {spec!r} is reserved by Windows")
    if len(key) == 1 and key.isascii() and key.isalnum():
        vk = ord(key.upper())
    elif key in _NAMED_VK:
        vk = _NAMED_VK[key]
    else:
        raise ValueError(f"hotkey {spec!r}: key must be a letter, digit or F1-F12")
    order = [m for m in MODIFIERS if m in mset]
    return Combo(mset, vk, "+".join([*order, key]))


class HotkeyState:
    """Pure key-tracking logic: feed key downs/ups, get actions.

    Keys are "ctrl" / "alt" / "shift" or a virtual-key code. `press` fires on the first
    down of its key with exactly its modifiers held (auto-repeat is ignored); a `hold`
    binding also fires `<name>_up` when its key or a modifier is released.
    """

    def __init__(self, bindings: dict[str, Combo], hold: set[str] | None = None) -> None:
        self.bindings = bindings
        self.hold = hold or set()
        self.mods: set[str] = set()
        self.down: set[int] = set()
        self.held: str | None = None  # the hold binding currently active

    def key_down(self, key: str | int) -> list[str]:
        if isinstance(key, str):
            self.mods.add(key)
            return []
        if key in self.down:
            return []  # auto-repeat
        self.down.add(key)
        for name, combo in self.bindings.items():
            if combo.vk == key and combo.mods == self.mods:
                if name in self.hold:
                    self.held = name
                return [name]
        return []

    def key_up(self, key: str | int) -> list[str]:
        out: list[str] = []
        if isinstance(key, str):
            self.mods.discard(key)
            if self.held and key in self.bindings[self.held].mods:
                out.append(f"{self.held}_up")
                self.held = None
            return out
        self.down.discard(key)
        if self.held and self.bindings[self.held].vk == key:
            out.append(f"{self.held}_up")
            self.held = None
        return out


def _token(key) -> str | int | None:
    """pynput key -> "ctrl" | "alt" | "shift" | virtual-key code."""
    from pynput.keyboard import Key, KeyCode

    if isinstance(key, Key):
        name = key.name
        if name.startswith("ctrl"):
            return "ctrl"
        if name.startswith("alt"):  # alt, alt_l, alt_r, alt_gr
            return "alt"
        if name.startswith("shift"):
            return "shift"
        vk = getattr(key.value, "vk", None)
        return vk if isinstance(vk, int) else None
    if isinstance(key, KeyCode):
        return key.vk if isinstance(key.vk, int) else None
    return None


class GlobalHotkeys:
    """pynput listener thread -> HotkeyState -> `on_action(name)` (thread-safe callable)."""

    def __init__(
        self, bindings: dict[str, Combo], hold: set[str], on_action: Callable[[str], None]
    ) -> None:
        self.state = HotkeyState(bindings, hold)
        self.on_action = on_action
        self._listener = None
        self._lock = threading.Lock()
        self.error: str | None = None

    @property
    def running(self) -> bool:
        return self._listener is not None and self._listener.running

    def start(self) -> None:
        from pynput import keyboard

        def on_press(key, injected=False) -> None:
            self._dispatch(self.state.key_down, key)

        def on_release(key, injected=False) -> None:
            self._dispatch(self.state.key_up, key)

        try:
            self._listener = keyboard.Listener(on_press=on_press, on_release=on_release)
            self._listener.start()
            self._listener.wait()
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self._listener = None
            log.warning("global hotkeys unavailable: %s", self.error)

    def _dispatch(self, step: Callable[[str | int], list[str]], key) -> None:
        try:
            tok = _token(key)
            if tok is None:
                return
            with self._lock:
                actions = step(tok)
            for a in actions:
                self.on_action(a)
        except Exception:  # an exception would stop the listener
            log.exception("hotkey handling failed")

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.stop()
            listener.join(timeout=2)
