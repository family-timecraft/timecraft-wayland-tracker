"""Extension outage accounting: the ok flag, deferred bounding, idle vs dead."""

import time

from tests.conftest import focus_payload

FOCUSED = ("app.A", "A", 100, None, "native", 0, "HDMI-1", 1, True)
OUTAGE = (None,) * 8 + (False,)
IDLE = (None,) * 8 + (True,)


def kinds(conn):
    return [
        row[0]
        for row in conn.execute("SELECT kind FROM focus_events ORDER BY id")
    ]


def session_for(tracker_module, conn, collector, monkeypatch, sample):
    holder = {"sample": sample}
    monkeypatch.setattr(
        tracker_module, "get_current_active_window", lambda: holder["sample"]
    )
    session = tracker_module.PollSession(conn, collector, 2.0, 0.0, 30)
    return session, holder


def test_successful_sample_reports_ok(tracker_module, mock_bus):
    mock_bus["focused"] = focus_payload(
        "app.A", "Title A", pid=100, monitor_index=0, monitor_connector="HDMI-1"
    )
    sample = tracker_module.get_current_active_window()
    assert sample[0] == "app.A"
    assert sample[8] is True


def test_idle_sample_reports_ok_not_outage(tracker_module, mock_bus):
    """Nothing focused is a real state; it must still close streams."""
    mock_bus["focused"] = {"focused": False}
    sample = tracker_module.get_current_active_window()
    assert sample[0] is None
    assert sample[8] is True


def test_failed_sample_reports_not_ok(tracker_module, monkeypatch):
    def boom():
        raise RuntimeError("no session bus")

    monkeypatch.setattr(tracker_module, "_session_bus", boom)
    sample = tracker_module.get_current_active_window()
    assert sample[0] is None
    assert sample[8] is False


def test_outage_writes_no_unfocused_marker(
    tracker_module, conn, collector, monkeypatch
):
    session, holder = session_for(
        tracker_module, conn, collector, monkeypatch, FOCUSED
    )
    session.step()
    assert kinds(conn) == ["focus"]

    holder["sample"] = OUTAGE
    session.step()
    session.step()
    assert kinds(conn) == ["focus"], "an outage must not close streams as unfocused"
    assert session.outage_since is not None
    assert collector.active_focus, "streams stay open while the extension is away"


def test_long_outage_bounds_streams_with_recovery(
    tracker_module, conn, collector, monkeypatch
):
    session, holder = session_for(
        tracker_module, conn, collector, monkeypatch, FOCUSED
    )
    session.step()
    holder["sample"] = OUTAGE
    session.outage_since = time.time() - tracker_module.OUTAGE_GRACE - 1
    session.step()
    assert kinds(conn) == ["focus", "recovery"]
    assert collector.active_focus == {}  # downtime is bounded, not billed
    assert session.outage_bounded is True
    session.step()  # already bounded -> no repeat
    assert kinds(conn) == ["focus", "recovery"]


def test_recovery_resumes_accounting(
    tracker_module, conn, collector, monkeypatch, caplog
):
    import logging

    session, holder = session_for(
        tracker_module, conn, collector, monkeypatch, FOCUSED
    )
    session.step()
    holder["sample"] = OUTAGE
    session.step()
    holder["sample"] = FOCUSED
    with caplog.at_level(logging.INFO, logger="timecraft-tracker"):
        session.step()
    assert session.outage_since is None and session.outage_bounded is False
    assert kinds(conn) == ["focus"], "same window resumes as the same stream"
    assert collector.active_focus
    assert any(
        "extension back after" in r.getMessage().lower()
        for r in caplog.records
    )