"""Owner-confirmed management of trusted taps and caveat hash seeding."""

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from morning_brew.domain import (
    EXIT_ERROR,
    EXIT_OK,
    Kind,
    ModelInvalidOutput,
    ModelUnavailable,
    Snapshot,
)
from morning_brew.ports import SeenStorePort
from morning_brew.store.atomic import write_json_atomic
from morning_brew.store.seen import seed_caveat_hashes
from morning_brew.textsafe import strip_control

log = logging.getLogger(__name__)

TRUSTED_TAPS_FILE = "trusted_taps.json"
_CORE = "homebrew/core"
_TAP_RE = re.compile(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*")
_MAX_PROMPT_ATTEMPTS = 5


@dataclass(frozen=True)
class SetupResult:
    trusted_taps: frozenset[str]
    seeded: int


def valid_tap_name(tap: str) -> bool:
    """Return True when ``tap`` is a safe ``owner/repo`` tap name."""
    norm = tap.strip().lower()
    return bool(_TAP_RE.fullmatch(norm)) and ".." not in norm


def read_trusted_taps(state_dir: Path) -> frozenset[str]:
    try:
        raw = json.loads((state_dir / TRUSTED_TAPS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(t.lower() for t in raw if isinstance(t, str))


def write_trusted_taps(state_dir: Path, taps: Iterable[str]) -> frozenset[str]:
    cleaned = frozenset(t.strip().lower() for t in taps if t.strip().lower() != _CORE)
    write_json_atomic(state_dir / TRUSTED_TAPS_FILE, sorted(cleaned))
    return cleaned


def trust_taps(
    state_dir: Path, taps: Iterable[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Add ``taps`` to ``trusted_taps.json``. Returns ``(added, effective)``."""
    existing = read_trusted_taps(state_dir)
    requested = frozenset(t.strip().lower() for t in taps if t.strip().lower() != _CORE)
    added = requested - existing
    updated = write_trusted_taps(state_dir, existing | requested)
    return added, updated


def untrust_taps(
    state_dir: Path, taps: Iterable[str]
) -> tuple[frozenset[str], frozenset[str]]:
    """Remove ``taps`` from ``trusted_taps.json``. Returns ``(removed, remaining)``."""
    existing = read_trusted_taps(state_dir)
    requested = frozenset(t.strip().lower() for t in taps)
    removed = existing & requested
    remaining = write_trusted_taps(state_dir, existing - requested)
    return removed, remaining


def proposed_taps(snapshot: Snapshot) -> frozenset[str]:
    return frozenset(
        c.tap.lower()
        for c in snapshot.candidates
        if c.kind is Kind.FORMULA
        and c.installed is not None
        and c.tap
        and c.tap.lower() != _CORE
    )


def _taps_from_snapshot(snapshot: Snapshot) -> dict[str, tuple[str, ...]]:
    by_tap: dict[str, set[str]] = {}
    for c in snapshot.candidates:
        if c.kind is Kind.FORMULA and c.installed is not None and c.tap:
            tap = c.tap.lower()
            if tap != _CORE:
                by_tap.setdefault(tap, set()).add(c.full_name.rsplit("/", 1)[-1])
    return {tap: tuple(sorted(names)) for tap, names in sorted(by_tap.items())}


def _parse_indices(raw: str, max_idx: int) -> set[int] | None:
    """Parse 1-based indices and ranges like ``1,3,5-7`` or ``2 4``."""
    tokens = [tok for tok in re.split(r"[\s,]+", raw.strip()) if tok]
    if not tokens:
        return None
    out: set[int] = set()
    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-", 1)
            if not (parts[0].isdigit() and parts[1].isdigit()):
                return None
            lo, hi = int(parts[0]), int(parts[1])
            if lo < 1 or hi > max_idx or lo > hi:
                return None
            out.update(range(lo, hi + 1))
        elif tok.isdigit():
            val = int(tok)
            if val < 1 or val > max_idx:
                return None
            out.add(val)
        else:
            return None
    return out


def _status_badge(tap: str, saved: frozenset[str], from_config: frozenset[str]) -> str:
    in_saved = tap in saved
    in_cfg = tap in from_config
    if in_saved and in_cfg:
        return "[trusted,config]"
    if in_cfg:
        return "[config]        "
    if in_saved:
        return "[trusted]       "
    return "[       ]       "


def _format_formulae(formulae: tuple[str, ...]) -> str:
    if not formulae:
        return "(no installed formulae)"
    shown = [strip_control(name) for name in formulae[:4]]
    suffix = f", +{len(formulae) - 4} more" if len(formulae) > 4 else ""
    return f"({', '.join(shown)}{suffix})"


def run_setup(
    snapshot: Snapshot | None,
    installed_caveats: Mapping[str, str | None],
    seen: SeenStorePort,
    state_dir: Path,
    confirm: Callable[[str], bool],
    digest_hint: str | None = None,
    *,
    taps: frozenset[str] | None = None,
) -> SetupResult:
    existing = read_trusted_taps(state_dir)
    if taps is None:
        discovered = proposed_taps(snapshot) if snapshot is not None else frozenset()
        target_taps = existing | discovered
    else:
        target_taps = frozenset(t.lower() for t in taps if t.lower() != _CORE)
    with_caveats = sum(1 for t in installed_caveats.values() if t and t.strip())
    added = sorted(target_taps - existing)
    removed = sorted(existing - target_taps)
    lines = ["morning-brew setup will:"]
    if added:
        lines.append("  trust these taps: " + ", ".join(added))
    if removed:
        lines.append("  untrust these taps: " + ", ".join(removed))
    if not added and not removed:
        if target_taps:
            lines.append("  keep trusted taps: " + ", ".join(sorted(target_taps)))
        else:
            lines.append("  trust no extra taps (only homebrew/core)")
    lines.append(
        f"  record caveat hashes for {with_caveats} installed formulae "
        "(existing hashes are never overwritten)"
    )
    if digest_hint:
        lines.append(digest_hint)
    if not confirm("\n".join(lines)):
        return SetupResult(frozenset(), 0)
    written = write_trusted_taps(state_dir, target_taps)
    seeded = seed_caveat_hashes(seen, installed_caveats)
    return SetupResult(written, seeded)


def _prompt_safe(ask: Callable[[str], str], prompt: str) -> str | None:
    try:
        return ask(prompt)
    except EOFError:
        return None


def _select_taps_interactive(
    all_taps: list[str],
    taps_map: Mapping[str, tuple[str, ...]],
    existing: frozenset[str],
    config_trusted: frozenset[str],
    ask: Callable[[str], str],
    say: Callable[[str], None],
) -> frozenset[str] | None:
    chosen = set(existing)
    total = len(all_taps)
    for idx, tap in enumerate(all_taps, start=1):
        formulae = _format_formulae(taps_map.get(tap, ()))
        state = "trusted" if tap in existing else "untrusted"
        if tap in config_trusted:
            state += ", in config.toml"
        header = f"[{idx}/{total}] {strip_control(tap)} {formulae} [{state}]"
        for _ in range(_MAX_PROMPT_ATTEMPTS):
            ans = _prompt_safe(
                ask,
                f"{header} — [y]es/[n]o/[Enter=keep]/[a]ll/[k]eep rest/[q]uit: ",
            )
            if ans is None:
                return None
            choice = ans.strip().lower()
            if choice == "":
                break
            if choice in ("y", "yes"):
                chosen.add(tap)
                break
            if choice in ("n", "no"):
                chosen.discard(tap)
                if tap in config_trusted:
                    say(
                        f"  note: {strip_control(tap)} is also in config.toml; "
                        "edit config.toml to remove it completely."
                    )
                break
            if choice in ("a", "all"):
                for rem in all_taps[idx - 1 :]:
                    if rem in taps_map or rem in existing:
                        chosen.add(rem)
                return frozenset(chosen)
            if choice in ("k", "keep"):
                return frozenset(chosen)
            if choice in ("q", "quit"):
                return None
            say(
                "  enter y, n, Enter (keep), a (all remaining), "
                "k (keep rest), or q (quit)."
            )
        else:
            say("  too many invalid responses; keeping current setting for this tap.")
    return frozenset(chosen)


def _choose_taps(
    all_taps: list[str],
    taps_map: Mapping[str, tuple[str, ...]],
    existing: frozenset[str],
    config_trusted: frozenset[str],
    ask: Callable[[str], str],
    say: Callable[[str], None],
) -> frozenset[str] | None:
    say(
        "Tap trust: [a]ll, [i]nteractive, [e]xcept N,M,... (all except), "
        "[r]emove N,M,... (untrust), [k]eep, [q]uit"
    )
    installed_set = frozenset(taps_map)
    for _ in range(_MAX_PROMPT_ATTEMPTS):
        raw = _prompt_safe(ask, "Choice [a/i/e/r/k/q]: ")
        if raw is None:
            return None
        stripped = raw.strip()
        if not stripped:
            return None
        parts = stripped.split(None, 1)
        cmd = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""

        if cmd in ("q", "quit", "n", "no"):
            return None
        if cmd in ("k", "keep"):
            return existing
        if cmd in ("a", "all"):
            return existing | installed_set
        if cmd in ("i", "interactive"):
            return _select_taps_interactive(
                all_taps, taps_map, existing, config_trusted, ask, say
            )
        if cmd in ("e", "except"):
            if not rest:
                prompted = _prompt_safe(ask, "Exclude tap numbers (e.g. 3,14): ")
                if prompted is None:
                    return None
                rest = prompted
            indices = _parse_indices(rest, len(all_taps))
            if indices is None:
                say(
                    f"  invalid numbers; enter 1..{len(all_taps)} "
                    "separated by commas or spaces."
                )
                continue
            excluded = {all_taps[i - 1] for i in indices}
            in_cfg = sorted(excluded & config_trusted)
            if in_cfg:
                say(
                    "  note: also in config.toml (edit config.toml to remove): "
                    + ", ".join(in_cfg)
                )
            return (existing | installed_set) - excluded
        if cmd in ("r", "remove", "u", "untrust"):
            if not rest:
                prompted = _prompt_safe(
                    ask, "Remove trust for tap numbers (e.g. 1,8): "
                )
                if prompted is None:
                    return None
                rest = prompted
            indices = _parse_indices(rest, len(all_taps))
            if indices is None:
                say(
                    f"  invalid numbers; enter 1..{len(all_taps)} "
                    "separated by commas or spaces."
                )
                continue
            removed = {all_taps[i - 1] for i in indices}
            in_cfg = sorted(removed & config_trusted)
            if in_cfg:
                say(
                    "  note: also in config.toml (edit config.toml to remove): "
                    + ", ".join(in_cfg)
                )
            return existing - removed
        say("  enter a, i, e N,M, r N,M, k, or q.")
    return None


def setup_command(
    *,
    snapshot: Callable[[], Snapshot],
    installed_caveats: Callable[[], Mapping[str, str | None]],
    seen: SeenStorePort,
    state_dir: Path,
    ask: Callable[[str], str],
    say: Callable[[str], None],
    ollama_digest: Callable[[], str | None] | None,
    model: str,
    installed_taps: Callable[[], Mapping[str, tuple[str, ...]]] | None = None,
    config_trusted_taps: frozenset[str] = frozenset(),
) -> int:
    """[I4] ``morning-brew setup``: manage installed non-core taps and caveat hashes."""
    if installed_taps is not None:
        taps_map = {
            t.strip().lower(): tuple(sorted(names))
            for t, names in installed_taps().items()
            if t.strip().lower() and t.strip().lower() != _CORE
        }
        snap: Snapshot | None = None
    else:
        snap = snapshot()
        taps_map = _taps_from_snapshot(snap)
    caveats = installed_caveats()

    hint = None
    if ollama_digest is not None:
        try:
            digest = ollama_digest()
        except (ModelUnavailable, ModelInvalidOutput):
            digest = None  # Ollama down: no hint, setup goes on
        if digest:
            hint = (
                f"  Ollama is up and {strip_control(model)} has digest {digest};\n"
                f'  to pin it, set local_digest = "sha256:{digest}" in config.toml'
            )

    existing = read_trusted_taps(state_dir)
    cfg_taps = frozenset(t.lower() for t in config_trusted_taps if t.lower() != _CORE)
    all_taps = sorted(set(taps_map) | existing | cfg_taps)

    if all_taps:
        say(f"Installed & configured non-core taps ({len(all_taps)}):")
        width = len(str(len(all_taps)))
        for idx, tap in enumerate(all_taps, start=1):
            badge = _status_badge(tap, existing, cfg_taps)
            formulae = _format_formulae(taps_map.get(tap, ()))
            say(f"  {idx:>{width}}. {badge} {strip_control(tap)} {formulae}")
        chosen = _choose_taps(all_taps, taps_map, existing, cfg_taps, ask, say)
        if chosen is None:
            say("Setup cancelled; nothing written.")
            return EXIT_OK
    else:
        chosen = existing

    confirmed = False

    def confirm(text: str) -> bool:
        nonlocal confirmed
        say(text)
        ans = _prompt_safe(ask, "Proceed? [y/N] ")
        confirmed = ans is not None and ans.strip().lower() == "y"
        return confirmed

    result = run_setup(
        snap, caveats, seen, state_dir, confirm, digest_hint=hint, taps=chosen
    )
    if not confirmed:
        say("Setup cancelled; nothing written.")
        return EXIT_OK
    taps_text = ", ".join(sorted(result.trusted_taps)) or "none"
    say(f"Trusted taps: {taps_text}. Caveat hashes recorded: {result.seeded}.")
    return EXIT_OK


def list_taps_command(
    *,
    state_dir: Path,
    config_trusted_taps: frozenset[str],
    say: Callable[[str], None],
    installed_taps: Callable[[], Mapping[str, tuple[str, ...]]] | None = None,
) -> int:
    """Print trusted taps (state + config) and optionally installed non-core taps."""
    saved = read_trusted_taps(state_dir)
    cfg = frozenset(t.lower() for t in config_trusted_taps if t.lower() != _CORE)
    taps_map = (
        {
            t.strip().lower(): tuple(sorted(names))
            for t, names in installed_taps().items()
            if t.strip().lower() and t.strip().lower() != _CORE
        }
        if installed_taps is not None
        else {}
    )
    all_taps = sorted(set(taps_map) | saved | cfg)
    if not all_taps:
        say("No non-core taps installed or trusted (only homebrew/core).")
        return EXIT_OK
    width = len(str(len(all_taps)))
    for idx, tap in enumerate(all_taps, start=1):
        badge = _status_badge(tap, saved, cfg)
        formulae = _format_formulae(taps_map.get(tap, ())) if taps_map else ""
        suffix = f" {formulae}" if formulae else ""
        say(f"  {idx:>{width}}. {badge} {strip_control(tap)}{suffix}")
    return EXIT_OK


def mutate_taps_command(
    *,
    state_dir: Path,
    config_trusted_taps: frozenset[str],
    to_trust: Iterable[str],
    to_untrust: Iterable[str],
    say: Callable[[str], None],
    err: Callable[[str], None],
) -> int:
    """Directly trust and/or untrust taps in ``trusted_taps.json``."""
    cfg = frozenset(t.lower() for t in config_trusted_taps if t.lower() != _CORE)
    add_list = [t.strip().lower() for t in to_trust]
    rem_list = [t.strip().lower() for t in to_untrust]
    for tap in add_list + rem_list:
        if tap == _CORE:
            err(f"cannot modify {_CORE}: homebrew/core is always trusted")
            return EXIT_ERROR
        if not valid_tap_name(tap):
            err(f"invalid tap name: {tap} (expected owner/repo)")
            return EXIT_ERROR

    overlap = set(add_list) & set(rem_list)
    if overlap:
        err("cannot both trust and untrust the same tap: " + ", ".join(sorted(overlap)))
        return EXIT_ERROR

    if add_list:
        added, _ = trust_taps(state_dir, add_list)
        if added:
            say("Trusted: " + ", ".join(sorted(added)))
        already = sorted(set(add_list) - added)
        if already:
            say("Already trusted: " + ", ".join(already))

    if rem_list:
        removed, _ = untrust_taps(state_dir, rem_list)
        if removed:
            say("Untrusted: " + ", ".join(sorted(removed)))
        missing = sorted(set(rem_list) - removed)
        if missing:
            say("Not in trusted_taps.json: " + ", ".join(missing))
        in_cfg = sorted(set(rem_list) & cfg)
        if in_cfg:
            say(
                "Note: still trusted via config.toml (edit config.toml to remove): "
                + ", ".join(in_cfg)
            )

    current = sorted(read_trusted_taps(state_dir) | cfg)
    say("Effective trusted taps: " + (", ".join(current) or "none"))
    return EXIT_OK
