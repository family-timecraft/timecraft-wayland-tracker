"""Poll-step ordering: bound streams, then sample, then enumerate windows."""

import time

FOCUSED = ("app.A", "A", 100, None, "native", 0, "HDMI-1", 1, True)


def build(tracker_module, conn, collector, monkeypatch, sample=FOCUSED):
    order = []
    monkeypatch.setattr(
        tracker_module,
        "probe_screen_lock",
        lambda preferred=None, skip=None: (False, "org.gnome.ScreenSaver", []),
    )
    monkeypatch.setattr(
        tracker_module,
        "get_current_active_window",
        lambda: (order.append("sample"), sample)[1],
    )
    monkeypatch.setattr(
        collector,
        "snapshot_open_windows",
        lambda *args, **kwargs: (
            order.append("snapshot"),
            {"instances": 0, "recovered": 0},
        )[1],
    )
    session = tracker_module.PollSession(conn, collector, 2.0, 0.0, 30)
    return session, order


def test_unlock_samples_before_enumerating_windows(
    tracker_module, conn, collector, monkeypatch
):
    session, order = build(tracker_module, conn, collector, monkeypatch)
    collector.screen_locked = True  # the probe reports unlocked -> transition
    session.step()
    assert collector.screen_locked is False
    assert order == ["sample", "snapshot"], (
        "GetAllWindows runs after the sample, not in front of it"
    )


def test_suspend_gap_resumes_before_sampling(
    tracker_module, conn, collector, monkeypatch
):
    session, order = build(tracker_module, conn, collector, monkeypatch)
    session.last_loop_ts = time.time() - 3600  # force a suspend gap
    session.step()
    assert order == ["sample", "snapshot"]
    kinds = [row[0] for row in conn.execute("SELECT kind FROM focus_events ORDER BY id")]
    # The resume marker bounds the gap before the focus row; a recovery
    # marker written afterwards would have closed the fresh stream.
    assert kinds.index("resumed") < kinds.index("focus")


def test_recover_streams_is_db_only_and_idempotent(
    tracker_module, conn, collector
):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1000, window_id=1)
    assert collector.active_focus
    assert collector.recover_streams(1010) == 1
    # The stream is closed in both caches; active_focus keeps its entry until
    # the next sample overwrites it (same contract as before the split), so
    # the next observe() sees an unopened stream and appends a new row.
    assert collector._stream_is_open("id:0") is False
    assert collector.recover_streams(1020) == 0  # already bounded
    kinds = [row[0] for row in conn.execute("SELECT kind FROM focus_events ORDER BY id")]
    assert kinds == ["focus", "recovery"]


def test_snapshot_can_skip_recovery_when_caller_did_it(
    tracker_module, conn, collector, monkeypatch
):
    collector.observe("app.A", "A", 100, None, "native", 0, "HDMI-1",
                      now=1000, window_id=1)
    monkeypatch.setattr(tracker_module, "get_all_windows", lambda: [])
    summary = collector.snapshot_open_windows(now=1005, recover=False)
    assert summary == {"instances": 0, "recovered": 0}
    kinds = [row[0] for row in conn.execute("SELECT kind FROM focus_events ORDER BY id")]
    assert kinds == ["focus"]  # no second recovery marker