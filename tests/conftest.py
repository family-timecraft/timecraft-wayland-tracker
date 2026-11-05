"""Shared pytest fixtures: temp DB + headless mock D-Bus (no GNOME needed)."""

import importlib.util
import json
import os
import sys

import pytest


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


class FakeProxy:
    """Minimal stand-in for the extension, ScreenSaver and login1 objects."""

    def __init__(self, state):
        self._state = state

    def Get(self, *args, **kwargs):
        # No args    -> extension FocusedWindow.Get() -> JSON string
        # (iface, m) -> org.freedesktop.DBus.Properties.Get: "LockedHint" is
        #               the login1 lock vote, "ActiveSession" the seat path.
        if args:
            member = str(args[-1])
            if member == "ActiveSession":
                return ("9", self._state["login1_path"])
            return self._state.get("locked_hint", False)
        return json.dumps(self._state["focused"])

    def GetVisibleWindows(self):  # extension -> JSON list string
        return json.dumps(self._state["visible"])

    def GetAllWindows(self):  # extension -> JSON list string (all open windows)
        pending = self._state.get("all")
        return json.dumps(pending if pending is not None else self._state["visible"])

    def GetActive(self):  # ScreenSaver.GetActive() -> bool
        return self._state["locked"]

    def GetSessionByPID(self, *args, **kwargs):  # login1 -> session object path
        return self._state["login1_path"]

    def ListSessions(self, *args, **kwargs):  # a(susso): id, uid, name, seat, path
        return [
            ("9", os.getuid(), "tester", "seat0", self._state["login1_path"])
        ]


class FakeBus:
    def __init__(self, state):
        self._state = state
        self.receivers = []

    def get_object(self, *args, **kwargs):
        return FakeProxy(self._state)

    def add_signal_receiver(self, *args, **kwargs):
        self.receivers.append((args, kwargs))


class FakeDbusModule:
    @staticmethod
    def Interface(proxy, *args, **kwargs):
        return proxy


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
    state = {
        "focused": {"focused": False},
        "visible": [],
        "all": None,
        "locked": False,
        "locked_hint": False,
        "login1_path": "/org/freedesktop/login1/session/9",
    }
    fake_bus = FakeBus(state)
    monkeypatch.setattr(tracker_module, "_session_bus", lambda: fake_bus)
    monkeypatch.setattr(tracker_module, "_system_bus", lambda: fake_bus)
    monkeypatch.setattr(
        tracker_module, "dbus", FakeDbusModule(), raising=False
    )
    return state


def focus_payload(app_id="app.A", title="Title A", pid=100,
                   monitor_index=0, monitor_connector="HDMI-1",
                   window_id=0):
    return {
        "focused": True,
        "app_id": app_id,
        "title": title,
        "pid": pid,
        "window_id": window_id,
        "sandboxed_app_id": None,
        "monitor_index": monitor_index,
        "monitor_connector": monitor_connector,
    }
