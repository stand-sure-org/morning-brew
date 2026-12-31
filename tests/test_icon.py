"""Hermetic tests for Kitty graphics terminal icon rendering and CLI hooks."""

from __future__ import annotations

import base64
import io
import re
import struct
from unittest.mock import MagicMock

import pytest

from fakes import FakeAudit, FakeHolds, FakeNotifier, FakeStamp, FakeStatus
from morning_brew import cli
from morning_brew.cli import CliDeps, main
from morning_brew.config import Config
from morning_brew.domain import RunResult
from morning_brew.icon import kitty_escape, load_icon_bytes, should_draw, show_icon
from morning_brew.textsafe import strip_control

GHOSTTY_ENV = {"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty"}


class FakeTTY(io.StringIO):
    def __init__(self, *, tty: bool = True, fail_write: bool = False) -> None:
        super().__init__()
        self._tty = tty
        self._fail_write = fail_write
        self.flushed = 0

    def isatty(self) -> bool:
        return self._tty

    def write(self, s: str) -> int:
        if self._fail_write:
            raise BrokenPipeError("broken pipe")
        return super().write(s)

    def flush(self) -> None:
        self.flushed += 1
        super().flush()


# --- should_draw: every rule from TerminalIcon.swift / DESIGN.md section 2 ---


@pytest.mark.parametrize(
    "env",
    [
        {"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty"},
        {"TERM": "xterm-ghostty"},
        {"TERM": "xterm-kitty"},
        {"TERM": "xterm-256color", "KITTY_WINDOW_ID": "1"},
    ],
)
def test_should_draw_allows_supported_terminals_on_tty(env):
    assert should_draw(env, stdout_is_tty=True) is True


def test_should_draw_false_when_not_a_tty():
    assert should_draw(GHOSTTY_ENV, stdout_is_tty=False) is False


@pytest.mark.parametrize(
    "var",
    ["NO_ICON", "NO_COLOR", "CLAUDECODE", "OPENCLAW_SHELL", "CI"],
)
def test_should_draw_suppressed_by_non_empty_opt_out_or_agent_env(var):
    assert should_draw({**GHOSTTY_ENV, var: "1"}, stdout_is_tty=True) is False
    # Empty string does not suppress these (matches TerminalIcon.swift isSet).
    assert should_draw({**GHOSTTY_ENV, var: ""}, stdout_is_tty=True) is True


@pytest.mark.parametrize("var", ["TMUX", "STY", "ZELLIJ"])
@pytest.mark.parametrize("val", ["0", "", "/tmp/tmux-501/default,1,0"])
def test_should_draw_suppressed_by_multiplexer_even_when_zero_or_empty(var, val):
    assert should_draw({**GHOSTTY_ENV, var: val}, stdout_is_tty=True) is False


@pytest.mark.parametrize("term", [None, "", "dumb"])
def test_should_draw_suppressed_when_term_missing_empty_or_dumb(term):
    env = {"TERM_PROGRAM": "ghostty"}
    if term is not None:
        env["TERM"] = term
    assert should_draw(env, stdout_is_tty=True) is False


@pytest.mark.parametrize(
    "env",
    [
        {"TERM": "xterm-256color"},
        {"TERM": "xterm-256color", "TERM_PROGRAM": "Apple_Terminal"},
        {"TERM": "xterm-256color", "TERM_PROGRAM": "iTerm.app"},
        {"TERM": "xterm-256color", "KITTY_WINDOW_ID": ""},
    ],
)
def test_should_draw_false_on_unsupported_terminals(env):
    assert should_draw(env, stdout_is_tty=True) is False


# --- kitty_escape: DESIGN.md section 3 ---------------------------------------


def test_kitty_escape_single_chunk_format_and_roundtrip():
    raw = b"\x89PNG\r\n\x1a\nhello-world"
    esc = kitty_escape(raw)
    assert esc.endswith("\n")
    body = esc[:-1]
    assert body.startswith("\x1b_Ga=T,f=100,c=4,r=2,q=2,m=0;")
    assert body.endswith("\x1b\\")
    payload = body.split(";", 1)[1].removesuffix("\x1b\\")
    assert base64.b64decode(payload) == raw


def test_kitty_escape_multi_chunk_keys_only_on_first_and_m0_last():
    raw = bytes(range(256)) * 20  # 5120 bytes -> 6828 base64 chars -> 2 chunks
    esc = kitty_escape(raw, chunk_size=100)
    assert esc.endswith("\n")
    frames = re.findall(r"\x1b_G([^;]*);([^\x1b]*)\x1b\\", esc[:-1])
    assert len(frames) > 2
    assert frames[0][0] == "a=T,f=100,c=4,r=2,q=2,m=1"
    for keys, _ in frames[1:-1]:
        assert keys == "m=1"
    assert frames[-1][0] == "m=0"
    reconstructed = "".join(chunk for _, chunk in frames)
    assert base64.b64decode(reconstructed) == raw


# --- Packaged 128px PNG asset ------------------------------------------------


def test_packaged_icon_is_valid_128x128_png():
    data = load_icon_bytes()
    assert data is not None
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert data[12:16] == b"IHDR"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (128, 128)


# --- show_icon I/O behavior --------------------------------------------------


def test_show_icon_writes_and_flushes_on_supported_tty():
    stream = FakeTTY(tty=True)
    assert show_icon(env=GHOSTTY_ENV, stream=stream) is True
    assert stream.flushed >= 1
    out = stream.getvalue()
    assert out.startswith("\x1b_Ga=T,f=100,c=4,r=2,q=2,")
    assert out.endswith("\x1b\\\n")


def test_show_icon_silent_skip_when_not_tty_or_missing_asset_or_write_error(tmp_path):
    # Not a TTY -> nothing written.
    pipe = FakeTTY(tty=False)
    assert show_icon(env=GHOSTTY_ENV, stream=pipe) is False
    assert pipe.getvalue() == ""

    # Missing asset -> silent skip, no exception.
    tty = FakeTTY(tty=True)
    assert (
        show_icon(env=GHOSTTY_ENV, stream=tty, icon_path=tmp_path / "missing.png")
        is False
    )
    assert tty.getvalue() == ""

    # Empty asset -> silent skip.
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert show_icon(env=GHOSTTY_ENV, stream=tty, icon_path=empty) is False
    assert tty.getvalue() == ""

    # Broken pipe on write -> silent skip, never fails the command.
    broken = FakeTTY(tty=True, fail_write=True)
    assert show_icon(env=GHOSTTY_ENV, stream=broken) is False


def test_strip_control_still_strips_apc_kitty_escapes():
    # Do not weaken strip_control: _emit remains safe against terminal escapes.
    esc = kitty_escape(b"abc")
    assert "\x1b" not in strip_control(esc)


# --- CLI command wiring ------------------------------------------------------


def _fake_deps(tmp_path, calls: list[str]) -> tuple[CliDeps, list[str]]:
    ports = MagicMock()
    ports.status = FakeStatus(last=None)
    ports.audit = FakeAudit(calls=[], events=[])
    ports.holds = FakeHolds()
    ports.stamp = FakeStamp(calls=[])
    ports.notifier = FakeNotifier(calls=[])
    from datetime import UTC, datetime

    ports.clock = lambda: datetime(2026, 11, 17, 9, 0, tzinfo=UTC)

    def make(name: str):
        def fn() -> int:
            calls.append(name)
            return 0

        return fn

    deps = CliDeps(
        ports=ports,
        config=Config(state_dir=tmp_path),
        review=make("review"),
        install=make("install"),
        uninstall=make("uninstall"),
        eval=make("eval"),
        setup=make("setup"),
        list_taps=make("list_taps"),
    )
    return deps, calls


@pytest.mark.parametrize(
    "argv",
    [
        ["status"],
        ["review"],
        ["setup"],
        ["setup", "--list"],
    ],
)
def test_cli_draws_icon_on_status_review_and_setup_when_tty(
    tmp_path, monkeypatch, argv
):
    stream = FakeTTY(tty=True)
    calls: list[str] = []
    deps, _ = _fake_deps(tmp_path, calls)
    # Record order: icon must be drawn before review/setup runs.
    original_show = cli.show_icon

    def tracked_show() -> bool:
        drawn = original_show(env=GHOSTTY_ENV, stream=stream)
        if drawn:
            calls.append("icon")
        return drawn

    monkeypatch.setattr(cli, "_show_terminal_icon", tracked_show)
    assert main(argv, deps_factory=lambda: deps) == 0
    assert "\x1b_Ga=T,f=100,c=4,r=2,q=2," in stream.getvalue()
    if argv[0] in ("review", "setup"):
        assert calls[0] == "icon"


@pytest.mark.parametrize(
    "argv",
    [
        ["run"],
        ["run", "--dry-run"],
        ["explain", "--list"],
        ["explain", "--list", "--json"],
        ["install"],
        ["uninstall"],
        ["eval"],
    ],
)
def test_cli_never_draws_icon_on_non_icon_or_json_commands(tmp_path, monkeypatch, argv):
    calls: list[str] = []
    deps, _ = _fake_deps(tmp_path, calls)
    monkeypatch.setattr(
        cli, "run_once", lambda *a, **k: RunResult(exit_code=0, summary=None)
    )
    icon_called = False

    def spy_icon() -> None:
        nonlocal icon_called
        icon_called = True

    monkeypatch.setattr(cli, "_show_terminal_icon", spy_icon)
    assert main(argv, deps_factory=lambda: deps) == 0
    assert icon_called is False


def test_cli_setup_usage_error_does_not_draw_icon(tmp_path, monkeypatch):
    deps, _ = _fake_deps(tmp_path, [])
    icon_called = False

    def spy_icon() -> None:
        nonlocal icon_called
        icon_called = True

    monkeypatch.setattr(cli, "_show_terminal_icon", spy_icon)
    assert main(["setup", "--list", "--trust", "a/b"], deps_factory=lambda: deps) == 2
    assert icon_called is False
