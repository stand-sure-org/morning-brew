"""Hermetic tests for shell completion generation and dynamic candidates."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from morning_brew import cli
from morning_brew.cli import _parser, main
from morning_brew.completion import (
    SUPPORTED_SHELLS,
    complete_candidates,
    complete_packages,
    complete_taps_trust,
    complete_taps_untrust,
    extract_cli_spec,
    render_completion,
)

ROOT = Path(__file__).resolve().parent.parent


def _write_audit(state_dir: Path, rows: list[dict | str]) -> Path:
    path = state_dir / "audit.jsonl"
    lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _decision(pkg: str, *, stage: str = "decide", verdict: str | None = "hold") -> dict:
    return {
        "run_id": "r1",
        "ts": "2026-11-17T09:00:00+00:00",
        "brew_version": "7.0.14",
        "stage": stage,
        "package": pkg,
        "verdict": verdict,
    }


# --- CLI introspection & script rendering -------------------------------------


def test_extract_cli_spec_includes_commands_and_flags_excludes_hidden():
    spec = extract_cli_spec(_parser())
    names = {c.name for c in spec.commands}
    assert {
        "run",
        "status",
        "explain",
        "review",
        "install",
        "uninstall",
        "eval",
        "setup",
        "completion",
    } <= names
    assert "_complete" not in names

    by_name = {c.name: c for c in spec.commands}
    assert "--dry-run" in by_name["run"].flags
    assert "--dry-run" in by_name["install"].flags
    assert {"--json", "--list", "--latest"} <= set(by_name["explain"].flags)
    assert {"--list", "--trust", "--untrust"} <= set(by_name["setup"].flags)
    assert {"--trust", "--untrust"} <= set(by_name["setup"].value_flags)


@pytest.mark.parametrize("shell", SUPPORTED_SHELLS)
def test_render_completion_contains_all_visible_commands_and_hides_internal(shell):
    script = render_completion(shell, _parser())
    for cmd in ("run", "status", "explain", "review", "setup", "completion"):
        assert cmd in script
    assert "_complete" in script  # invoked for dynamic candidates
    # Never offered as a top-level completion choice.
    assert "'_complete:" not in script
    assert "-a '_complete'" not in script
    assert (
        'compgen -W "' not in script
        or "_complete" not in script.split('compgen -W "')[2].split('"')[0]
    )


def test_bash_completion_script_has_valid_syntax():
    bash = shutil.which("bash")
    assert bash is not None
    script = render_completion("bash", _parser())
    res = subprocess.run(
        [bash, "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_zsh_completion_script_has_valid_syntax():
    zsh = shutil.which("zsh")
    if zsh is None:
        pytest.skip("zsh not installed")
    script = render_completion("zsh", _parser())
    res = subprocess.run(
        [zsh, "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


# --- Dynamic candidate providers ----------------------------------------------


def test_complete_packages_reads_audit_skips_corrupt_and_invalid(tmp_path):
    _write_audit(
        tmp_path,
        [
            _decision("redis"),
            _decision("python@3.13", stage="dry_run", verdict="defer"),
            _decision("vectordotdev/brew/vector"),
            _decision("redis"),  # duplicate
            _decision("ignored-stage", stage="notify", verdict="hold"),
            _decision("no-verdict", stage="decide", verdict=None),
            _decision("-leading-dash"),
            _decision("bad/../path"),
            _decision("evil;rm -rf /"),
            _decision("ctrl\x1b[31mseq"),
            "{not valid json",
            "[]",
        ],
    )
    assert complete_packages("", state_dir=tmp_path) == [
        "python@3.13",
        "redis",
        "vectordotdev/brew/vector",
    ]
    assert complete_packages("py", state_dir=tmp_path) == ["python@3.13"]
    assert complete_packages("vec", state_dir=tmp_path) == ["vectordotdev/brew/vector"]
    assert complete_packages("zzz", state_dir=tmp_path) == []


def test_complete_packages_missing_or_unreadable_returns_empty(tmp_path):
    assert complete_packages("", state_dir=tmp_path) == []
    # Directory where file is expected triggers OSError on open.
    (tmp_path / "audit.jsonl").mkdir()
    assert complete_packages("", state_dir=tmp_path) == []


def test_complete_taps_trust_and_untrust(tmp_path):
    taps_root = tmp_path / "Taps"
    (taps_root / "homebrew" / "homebrew-core").mkdir(parents=True)
    (taps_root / "bufbuild" / "homebrew-buf").mkdir(parents=True)
    (taps_root / "CharmBracelet" / "homebrew-tap").mkdir(parents=True)
    (taps_root / ".hidden" / "homebrew-skip").mkdir(parents=True)
    (taps_root / "not-a-dir").write_text("noise", encoding="utf-8")

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "trusted_taps.json").write_text(
        json.dumps(["charmbracelet/tap", "homebrew/core", "bad tap"]),
        encoding="utf-8",
    )
    _write_audit(
        state_dir,
        [
            _decision("vectordotdev/brew/vector"),
            _decision("redis"),
        ],
    )

    # --trust suggests untrusted non-core taps from disk + audit, never core
    assert complete_taps_trust("", state_dir=state_dir, taps_dirs=(taps_root,)) == [
        "bufbuild/buf",
        "vectordotdev/brew",
    ]
    assert complete_taps_trust("Buf", state_dir=state_dir, taps_dirs=(taps_root,)) == [
        "bufbuild/buf"
    ]

    # --untrust suggests currently trusted non-core taps from trusted_taps.json
    assert complete_taps_untrust("", state_dir=state_dir) == ["charmbracelet/tap"]
    assert complete_taps_untrust("charm", state_dir=state_dir) == ["charmbracelet/tap"]
    assert complete_taps_untrust("buf", state_dir=state_dir) == []


def test_complete_candidates_swallows_errors(monkeypatch, tmp_path):
    from morning_brew import completion

    def explode(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(completion, "complete_packages", explode)
    assert complete_candidates("packages", "", state_dir=tmp_path) == []


# --- Real bash completion execution (hermetic stub CLI) -----------------------


def _run_bash_complete(
    tmp_path: Path,
    words: list[str],
    cword: int,
    *,
    stub_body: str = "",
) -> tuple[list[str], str]:
    bash = shutil.which("bash")
    assert bash is not None
    script = render_completion("bash", _parser())
    stub = tmp_path / "morning-brew"
    stub.write_text("#!/bin/sh\n" + stub_body + "\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
    quoted_words = " ".join(json.dumps(w) for w in words)
    driver = f"""
{script}
COMP_WORDS=({quoted_words})
COMP_CWORD={cword}
_morning_brew
printf '%s\\n' "${{COMPREPLY[@]}}"
"""
    res = subprocess.run(
        [bash, "-c", driver],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    lines = [line for line in res.stdout.splitlines() if line]
    return lines, res.stderr


def test_bash_completes_subcommands_and_flags_without_calling_cli(tmp_path):
    # Stub fails loudly if ever invoked: subcommand/flag completion must stay pure bash.
    stub_body = 'echo "SHOULD_NOT_CALL" >&2; exit 1'

    cmds, err = _run_bash_complete(
        tmp_path, ["morning-brew", ""], 1, stub_body=stub_body
    )
    assert err == ""
    assert {"run", "status", "explain", "review", "setup", "completion"} <= set(cmds)
    assert "_complete" not in cmds

    filtered, err = _run_bash_complete(
        tmp_path, ["morning-brew", "r"], 1, stub_body=stub_body
    )
    assert err == ""
    assert sorted(filtered) == ["review", "run"]

    ex_flags, err = _run_bash_complete(
        tmp_path, ["morning-brew", "explain", "--"], 2, stub_body=stub_body
    )
    assert err == ""
    assert {"--json", "--list", "--latest", "--help"} <= set(ex_flags)

    setup_flags, err = _run_bash_complete(
        tmp_path, ["morning-brew", "setup", "--"], 2, stub_body=stub_body
    )
    assert err == ""
    assert {"--list", "--trust", "--untrust", "--help"} <= set(setup_flags)

    shells, err = _run_bash_complete(
        tmp_path, ["morning-brew", "completion", ""], 2, stub_body=stub_body
    )
    assert err == ""
    assert sorted(shells) == ["bash", "fish", "zsh"]


def test_bash_completes_dynamic_packages_and_taps(tmp_path):
    stub_body = """
if [ "$1" = "_complete" ] && [ "$2" = "packages" ]; then
    for p in python@3.13 redis vectordotdev/brew/vector; do
        case "$p" in "$3"*) printf '%s\\n' "$p" ;; esac
    done
elif [ "$1" = "_complete" ] && [ "$2" = "taps-trust" ]; then
    for t in bufbuild/buf vectordotdev/brew; do
        case "$t" in "$3"*) printf '%s\\n' "$t" ;; esac
    done
elif [ "$1" = "_complete" ] && [ "$2" = "taps-untrust" ]; then
    for t in charmbracelet/tap; do
        case "$t" in "$3"*) printf '%s\\n' "$t" ;; esac
    done
fi
"""
    pkgs, err = _run_bash_complete(
        tmp_path, ["morning-brew", "explain", ""], 2, stub_body=stub_body
    )
    assert err == ""
    assert pkgs == ["python@3.13", "redis", "vectordotdev/brew/vector"]

    py, err = _run_bash_complete(
        tmp_path, ["morning-brew", "explain", "py"], 2, stub_body=stub_body
    )
    assert err == ""
    assert py == ["python@3.13"]

    # Already gave a package name -> no second positional package completion.
    second, err = _run_bash_complete(
        tmp_path, ["morning-brew", "explain", "redis", ""], 3, stub_body=stub_body
    )
    assert err == ""
    assert second == []

    # --list suppresses package name completion.
    with_list, err = _run_bash_complete(
        tmp_path, ["morning-brew", "explain", "--list", ""], 3, stub_body=stub_body
    )
    assert err == ""
    assert with_list == []

    # setup --trust <TAB> and --trust=<TAB> (split on '=' as default bash does)
    trust, err = _run_bash_complete(
        tmp_path, ["morning-brew", "setup", "--trust", "b"], 3, stub_body=stub_body
    )
    assert err == ""
    assert trust == ["bufbuild/buf"]

    trust_eq_split, err = _run_bash_complete(
        tmp_path,
        ["morning-brew", "setup", "--trust", "=", "v"],
        4,
        stub_body=stub_body,
    )
    assert err == ""
    assert trust_eq_split == ["vectordotdev/brew"]

    trust_eq_joined, err = _run_bash_complete(
        tmp_path,
        ["morning-brew", "setup", "--trust=b"],
        2,
        stub_body=stub_body,
    )
    assert err == ""
    assert trust_eq_joined == ["bufbuild/buf"]

    untrust, err = _run_bash_complete(
        tmp_path, ["morning-brew", "setup", "--untrust", ""], 3, stub_body=stub_body
    )
    assert err == ""
    assert untrust == ["charmbracelet/tap"]


def test_bash_completion_is_silent_when_helper_fails(tmp_path):
    stub_body = 'echo "fatal error" >&2; exit 1'
    out, err = _run_bash_complete(
        tmp_path, ["morning-brew", "explain", ""], 2, stub_body=stub_body
    )
    assert out == []
    assert err == ""


def _available_bashes() -> list[str]:
    found: list[str] = []
    for candidate in ("/bin/bash", "/opt/homebrew/bin/bash", shutil.which("bash")):
        if candidate and Path(candidate).is_file() and candidate not in found:
            found.append(candidate)
    return found


@pytest.mark.parametrize("bash_bin", _available_bashes())
def test_bash_pty_versioned_packages_and_equals_flags(tmp_path, bash_bin):
    """Real PTY with --norc so default COMP_WORDBREAKS (containing @ and =) applies."""
    import pty
    import select
    import time

    script_file = tmp_path / "morning-brew.bash"
    script_file.write_text(render_completion("bash", _parser()), encoding="utf-8")

    stub = tmp_path / "morning-brew"
    stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "_complete" ] && [ "$2" = "packages" ]; then\n'
        "    for p in tcl-tk@8 python@3.13 redis; do\n"
        '        case "$p" in "$3"*) printf "%s\\n" "$p" ;; esac\n'
        "    done\n"
        'elif [ "$1" = "_complete" ] && [ "$2" = "taps-trust" ]; then\n'
        "    for t in bufbuild/buf; do\n"
        '        case "$t" in "$3"*) printf "%s\\n" "$t" ;; esac\n'
        "    done\n"
        'elif [ "$1" = "_complete" ] && [ "$2" = "taps-untrust" ]; then\n'
        "    for t in charmbracelet/tap; do\n"
        '        case "$t" in "$3"*) printf "%s\\n" "$t" ;; esac\n'
        "    done\n"
        "fi\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

    pid, fd = pty.fork()
    if pid == 0:
        os.environ.clear()
        os.environ["PATH"] = f"{tmp_path}:/usr/bin:/bin"
        os.environ["HOME"] = str(tmp_path)
        os.environ["PS1"] = "$ "
        os.environ["TERM"] = "dumb"
        os.execv(bash_bin, [bash_bin, "--norc", "--noprofile"])

    def send(data: bytes, wait_s: float = 0.25, *, stop_on: bytes | None = None) -> str:
        os.write(fd, data)
        chunks: list[bytes] = []
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.02)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
                if stop_on is not None and stop_on in b"".join(chunks):
                    break
        return b"".join(chunks).decode("utf-8", errors="replace")

    def complete_line(typed: str) -> str:
        send(f"{typed}\t".encode(), wait_s=0.25)
        # Echo the completed line via a comment so we read exact buffer contents.
        out = send(b"\x01#BUF:\r", wait_s=0.3, stop_on=b"\n$ ")
        for line in out.splitlines():
            if "#BUF:" in line:
                return line.split("#BUF:", 1)[1]
        return out

    try:
        send(f"source {script_file}\n".encode(), wait_s=0.3, stop_on=b"\n$ ")
        # Before @
        assert complete_line("morning-brew explain tcl-tk") == (
            "morning-brew explain tcl-tk@8 "
        )
        # Right after @ (no double prefix, not empty)
        assert complete_line("morning-brew explain tcl-tk@") == (
            "morning-brew explain tcl-tk@8 "
        )
        # Partial version text after @
        assert complete_line("morning-brew explain python@3.1") == (
            "morning-brew explain python@3.13 "
        )
        # Already has a versioned package -> must not suggest a second package
        assert complete_line("morning-brew explain python@3.13 ") == (
            "morning-brew explain python@3.13 "
        )
        # --trust=<TAB> (empty after '=') and --trust=buf<TAB>
        assert complete_line("morning-brew setup --trust=") == (
            "morning-brew setup --trust=bufbuild/buf "
        )
        assert complete_line("morning-brew setup --trust=buf") == (
            "morning-brew setup --trust=bufbuild/buf "
        )
        assert complete_line("morning-brew setup --untrust=") == (
            "morning-brew setup --untrust=charmbracelet/tap "
        )
        assert complete_line("morning-brew setup --untrust=charm") == (
            "morning-brew setup --untrust=charmbracelet/tap "
        )
    finally:
        try:
            os.write(fd, b"exit\n")
        except OSError:
            pass
        os.close(fd)
        os.waitpid(pid, 0)


# --- CLI fast path (never calls build_deps / brew / fnox) ---------------------


def test_cli_completion_and_dynamic_complete_never_call_deps_factory(
    tmp_path, monkeypatch, capsys
):
    def forbidden_deps():
        raise AssertionError("deps_factory must never be called for completion")

    assert main(["completion", "bash"], deps_factory=forbidden_deps) == 0
    assert "_morning_brew" in capsys.readouterr().out

    _write_audit(tmp_path, [_decision("redis"), _decision("jq")])
    monkeypatch.setattr(cli, "_completion_state_dir", lambda: tmp_path)
    assert main(["_complete", "packages", "r"], deps_factory=forbidden_deps) == 0
    assert capsys.readouterr().out.splitlines() == ["redis"]


def test_cli_help_hides_internal_complete_subcommand(capsys):
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "completion" in out
    assert "_complete" not in out


# --- Homebrew formula packaging -----------------------------------------------


def test_homebrew_formula_installs_completions():
    import importlib.util

    script_path = ROOT / "packaging" / "homebrew" / "render_formula.py"
    spec = importlib.util.spec_from_file_location("render_formula", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rendered = mod.render_formula(
        version="0.1.0",
        sdist_url="https://example.invalid/morning_brew-0.1.0.tar.gz",
        sdist_sha256="0" * 64,
        resources=[],
    )
    assert (
        'generate_completions_from_executable(bin/"morning-brew", "completion")'
        in rendered
    )
    formula_text = (ROOT / "packaging" / "homebrew" / "morning-brew.rb").read_text(
        encoding="utf-8"
    )
    assert (
        'generate_completions_from_executable(bin/"morning-brew", "completion")'
        in formula_text
    )
    assert os.linesep in formula_text
