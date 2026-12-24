"""Root pytest configuration.

`tools/` holds maintainer scripts such as the app manifest validator. The
directory sits outside the uv workspace membership. The pytest console script
needs the repository root on `sys.path` to import `tools.manifest`.
"""

import sys
from pathlib import Path

import pytest


sys.path.insert(0, str(Path(__file__).resolve().parent))


@pytest.fixture(autouse=True)
def isolated_reservation_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hardware fakes must never reserve a real device's shared lock path."""
    monkeypatch.setenv("PALMIMO_LOCK_DIR", str(tmp_path / "reservations"))


@pytest.fixture(autouse=True)
def isolate_incident_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
