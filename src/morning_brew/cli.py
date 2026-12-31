"""Command-line entry point. The only module allowed to print."""

import argparse
import json
import logging
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from morning_brew.completion import (
    COMPLETE_KINDS,
    SUPPORTED_SHELLS,
    complete_candidates,
    default_state_dir,
    render_completion,
)
from morning_brew.config import Config
from morning_brew.domain import (
    EXIT_ERROR,
    EXIT_OK,
    AuditEvent,
    BrewBusyError,
    BrewParseError,
    BrewUpdateError,
    ConfigError,
    GateNotPassed,
    InstallError,
    InvalidPackageName,
    StateUnwritable,
    UnlabeledCases,
)
from morning_brew.icon import show_icon
from morning_brew.orchestrator import run_once
from morning_brew.ports import Ports
from morning_brew.schedule import dead_man
from morning_brew.setup import list_taps_command, mutate_taps_command
from morning_brew.shadow import ShadowReport
from morning_brew.summary import render_summary
from morning_brew.textsafe import strip_control

EXIT_USAGE = 2
_DECISION_STAGES = frozenset({"decide", "dry_run"})
_NAME = re.compile(r"[A-Za-z0-9@._+/-]+")
_CLAUDE_ALARMS = frozenset({"auth", "secret"})
# [C16] Expected failures end in one clean line and exit 1, never a traceback.
_CLEAN_ERRORS = (
    BrewParseError,
    BrewBusyError,
    BrewUpdateError,
    InvalidPackageName,
    ConfigError,
    StateUnwritable,
    InstallError,
    OSError,
)
UNLABELED_MESSAGE = "label the 10 real caveats in golden-real-caveats.md first"
GATE_LOCKED_ANOMALY = "live locked: gate not passed"  # [R56]
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
_logging_configured = False
GATE_HINT = (
    'set chain_mode = "shadow", run `morning-brew eval` until it passes, '
    "then switch back to live"
)


@dataclass
class CliDeps:
    ports: Ports
    config: Config
    review: Callable[[], int]
    install: Callable[[], int]
    uninstall: Callable[[], int]
    eval: Callable[[], int]
    print_plist: Callable[[], bytes] | None = None
    # [C12] The run's Claude client error kind ("auth" / "secret" / None).
    triage_error: Callable[[], str | None] | None = None
    shadow: Callable[[], ShadowReport] | None = None
    # [R56] live mode was asked for but the gate has not passed: the chain was
    # built in shadow mode and ``run`` reports an urgent anomaly.
    gate_locked: bool = False
    setup: Callable[[], int] | None = None
    config_trusted_taps: frozenset[str] = frozenset()
    list_taps: Callable[[], int] | None = None


def _emit(text: str) -> None:
    print(strip_control(text))


def _show_terminal_icon() -> None:
    show_icon()


def _err(text: str) -> None:
    print(strip_control(text), file=sys.stderr)


def _valid_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name)) and not name.startswith("-") and ".." not in name


def _completion_state_dir() -> Path:
    return default_state_dir()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="morning-brew")
    sub = p.add_subparsers(
        dest="command",
        required=True,
        metavar="{run,status,explain,review,install,uninstall,eval,setup,completion}",
    )
    run = sub.add_parser("run", help="run one triage-and-upgrade pass")
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser("status", help="show the last run summary")
    ex = sub.add_parser("explain", help="show why a package was decided as it was")
    ex.add_argument("package", nargs="?", default=None)
    ex.add_argument("--json", action="store_true")
    ex.add_argument(
        "--list",
        action="store_true",
        dest="list_packages",
        help="list packages in the audit log with their latest decision",
    )
    ex.add_argument(
        "--latest",
        action="store_true",
        help="limit --list or interactive picker to the most recent run",
    )
    sub.add_parser("review", help="review held packages")
    ins = sub.add_parser("install", help="install the launchd agent")
    ins.add_argument("--dry-run", action="store_true")
    sub.add_parser("uninstall", help="remove the launchd agent")
    sub.add_parser("eval", help="run the golden-set evaluation")
    setp = sub.add_parser("setup", help="confirm trusted taps and seed caveat hashes")
    setp.add_argument(
        "--list",
        action="store_true",
        help="list installed and trusted non-core taps",
    )
    setp.add_argument(
        "--trust",
        action="append",
        default=[],
        metavar="TAP",
        help="add a tap (owner/repo) to trusted_taps.json (repeatable)",
    )
    setp.add_argument(
        "--untrust",
        action="append",
        default=[],
        metavar="TAP",
        help="remove a tap (owner/repo) from trusted_taps.json (repeatable)",
    )
    comp = sub.add_parser("completion", help="print a shell completion script")
    comp.add_argument("shell", choices=SUPPORTED_SHELLS)
    dyn = sub.add_parser("_complete")
    dyn.add_argument("kind", choices=COMPLETE_KINDS)
    dyn.add_argument("prefix", nargs="?", default="")
    return p


def _alarms(deps: CliDeps) -> Callable[[], tuple[str, ...]]:
    """[M6] Read by the orchestrator after triage: one summary, one notify."""

    def alarms() -> tuple[str, ...]:
        out: list[str] = []
        if deps.gate_locked:
            out.append(GATE_LOCKED_ANOMALY)
        kind = deps.triage_error() if deps.triage_error is not None else None
        if kind in _CLAUDE_ALARMS:
            # [C12] A stale or missing key would otherwise hold GREY forever.
            out.append(f"claude {kind} failure: check the API key (fnox)")
        return tuple(out)

    return alarms


def _cmd_run(deps: CliDeps, dry_run: bool) -> int:
    result = run_once(deps.ports, deps.config, dry_run=dry_run, alarms=_alarms(deps))
    if result.summary is not None:
        _emit(render_summary(result.summary))
    return result.exit_code


def _shadow_line(deps: CliDeps) -> None:
    if deps.config.chain_mode != "shadow" or deps.shadow is None:
        return
    _emit(f"shadow runs: {deps.shadow().runs}/{deps.config.shadow_runs}")


def _cmd_status(deps: CliDeps) -> int:
    # [I2] The dead-man is recomputed now, from the stamp: the last summary
    # cannot know how long ago it was written.
    ports = deps.ports
    stale = dead_man(ports.clock(), ports.stamp.read(), deps.config.dead_man_hours)
    summary = ports.status.read()
    if summary is None:
        _emit("no runs recorded")
        if stale:
            _emit("DEAD-MAN: no successful run within the allowed window")
    else:
        _emit(render_summary(replace(summary, dead_man=stale)))
    _shadow_line(deps)
    return EXIT_ERROR if stale else EXIT_OK


def _latest_run_events(events: Sequence[AuditEvent]) -> list[AuditEvent]:
    """Decision events of the newest run; ties on ts go to the later-appended."""
    decided = [
        (e.ts, i, e)
        for i, e in enumerate(events)
        if e.stage in _DECISION_STAGES and e.verdict is not None
    ]
    if not decided:
        return []
    latest = max(decided, key=lambda t: (t[0], t[1]))[2]
    return [e for _, _, e in decided if e.run_id == latest.run_id]


def _decided_package_summaries(
    events: Sequence[AuditEvent], *, latest_only: bool = False
) -> list[tuple[str, AuditEvent]]:
    """Return ``(package, latest_decision_event)`` sorted by package name."""
    decided = [
        (i, e)
        for i, e in enumerate(events)
        if e.stage in _DECISION_STAGES and e.verdict is not None and e.package
    ]
    if not decided:
        return []
    if latest_only:
        latest_run = max(decided, key=lambda pair: (pair[1].ts, pair[0]))[1].run_id
        decided = [(i, e) for i, e in decided if e.run_id == latest_run]
    by_pkg: dict[str, tuple[int, AuditEvent]] = {}
    for i, e in decided:
        pkg = e.package
        assert pkg is not None
        prev = by_pkg.get(pkg)
        if prev is None or (e.ts, i) >= (prev[1].ts, prev[0]):
            by_pkg[pkg] = (i, e)
    return sorted(
        ((pkg, ev) for pkg, (_, ev) in by_pkg.items()),
        key=lambda item: item[0].lower(),
    )


def _explain_preview_prog() -> str:
    candidate = Path(sys.executable).parent / "morning-brew"
    if candidate.is_file():
        return str(candidate)
    return sys.argv[0] if sys.argv else "morning-brew"


def _pick_package_with_fzf(
    summaries: Sequence[tuple[str, AuditEvent]],
) -> str | None:
    """Interactive fuzzy picker over audited packages; returns None if unavailable."""
    fzf = shutil.which("fzf")
    if not fzf or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    lines = [
        "\t".join(
            [
                strip_control(pkg),
                strip_control(ev.verdict or "-"),
                strip_control(ev.rule_id or "-"),
                ev.ts.date().isoformat(),
            ]
        )
        for pkg, ev in summaries
    ]
    preview = f"{shlex.quote(_explain_preview_prog())} explain {{1}}"
    proc = subprocess.run(
        [
            fzf,
            "--delimiter=\t",
            "--with-nth=1..",
            "--header=Select a package to explain (Esc to cancel)",
            f"--preview={preview}",
            "--preview-window=right:60%:wrap",
        ],
        input="\n".join(lines) + "\n",
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return ""
    return proc.stdout.splitlines()[0].split("\t", 1)[0]


def _emit_package_list(
    summaries: Sequence[tuple[str, AuditEvent]], as_json: bool
) -> int:
    if as_json:
        _emit(
            json.dumps(
                [
                    {
                        "package": pkg,
                        "decision": ev.verdict,
                        "rule_id": ev.rule_id,
                        "run_id": ev.run_id,
                        "ts": ev.ts.isoformat(),
                    }
                    for pkg, ev in summaries
                ]
            )
        )
        return EXIT_OK
    if not summaries:
        _emit("no decisions recorded")
        return EXIT_OK
    pkg_w = max(len(pkg) for pkg, _ in summaries)
    verd_w = max(len(ev.verdict or "-") for _, ev in summaries)
    rule_w = max(len(ev.rule_id or "-") for _, ev in summaries)
    for pkg, ev in summaries:
        verdict = ev.verdict or "-"
        rule = ev.rule_id or "-"
        date = ev.ts.date().isoformat()
        _emit(f"{pkg:<{pkg_w}}  {verdict:<{verd_w}}  {rule:<{rule_w}}  {date}")
    return EXIT_OK


def _cmd_explain(
    deps: CliDeps,
    package: str | None,
    as_json: bool,
    *,
    list_packages: bool = False,
    latest_only: bool = False,
) -> int:
    if package is not None and list_packages:
        _err("morning-brew explain: cannot combine package name with --list")
        return EXIT_USAGE
    if package is None:
        summaries = _decided_package_summaries(
            deps.ports.audit.all_events(), latest_only=latest_only
        )
        if list_packages:
            return _emit_package_list(summaries, as_json)
        if not summaries:
            _emit("no decisions recorded")
            return EXIT_OK
        picked = _pick_package_with_fzf(summaries)
        if picked is None:
            return _emit_package_list(summaries, as_json)
        if picked == "":
            return EXIT_OK
        package = picked
    if not _valid_name(package):
        _err(f"invalid package name: {package}")
        return EXIT_USAGE
    events = deps.ports.audit.events_for(package)
    latest = _latest_run_events(events)
    if not latest:
        _err(f"no record for {package}")
        return EXIT_USAGE
    if as_json:
        final = latest[-1]  # events_for is append-ordered; the last one is final
        _emit(
            json.dumps(
                {
                    "package": package,
                    "decision": final.verdict,
                    "rule_id": final.rule_id,
                    "component": final.component,
                    "hold_kind": final.hold_kind,
                    "run_id": final.run_id,
                }
            )
        )
        return EXIT_OK
    _emit(f"Audit trail for {package}:")
    for e in sorted(events, key=lambda e: e.ts):
        parts = [e.ts.isoformat(), e.run_id, e.stage]
        parts += [p for p in (e.rule_id, e.verdict, e.action_result) if p]
        if e.component:
            parts.append(f"component={e.component}")
        _emit("  " + " ".join(parts))
        if e.reasoning:
            _emit(f"    reasoning: {e.reasoning}")
    return EXIT_OK


def _cmd_install(deps: CliDeps, dry_run: bool) -> int:
    if not dry_run:
        return deps.install()
    if deps.print_plist is None:
        _err("install --dry-run is unavailable: no plist renderer configured")
        return EXIT_ERROR
    _emit(deps.print_plist().decode("utf-8", errors="replace"))
    return EXIT_OK


def _configure_logging() -> None:
    """[M5] The entry point owns logging; library code only gets loggers."""
    global _logging_configured
    if _logging_configured:
        return
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    _logging_configured = True


def main(
    argv: Sequence[str] | None = None,
    *,
    deps_factory: Callable[[], CliDeps] | None = None,
) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if args.command == "completion":
        _emit(render_completion(args.shell, parser).rstrip("\n"))
        return EXIT_OK
    if args.command == "_complete":
        for item in complete_candidates(
            args.kind, args.prefix, state_dir=_completion_state_dir()
        ):
            _emit(item)
        return EXIT_OK
    _configure_logging()
    if deps_factory is None:
        from morning_brew.wiring import build_deps  # lazy: built in T24

        deps_factory = build_deps
    try:
        return _dispatch(args, deps_factory())
    except GateNotPassed as exc:
        _err(f"morning-brew: {_one_line(exc)}; {GATE_HINT}")
    except UnlabeledCases:
        _err(f"morning-brew eval: {UNLABELED_MESSAGE}")
    except _CLEAN_ERRORS as exc:
        _err(f"morning-brew {args.command}: {type(exc).__name__}: {_one_line(exc)}")
    return EXIT_ERROR


def _one_line(exc: BaseException) -> str:
    lines = str(exc).strip().splitlines()
    return lines[0] if lines else type(exc).__name__


def _dispatch(args: argparse.Namespace, deps: CliDeps) -> int:
    match args.command:
        case "run":
            return _cmd_run(deps, args.dry_run)
        case "status":
            _show_terminal_icon()
            return _cmd_status(deps)
        case "explain":
            return _cmd_explain(
                deps,
                args.package,
                args.json,
                list_packages=args.list_packages,
                latest_only=args.latest,
            )
        case "review":
            _show_terminal_icon()
            return deps.review()
        case "install":
            return _cmd_install(deps, args.dry_run)
        case "uninstall":
            return deps.uninstall()
        case "eval":
            return deps.eval()
        case "setup":
            return _cmd_setup(args, deps)
    _err(f"unknown command: {args.command}")  # pragma: no cover
    return EXIT_USAGE  # pragma: no cover


def _cmd_setup(args: argparse.Namespace, deps: CliDeps) -> int:
    if args.list and (args.trust or args.untrust):
        _err("morning-brew setup: cannot combine --list with --trust/--untrust")
        return EXIT_USAGE
    _show_terminal_icon()
    if args.list:
        if deps.list_taps is not None:
            return deps.list_taps()
        return list_taps_command(
            state_dir=deps.config.state_dir,
            config_trusted_taps=deps.config_trusted_taps,
            say=_emit,
        )
    if args.trust or args.untrust:
        return mutate_taps_command(
            state_dir=deps.config.state_dir,
            config_trusted_taps=deps.config_trusted_taps,
            to_trust=args.trust,
            to_untrust=args.untrust,
            say=_emit,
            err=_err,
        )
    if deps.setup is None:
        _err("setup is unavailable: not wired")
        return EXIT_ERROR
    return deps.setup()
