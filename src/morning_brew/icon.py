"""Kitty graphics protocol terminal icon rendering.

Pure detection and escape encoding ported from Pyxis's ``TerminalIcon.swift``
(``.specify/features/terminal-icon/DESIGN.md``). Uses its own narrow
``sys.stdout.write`` + ``flush`` path so ``cli._emit`` and ``strip_control``
remain unchanged. Silently skips on non-TTYs, suppressed environments, missing
assets, or I/O errors so the icon never breaks a command.
"""

from __future__ import annotations

import base64
import os
import sys
from collections.abc import Mapping
from importlib import resources
from pathlib import Path
from typing import TextIO

_NON_EMPTY_SUPPRESS = (
    "NO_ICON",
    "NO_COLOR",
    "CLAUDECODE",
    "OPENCLAW_SHELL",
    "CI",
)
# Presence alone suppresses: Zellij's first session exports ZELLIJ=0.
_PRESENT_SUPPRESS = ("TMUX", "STY", "ZELLIJ")
_ASSET_SUBPATH = "assets/morningbrew-run.png"


def _is_set(env: Mapping[str, str], name: str) -> bool:
    return bool(env.get(name))


def should_draw(env: Mapping[str, str], *, stdout_is_tty: bool) -> bool:
    """Return True only on a supported TTY with no opt-out, agent, CI, or mux."""
    if not stdout_is_tty:
        return False
    if any(_is_set(env, var) for var in _NON_EMPTY_SUPPRESS):
        return False
    if any(var in env for var in _PRESENT_SUPPRESS):
        return False
    term = env.get("TERM", "")
    if not term or term == "dumb":
        return False
    return (
        env.get("TERM_PROGRAM") == "ghostty"
        or term == "xterm-ghostty"
        or term == "xterm-kitty"
        or _is_set(env, "KITTY_WINDOW_ID")
    )


def kitty_escape(png: bytes, *, chunk_size: int = 4096) -> str:
    """Build a chunked Kitty graphics ``a=T`` PNG escape sequence (4x2 cells, q=2)."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    payload = base64.b64encode(png).decode("ascii")
    if not payload:
        chunks = [""]
    else:
        chunks = [
            payload[i : i + chunk_size] for i in range(0, len(payload), chunk_size)
        ]
    parts: list[str] = []
    last = len(chunks) - 1
    for idx, chunk in enumerate(chunks):
        more = "m=1" if idx < last else "m=0"
        keys = f"a=T,f=100,c=4,r=2,q=2,{more}" if idx == 0 else more
        parts.append(f"\x1b_G{keys};{chunk}\x1b\\")
    return "".join(parts) + "\n"


def load_icon_bytes(path: Path | None = None) -> bytes | None:
    """Load packaged 128px PNG bytes (or from ``path``); return None if unreadable."""
    try:
        if path is not None:
            data = path.read_bytes()
        else:
            data = resources.files("morning_brew").joinpath(_ASSET_SUBPATH).read_bytes()
    except (OSError, ModuleNotFoundError):
        return None
    return data if data else None


def show_icon(
    *,
    env: Mapping[str, str] | None = None,
    stream: TextIO | None = None,
    icon_path: Path | None = None,
) -> bool:
    """Emit the Kitty graphics icon on a supported TTY; silently skip otherwise."""
    target = sys.stdout if stream is None else stream
    try:
        is_tty = bool(target.isatty())
    except (AttributeError, ValueError, OSError):
        return False
    actual_env = os.environ if env is None else env
    if not should_draw(actual_env, stdout_is_tty=is_tty):
        return False
    png = load_icon_bytes(icon_path)
    if png is None:
        return False
    try:
        target.flush()
        target.write(kitty_escape(png))
        target.flush()
    except OSError:
        return False
    return True
