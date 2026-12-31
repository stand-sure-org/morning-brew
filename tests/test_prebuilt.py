"""R07: which bottle-less formulae download a prebuilt arm64 macOS binary."""

import pytest

from morning_brew.brew.prebuilt import is_prebuilt_arm64

GH = "https://github.com/"


def entry(url, build=(), **stable):
    return {
        "urls": {"stable": {"url": url, **stable}},
        "build_dependencies": list(build),
        "bottle": {},
    }


@pytest.mark.parametrize(
    "url",
    [
        GH
        + "slingdata-io/sling-cli/releases/download/v1.6.10/sling_darwin_arm64.tar.gz",
        GH
        + "HolmesGPT/holmesgpt/releases/download/0.50.0/holmes-darwin-arm64-0.50.0.zip",
        GH
        + "telepresenceio/telepresence/releases/download/v2/telepresence-darwin-arm64",
        "https://downloads.snyk.io/cli/v1.1310.0/snyk-macos-arm64?utm_source=HOMEBREW",
        GH + "sigstore/gitsign/releases/download/v0.8.0/gitsign_0.8.0_darwin_arm64",
        GH + "x/y/releases/download/%40a%2Fcli%403.0.1/smartthings-mac-arm64.tgz",
        GH
        + "acorn-io/runtime/releases/download/v0/acorn-v0.10.1-macOS-universal.tar.gz",
        GH + "openhue/openhue-cli/releases/download/0.27/openhue_Darwin_all.tar.gz",
        GH + "neiii/bridle/releases/download/v0.2.9/bridle-aarch64-apple-darwin.tar.xz",
        "https://install.datadoghq.com/vector/0.64.0/vector-0.64.0-arm64-apple-darwin.tar.gz",
        GH + "CycloneDX/cyclonedx-cli/releases/download/v0.33.1/cyclonedx-osx-arm64",
    ],
)
def test_prebuilt(url):
    assert is_prebuilt_arm64(entry(url))


@pytest.mark.parametrize(
    "url",
    [
        # source archives and git checkouts
        GH + "minorole/gsx/archive/refs/tags/v0.3.2.tar.gz",
        GH + "x/y/archive/refs/tags/tool-darwin-arm64.tar.gz",
        GH + "airbytehq/abctl.git",
        "git@github.com:stand-sure-org/codebase-indexer.git",
        # no platform in the name
        GH + "antoniorodr/memo/releases/download/v0.7.0/memo-0.7.0.tar.gz",
        GH + "openai/tart/releases/download/2.43.0/tart.tar.gz",
        # macOS, but the architecture is not stated
        GH + "mike-engel/jwt-cli/releases/download/6.2.0/jwt-macOS.tar.gz",
        GH
        + "OmniSharp/omnisharp-roslyn/releases/download/v1.35.3/omnisharp-osx.tar.gz",
        # wrong platform or architecture
        GH + "x/y/releases/download/v1/y_linux_arm64.tar.gz",
        GH + "x/y/releases/download/v1/y_darwin_amd64.tar.gz",
        # only a directory or the query names the platform
        "https://example.com/darwin-arm64/tool.tar.gz",
        "https://example.com/tool.tar.gz?os=darwin&arch=arm64",
        # another system, architecture or a source marker outweighs a match
        GH + "x/mac-tool/releases/download/v1/mac-tool-linux-arm64.tar.gz",
        "https://example.com/tool_darwin_amd64_all.tar.gz",
        "https://example.com/tool-darwin-x86_64-all.tar.gz",
        "https://example.com/tool-darwin-arm64-src.tar.gz",
        "https:///tool-darwin-arm64",
        # substrings are not tokens
        "https://example.com/machine-arm64.tar.gz",
        # not HTTPS
        "http://example.com/tool-darwin-arm64.tar.gz",
        "",
    ],
)
def test_not_prebuilt(url):
    assert not is_prebuilt_arm64(entry(url))


def test_a_fat_binary_naming_both_architectures_passes():
    assert is_prebuilt_arm64(entry("https://example.com/tool-darwin-x86_64-arm64.zip"))


def test_build_dependencies_mean_a_source_build():
    url = GH + "x/y/releases/download/v1/y_darwin_arm64.tar.gz"
    assert is_prebuilt_arm64(entry(url))
    assert not is_prebuilt_arm64(entry(url, build=["go"]))


def test_vcs_strategy_or_tag_is_not_a_download():
    url = "https://example.com/tool-darwin-arm64"
    assert not is_prebuilt_arm64(entry(url, using="git"))
    assert is_prebuilt_arm64(entry(url, using="nounzip"))
    assert not is_prebuilt_arm64(entry(url, tag="v1"))
    assert not is_prebuilt_arm64(entry(url, revision="abc"))


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"urls": None},
        {"urls": {"stable": None}},
        {"urls": {"stable": {"url": 3}}, "build_dependencies": []},
        {"urls": {"stable": {"url": "https://e.com/y-darwin-arm64"}}},
    ],
)
def test_missing_or_odd_fields_fail_closed(bad):
    assert not is_prebuilt_arm64(bad)
