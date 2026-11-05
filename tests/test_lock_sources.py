"""Lock sources: login1 LockedHint corroboration, demotion, channel logging.

Evidence (2026-11-04): the hint flips ~1 s *before* gnome-shell's shield
reports active, the extension's bus name disappears about a second before
that, and one episode (22:59) had the name gone with ``GetActive()`` False
for the whole window. These tests pin the three behaviours that follow:
the hint may promote an unregistered lock, a *stale* hint may not, and a
vanishing extension with no lock registered must say so out loud.
"""

import logging
import time

FOCUSED = ("app.A", "A", 100, None, "native", 0, "HDMI-1", 1, True)
OUTAGE = (None,) * 8 + (False,)


# --- login1 LockedHint as an independent vote --------------------------------

def test_hint_promotes_a_lock_the_shield_has_not_registered(
    tracker_module, mock_bus, caplog
):
    mock_bus["locked"] = False  # shield still animating
    mock_bus["locked_hint"] = True  # logind already told
    with caplog.at_level(logging.DEBUG, logger="timecraft-tracker"):
        locked, service, failed = tracker_module.probe_screen_lock()
    assert locked is True
    assert service == "org.gnome.ScreenSaver"  # a live source still answers
    assert failed == []
    assert any(
        "LockedHint corroborates" in r.getMessage() for r in caplog.records
    )


def test_screensaver_true_short_circuits_the_hint(tracker_module, mock_bus):
    mock_bus["locked"] = True
    mock_bus["locked_hint"] = False  # passwordless accounts never set it
    locked, service, failed = tracker_module.probe_screen_lock()
    assert locked is True
    assert service == "org.gnome.ScreenSaver"
    assert tracker_module.LOGIN1_SERVICE not in failed  # hint not even asked


def test_hint_false_never_overturns_a_live_shield_answer(
    tracker_module, mock_bus
):
    mock_bus["locked"] = False
    mock_bus["locked_hint"] = False
    locked, service, failed = tracker_module.probe_screen_lock()
    assert (locked, failed) == (False, [])
    assert service == "org.gnome.ScreenSaver"


def test_hint_decides_when_no_screensaver_answers(tracker_module, mock_bus, monkeypatch):
    def boom():
        raise RuntimeError("no session bus")

    monkeypatch.setattr(tracker_module, "_session_bus", boom)
    mock_bus["locked_hint"] = True
    locked, service, failed = tracker_module.probe_screen_lock()
    assert locked is True
    assert service == tracker_module.LOGIN1_SERVICE
    assert "org.gnome.ScreenSaver" in failed


def test_unreadable_hint_is_a_miss_not_a_crash(tracker_module, mock_bus, monkeypatch):
    def boom():
        raise RuntimeError("no system bus")

    monkeypatch.setattr(tracker_module, "_system_bus", boom)
    mock_bus["locked"] = False
    locked, service, failed = tracker_module.probe_screen_lock()
    assert locked is False
    assert service == "org.gnome.ScreenSaver"  # the session side still works
    assert tracker_module.LOGIN1_SERVICE in failed  # -> cache backs off 60 s


def test_process_outside_a_login_session_backs_off(
    tracker_module, mock_bus, monkeypatch
):
    """A systemd user service has no session: every lookup path returns ''."""
    mock_bus["login1_path"] = ""
    mock_bus["locked"] = False
    locked, _service, failed = tracker_module.probe_screen_lock()
    assert locked is False
    assert tracker_module.LOGIN1_SERVICE in failed
    assert tracker_module._LOGIN1_UNTIL > 0  # next attempt is deferred


def test_a_permanent_hint_disagreement_is_demoted(
    tracker_module, mock_bus, monkeypatch, caplog
):
    mock_bus["locked"] = False  # shield insists: unlocked
    mock_bus["locked_hint"] = True  # hint insists: locked

    monkeypatch.setattr(tracker_module, "HINT_DISAGREE_TTL", 60.0)
    assert tracker_module.probe_screen_lock()[0] is True  # believed at first

    monkeypatch.setattr(tracker_module, "HINT_DISAGREE_TTL", 0.0)
    with caplog.at_level(logging.WARNING, logger="timecraft-tracker"):
        assert tracker_module.probe_screen_lock()[0] is False
    assert any(
        "LockedHint still reports locked" in r.getMessage()
        for r in caplog.records
    )

    caplog.clear()  # demotion sticks: no warning storm while it persists
    with caplog.at_level(logging.WARNING, logger="timecraft-tracker"):
        assert tracker_module.probe_screen_lock()[0] is False
    assert not any(
        "LockedHint still reports locked" in r.getMessage()
        for r in caplog.records
    )


def test_sources_agreeing_clears_the_demotion(
    tracker_module, mock_bus, monkeypatch
):
    mock_bus["locked"] = False
    mock_bus["locked_hint"] = True
    monkeypatch.setattr(tracker_module, "HINT_DISAGREE_TTL", 0.0)
    assert tracker_module.probe_screen_lock()[0] is False  # demoted

    mock_bus["locked"] = True  # shield catches up -> agreement
    assert tracker_module.probe_screen_lock()[0] is True
    assert tracker_module._HINT_DEMOTED is False
    assert tracker_module._HINT_SINCE is None

    monkeypatch.setattr(tracker_module, "HINT_DISAGREE_TTL", 60.0)
    mock_bus["locked"] = False  # a fresh disagreement is trusted again
    assert tracker_module.probe_screen_lock()[0] is True


# --- subscription + transition logging --------------------------------------

def test_subscription_success_is_logged(tracker_module, mock_bus, caplog):
    """A log with only failure lines cannot prove which channel was armed."""
    with caplog.at_level(logging.INFO, logger="timecraft-tracker"):
        status = tracker_module.subscribe_lock_sleep(None)
    assert status == {"screensaver": True, "login1": True}
    messages = [r.getMessage() for r in caplog.records]
    assert any("ScreenSaver ActiveChanged" in m for m in messages)
    assert any("PrepareForSleep" in m for m in messages)


def test_lock_and_unlock_are_both_visible_in_the_log(
    tracker_module, conn, collector, caplog
):
    with caplog.at_level(logging.INFO, logger="timecraft-tracker"):
        collector.on_lock_changed(True)
        collector.on_lock_changed(False)
    messages = [r.getMessage() for r in caplog.records]
    assert any("Screen locked" in m for m in messages)
    assert any("Screen unlocked" in m for m in messages)
    kinds = [
        row[0]
        for row in conn.execute("SELECT kind FROM focus_events ORDER BY id")
    ]
    assert kinds == ["locked", "unlocked"]


# --- extension gone while nothing reports a lock -----------------------------

def make_session(tracker_module, conn, collector, monkeypatch, sample):
    holder = {"sample": sample}
    monkeypatch.setattr(
        tracker_module, "get_current_active_window", lambda: holder["sample"]
    )
    return tracker_module.PollSession(conn, collector, 2.0, 0.0, 30), holder


def test_extension_loss_while_unlocked_is_flagged_once(
    tracker_module, conn, collector, mock_bus, monkeypatch, caplog
):
    session, holder = make_session(
        tracker_module, conn, collector, monkeypatch, FOCUSED
    )
    session.step()
    holder["sample"] = OUTAGE
    session.outage_since = (
        time.time() - tracker_module.OUTAGE_GRACE - 1
    )
    with caplog.at_level(logging.WARNING, logger="timecraft-tracker"):
        session.step()
        session.step()
    warnings = [
        r.getMessage()
        for r in caplog.records
        if "lock probe still reports" in r.getMessage()
    ]
    assert len(warnings) == 1, "one WARNING per episode, not per poll"
    assert session.lock_disagreement_warned is True


def test_no_flag_once_the_lock_registers(
    tracker_module, conn, collector, mock_bus, monkeypatch, caplog
):
    """ActiveChanged landing late still counts as a lock, not as a mystery."""
    session, holder = make_session(
        tracker_module, conn, collector, monkeypatch, FOCUSED
    )
    session.step()
    holder["sample"] = OUTAGE
    session.outage_since = time.time() - tracker_module.OUTAGE_GRACE - 1
    session.handle_lock_signal(True)  # the signal finally arrives
    with caplog.at_level(logging.WARNING, logger="timecraft-tracker"):
        session.step()
    assert not any(
        "lock probe still reports" in r.getMessage() for r in caplog.records
    )
    assert collector.screen_locked is True
    kinds = [
        row[0]
        for row in conn.execute("SELECT kind FROM focus_events ORDER BY id")
    ]
    assert "locked" in kinds, "the episode is accounted as a lock"


def test_flag_resets_for_the_next_episode(
    tracker_module, conn, collector, mock_bus, monkeypatch, caplog
):
    session, holder = make_session(
        tracker_module, conn, collector, monkeypatch, FOCUSED
    )
    session.step()
    holder["sample"] = OUTAGE
    session.outage_since = (
        time.time() - tracker_module.OUTAGE_GRACE - 1
    )
    with caplog.at_level(logging.WARNING, logger="timecraft-tracker"):
        session.step()
    assert session.lock_disagreement_warned is True

    holder["sample"] = FOCUSED
    session.step()  # recovery closes the episode
    assert session.lock_disagreement_warned is False

    holder["sample"] = OUTAGE
    session.outage_since = (
        time.time() - tracker_module.OUTAGE_GRACE - 1
    )
    with caplog.at_level(logging.WARNING, logger="timecraft-tracker"):
        session.step()
    assert sum(
        1
        for r in caplog.records
        if "lock probe still reports" in r.getMessage()
    ) == 2, "each episode gets its own WARNING"
