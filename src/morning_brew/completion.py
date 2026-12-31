"""Fast, dependency-free shell completion scripts and dynamic candidate lookup.

Dynamic completion reads only local state files (``audit.jsonl``,
``trusted_taps.json``) and Homebrew's on-disk ``Library/Taps`` directory. It
never invokes ``brew``, never fetches secrets or API keys, and prints nothing
on error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from morning_brew.setup import read_trusted_taps, valid_tap_name

SUPPORTED_SHELLS: tuple[str, ...] = ("bash", "zsh", "fish")
COMPLETE_KINDS: tuple[str, ...] = ("packages", "taps-trust", "taps-untrust")

_CORE_TAP = "homebrew/core"
_DECISION_STAGES = frozenset({"decide", "dry_run"})
_PKG_RE = re.compile(r"[A-Za-z0-9@._+/-]+")
_NO_VALUE_ACTIONS = (
    argparse._StoreTrueAction,
    argparse._StoreFalseAction,
    argparse._StoreConstAction,
    argparse._CountAction,
    argparse._HelpAction,
    argparse._VersionAction,
)


@dataclass(frozen=True)
class CommandSpec:
    name: str
    help: str
    flags: tuple[str, ...]
    flag_help: tuple[tuple[str, str], ...]
    value_flags: tuple[str, ...]


@dataclass(frozen=True)
class CliSpec:
    prog: str
    top_flags: tuple[str, ...]
    commands: tuple[CommandSpec, ...]


def default_state_dir() -> Path:
    return Path.home() / ".local" / "state" / "morning-brew"


def _valid_pkg(name: str) -> bool:
    return (
        bool(_PKG_RE.fullmatch(name)) and not name.startswith("-") and ".." not in name
    )


def _extract_flags(
    parser: argparse.ArgumentParser,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...], tuple[str, ...]]:
    flags: list[str] = []
    flag_help: list[tuple[str, str]] = []
    value_flags: list[str] = []
    for action in parser._actions:
        if not action.option_strings or action.help == argparse.SUPPRESS:
            continue
        takes_value = action.nargs != 0 and not isinstance(action, _NO_VALUE_ACTIONS)
        help_text = (action.help or "").strip()
        for opt in action.option_strings:
            flags.append(opt)
            flag_help.append((opt, help_text))
            if takes_value:
                value_flags.append(opt)
    return tuple(flags), tuple(flag_help), tuple(value_flags)


def extract_cli_spec(parser: argparse.ArgumentParser) -> CliSpec:
    """Introspect visible subcommands and flags from an argparse parser."""
    top_flags, _, _ = _extract_flags(parser)
    sub_actions = [
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    ]
    commands: list[CommandSpec] = []
    for sub in sub_actions:
        help_by_name = {ca.dest: ca.help for ca in sub._choices_actions}
        for name, subparser in sub.choices.items():
            if name.startswith("_"):
                continue
            help_text = help_by_name.get(name, "")
            if help_text == argparse.SUPPRESS:
                continue
            flags, flag_help, value_flags = _extract_flags(subparser)
            commands.append(
                CommandSpec(
                    name=name,
                    help=(help_text or "").strip(),
                    flags=flags,
                    flag_help=flag_help,
                    value_flags=value_flags,
                )
            )
    commands.sort(key=lambda c: c.name)
    return CliSpec(prog=parser.prog, top_flags=top_flags, commands=tuple(commands))


def _default_taps_dirs() -> tuple[Path, ...]:
    candidates: list[Path] = []
    env_repo = os.environ.get("HOMEBREW_REPOSITORY", "").strip()
    if env_repo:
        candidates.append(Path(env_repo) / "Library" / "Taps")
    candidates.append(Path("/opt/homebrew/Library/Taps"))
    candidates.append(Path("/usr/local/Library/Taps"))
    deduped: list[Path] = []
    for path in candidates:
        if path not in deduped:
            deduped.append(path)
    return tuple(deduped)


def _scan_audit_jsonl(audit_path: Path) -> tuple[set[str], set[str]]:
    """Return ``(decided_packages, tap_names_from_packages)`` from ``audit.jsonl``."""
    packages: set[str] = set()
    taps: set[str] = set()
    try:
        with audit_path.open("rb") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(obj, dict):
                    continue
                pkg = obj.get("package")
                if not isinstance(pkg, str) or not _valid_pkg(pkg):
                    continue
                if (
                    obj.get("stage") in _DECISION_STAGES
                    and obj.get("verdict") is not None
                ):
                    packages.add(pkg)
                parts = pkg.split("/")
                if len(parts) == 3:
                    tap = f"{parts[0]}/{parts[1]}".lower()
                    if tap != _CORE_TAP and valid_tap_name(tap):
                        taps.add(tap)
    except OSError:
        return set(), set()
    return packages, taps


def complete_packages(prefix: str = "", *, state_dir: Path | None = None) -> list[str]:
    """Return sorted unique decided package names matching ``prefix``."""
    root = state_dir if state_dir is not None else default_state_dir()
    packages, _ = _scan_audit_jsonl(root / "audit.jsonl")
    return sorted((p for p in packages if p.startswith(prefix)), key=str.lower)


def discover_installed_taps(
    taps_dirs: Sequence[Path] | None = None,
) -> set[str]:
    """Scan Homebrew's local ``Library/Taps`` directory without running ``brew``."""
    dirs = _default_taps_dirs() if taps_dirs is None else taps_dirs
    found: set[str] = set()
    for base in dirs:
        try:
            owners = list(base.iterdir())
        except OSError:
            continue
        for owner_dir in owners:
            owner = owner_dir.name
            if owner.startswith(".") or not owner_dir.is_dir():
                continue
            try:
                repos = list(owner_dir.iterdir())
            except OSError:
                continue
            for repo_dir in repos:
                repo = repo_dir.name
                if repo.startswith(".") or not repo_dir.is_dir():
                    continue
                short = repo.removeprefix("homebrew-")
                tap = f"{owner}/{short}".lower()
                if tap != _CORE_TAP and valid_tap_name(tap):
                    found.add(tap)
    return found


def complete_taps_trust(
    prefix: str = "",
    *,
    state_dir: Path | None = None,
    taps_dirs: Sequence[Path] | None = None,
) -> list[str]:
    """Return untrusted non-core taps for ``setup --trust`` matching ``prefix``."""
    root = state_dir if state_dir is not None else default_state_dir()
    trusted = read_trusted_taps(root)
    _, audit_taps = _scan_audit_jsonl(root / "audit.jsonl")
    discovered = discover_installed_taps(taps_dirs) | audit_taps
    needle = prefix.lower()
    candidates = (
        t
        for t in discovered - trusted
        if t != _CORE_TAP and valid_tap_name(t) and t.startswith(needle)
    )
    return sorted(candidates)


def complete_taps_untrust(
    prefix: str = "", *, state_dir: Path | None = None
) -> list[str]:
    """Return currently trusted taps for ``setup --untrust`` matching ``prefix``."""
    root = state_dir if state_dir is not None else default_state_dir()
    trusted = read_trusted_taps(root)
    needle = prefix.lower()
    candidates = (
        t
        for t in trusted
        if t != _CORE_TAP and valid_tap_name(t) and t.startswith(needle)
    )
    return sorted(candidates)


def complete_candidates(
    kind: str,
    prefix: str = "",
    *,
    state_dir: Path | None = None,
    taps_dirs: Sequence[Path] | None = None,
) -> list[str]:
    """Dispatch dynamic completion; never raises and returns ``[]`` on failure."""
    try:
        if kind == "packages":
            return complete_packages(prefix, state_dir=state_dir)
        if kind == "taps-trust":
            return complete_taps_trust(prefix, state_dir=state_dir, taps_dirs=taps_dirs)
        if kind == "taps-untrust":
            return complete_taps_untrust(prefix, state_dir=state_dir)
    except Exception:
        return []
    return []


def _render_bash(spec: CliSpec) -> str:
    cmd_words = " ".join(c.name for c in spec.commands)
    top_flags = " ".join(spec.top_flags)
    shells_words = " ".join(SUPPORTED_SHELLS)

    flag_cases: list[str] = []
    for cmd in spec.commands:
        flags_str = " ".join(cmd.flags)
        flag_cases.append(
            f"        {cmd.name})\n"
            f'            COMPREPLY=( $(compgen -W "{flags_str}" -- "$cur") )\n'
            f"            return 0\n"
            f"            ;;"
        )
    flag_case_block = "\n".join(flag_cases)

    return f"""# Bash completion for {spec.prog}
# Generated by `{spec.prog} completion bash`.

_morning_brew_dynamic() {{
    local bin="$1" kind="$2" prefix="$3" strip_prefix="$4" add_prefix="$5"
    local line out
    out=$("$bin" _complete "$kind" "$prefix" 2>/dev/null) || return 0
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        if [[ -n "$strip_prefix" ]]; then
            line="${{line#"$strip_prefix"}}"
        fi
        [[ -n "$line" ]] && COMPREPLY+=("${{add_prefix}}${{line}}")
    done <<< "$out"
}}

_morning_brew() {{
    local cur="" prev="" pprev="" bin="" subcmd="" subcmd_idx=0 i word
    local -a prior=()
    COMPREPLY=()

    if [[ -n "${{COMP_LINE-}}" ]]; then
        local prefix_line="${{COMP_LINE:0:COMP_POINT}}"
        local -a words=()
        read -ra words <<< "$prefix_line"
        local nwords=${{#words[@]}}
        case "$prefix_line" in
            ""|*[[:space:]])
                cur=""
                (( nwords > 0 )) && prior=( "${{words[@]}}" )
                ;;
            *)
                if (( nwords > 0 )); then
                    cur="${{words[nwords-1]}}"
                    if (( nwords > 1 )); then
                        prior=( "${{words[@]:0:nwords-1}}" )
                    fi
                fi
                ;;
        esac
    else
        cur="${{COMP_WORDS[COMP_CWORD]}}"
        for (( i = 0; i < COMP_CWORD; i++ )); do
            prior+=( "${{COMP_WORDS[i]}}" )
        done
    fi

    local nprior=${{#prior[@]}}
    (( nprior >= 1 )) && prev="${{prior[nprior-1]}}"
    (( nprior >= 2 )) && pprev="${{prior[nprior-2]}}"

    bin="${{COMP_WORDS[0]:-}}"
    if [[ -z "$bin" ]] && (( nprior >= 1 )); then
        bin="${{prior[0]}}"
    fi
    if ! command -v "$bin" >/dev/null 2>&1; then
        bin="{spec.prog}"
    fi

    for (( i = 1; i < nprior; i++ )); do
        word="${{prior[i]}}"
        if [[ "$word" != -* ]]; then
            subcmd="$word"
            subcmd_idx=$i
            break
        fi
    done

    if [[ -z "$subcmd" ]]; then
        if [[ "$cur" == -* ]]; then
            COMPREPLY=( $(compgen -W "{top_flags}" -- "$cur") )
        else
            COMPREPLY=( $(compgen -W "{cmd_words}" -- "$cur") )
        fi
        return 0
    fi

    if [[ "$subcmd" == "setup" ]]; then
        if [[ "$prev" == "--trust" ]] \
            || [[ "$prev" == "=" && "$pprev" == "--trust" ]]; then
            _morning_brew_dynamic "$bin" taps-trust "$cur" "" ""
            return 0
        fi
        if [[ "$prev" == "--untrust" ]] \
            || [[ "$prev" == "=" && "$pprev" == "--untrust" ]]; then
            _morning_brew_dynamic "$bin" taps-untrust "$cur" "" ""
            return 0
        fi
        if [[ "$cur" == --trust=* ]]; then
            local val="${{cur#--trust=}}"
            if [[ "$COMP_WORDBREAKS" == *=* ]]; then
                _morning_brew_dynamic "$bin" taps-trust "$val" "" ""
            else
                _morning_brew_dynamic "$bin" taps-trust "$val" "" "--trust="
            fi
            return 0
        fi
        if [[ "$cur" == --untrust=* ]]; then
            local val="${{cur#--untrust=}}"
            if [[ "$COMP_WORDBREAKS" == *=* ]]; then
                _morning_brew_dynamic "$bin" taps-untrust "$val" "" ""
            else
                _morning_brew_dynamic "$bin" taps-untrust "$val" "" "--untrust="
            fi
            return 0
        fi
    fi

    if [[ "$cur" == -* ]]; then
        case "$subcmd" in
{flag_case_block}
        esac
        return 0
    fi

    if [[ "$subcmd" == "explain" ]]; then
        local has_pkg=0 has_list=0
        for (( i = subcmd_idx + 1; i < nprior; i++ )); do
            word="${{prior[i]}}"
            if [[ "$word" == "--list" ]]; then
                has_list=1
            elif [[ "$word" != -* ]]; then
                has_pkg=1
            fi
        done
        if (( ! has_pkg && ! has_list )); then
            local strip_prefix=""
            if [[ "$COMP_WORDBREAKS" == *@* && "$cur" == *@* ]]; then
                strip_prefix="${{cur%@*}}"
            fi
            _morning_brew_dynamic "$bin" packages "$cur" "$strip_prefix" ""
        fi
        return 0
    fi

    if [[ "$subcmd" == "completion" ]]; then
        local has_shell=0
        for (( i = subcmd_idx + 1; i < nprior; i++ )); do
            if [[ "${{prior[i]}}" != -* ]]; then
                has_shell=1
                break
            fi
        done
        if (( ! has_shell )); then
            COMPREPLY=( $(compgen -W "{shells_words}" -- "$cur") )
        fi
        return 0
    fi

    return 0
}}

complete -F _morning_brew {spec.prog}
"""


def _zsh_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:")


def _render_zsh(spec: CliSpec) -> str:
    cmd_entries = "\n".join(
        f"        '{c.name}:{_zsh_escape(c.help)}'" for c in spec.commands
    )
    cases: list[str] = []
    for c in spec.commands:
        arg_lines: list[str] = []
        for opt, help_text in c.flag_help:
            desc = _zsh_escape(help_text)
            if c.name == "setup" and opt == "--trust":
                arg_lines.append(
                    f"            '*{opt}[{desc}]:tap:_morning_brew_taps_trust'"
                )
            elif c.name == "setup" and opt == "--untrust":
                arg_lines.append(
                    f"            '*{opt}[{desc}]:tap:_morning_brew_taps_untrust'"
                )
            else:
                arg_lines.append(f"            '{opt}[{desc}]'")
        if c.name == "explain":
            arg_lines.append("            '1:package:_morning_brew_packages'")
        elif c.name == "completion":
            shells = " ".join(SUPPORTED_SHELLS)
            arg_lines.append(f"            '1:shell:({shells})'")
        joined = " \\\n".join(arg_lines)
        cases.append(
            f"        {c.name})\n            _arguments -s \\\n{joined}\n            ;;"
        )
    case_block = "\n".join(cases)

    return f"""#compdef {spec.prog}
# Zsh completion for {spec.prog}
# Generated by `{spec.prog} completion zsh`.

_morning_brew_packages() {{
    local -a pkgs
    pkgs=(${{(f)"$({spec.prog} _complete packages "$PREFIX" 2>/dev/null)"}})
    _describe 'package' pkgs
}}

_morning_brew_taps_trust() {{
    local -a taps
    taps=(${{(f)"$({spec.prog} _complete taps-trust "$PREFIX" 2>/dev/null)"}})
    _describe 'tap' taps
}}

_morning_brew_taps_untrust() {{
    local -a taps
    taps=(${{(f)"$({spec.prog} _complete taps-untrust "$PREFIX" 2>/dev/null)"}})
    _describe 'tap' taps
}}

_morning_brew() {{
    local -a commands
    commands=(
{cmd_entries}
    )

    _arguments -C \
        '(-h --help)'{{-h,--help}}'[show help message]' \
        '1:command:->cmd' \
        '*::arg:->args'

    case "$state" in
        cmd)
            _describe -t commands '{spec.prog} command' commands
            ;;
        args)
            case "$words[1]" in
{case_block}
            esac
            ;;
    esac
}}

_morning_brew "$@"
"""


def _fish_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


def _render_fish(spec: CliSpec) -> str:
    lines = [
        f"# Fish completion for {spec.prog}",
        f"# Generated by `{spec.prog} completion fish`.",
        f"complete -c {spec.prog} -f",
    ]
    for c in spec.commands:
        desc = _fish_escape(c.help)
        lines.append(
            f"complete -c {spec.prog} -n '__fish_use_subcommand' "
            f"-a '{c.name}' -d '{desc}'"
        )
    for c in spec.commands:
        for opt, help_text in c.flag_help:
            desc = _fish_escape(help_text)
            if opt.startswith("--"):
                flag_arg = f"-l '{opt[2:]}'"
            elif opt.startswith("-") and len(opt) == 2:
                flag_arg = f"-s '{opt[1]}'"
            else:
                continue
            extra = ""
            if c.name == "setup" and opt == "--trust":
                extra = f" -r -a '({spec.prog} _complete taps-trust 2>/dev/null)'"
            elif c.name == "setup" and opt == "--untrust":
                extra = f" -r -a '({spec.prog} _complete taps-untrust 2>/dev/null)'"
            lines.append(
                f"complete -c {spec.prog} -n '__fish_seen_subcommand_from {c.name}' "
                f"{flag_arg}{extra} -d '{desc}'"
            )
        if c.name == "explain":
            lines.append(
                f"complete -c {spec.prog} -n '__fish_seen_subcommand_from explain' "
                f"-a '({spec.prog} _complete packages 2>/dev/null)'"
            )
        elif c.name == "completion":
            shells = " ".join(SUPPORTED_SHELLS)
            lines.append(
                f"complete -c {spec.prog} -n '__fish_seen_subcommand_from completion' "
                f"-a '{shells}'"
            )
    return "\n".join(lines) + "\n"


def render_completion(shell: str, parser: argparse.ArgumentParser) -> str:
    """Render a completion script for ``shell`` derived from ``parser``."""
    spec = extract_cli_spec(parser)
    if shell == "bash":
        return _render_bash(spec)
    if shell == "zsh":
        return _render_zsh(spec)
    if shell == "fish":
        return _render_fish(spec)
    raise ValueError(f"unsupported shell: {shell!r}")
