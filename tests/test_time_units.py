"""Clock units: ``focus_events.focus_time`` is ms, ``usage_log`` is seconds."""

import os
import time


def test_now_ms_is_epoch_milliseconds(tracker_module):
    assert abs(tracker_module.now_ms() - int(time.time() * 1000)) < 2000
    assert tracker_module.now_ms() > 10**12  # seconds would be ~10^9


def test_focus_time_keeps_milliseconds_usage_log_narrows(
    tracker_module, collector, db_path
):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1_700_000_000_456, window_id=7)
    focus_time = collector.conn.execute(
        "SELECT focus_time FROM focus_events"
    ).fetchone()[0]
    instance = collector.conn.execute(
        "SELECT start_time, last_seen FROM usage_log"
    ).fetchone()
    assert focus_time == 1_700_000_000_456  # ms preserved verbatim
    assert instance[0] == 1_700_000_000      # seconds


def test_sub_second_switches_keep_distinct_timestamps(tracker_module, collector):
    """Two switches 300 ms apart must not collapse into one second."""
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1_700_000_000_100, window_id=1)
    collector.observe("app.B", "B", 101, None, "native", 0, "HDMI-1",
                      now=1_700_000_000_400, window_id=2)
    times = [
        row[0]
        for row in collector.conn.execute(
            "SELECT focus_time FROM focus_events ORDER BY id"
        )
    ]
    assert len(times) == 2
    assert times[1] - times[0] == 300  # a second-resolution column would say 0


def test_heartbeat_narrows_to_seconds(tracker_module, collector, db_path):
    collector.observe("app.A", "A", os.getpid(), None, "native", 0, "HDMI-1",
                      now=1_700_000_000_000)
    collector.heartbeat(1_700_000_005_000)
    assert collector.conn.execute(
        "SELECT start_time, last_seen FROM usage_log"
    ).fetchone() == (1_700_000_000, 1_700_000_005)


def test_markers_default_to_now_ms(tracker_module, collector):
    before = tracker_module.now_ms()
    collector.on_lock_changed(True)
    after = tracker_module.now_ms()
    stamp = collector.conn.execute(
        "SELECT focus_time FROM focus_events ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert before <= stamp <= after  # markers default to the ms clock