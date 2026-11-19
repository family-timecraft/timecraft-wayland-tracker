"""Fake D-Bus doubles shared by the pytest suite and headless tools.

Kept free of ``pytest`` (and of any tracker import) so that dev tools such as
``tools/resource-budget.py`` can reuse them inside a *clean* interpreter:
importing ``tests.conftest`` would drag pytest's own ~30 MB of imports into
the very RSS measurement the resource budget is judged by.

State keys (same contract as the ``mock_bus`` fixture in ``conftest.py``):

    state["focused"]     extension FocusedWindow.Get() -> dict
    state["visible"]     extension GetVisibleWindows() -> list[dict]
    state["all"]         extension GetAllWindows() -> list[dict] | None
    state["locked"]      ScreenSaver.GetActive() -> bool
    state["locked_hint"] login1 LockedHint -> bool
    state["login1_path"] login1 session object path -> str
"""

import json
import os


def default_state():
    """Scripted idle desktop: no focus, no windows, unlocked."""
    return {
        "focused": {"focused": False},
        "visible": [],
        "all": None,
        "locked": False,
        "locked_hint": False,
        "login1_path": "/org/freedesktop/login1/session/9",
    }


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
