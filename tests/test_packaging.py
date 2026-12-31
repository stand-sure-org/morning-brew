"""What goes to PyPI is an allow-list, so untracked local files can't leak."""

import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def test_sdist_ships_only_the_source_tree():
    # Hatchling reads only the root .gitignore. Without an allow-list, a build in
    # a working checkout packs files that nested ones ignore, such as the session
    # transcripts under .entire/metadata.
    config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    sdist = config["tool"]["hatch"]["build"]["targets"].get("sdist", {})
    assert sdist.get("only-include") == ["src"]
