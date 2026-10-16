"""D-Bus boundary tests via mock_bus fixture (no GNOME session)."""

import sqlite3

from tests.conftest import focus_payload


def open_instances(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT app_id, app_name, start_time, last_seen, is_closed"
            " FROM usage_log ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def open_events(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT monitor_key, kind, focus_time FROM focus_events ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_wait_for_service_ok(tracker_module, mock_bus):
    mock_bus["focused"] = focus_payload("app.A", "A")
    assert tracker_module.wait_for_dbus_service(timeout=1) is True


def test_wait_for_service_timeout(tracker_module, monkeypatch):
    monkeypatch.setattr(
        tracker_module, "_session_bus",
        lambda: (_ for _ in ()).throw(RuntimeError("no bus")),
    )
    monkeypatch.setattr(tracker_module.time, "sleep", lambda *a, **k: None)
    assert tracker_module.wait_for_dbus_service(timeout=1) is False


def test_screen_locked_states(tracker_module, mock_bus):
    mock_bus["locked"] = False
    assert tracker_module.is_screen_locked() is False
    mock_bus["locked"] = True
    assert tracker_module.is_screen_locked() is True


def test_get_current_active_window_parses(tracker_module, mock_bus):
    mock_bus["focused"] = focus_payload("app.A", "Title A", pid=100,
                                        monitor_index=0, monitor_connector="HDMI-1")
    sample = tracker_module.get_current_active_window()
    assert sample[0] == "app.A" and sample[1] == "Title A"
    assert sample[5] == 0 and sample[6] == "HDMI-1"
    mock_bus["focused"] = {"focused": False}
    assert tracker_module.get_current_active_window()[0] is None


def test_get_visible_windows_parses(tracker_module, mock_bus):
    mock_bus["visible"] = [focus_payload("app.A", "A"), focus_payload("app.B", "B")]
    windows = tracker_module.get_visible_windows()
    assert [w["app_id"] for w in windows] == ["app.A", "app.B"]


def test_get_all_windows_falls_back_to_visible(tracker_module, mock_bus):
    mock_bus["visible"] = [focus_payload("app.A", "A")]
    mock_bus["all"] = None
    windows = tracker_module.get_all_windows()
    assert [w["app_id"] for w in windows] == ["app.A"]
    mock_bus["all"] = [focus_payload("app.C", "C")]
    windows = tracker_module.get_all_windows()
    assert [w["app_id"] for w in windows] == ["app.C"]


def test_snapshot_inserts_instances_no_focus(collector, db_path, tracker_module, mock_bus):
    mock_bus["all"] = [dict(focus_payload("app.A", "A"), focused=True)]
    tracker_module.recover_visible_sessions(
        collector.conn, collector.active_sessions, username="tester"
    )
    assert len(open_instances(db_path)) == 1
    assert open_events(db_path) == []  # snapshot invents no focus


def test_subscribe_focus_changed_registers(tracker_module, mock_bus, monkeypatch):
    state = {"focused": {"focused": False}, "visible": [], "locked": False}

    class LocalBus:
        def __init__(self):
            self.receivers = []

        def get_object(self, *a, **k):
            return None

        def add_signal_receiver(self, *args, **kwargs):
            self.receivers.append((args, kwargs))

    bus = LocalBus()
    monkeypatch.setattr(tracker_module, "_session_bus", lambda: bus)
    wakeup = tracker_module.SignalWakeup()
    assert tracker_module.subscribe_focus_changed(wakeup) is True
    assert len(bus.receivers) == 1
    wakeup.notify()
    assert wakeup.wait(0.01) is True
