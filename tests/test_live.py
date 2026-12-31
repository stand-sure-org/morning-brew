"""The live upgrade view, driven through a real pseudo-terminal."""

import os
import pty
import signal
import sys
import termios
import threading
import time

import pytest

from morning_brew.brew.adapter import BrewCli
from morning_brew.brew.live import LiveRunner
from morning_brew.domain import BrewBusyError, CommandResult

ENV = {"HOMEBREW_NO_AUTO_UPDATE": "1", "PATH": "/usr/bin:/bin", "TERM": "xterm"}


class Term:
    """A pty whose far side is read continuously, like a terminal does."""

    def __init__(self):
        self.master, self.slave = pty.openpty()
        self.out = os.fdopen(os.dup(self.slave), "w", encoding="utf-8")
        self.seen = b""
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        try:
            while data := os.read(self.master, 65536):
                self.seen += data
        except OSError:
            pass

    def wait_for(self, needle, timeout=4):
        end = time.monotonic() + timeout
        while needle not in self.seen:
            assert time.monotonic() < end, (needle, self.seen[-500:])
            time.sleep(0.01)

    def press(self, keys):
        os.write(self.master, keys)

    def runner(self):
        return LiveRunner(ENV, self.slave, self.out)


@pytest.fixture
def term():
    t = Term()
    yield t
    t.out.close()
    os.close(t.slave)
    os.close(t.master)


def py(code):
    return [sys.executable, "-u", "-c", code]


def gated(path, before, after):
    """Print ``before``, wait until the test creates ``path``, print ``after``."""
    return py(
        "import os,time,sys\n"
        f"print({before!r})\n"
        f"while not os.path.exists({str(path)!r}): time.sleep(0.01)\n"
        f"print({after!r})\n"
    )


def in_thread(fn):
    box = []
    t = threading.Thread(target=lambda: box.append(fn()))
    t.start()
    return t, box


@pytest.mark.parametrize("key", [b"o", b"\x0f"])
def test_toggle_replays_hidden_output_then_hides_again(term, tmp_path, key):
    gate = tmp_path / "go"
    argv = gated(gate, "==> Fetching pkg\nquiet detail", "last detail")
    before = termios.tcgetattr(term.slave)
    t, box = in_thread(lambda: term.runner()(argv, 6))
    term.wait_for(b"[o] details  Fetching pkg")
    assert b"quiet detail" not in term.seen
    term.press(key)
    term.wait_for(b"quiet detail")
    term.wait_for(b"[o] hide details")
    term.press(key)
    end = term.seen.rindex(b"hide details")
    deadline = time.monotonic() + 4
    while b"[o] details" not in term.seen[end:]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    gate.touch()
    t.join(10)
    assert box == [
        CommandResult(0, "==> Fetching pkg\nquiet detail\nlast detail\n", "")
    ]
    assert b"last detail" not in term.seen
    assert termios.tcgetattr(term.slave) == before


def test_finished_downloads_on_stderr_count_as_steps(term):
    code = (
        "import sys,time\n"
        "print('\u2714\ufe0e Bottle jq (1.8.2)', file=sys.stderr); time.sleep(0.5)\n"
    )
    term.runner()(py(code), 6)
    term.wait_for("\u2714\ufe0e Bottle jq".encode())


def test_streams_stay_separate_and_large_output_does_not_block(term):
    code = (
        "import sys\n"
        "for i in range(20000):\n"
        "    print('out', i); print('err', i, file=sys.stderr)\n"
        "sys.exit(3)\n"
    )
    r = term.runner()([sys.executable, "-c", code], 30)
    assert r.returncode == 3
    assert r.stdout.count("\n") == r.stderr.count("\n") == 20000
    assert "err" not in r.stdout and "out" not in r.stderr


def test_shown_output_is_stripped_and_redacted(term, tmp_path):
    gate = tmp_path / "go"
    secret = "sk-" + "ant-" + "a1b2c3d4" * 5
    argv = gated(gate, f"\x1b[8mhid\x1b[0mden api_key={secret}", "")
    t, _ = in_thread(lambda: term.runner()(argv, 6))
    term.press(b"o")
    term.wait_for(b"hidden api_key=")
    gate.touch()
    t.join(10)
    assert secret.encode() not in term.seen and b"\x1b[8m" not in term.seen


def test_split_utf8_is_decoded(term):
    code = (
        "import os,time\n"
        "b='\\u2713'.encode()\n"
        "os.write(1,b[:1]); time.sleep(0.1); os.write(1,b[1:])\n"
    )
    assert term.runner()(py(code), 10).stdout == "\u2713"


def test_timeout_and_missing_command_match_the_plain_runner(term):
    before = termios.tcgetattr(term.slave)
    r = term.runner()(["/bin/sleep", "30"], 0.3)
    assert (r.returncode, r.stdout) == (124, "")
    r = term.runner()(["/nope/brew"], 5)
    assert r.returncode == 127
    assert termios.tcgetattr(term.slave) == before


def test_background_grandchild_does_not_hang_the_view(term):
    start = time.monotonic()
    r = term.runner()(["/bin/sh", "-c", "sleep 30 & echo done"], 20)
    assert (r.returncode, r.stdout) == (0, "done\n")
    assert time.monotonic() - start < 10


@pytest.mark.parametrize(
    "sig,raised", [(signal.SIGINT, KeyboardInterrupt), (signal.SIGTERM, SystemExit)]
)
def test_signals_stop_brew_and_restore_the_terminal(term, tmp_path, sig, raised):
    before = termios.tcgetattr(term.slave)
    handler = signal.getsignal(signal.SIGTERM)
    pid_file = tmp_path / "pid"
    code = (
        "import os,time\n"
        f"open({str(pid_file)!r},'w').write(str(os.getpid()))\n"
        "print('==> ready'); time.sleep(30)\n"
    )

    def interrupt():
        term.wait_for(b"ready")
        os.kill(os.getpid(), sig)

    threading.Thread(target=interrupt).start()
    with pytest.raises(raised):
        term.runner()(py(code), 6)
    assert termios.tcgetattr(term.slave) == before
    assert signal.getsignal(signal.SIGTERM) is handler
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_keys_pressed_during_the_upgrade_never_reach_the_next_prompt(term, tmp_path):
    gate = tmp_path / "go"
    t, _ = in_thread(lambda: term.runner()(gated(gate, "==> x", ""), 6))
    term.wait_for(b"[o] details  x")
    term.press(b"a\na\ny\n")
    gate.touch()
    t.join(10)
    os.set_blocking(term.slave, False)
    with pytest.raises(BlockingIOError):
        os.read(term.slave, 10)


def test_auto_update_guard_and_no_stdin(term):
    with pytest.raises(ValueError):
        LiveRunner({}, term.slave, term.out)
    with pytest.raises(ValueError):
        term.runner()(["/bin/cat"], 5, input="x")


def test_only_upgrade_uses_the_live_runner():
    plain, live = [], []

    def record(calls, result):
        def run(argv, timeout, input=None):
            calls.append(argv[1])
            return result

        return run

    ok = CommandResult(0, "", "")
    brew = BrewCli(record(plain, ok), upgrade_runner=record(live, ok))
    assert brew.upgrade(["x"]).ok
    brew.dry_run_closure(["x"])
    brew.cleanup(["x"])
    assert live == ["upgrade"] and plain == ["upgrade", "cleanup"]


def test_busy_is_still_recognized_through_the_live_runner(term, tmp_path):
    brew = tmp_path / "brew"
    brew.write_text("#!/bin/sh\necho 'brew is already running' >&2\nexit 1\n")
    brew.chmod(0o755)
    with pytest.raises(BrewBusyError):
        BrewCli(
            lambda *a, **k: None, brew=str(brew), upgrade_runner=term.runner()
        ).upgrade(["x"])


def test_losing_the_keyboard_does_not_stop_brew(term, monkeypatch):
    real = os.read

    def read(fd, n):
        if fd == term.slave:
            raise OSError(5, "Input/output error")
        return real(fd, n)

    monkeypatch.setattr("morning_brew.brew.live.os.read", read)
    t, box = in_thread(
        lambda: term.runner()(py("import time; time.sleep(0.5); print('done')"), 6)
    )
    time.sleep(0.1)
    term.press(b"o")
    t.join(8)
    assert box == [CommandResult(0, "done\n", "")]
