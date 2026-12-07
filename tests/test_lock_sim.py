"""Lock simulation: ``TRACKER_LOCK_SIM`` votes through the real probe path.

The simulation replaces the two *votes* (ScreenSaver ``GetActive`` and the
login1 ``LockedHint``); everything built on them — short-circuit, hint
promotion, the answering-service sentinel, the cache — is the live code,
so a daemon without any desktop session can still be driven through lock
and unlock cycles.
"""

import json


def write_votes(tmp_path, monkeypatch, tracker_module, locked, locked_hint):
    """Point the tracker at a simulation file; returns the file path."""
    path = tmp_path / "lock-sim.json"
    path.write_text(
        json.dumps({"locked": locked, "locked_hint": locked_hint}),
        encoding="utf-8",
    )
    monkeypatch.setattr(tracker_module, "LOCK_SIM_PATH", str(path))
    return path


def test_simulated_lock_without_any_bus(tracker_module, tmp_path, monkeypatch):
    """Votes come from the file even when no D-Bus module/bus exists."""
    monkeypatch.setattr(tracker_module, "dbus", None)
    write_votes(tmp_path, monkeypatch, tracker_module, True, True)
    locked, service, failed = tracker_module.probe_screen_lock()
    assert locked is True
    assert service == "org.gnome.ScreenSaver"  # a source still answers
    assert failed == []


def test_simulated_unlock_reports_no_errors(tracker_module, tmp_path, monkeypatch):
    monkeypatch.setattr(tracker_module, "dbus", None)
    write_votes(tmp_path, monkeypatch, tracker_module, False, False)
    locked, service, failed = tracker_module.probe_screen_lock()
    assert (locked, failed) == (False, [])
    assert service == "org.gnome.ScreenSaver"


def test_simulated_hint_still_promotes_a_lock(tracker_module, tmp_path, monkeypatch):
    """The hint-leads-Shield transition stays expressible — the merge runs."""
    monkeypatch.setattr(tracker_module, "dbus", None)
    write_votes(tmp_path, monkeypatch, tracker_module, False, True)
    locked, _service, failed = tracker_module.probe_screen_lock()
    assert locked is True  # _hint_vote promoted the hint over GetActive
    assert failed == []


def test_malformed_simulation_degrades_to_the_real_probe(
    tracker_module, tmp_path, monkeypatch, mock_bus
):
    """A broken simulation file must not freeze lock state."""
    path = tmp_path / "lock-sim.json"
    path.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(tracker_module, "LOCK_SIM_PATH", str(path))
    mock_bus["locked"] = True  # the live (mocked) bus still answers
    locked, _service, _failed = tracker_module.probe_screen_lock()
    assert locked is True


def test_simulation_is_off_by_default(tracker_module, mock_bus):
    """No TRACKER_LOCK_SIM means the buses stay the only source."""
    assert tracker_module.LOCK_SIM_PATH == ""
    mock_bus["locked"] = True
    locked, service, _failed = tracker_module.probe_screen_lock()
    assert locked is True
    assert service == "org.gnome.ScreenSaver"


def test_cache_follows_simulated_transitions(tracker_module, tmp_path, monkeypatch):
    """Poll-loop lock/unlock cycles work end to end through the cache."""
    monkeypatch.setattr(tracker_module, "dbus", None)
    # A constant clock with ttl=0 makes every read re-probe deterministically.
    cache = tracker_module.ScreenLockCache(
        ttl=0.0, unhealthy_ttl=60.0, clock=lambda: 0.0
    )
    path = write_votes(tmp_path, monkeypatch, tracker_module, False, False)
    assert cache.is_locked() is False
    path.write_text(
        json.dumps({"locked": True, "locked_hint": True}), encoding="utf-8"
    )
    assert cache.is_locked() is True
    path.write_text(
        json.dumps({"locked": False, "locked_hint": False}), encoding="utf-8"
    )
    assert cache.is_locked() is False
    assert cache.probes == 3
    assert cache.hits == 0  # ttl=0: every read re-probes


def test_votes_helper_parses_and_reports_absence(tracker_module, tmp_path, monkeypatch):
    """The helper parses votes and reports unreadable files as absent."""
    path = write_votes(tmp_path, monkeypatch, tracker_module, True, False)
    assert tracker_module._lock_sim_votes() == (True, False)
    path.write_text("[]", encoding="utf-8")  # JSON, but wrong shape
    assert tracker_module._lock_sim_votes() is None
    monkeypatch.setattr(tracker_module, "LOCK_SIM_PATH", str(tmp_path / "nope.json"))
    assert tracker_module._lock_sim_votes() is None
