"""Skipped-switch observability: DEBUG lines, counters, stats summary."""

import logging


def messages(caplog):
    return [record.getMessage() for record in caplog.records]


def test_repoll_logs_focus_unchanged(collector, caplog):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1000, window_id=1)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="timecraft-tracker"):
        collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                          now=1002, window_id=1)  # steady state
    assert any(m.startswith("Focus unchanged: app.A") for m in messages(caplog)), (
        "a suppressed repoll must say so, otherwise a debug log looks focus-less"
    )


def test_new_focus_logs_focus_event(collector, caplog):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1000, window_id=1)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="timecraft-tracker"):
        collector.observe("app.B", "B", 101, None, "native", 0, "HDMI-1",
                          now=1002, window_id=2)
    assert any(m.startswith("Focus: app.B") for m in messages(caplog))


def test_missing_focus_logs_debug(collector, caplog):
    with caplog.at_level(logging.DEBUG, logger="timecraft-tracker"):
        collector.observe(None, None, None, None, None, None, None, now=1010)
    assert any(m.startswith("No focused window") for m in messages(caplog))


def test_counters_count_samples_rows_and_duplicates(collector):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1000, window_id=1)  # new focus -> row
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1002, window_id=1)  # repoll -> duplicate
    collector.observe("app.B", "B", 101, None, "native", 0, "HDMI-1",
                      now=1004, window_id=2)  # switch -> row
    assert collector.samples == 3
    assert collector.focus_rows == 2
    assert collector.duplicates == 1


def test_maybe_log_stats_emits_summary(
    tracker_module, conn, collector, caplog
):
    session = tracker_module.PollSession(conn, collector, 2.0, 10.0, 30)
    collector.samples = 10
    collector.focus_rows = 6
    collector.duplicates = 4
    session.last_stats = 0.0  # age the timer out
    with caplog.at_level(logging.DEBUG, logger="timecraft-tracker"):
        session.maybe_log_stats()
    summary = [m for m in messages(caplog) if m.startswith("Sampling:")]
    assert summary == [
        "Sampling: samples=10 focus_rows=6 duplicates=4 (unchanged 40% of samples)"
    ]
    assert session.last_stats > 0  # timer reset
    caplog.clear()
    session.maybe_log_stats()  # inside the interval -> silent
    assert not any(m.startswith("Sampling:") for m in messages(caplog))


def test_stats_interval_is_sane(tracker_module):
    assert tracker_module.STATS_LOG_INTERVAL >= 1.0