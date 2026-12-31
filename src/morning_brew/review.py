"""Interactive review of decided holds (FR-060, FR-080).

The human is the decider here: approving a hold upgrades its whole component
in one explicit ``brew upgrade -- ...`` call; skipping records the version so
it is never auto-upgraded (R14); deferring does nothing. The tool never pins.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from morning_brew.details import describe_component
from morning_brew.domain import (
    EXIT_OK,
    EXIT_TEMPFAIL,
    AuditEvent,
    BrewBusyError,
    BrewParseError,
    Decision,
    Hold,
    HoldKind,
    InvalidPackageName,
    Kind,
    LockHeld,
    Snapshot,
    Verdict,
)
from morning_brew.ports import (
    AuditPort,
    BrewPort,
    ComponentsFn,
    HoldStorePort,
    LiveProcessPort,
    LockPort,
)
from morning_brew.sanitize import tail_redacted
from morning_brew.textsafe import Span, strip_control

_MAX_REASONING = 500
_MAX_ATTEMPTS = 3
_PROMPT = "  [a]pprove / [s]kip this version / [d]efer / [o] details? "
_CONFIRM = "Type 'y' to upgrade the whole component, or 'o' for details: "
_DETAILS = ("o", "\x0f")  # Ctrl+O arrives as a character at a line prompt


@dataclass(frozen=True)
class ReviewResult:
    approved: tuple[str, ...]
    skipped: tuple[str, ...]
    deferred: tuple[str, ...]


class _Stop(Exception):
    """The input ended; stop the review cleanly."""


def review(
    holds: HoldStorePort,
    brew: BrewPort,
    components: ComponentsFn,
    live: LiveProcessPort,
    audit: AuditPort,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    now: datetime,
    run_id: str,
    self_deps: frozenset[str] = frozenset(),
    rules: Callable[[Snapshot], Sequence[Decision]] | None = None,
    paint: Callable[[Sequence[Span]], None] | None = None,
) -> ReviewResult:
    """``paint`` shows a line as role-tagged spans; without it ``say`` gets the
    plain text. ``rules`` re-evaluates the fresh snapshot (the orchestrator's
    rules and context) so every component member that is not ELIGIBLE is flagged.
    """
    approved: list[str] = []
    skipped: list[str] = []
    deferred: list[str] = []
    brew_version = ""
    looked_at: Snapshot | None = None  # for display only, never to act on

    def line(*spans: str | Span) -> None:
        row = [("", s) if isinstance(s, str) else s for s in spans]
        if paint is not None:
            paint(row)
        else:
            say("".join(text for _, text in row))

    def record(name: str, verdict: str, result: str | None = None) -> None:
        audit.record(
            AuditEvent(
                run_id=run_id,
                ts=now,
                brew_version=brew_version,
                stage="review",
                package=name,
                rule_id=None,
                verdict=verdict,
                action_result=result,
            )
        )

    def prompt(question: str) -> str:
        try:
            return ask(question).strip().lower()
        except EOFError:
            raise _Stop from None

    def show_details(name: str, snapshot: Snapshot) -> None:
        if all(c.full_name != name for c in snapshot.candidates):
            line(("ok", f"  {name}: no longer outdated."))
            return
        members = _component_of(name, snapshot, components)
        if members is None:
            line(f"  {name}: not an upgradable formula.")
            return
        for row in describe_component(name, members, snapshot):
            line(*row)

    def look(name: str) -> None:
        nonlocal looked_at
        if looked_at is None:
            line(("label", "  Reading dependencies from brew..."))
            try:
                looked_at = brew.snapshot()
            except BrewParseError as exc:
                line(
                    ("error", f"  Details unavailable: {tail_redacted(str(exc), 300)}")
                )
                return
        show_details(name, looked_at)

    def approve(h: Hold) -> bool:
        nonlocal brew_version, looked_at
        looked_at = None  # an upgrade is about to make it stale
        snapshot = brew.snapshot()
        brew_version = snapshot.brew_version
        outdated = {c.full_name for c in snapshot.candidates}
        if h.name not in outdated:
            holds.release(h.name)
            line(f"{h.name}: no longer outdated; hold released.")
            record(h.name, "approved", "no longer outdated")
            return False
        members = _component_of(h.name, snapshot, components)
        if members is None:
            line(f"{h.name}: not an upgradable formula; left for you.")
            record(h.name, "deferred", "not a formula")
            deferred.append(h.name)
            return False
        by_name = {c.full_name: c for c in snapshot.candidates}
        pinned = sorted(m for m in members if by_name.get(m) and by_name[m].pinned)
        if pinned:  # [I7] the owner's pin wins; the tool never upgrades it
            line(
                f"{h.name}: refused, the component has pinned members: "
                + ", ".join(pinned)
            )
            record(h.name, "deferred", "pinned member")
            deferred.append(h.name)
            return False
        if self_deps.intersection(members):
            line(
                f"{h.name}: the component contains a self-dependency of this "
                "tool; upgrade it yourself:"
            )
            line("  brew upgrade -- " + " ".join(members))
            record(h.name, "deferred", "self-dependency; manual command shown")
            deferred.append(h.name)
            return False
        if len(members) > 1:
            # [I7, FR-080] approving one hold upgrades every member: always
            # show them, flag any the rules or the ledger would not upgrade,
            # and require an explicit 'y' even when nothing is flagged.
            line("Component: " + " ".join(strip_control(m) for m in members))
            flagged = _flag_members(h.name, members, holds)
            flagged += _flag_by_rules(h.name, members, snapshot, rules)
            if flagged:
                line(("warn", "Not cleared for an automatic upgrade:"))
                for why in flagged:
                    line(f"  {why}")
            answer = prompt(_CONFIRM)
            while answer in _DETAILS:
                show_details(h.name, snapshot)
                answer = prompt(_CONFIRM)
            if answer != "y":
                line(("warn", "Not confirmed; nothing upgraded."))
                record(h.name, "deferred", "component members not confirmed")
                deferred.append(h.name)
                return False
        closure = brew.dry_run_closure(members)
        if closure != frozenset(members):  # [I7] brew would touch more or less
            extra = ", ".join(sorted(closure - set(members)))
            missing = ", ".join(sorted(set(members) - closure))
            line(
                f"{h.name}: brew's upgrade plan differs from the component "
                f"(extra [{extra}] missing [{missing}]); nothing upgraded."
            )
            record(h.name, "deferred", "closure mismatch")
            deferred.append(h.name)
            return False
        live_members = sorted(set(members) & live.live_set(snapshot))
        if live_members:
            line(("warn", f"Running processes use: {', '.join(live_members)}."))
            if prompt("Type 'yes' to upgrade anyway: ") != "yes":
                line(("warn", "Not confirmed; nothing upgraded."))
                record(h.name, "deferred", "live process not confirmed")
                deferred.append(h.name)
                return False
        line(("title", f"Upgrading {' '.join(members)}"))
        try:
            result = brew.upgrade(members)
        except BrewBusyError:
            line(("warn", "brew busy, try later"))
            record(h.name, "deferred", "brew busy")
            deferred.append(h.name)
            return False
        except InvalidPackageName:
            line(f"{h.name}: refused, invalid package name in component.")
            record(h.name, "deferred", "invalid package name")
            deferred.append(h.name)
            return False
        if not result.ok:
            line(("error", f"{h.name}: upgrade failed; hold kept."))
            line(strip_control(tail_redacted(result.stderr_tail, 500)))
            record(h.name, "approved", "upgrade failed")
            return False
        for member in members:
            if holds.get(member) is not None:
                holds.release(member)
        line(("ok", f"Upgraded: {' '.join(members)}"))
        record(h.name, "approved", "upgraded")
        approved.append(h.name)
        return True

    pending = [
        h
        for h in holds.list_all()
        if h.kind is HoldKind.DECIDED and h.skipped_for_version != h.held_at_version
    ]
    try:
        for number, listed in enumerate(pending, 1):
            # [I7] re-read: an earlier approval may have released this hold,
            # or a skip changed it, since the list was taken
            h = holds.get(listed.name)
            if (
                h is None
                or h.kind is not HoldKind.DECIDED
                or h.skipped_for_version == h.held_at_version
            ):
                continue
            _show(h, now, line, f"[{number}/{len(pending)}] ")
            for _ in range(_MAX_ATTEMPTS):
                answer = prompt(_PROMPT)
                while answer in _DETAILS:  # looking is free: no attempt used
                    look(h.name)
                    answer = prompt(_PROMPT)
                if answer == "a":
                    approve(h)
                    break
                if answer == "s":
                    holds.mark_skipped(h.name, h.held_at_version)
                    record(h.name, "skipped", h.held_at_version)
                    skipped.append(h.name)
                    break
                if answer == "d":
                    record(h.name, "deferred")
                    deferred.append(h.name)
                    break
                line(("warn", "  Please answer a, s, d or o."))
            else:
                line(f"{h.name}: no valid answer; deferred.")
                record(h.name, "deferred", "no valid answer")
                deferred.append(h.name)
    except _Stop:
        line("Input ended; review stopped.")
    return ReviewResult(tuple(approved), tuple(skipped), tuple(deferred))


def locked_review(
    lock: LockPort, run: Callable[[], object], say: Callable[[str], None]
) -> int:
    """[I7] Hold the run lock for the whole review, so a scheduled run and the
    owner never upgrade or rewrite holds at the same time."""
    try:
        with lock.acquire():
            run()
    except LockHeld:
        say("a run is in progress; try again when it finishes")
        return EXIT_TEMPFAIL
    return EXIT_OK


def _flag_members(
    name: str, members: tuple[str, ...], holds: HoldStorePort
) -> list[str]:
    """Other members with a hold row, each with why it is held."""
    lines: list[str] = []
    for member in members:
        if member == name:
            continue
        other = holds.get(member)
        if other is None:
            continue
        if other.skipped_for_version is not None and (
            other.skipped_for_version == other.held_at_version
        ):
            why = f"skipped by you for {other.held_at_version}"
        else:
            why = f"held ({other.kind.value}): {other.reason}"
        lines.append(strip_control(f"{member}: {why}"))
    return lines


def _flag_by_rules(
    name: str,
    members: tuple[str, ...],
    snapshot: Snapshot,
    rules: Callable[[Snapshot], Sequence[Decision]] | None,
) -> list[str]:
    if rules is None:
        return []
    lines: list[str] = []
    for d in rules(snapshot):
        if d.full_name == name or d.full_name not in members:
            continue
        if d.verdict is Verdict.ELIGIBLE:
            continue
        lines.append(
            strip_control(f"{d.full_name}: {d.verdict} ({d.rule_id}): {d.reason}")
        )
    return lines


def _component_of(
    name: str, snapshot: Snapshot, components: ComponentsFn
) -> tuple[str, ...] | None:
    if any(c.full_name == name and c.kind is Kind.CASK for c in snapshot.candidates):
        return None
    decisions = [
        Decision(c.full_name, Verdict.ELIGIBLE, "review", "approved by owner")
        for c in snapshot.candidates
    ]
    for plan in components(snapshot, decisions):
        if name in plan.members:
            return tuple(sorted(plan.members))
    return None


def _show(h: Hold, now: datetime, line: Callable[..., None], count: str) -> None:
    age = max((now - h.first_held).days, 0)

    def row(label: str, *spans: str | Span) -> None:
        line(("label", f"  {label:<9}"), *spans)

    line("")
    line(
        ("title", count),
        ("name", strip_control(h.name)),
        " held at ",
        ("version", strip_control(h.held_at_version)),
    )
    row("reason:", ("warn", strip_control(h.reason)))
    row("age:", f"{age} days")
    if h.blocked_by and h.blocked_by != h.name:
        row("blocked:", f"by {strip_control(h.blocked_by)}")
    if h.model_reasoning:
        text = strip_control(h.model_reasoning)[:_MAX_REASONING]
        row("model:", ("label", "(derived from untrusted text) "), text)
    line("")
