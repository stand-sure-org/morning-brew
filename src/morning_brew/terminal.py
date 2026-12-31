"""Styled terminal lines. The only place colour escapes are created.

Callers pass spans of ``(role, text)`` and never an escape sequence: each text
is stripped of control characters here, so package data cannot style or hide
anything.
"""

from collections.abc import Mapping, Sequence
from typing import TextIO

from morning_brew.textsafe import Span, strip_control

_RESET = "\x1b[0m"
_STYLES = {
    "title": "\x1b[1;36m",
    "name": "\x1b[1m",
    "version": "\x1b[36m",
    "label": "\x1b[2m",
    "ok": "\x1b[32m",
    "warn": "\x1b[33m",
    "error": "\x1b[31m",
}


def use_color(stream: TextIO, env: Mapping[str, str]) -> bool:
    try:
        return (
            stream.isatty()
            and not env.get("NO_COLOR")
            and env.get("TERM", "") not in ("", "dumb")
        )
    except ValueError:  # a closed stream
        return False


def is_interactive(stdin: TextIO, stdout: TextIO, env: Mapping[str, str]) -> bool:
    """Keys can be read and one status line can be redrawn in place."""
    try:
        return (
            stdin.isatty()
            and stdout.isatty()
            and env.get("TERM", "") not in ("", "dumb")
        )
    except ValueError:  # a closed stream
        return False


def paint(spans: Sequence[Span]) -> str:
    out = []
    for role, text in spans:
        clean = strip_control(text)
        style = _STYLES.get(role)
        out.append(f"{style}{clean}{_RESET}" if style and clean else clean)
    return "".join(out)


class Console:
    def __init__(self, out: TextIO) -> None:
        self._out = out

    def line(self, spans: Sequence[Span]) -> None:
        self._out.write(paint(spans) + "\n")
        self._out.flush()
