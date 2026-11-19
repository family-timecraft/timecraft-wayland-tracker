"""Shared pytest fixtures: temp DB + headless mock D-Bus (no GNOME needed)."""

import importlib.util
import os
import sys

import pytest

# The fake D-Bus doubles live in their own pytest-free module so dev tools
# (tools/resource-budget.py) can reuse them in a clean interpreter; see the
# module docstring there for the scripted-state contract.
from tests.fake_dbus import (
    FakeBus,
    FakeDbusModule,
    default_state,
    focus_payload,
)


def _load_tracker():
    path = os.path.join(os.path.dirname(__file__), "..", "wayland-usage-tracker.py")
    spec = importlib.util.spec_from_file_location("wayland_usage_tracker", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["wayland_usage_tracker"] = module
    spec.loader.exec_module(module)
    return module


_tracker = _load_tracker()


@pytest.fixture()
def tracker_module():
    return _tracker


@pytest.fixture()
def db_path(tmp_path, tracker_module):
    path = str(tmp_path / "usage.db")
    tracker_module.init_db(path)
    return path


@pytest.fixture()
def conn(db_path, tracker_module):
    connection = tracker_module.open_db(db_path)
    yield connection
    connection.close()


@pytest.fixture()
def collector(conn, tracker_module):
    return tracker_module.SessionCollector(conn, username="tester")


@pytest.fixture(autouse=True)
def reset_lock_probe_state(tracker_module):
    """Module-level login1/hint state must never leak between tests."""
    tracker_module._LOGIN1_PATH = ""
    tracker_module._LOGIN1_UNTIL = 0.0
    tracker_module._HINT_SINCE = None
    tracker_module._HINT_DEMOTED = False
    yield


@pytest.fixture()
def mock_bus(monkeypatch, tracker_module):
    """Patch _session_bus/_system_bus + dbus.Interface with scripted state.

    Usage:
        mock_bus["focused"] = {"focused": True, "app_id": "app.A", ...}
        mock_bus["visible"] = [...]
        mock_bus["locked"] = True/False            # ScreenSaver.GetActive()
        mock_bus["locked_hint"] = True/False       # login1 LockedHint
        mock_bus["login1_path"] = "/org/..."       # resolved session path
    """
    state = default_state()
    fake_bus = FakeBus(state)
    monkeypatch.setattr(tracker_module, "_session_bus", lambda: fake_bus)
    monkeypatch.setattr(tracker_module, "_system_bus", lambda: fake_bus)
    monkeypatch.setattr(
        tracker_module, "dbus", FakeDbusModule(), raising=False
    )
    return state

