"""Instance liveness: dead instances are reaped on their own cadence.

Every reader bills an open row (`is_closed = 0`) against `now`, so an
instance that is never closed keeps accruing time forever. Reaping used to
ride on the heartbeat, which the shipped unit disables
(`TRACKER_HEARTBEAT_INTERVAL=0`).
"""

import os
import time


def open_rows(conn):
    return conn.execute(
        "SELECT app_id FROM usage_log WHERE is_closed = 0 ORDER BY id"
    ).fetchall()


def test_reap_runs_even_with_heartbeat_disabled(
    tracker_module, conn, collector, monkeypatch
):
    collector.observe("app.Dead", "D", 999_999_999, None, "native", 0, "HDMI-1",
                      now=1_000_000)
    assert len(open_rows(conn)) == 1

    monkeypatch.setattr(
        tracker_module,
        "probe_screen_lock",
        lambda preferred=None, skip=None: (False, "org.gnome.ScreenSaver", []),
    )
    monkeypatch.setattr(
        tracker_module, "get_current_active_window", lambda: (None,) * 8 + (True,)
    )
    # heartbeat_interval = 0 is exactly what timecraft-tracker.service sets
    session = tracker_module.PollSession(conn, collector, 2.0, 0.0, 30)
    session.last_reap = 0.0  # cadence is due
    session.step()

    assert open_rows(conn) == [], "a dead pid must not stay open while billing now"


def test_reap_respects_its_cadence(
    tracker_module, conn, collector, monkeypatch
):
    collector.observe("app.Dead", "D", 999_999_999, None, "native", 0, "HDMI-1",
                      now=1_000_000)
    monkeypatch.setattr(
        tracker_module,
        "probe_screen_lock",
        lambda preferred=None, skip=None: (False, "org.gnome.ScreenSaver", []),
    )
    monkeypatch.setattr(
        tracker_module, "get_current_active_window", lambda: (None,) * 8 + (True,)
    )
    session = tracker_module.PollSession(conn, collector, 2.0, 0.0, 30)
    session.step()  # just constructed -> not due yet
    assert len(open_rows(conn)) == 1, "fresh sessions must not reap on step 1"
    assert tracker_module.REAP_INTERVAL > 0


def test_live_instance_survives_reap(tracker_module, conn, collector):
    """Positive proof: a verified-alive pid stays open (no false close)."""
    pid = os.getpid()
    exe = os.readlink(f"/proc/{pid}/exe")  # identity must match the stored path
    collector.observe("app.Me", "Me", pid, exe, "native", 0, "HDMI-1",
                      now=1_000_000)
    assert collector.reap_dead_instances(1_001_000) == 0
    assert len(open_rows(conn)) == 1


def test_periodic_snapshot_discovers_window_never_focused(
    tracker_module, conn, collector, monkeypatch
):
    """A window opened in the background needs an instance to be counted."""
    monkeypatch.setattr(
        tracker_module,
        "probe_screen_lock",
        lambda preferred=None, skip=None: (False, "org.gnome.ScreenSaver", []),
    )
    # focus sits elsewhere all along: nothing ever calls observe() for app.B
    monkeypatch.setattr(
        tracker_module, "get_current_active_window", lambda: (None,) * 8 + (True,)
    )
    calls = {"n": 0}

    def windows():
        calls["n"] += 1
        return [{
            "app_id": "app.B", "title": "B", "pid": os.getpid(),
            "monitor_index": 0, "monitor_connector": "HDMI-1",
        }]

    monkeypatch.setattr(tracker_module, "get_all_windows", windows)

    session = tracker_module.PollSession(conn, collector, 2.0, 0.0, 30)
    session.last_snapshot = 0.0  # cadence due
    session.step()

    assert calls["n"] == 1
    assert [r[0] for r in conn.execute("SELECT app_id FROM usage_log")] == ["app.B"]
    assert open_rows(conn) == [("app.B",)]

    session.last_snapshot = time.time()  # not due -> no re-enumeration
    session.step()
    assert calls["n"] == 1, "the periodic arm must respect its cadence"
    assert tracker_module.SNAPSHOT_INTERVAL > 0