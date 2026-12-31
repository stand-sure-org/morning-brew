"""What one approval would change, and who shares it. Pure; no I/O."""

from collections.abc import Iterable, Mapping, Sequence

from morning_brew.domain import Snapshot
from morning_brew.textsafe import Span

MAX_NAMES = 8


def _names(names: Iterable[str]) -> str:
    ordered = sorted(names)
    shown = ", ".join(ordered[:MAX_NAMES])
    extra = len(ordered) - MAX_NAMES
    return f"{shown} and {extra} more" if extra > 0 else shown


def _users(graph: Mapping[str, tuple[str, ...]], name: str) -> set[str]:
    return {pkg for pkg, deps in graph.items() if name in deps}


def describe_component(
    name: str, members: Sequence[str], snapshot: Snapshot
) -> list[tuple[Span, ...]]:
    """One row per line: each member's version change, its links to the other
    members, and the installed packages outside the upgrade that share it."""
    group = set(members)
    every = snapshot.dep_graph
    direct = snapshot.direct_deps or every
    by_name = {c.full_name: c for c in snapshot.candidates}
    count = len(members)
    heading = (
        f"  Approving upgrades {count} packages together:"
        if count > 1
        else "  Approving upgrades only this package:"
    )
    rows: list[tuple[Span, ...]] = [(("title", heading),)]

    def row(label: str, text: str) -> None:
        rows.append((("label", f"      {label:<13}"), ("", text)))

    for member in sorted(members, key=lambda m: (m != name, m)):
        c = by_name[member]
        rows.append(
            (
                ("", "    "),
                ("name", member),
                ("", "  "),
                ("version", f"{c.installed or '?'} -> {c.current}"),
                ("label", f"  {c.bump.value}"),
            )
        )
        needs = group.intersection(direct.get(member, ())) - {member}
        indirect = group.intersection(every.get(member, ())) - needs - {member}
        if needs:
            row("needs", _names(needs))
        if indirect:
            row("needs (via)", _names(indirect))
        users = _users(direct, member)
        if users & group:
            row("needed by", _names(users & group))
        if users - group:
            row("also used by", _names(users - group) + " (not upgraded)")
        if not users:
            row("used by", "nothing else installed")
    current = {d for m in members for d in every.get(m, ())} - group
    outdated = current.intersection(by_name)
    if current - outdated:
        n = len(current - outdated)
        noun = "dependency" if n == 1 else "dependencies"
        rows.append((("label", f"    Plus {n} {noun} already up to date."),))
    return rows
