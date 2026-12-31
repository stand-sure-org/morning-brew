from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta

import pytest

from builders import NOW, make_candidate, make_snapshot
from fakes import FakeAudit, FakeBrew, FakeHolds, FakeLive
from morning_brew.components import plan_components
from morning_brew.domain import BrewParseError, Hold, HoldKind, UpgradeResult
from morning_brew.review import ReviewResult, review


@dataclass
class RecHolds(FakeHolds):
    skipped: list[tuple[str, str]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    def release(self, name: str) -> None:
        self.log.append(f"release:{name}")
        super().release(name)

    def mark_skipped(self, name: str, version: str) -> None:
        self.skipped.append((name, version))
        old = self.holds[name]
        self.holds[name] = Hold(
            name=old.name,
            kind=old.kind,
            held_at_version=old.held_at_version,
            reason=old.reason,
            first_held=old.first_held,
            skipped_for_version=version,
        )


def hold(name: str, version: str = "1.0.1", **kw: object) -> Hold:
    base = {
        "name": name,
        "kind": HoldKind.DECIDED,
        "held_at_version": version,
        "reason": "major bump",
        "first_held": NOW - timedelta(days=5),
    }
    base.update(kw)
    return Hold(**base)  # type: ignore[arg-type]


def script(answers: list[str]) -> Callable[[str], str]:
    it: Iterator[str] = iter(answers)

    def ask(prompt: str) -> str:
        try:
            return next(it)
        except StopIteration:
            raise EOFError from None

    return ask


def snap() -> object:
    return make_snapshot(
        make_candidate("awscli", runtime_deps=("aws-c-auth",)),
        make_candidate("aws-c-auth", runtime_deps=("aws-c-s3",)),
        make_candidate("aws-c-s3"),
        make_candidate("grype", current="0.122.0"),
        make_candidate("other"),
    )


class Env:
    def __init__(self, holds: list[Hold], live: frozenset[str] = frozenset()) -> None:
        self.calls: list[str] = []
        self.holds = RecHolds({h.name: h for h in holds})
        self.brew = FakeBrew(self.calls, [snap()])  # type: ignore[arg-type]
        self.live = FakeLive(live)
        self.audit = FakeAudit(self.calls)
        self.out: list[str] = []

    def run(
        self, answers: list[str], self_deps: frozenset[str] = frozenset()
    ) -> ReviewResult:
        return review(
            self.holds,
            self.brew,
            lambda s, d: plan_components(s, d),
            self.live,
            self.audit,
            ask=script(answers),
            say=self.out.append,
            now=NOW,
            run_id="r",
            self_deps=self_deps,
        )


def two() -> Env:
    return Env([hold("awscli"), hold("grype", "0.122.0")])


def test_approve_one_skip_one() -> None:
    env = two()
    r = env.run(["a", "y", "s"])
    assert env.brew.upgrades == [("aws-c-auth", "aws-c-s3", "awscli")]
    assert r.skipped == ("grype",)
    assert r.approved == ("awscli",)
    assert env.holds.get("grype").skipped_for_version == "0.122.0"  # type: ignore[union-attr]
    assert env.holds.get("awscli") is None


def test_live_process_member_needs_explicit_yes() -> None:
    env = Env([hold("awscli")], live=frozenset({"aws-c-s3"}))
    r = env.run(["a", "y", "no"])
    assert env.brew.upgrades == [] and env.holds.get("awscli") is not None
    assert r.approved == ()
    env = Env([hold("awscli")], live=frozenset({"aws-c-s3"}))
    env.run(["a", "y", "yes"])
    assert len(env.brew.upgrades) == 1


def test_reasoning_is_labeled_and_stripped() -> None:
    env = Env([hold("grype", model_reasoning="bad \x1b[31mred\x1b[0m " + "x" * 900)])
    env.run(["d"])
    labeled = [line for line in env.out if "(derived from untrusted text)" in line]
    assert labeled and not any("\x1b" in line for line in env.out)
    assert all(len(line) < 700 for line in labeled)
    assert "x" * 501 not in "".join(env.out)


def test_display_has_package_version_reason_age() -> None:
    env = Env([hold("grype", "0.122.0")])
    env.run(["d"])
    text = "\n".join(env.out)
    assert "grype" in text and "0.122.0" in text and "major bump" in text
    assert "5 days" in text


def test_review_never_pins() -> None:
    env = two()
    env.run(["a", "y", "s"])
    assert not any("pin" in c for c in env.calls)


def test_only_decided_holds_listed() -> None:
    env = Env(
        [
            hold("awscli"),
            hold("grype", kind=HoldKind.TRANSIENT),
        ]
    )
    prompts: list[str] = []

    def ask(p: str) -> str:
        prompts.append(p)
        return "d"

    r = review(
        env.holds, env.brew, plan_components, env.live, env.audit,
        ask=ask, say=env.out.append, now=NOW, run_id="r",
    )  # fmt: skip
    assert r.deferred == ("awscli",) and len(prompts) == 1
    assert not any("grype" in line for line in env.out)


def test_audit_records_review_actions() -> None:
    env = two()
    env.run(["a", "y", "s"])
    evs = [e for e in env.audit.events if e.stage == "review"]
    assert [(e.package, e.verdict, e.rule_id) for e in evs] == [
        ("awscli", "approved", None),
        ("grype", "skipped", None),
    ]
    env = Env([hold("grype")])
    env.run(["d"])
    assert env.audit.events[-1].verdict == "deferred"


def test_no_longer_outdated_releases_without_upgrade() -> None:
    env = Env([hold("gone")])
    r = env.run(["a"])
    assert env.brew.upgrades == [] and env.holds.get("gone") is None
    assert any("no longer outdated" in line for line in env.out)
    assert r.approved == ()


def test_busy_keeps_hold() -> None:
    env = Env([hold("awscli")])
    env.brew.busy_on = frozenset({"awscli"})
    r = env.run(["a", "y"])
    assert env.holds.get("awscli") is not None
    assert any("brew busy, try later" in line for line in env.out)
    assert r.approved == ()


def test_failed_upgrade_keeps_hold_and_shows_redacted_tail() -> None:
    env = Env([hold("awscli")])
    env.brew.upgrade_results = {"awscli": UpgradeResult(False, "boom \x1b[31m!")}
    env.run(["a", "y"])
    assert env.holds.get("awscli") is not None
    assert any("boom" in line for line in env.out)
    assert not any("\x1b" in line for line in env.out)


def test_self_dependency_shows_command_not_upgrade() -> None:
    env = Env([hold("awscli")])
    r = env.run(["a"], self_deps=frozenset({"aws-c-s3"}))
    assert env.brew.upgrades == [] and env.holds.get("awscli") is not None
    assert any("brew upgrade -- aws-c-auth aws-c-s3 awscli" in line for line in env.out)
    assert r.approved == ()


def test_unknown_answers_reprompt_then_defer() -> None:
    env = Env([hold("awscli")])
    r = env.run(["x", "?", "zz"])
    assert r.deferred == ("awscli",) and env.brew.upgrades == []


def test_eof_stops_cleanly() -> None:
    env = two()
    r = env.run(["s"])  # second prompt hits EOF
    assert r.skipped == ("awscli",) or r.skipped == ("grype",)
    assert len(r.skipped) == 1 and r.deferred == () and r.approved == ()


def test_skipped_holds_not_relisted() -> None:
    env = Env([hold("grype", "0.122.0", skipped_for_version="0.122.0")])
    r = env.run([])
    assert r == ReviewResult((), (), ())


@pytest.mark.parametrize("ans", ["A", " a "])
def test_answers_normalised(ans: str) -> None:
    env = Env([hold("grype")])
    assert env.run([ans]).approved == ("grype",)


# --- I7: approve checks the whole component; review holds the run lock ------


class Asker:
    def __init__(self, answers: list[str]) -> None:
        self._ask = script(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self._ask(prompt)


def run_env(env: Env, asker: Asker) -> ReviewResult:
    return review(
        env.holds, env.brew, plan_components, env.live, env.audit,
        ask=asker, say=env.out.append, now=NOW, run_id="r",
    )  # fmt: skip


def test_review_refuses_component_with_pinned_member() -> None:
    env = Env([hold("awscli")])
    env.brew.snapshots = [
        make_snapshot(
            make_candidate("awscli", runtime_deps=("aws-c-auth",)),
            make_candidate("aws-c-auth", runtime_deps=("aws-c-s3",)),
            make_candidate("aws-c-s3", pinned=True),
        )
    ]
    asker = Asker(["a"])
    r = run_env(env, asker)
    assert env.brew.upgrades == [] and r.deferred == ("awscli",)
    assert any("pinned" in line and "aws-c-s3" in line for line in env.out)
    assert len(asker.prompts) == 1  # refused outright, no confirmation asked


def test_review_flags_other_held_member_and_aborts_without_y() -> None:
    env = Env([hold("awscli"), hold("aws-c-auth")])
    asker = Asker(["a", "n", "d"])
    r = run_env(env, asker)
    assert env.brew.upgrades == []
    assert any("aws-c-auth" in line and "held" in line for line in env.out)
    assert "awscli" in r.deferred


def test_review_flags_owner_skipped_member() -> None:
    env = Env(
        [hold("awscli"), hold("aws-c-s3", skipped_for_version="1.0.1")],
    )
    asker = Asker(["a", ""])
    run_env(env, asker)
    assert env.brew.upgrades == []
    assert any("aws-c-s3" in line and "skipped" in line for line in env.out)


def test_review_y_upgrades_and_released_member_is_not_reprompted() -> None:
    env = Env([hold("awscli"), hold("aws-c-auth")])
    asker = Asker(["a", "y"])
    r = run_env(env, asker)
    assert env.brew.upgrades == [("aws-c-auth", "aws-c-s3", "awscli")]
    assert r.approved == ("awscli",)
    # aws-c-auth's hold went with the component: re-read, not prompted again
    assert len(asker.prompts) == 2
    assert not any(line.startswith("aws-c-auth held at") for line in env.out)


def test_review_closure_mismatch_aborts() -> None:
    env = Env([hold("grype")])
    env.brew.closure = {"grype": frozenset({"grype", "surprise"})}
    r = run_env(env, Asker(["a"]))
    assert env.brew.upgrades == [] and r.deferred == ("grype",)
    assert any("surprise" in line for line in env.out)


def test_locked_review_reports_a_run_in_progress() -> None:
    from morning_brew.domain import LockHeld
    from morning_brew.review import locked_review

    class HeldLock:
        def acquire(self):
            raise LockHeld("held")

    out: list[str] = []
    ran: list[int] = []
    assert locked_review(HeldLock(), lambda: ran.append(1), out.append) == 75
    assert ran == [] and any("a run is in progress" in line for line in out)


def test_locked_review_holds_the_lock_for_the_whole_review() -> None:
    from fakes import FakeLock
    from morning_brew.review import locked_review

    calls: list[str] = []
    lock = FakeLock(calls)
    assert locked_review(lock, lambda: calls.append("review"), lambda s: None) == 0
    assert calls == ["lock", "review"]


def test_review_always_lists_every_component_member() -> None:
    env = Env([hold("awscli")])
    asker = Asker(["a", "y"])
    run_env(env, asker)
    listed = [i for i, line in enumerate(env.out) if line.startswith("Component:")]
    upgraded = [i for i, line in enumerate(env.out) if line.startswith("Upgraded:")]
    assert listed and upgraded and listed[0] < upgraded[0]
    assert env.out[listed[0]] == "Component: aws-c-auth aws-c-s3 awscli"
    assert env.brew.upgrades == [("aws-c-auth", "aws-c-s3", "awscli")]
    assert len(asker.prompts) == 2  # the approve, then the component 'y'


def test_unflagged_multi_member_component_requires_y() -> None:
    # [FR-080] no other member has a hold row, yet one keypress is not enough
    env = Env([hold("awscli")])
    asker = Asker(["a"])  # input ends at the component prompt
    r = run_env(env, asker)
    assert env.brew.upgrades == [] and r.approved == ()
    assert len(asker.prompts) == 2 and "'y'" in asker.prompts[1]
    assert env.holds.get("awscli") is not None


@pytest.mark.parametrize("answer", ["n", "", "yes", "Y please"])
def test_component_prompt_anything_but_y_aborts(answer: str) -> None:
    env = Env([hold("awscli")])
    r = run_env(env, Asker(["a", answer]))
    assert env.brew.upgrades == [] and r.deferred == ("awscli",)
    assert env.holds.get("awscli") is not None


def test_singleton_component_needs_no_component_prompt() -> None:
    env = Env([hold("grype")])
    asker = Asker(["a"])
    assert run_env(env, asker).approved == ("grype",)
    assert len(asker.prompts) == 1


def test_member_not_eligible_by_rules_is_flagged_with_rule_id() -> None:
    from morning_brew.domain import Decision, Verdict

    def rules(snapshot):
        return [
            Decision(c.full_name, Verdict.HOLD, "R06", "R06 untrusted tap x/y")
            if c.full_name == "aws-c-s3"
            else Decision(c.full_name, Verdict.DEFER, "R10", "soaking")
            if c.full_name == "aws-c-auth"
            else Decision(c.full_name, Verdict.ELIGIBLE, "R12", "clean")
            for c in snapshot.candidates
        ]

    env = Env([hold("awscli")])
    out = env.out
    r = review(
        env.holds, env.brew, plan_components, env.live, env.audit,
        ask=Asker(["a", "n"]), say=out.append, now=NOW, run_id="r", rules=rules,
    )  # fmt: skip
    assert env.brew.upgrades == [] and r.deferred == ("awscli",)
    flagged = "\n".join(out)
    assert "aws-c-s3" in flagged and "R06" in flagged
    assert "aws-c-auth" in flagged and "R10" in flagged and "defer" in flagged


def test_rules_see_the_fresh_snapshot() -> None:
    seen: list[object] = []

    def rules(snapshot):
        seen.append(snapshot)
        return []

    env = Env([hold("awscli")])
    review(
        env.holds, env.brew, plan_components, env.live, env.audit,
        ask=Asker(["a", "y"]), say=env.out.append, now=NOW, run_id="r", rules=rules,
    )  # fmt: skip
    assert seen and seen[0] is env.brew.snapshots[0]


# --- layout, details and styling ---------------------------------------------


def test_items_are_numbered_and_separated_by_blank_lines() -> None:
    env = two()
    env.run(["d", "d"])
    first = next(i for i, t in enumerate(env.out) if t.startswith("[1/2] awscli"))
    second = next(i for i, t in enumerate(env.out) if t.startswith("[2/2] grype"))
    assert env.out[first - 1] == "" and env.out[second - 1] == ""


def test_blocked_by_is_shown_only_when_it_is_another_package() -> None:
    env = Env(
        [hold("awscli", blocked_by="aws-c-s3"), hold("grype", blocked_by="grype")]
    )
    env.run(["d", "d"])
    assert [t.split() for t in env.out if "blocked" in t] == [
        ["blocked:", "by", "aws-c-s3"]
    ]


def test_details_show_shared_deps_then_ask_again() -> None:
    env = Env([hold("awscli")])
    r = env.run(["o", "o", "o", "o", "d"])
    text = "\n".join(env.out)
    assert "Approving upgrades 3 packages together" in text
    assert "aws-c-auth" in text and "1.0.0 -> 1.0.1" in text
    assert r.deferred == ("awscli",)  # four looks did not use up the attempts
    assert env.calls.count("brew.snapshot") == 1  # read once, then remembered


def test_details_never_stand_in_for_the_fresh_snapshot_on_approve() -> None:
    env = Env([hold("grype")])
    env.run(["o", "a"])
    assert env.calls.count("brew.snapshot") == 2
    assert env.brew.upgrades == [("grype",)]


def test_details_at_the_component_question_do_not_confirm_it() -> None:
    env = Env([hold("awscli")])
    env.run(["a", "o", "n"])
    assert env.brew.upgrades == []
    assert any("3 packages together" in t for t in env.out)
    env = Env([hold("awscli")])
    env.run(["a", "o", "y"])
    assert len(env.brew.upgrades) == 1


def test_unreadable_details_do_not_end_the_review() -> None:
    env = Env([hold("grype")])

    def broken() -> object:
        raise BrewParseError("brew info exited 1")

    env.brew.snapshot = broken  # type: ignore[assignment,method-assign]
    r = env.run(["o", "d"])
    assert any("Details unavailable" in t for t in env.out)
    assert r.deferred == ("grype",)


def test_paint_gets_roles_and_replaces_say() -> None:
    env = Env([hold("grype")])
    rows: list[list[tuple[str, str]]] = []
    review(
        env.holds, env.brew, plan_components, env.live, env.audit,
        ask=script(["a"]), say=env.out.append, now=NOW, run_id="r",
        paint=lambda spans: rows.append(list(spans)),
    )  # fmt: skip
    spans = [s for row in rows for s in row]
    assert env.out == []
    assert ("name", "grype") in spans
    assert ("ok", "Upgraded: grype") in spans
