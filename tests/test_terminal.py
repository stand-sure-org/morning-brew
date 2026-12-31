import io

import pytest

from morning_brew.terminal import Console, is_interactive, paint, use_color


class Tty(io.StringIO):
    def isatty(self):
        return True


@pytest.mark.parametrize(
    "stream,env,expected",
    [
        (Tty(), {"TERM": "xterm-kitty"}, True),
        (io.StringIO(), {"TERM": "xterm-kitty"}, False),
        (Tty(), {"TERM": "xterm", "NO_COLOR": "1"}, False),
        (Tty(), {"TERM": "xterm", "NO_COLOR": ""}, True),
        (Tty(), {"TERM": "dumb"}, False),
        (Tty(), {}, False),
    ],
)
def test_use_color(stream, env, expected):
    assert use_color(stream, env) is expected


def test_interactive_needs_both_ends():
    env = {"TERM": "xterm"}
    assert is_interactive(Tty(), Tty(), env)
    assert not is_interactive(io.StringIO(), Tty(), env)
    assert not is_interactive(Tty(), io.StringIO(), env)
    assert not is_interactive(Tty(), Tty(), {"TERM": "dumb"})
    closed = io.StringIO()
    closed.close()
    assert not is_interactive(closed, Tty(), env)


def test_package_text_cannot_style_or_hide_itself():
    out = paint([("name", "a\x1b[8mb\x1b[0m"), ("", "\x1b]0;title\x07c")])
    assert out == "\x1b[1mab\x1b[0mc"


def test_console_writes_one_line():
    out = io.StringIO()
    Console(out).line([("unknown-role", "x"), ("ok", "")])
    assert out.getvalue() == "x\n"
