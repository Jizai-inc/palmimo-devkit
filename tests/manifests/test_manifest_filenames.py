"""Which filenames in an app directory are `palmimo.toml` manifests (doc/reference/app-manifest.md)."""

import pytest

from tools.manifest import is_manifest_filename


@pytest.mark.parametrize(
    "name",
    ["palmimo.toml", "palmimo.realtime.toml", "palmimo.a1-b.toml"],
)
def test_is_manifest_filename_accepts_default_and_variants(name: str) -> None:
    assert is_manifest_filename(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "palmimo_backup.toml",
        "palmimo.TOML",
        "palmimo..toml",
        "palmimo.Realtime.toml",
        "xpalmimo.toml",
    ],
)
def test_is_manifest_filename_rejects_non_manifests(name: str) -> None:
    assert is_manifest_filename(name) is False
