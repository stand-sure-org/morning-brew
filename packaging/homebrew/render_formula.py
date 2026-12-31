#!/usr/bin/env python3
"""Render a Homebrew formula for morning-brew from pyproject.toml and uv.lock.

Usage:
    python3 packaging/homebrew/render_formula.py \
        --sdist-url https://files.pythonhosted.org/.../morning_brew-0.1.0.tar.gz \
        --sdist-sha256 <64-hex-sha256> \
        --output packaging/homebrew/morning-brew.rb
"""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def collect_runtime_resources(lock: dict) -> list[dict[str, str]]:
    """Walk uv.lock from morning-brew + [claude] extra for sorted sdist resources."""
    by_name = {pkg["name"]: pkg for pkg in lock["package"]}
    root = by_name["morning-brew"]
    queue = [d["name"] for d in root.get("dependencies", [])] + [
        d["name"] for d in root.get("optional-dependencies", {}).get("claude", [])
    ]
    seen: set[str] = set()
    resources: list[dict[str, str]] = []
    while queue:
        name = queue.pop(0)
        if name in seen or name not in by_name:
            continue
        seen.add(name)
        pkg = by_name[name]
        sdist = pkg.get("sdist")
        if not sdist:
            raise SystemExit(f"missing sdist entry in uv.lock for {name}")
        sha = sdist["hash"].removeprefix("sha256:")
        resources.append({"name": name, "url": sdist["url"], "sha256": sha})
        for dep in pkg.get("dependencies", []):
            queue.append(dep["name"])
    return sorted(resources, key=lambda r: r["name"].lower())


def render_formula(
    *,
    version: str,
    sdist_url: str,
    sdist_sha256: str,
    resources: list[dict[str, str]],
) -> str:
    resource_blocks = "\n\n".join(
        (
            f'  resource "{r["name"]}" do\n'
            f'    url "{r["url"]}"\n'
            f'    sha256 "{r["sha256"]}"\n'
            f"  end"
        )
        for r in resources
    )
    return f"""class MorningBrew < Formula
  include Language::Python::Virtualenv

  desc "Launchd-driven triage of Homebrew upgrades"
  homepage "https://github.com/stand-sure-org/morning-brew"
  url "{sdist_url}"
  sha256 "{sdist_sha256}"
  license "Apache-2.0"

  depends_on "rust" => :build
  depends_on :macos
  depends_on "python@3.13"

{resource_blocks}

  def install
    virtualenv_install_with_resources
    generate_completions_from_executable(bin/"morning-brew", "completion")
  end

  def caveats
    <<~EOS
      To complete setup:
        1. Store your Anthropic key in ~/.config/morning-brew/fnox.toml
           (via `fnox set ANTHROPIC_API_KEY`).
        2. Run `morning-brew setup` to confirm trusted taps and seed caveat hashes.
        3. Run `morning-brew install` to install and bootstrap the LaunchAgent.
    EOS
  end

  test do
    assert_match "morning-brew", shell_output("#{{bin}}/morning-brew --help")
    assert_match "_morning_brew", shell_output("#{{bin}}/morning-brew completion bash")
  end
end
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sdist-url",
        default="https://files.pythonhosted.org/packages/source/m/morning-brew/morning_brew-0.1.0.tar.gz",
    )
    parser.add_argument(
        "--sdist-sha256",
        default="REPLACE_WITH_PYPI_SDIST_SHA256",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "packaging" / "homebrew" / "morning-brew.rb",
    )
    args = parser.parse_args()

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    resources = collect_runtime_resources(lock)
    text = render_formula(
        version=version,
        sdist_url=args.sdist_url,
        sdist_sha256=args.sdist_sha256,
        resources=resources,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
