"""Does a bottle-less formula download a prebuilt arm64 macOS binary? No I/O.

Third-party taps rarely publish bottles: most (GoReleaser and friends) point
``url`` at a binary release instead. The formula JSON does not say so, so this
reads the download's file name and fails closed: anything not plainly a macOS
arm64 (or universal) artifact is "no", and rule R07 holds it for the owner.
"""

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit

_MACOS = frozenset({"darwin", "macos", "osx", "mac"})
_ARM = frozenset({"arm64", "aarch64", "universal", "universal2"})
_X86 = frozenset({"amd64", "x86", "x64", "i386", "i686", "386", "intel"})
_OTHER = frozenset(
    {"linux", "windows", "win", "win32", "win64", "freebsd", "openbsd", "netbsd"}
    | {"solaris", "sunos", "android", "ios", "src", "source", "sources"}
)
# "nounzip" is an ordinary download of a bare binary; anything else is a VCS.
_PLAIN_DOWNLOADS = (None, "nounzip")
_SEPARATORS = re.compile(r"[^a-z0-9]+")


def is_prebuilt_arm64(entry: Mapping[str, Any]) -> bool:
    """``entry`` is one formula of ``brew info --json=v2``."""
    if entry.get("build_dependencies") != []:
        return False  # built from source, or the field is missing
    stable = (entry.get("urls") or {}).get("stable") or {}
    url = stable.get("url")
    if not isinstance(url, str):
        return False
    if stable.get("tag") or stable.get("revision"):
        return False
    if stable.get("using") not in _PLAIN_DOWNLOADS:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or not parts.netloc or "/archive/" in parts.path:
        return False
    name = unquote(parts.path.rsplit("/", 1)[-1]).lower()
    tokens = set(_SEPARATORS.split(name))
    if not tokens & _MACOS or tokens & _OTHER:
        return False
    # "all" means every architecture only when no Intel name narrows it.
    return bool(tokens & _ARM) or ("all" in tokens and not tokens & _X86)
