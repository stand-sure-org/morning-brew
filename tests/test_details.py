from builders import make_candidate, make_snapshot
from morning_brew.details import describe_component


def text(name, members, snapshot):
    rows = describe_component(name, members, snapshot)
    return ["".join(t for _, t in row) for row in rows]


def shared():
    c = [
        make_candidate("app", runtime_deps=("lib", "core", "tls")),
        make_candidate("core", current="2.0.0", runtime_deps=("tls",)),
    ]
    graph = {
        "app": ("lib", "core", "tls"),
        "core": ("tls",),
        "lib": ("core", "tls"),
        "other": ("core", "tls"),
        "tls": (),
    }
    direct = {**graph, "app": ("lib",), "other": ("core",)}
    return make_snapshot(*c, dep_graph=graph, direct_deps=direct)


def test_shared_dependency_lists_users_outside_the_upgrade():
    out = text("app", ("app", "core"), shared())
    assert out[0].strip() == "Approving upgrades 2 packages together:"
    core = out.index("    core  1.0.0 -> 2.0.0  patch")
    assert "lib, other (not upgraded)" in out[core + 1]


def test_transitive_only_link_is_marked_as_indirect():
    out = text("app", ("app", "core"), shared())
    assert any("needs (via)" in t and "core" in t for t in out)
    assert not any(t.strip().startswith("needs ") and "(via)" not in t for t in out)


def test_counts_current_dependencies():
    out = text("app", ("app", "core"), shared())
    assert out[-1].strip() == "Plus 2 dependencies already up to date."


def test_the_held_package_comes_first():
    out = text("core", ("app", "core"), shared())
    assert out[1].strip().startswith("core")


def test_single_package_nobody_uses():
    out = text("solo", ("solo",), make_snapshot(make_candidate("solo")))
    assert out[0].strip() == "Approving upgrades only this package:"
    assert "nothing else installed" in out[-1]


def test_long_lists_are_capped():
    graph = {f"u{i:02d}": ("lib",) for i in range(12)} | {"lib": ()}
    s = make_snapshot(make_candidate("lib"), dep_graph=graph, direct_deps=graph)
    out = text("lib", ("lib",), s)
    assert any("u07 and 4 more" in t for t in out)
