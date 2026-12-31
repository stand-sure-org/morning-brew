"""Run one brew upgrade in the foreground with a live, expandable view.

Same contract as ``SubprocessRunner`` (argv only, allowlisted environment, no
child stdin, separate stdout and stderr, rc 124 on timeout, 127 when missing);
it also draws a status line, and ``o`` or Ctrl+O shows or hides brew's output.
Both pipes are always drained, shown or not, so brew never blocks on us.
"""

import codecs
import logging
import os
import selectors
import signal
import subprocess
import termios
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from typing import TextIO

from morning_brew.brew.runner import (
    NOT_FOUND_RC,
    TIMEOUT_RC,
    require_no_auto_update,
)
from morning_brew.domain import CommandResult
from morning_brew.sanitize import redact
from morning_brew.textsafe import strip_control

log = logging.getLogger(__name__)

_TOGGLE = (b"o", b"O", b"\x0f")
_CLEAR = "\r\x1b[2K"
_TICK_S = 0.25
_EXIT_GRACE_S = 2.0  # a grandchild may keep the pipes open after brew exits
_STOP_GRACE_S = 10.0


class _View:
    def __init__(self, out: TextIO, fd: int) -> None:
        self._out = out
        self._fd = fd
        self._lines: list[str] = []
        self._shown = 0
        self._step = "starting"
        self._status = ""
        self.expanded = False

    def add(self, raw: str) -> None:
        line = strip_control(redact(raw)).rstrip()
        if not line:
            return
        self._lines.append(line)
        if line.startswith(("==>", "\u2714")):  # a step, or a finished download
            self._step = line.removeprefix("==>").strip()

    def draw(self, elapsed: float) -> None:
        fresh = self._lines[self._shown :] if self.expanded else []
        minutes, seconds = divmod(int(elapsed), 60)
        hint = "[o] hide details" if self.expanded else "[o] details"
        head = f"  {minutes}:{seconds:02d}  {hint}  "
        status = (head + self._step)[: max(self._width() - 2, 10)]
        if not fresh and status == self._status:
            return
        body = "".join(f"  {line}\n" for line in fresh)
        self._out.write(_CLEAR + body + status)
        self._out.flush()
        self._shown += len(fresh)
        self._status = status

    def close(self) -> None:
        self._out.write(_CLEAR)
        self._out.flush()

    def _width(self) -> int:
        try:
            columns = os.get_terminal_size(self._fd).columns
        except OSError:
            columns = 0
        return columns or 80  # some terminals report 0 until first resized


class _Stream:
    """One pipe: the full text for the result, whole lines for the view."""

    def __init__(self, view: _View) -> None:
        self._decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self._view = view
        self._parts: list[str] = []
        self._partial = ""

    def feed(self, data: bytes, final: bool = False) -> None:
        text = self._decode(data, final)
        self._parts.append(text)
        *lines, self._partial = (self._partial + text).split("\n")
        if final and self._partial:
            lines.append(self._partial)
            self._partial = ""
        for line in lines:
            self._view.add(line)

    def text(self) -> str:
        return "".join(self._parts)


@contextmanager
def _key_mode(fd: int) -> Iterator[None]:
    """Unbuffered, unechoed keys; Ctrl+C still interrupts. Always restored."""
    saved = termios.tcgetattr(fd)
    mode = termios.tcgetattr(fd)
    # IEXTEN off: macOS otherwise swallows Ctrl+O (VDISCARD) in the driver.
    mode[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
    mode[6][termios.VMIN] = 1
    mode[6][termios.VTIME] = 0
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, mode)
        yield
    finally:
        # FLUSH: an impatient key press must never answer the next prompt.
        with suppress(termios.error):  # the terminal itself may be gone
            termios.tcsetattr(fd, termios.TCSAFLUSH, saved)


@contextmanager
def _sigterm_unwinds() -> Iterator[None]:
    """Turn SIGTERM into SystemExit so the terminal and brew are cleaned up."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    old = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old)


def _stop(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(_STOP_GRACE_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


class LiveRunner:
    def __init__(self, env: Mapping[str, str], stdin_fd: int, out: TextIO) -> None:
        require_no_auto_update(env)
        self._env = dict(env)
        self._stdin = stdin_fd
        self._out = out

    def __call__(
        self, argv: Sequence[str], timeout: float, input: str | None = None
    ) -> CommandResult:
        if input is not None:
            raise ValueError("the live runner does not feed stdin")
        args = list(argv)
        with _sigterm_unwinds(), _key_mode(self._stdin):
            try:
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=dict(self._env),
                )
            except FileNotFoundError as exc:
                log.warning("command not found: %s", args[:1])
                return CommandResult(NOT_FOUND_RC, "", f"not found: {exc}")
            view = _View(self._out, self._stdin)
            try:
                with proc:
                    try:
                        return self._follow(proc, view, timeout, args)
                    finally:
                        _stop(proc)
            finally:
                view.close()

    def _follow(
        self,
        proc: subprocess.Popen[bytes],
        view: _View,
        timeout: float,
        args: list[str],
    ) -> CommandResult:
        assert proc.stdout is not None and proc.stderr is not None
        out, err = _Stream(view), _Stream(view)
        pipes = {proc.stdout.fileno(): out, proc.stderr.fileno(): err}
        start = time.monotonic()
        exited: float | None = None
        with selectors.DefaultSelector() as sel:
            for fd in (*pipes, self._stdin):
                sel.register(fd, selectors.EVENT_READ)
            while pipes or proc.poll() is None:
                now = time.monotonic()
                if now - start >= timeout:
                    log.warning("command timed out after %ss: %s", timeout, args[:2])
                    return CommandResult(TIMEOUT_RC, "", f"timeout after {timeout}s")
                if proc.poll() is not None:
                    exited = now if exited is None else exited
                    if now - exited >= _EXIT_GRACE_S:
                        break
                for key, _ in sel.select(_TICK_S):
                    fd = key.fd
                    try:
                        data = os.read(fd, 65536)
                    except OSError:
                        if fd != self._stdin:
                            raise
                        data = b""  # terminal gone: no more keys, brew goes on
                    if fd != self._stdin:
                        pipes[fd].feed(data, final=not data)
                        if not data:
                            del pipes[fd]
                    elif sum(data.count(k) for k in _TOGGLE) % 2:
                        view.expanded = not view.expanded
                    if not data:
                        sel.unregister(fd)
                view.draw(time.monotonic() - start)
        for stream in pipes.values():
            stream.feed(b"", final=True)
        return CommandResult(proc.wait(), out.text(), err.text())
