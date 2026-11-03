"""ScreenLockCache: TTL, dead-service backoff, signal adoption, timeouts."""


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_cache(tracker_module, monkeypatch, ttl=1.0, unhealthy_ttl=60.0, results=None):
    """Build a cache over a scripted probe; the last result repeats."""
    clock = FakeClock()
    calls = []
    script = list(results or [(False, None, [])])

    def fake_probe(preferred=None, skip=None):
        calls.append((preferred, frozenset(skip or ())))
        return script[min(len(calls) - 1, len(script) - 1)]

    monkeypatch.setattr(tracker_module, "probe_screen_lock", fake_probe)
    cache = tracker_module.ScreenLockCache(ttl, unhealthy_ttl, clock=clock)
    return cache, clock, calls


def test_result_is_cached_within_ttl(tracker_module, monkeypatch):
    cache, clock, calls = make_cache(
        tracker_module, monkeypatch, results=[(True, "org.gnome.ScreenSaver", [])]
    )
    assert cache.is_locked() is True
    assert cache.is_locked() is True  # served from cache
    assert len(calls) == 1 and cache.probes == 1 and cache.hits == 1
    clock.t = 1.5  # past the TTL -> probe again
    assert cache.is_locked() is True
    assert len(calls) == 2 and cache.probes == 2


def test_failing_service_is_skipped_then_retried(tracker_module, monkeypatch):
    cache, clock, calls = make_cache(
        tracker_module,
        monkeypatch,
        results=[
            (False, "org.freedesktop.ScreenSaver", ["org.gnome.ScreenSaver"]),
            (False, "org.freedesktop.ScreenSaver", []),
        ],
    )
    assert cache.is_locked() is False
    assert calls[0] == (None, frozenset())  # first probe tries everything
    clock.t = 2.0  # next TTL probe: the dead service is skipped, good one first
    cache.is_locked()
    preferred, skipped = calls[1]
    assert preferred == "org.freedesktop.ScreenSaver"
    assert "org.gnome.ScreenSaver" in skipped
    clock.t = 61.0  # unhealthy window expired -> everything tried again
    cache.is_locked()
    assert calls[2][1] == frozenset()


def test_no_answer_backs_off_instead_of_hammering(tracker_module, monkeypatch):
    cache, clock, calls = make_cache(
        tracker_module,
        monkeypatch,
        results=[(False, None, ["org.gnome.ScreenSaver", "org.freedesktop.ScreenSaver"])],
    )
    assert cache.is_locked() is False
    clock.t = 30.0  # well past the 1 s TTL but inside the unhealthy window
    cache.is_locked()
    assert len(calls) == 1, "a dead session bus must not be re-probed every poll"
    clock.t = 61.0
    cache.is_locked()
    assert len(calls) == 2


def test_signal_value_is_adopted_without_probing(tracker_module, monkeypatch):
    cache, _clock, calls = make_cache(
        tracker_module, monkeypatch, results=[(False, None, [])]
    )
    cache.set(True)  # ActiveChanged delivered the new state
    assert cache.is_locked() is True
    assert calls == [] and cache.probes == 0


def test_lock_signal_handler_keeps_cache_and_collector_in_sync(
    tracker_module, conn, collector, db_path
):
    """A signal-driven lock must not be reverted by the next cached probe."""
    session = tracker_module.PollSession(conn, collector, 2.0, 10.0, 30)
    session.handle_lock_signal(True)
    assert collector.screen_locked is True
    assert session.lock_cache.is_locked() is True  # adopted, not probed
    assert session.lock_cache.probes == 0
    kinds = [r[2] for r in conn.execute("SELECT id, usage_log_id, kind FROM focus_events")]
    assert "locked" in kinds


def test_iface_call_bounds_timeout(tracker_module):
    def with_timeout(*args, timeout=None):
        return timeout

    assert tracker_module._iface_call(with_timeout) == tracker_module.DBUS_CALL_TIMEOUT
    assert tracker_module._iface_call(with_timeout, timeout=0.5) == 0.5


def test_iface_call_falls_back_for_plain_callables(tracker_module):
    """Test doubles (and old proxies) without a timeout kwarg still work."""
    def plain(*args):
        return "ok"

    assert tracker_module._iface_call(plain) == "ok"
    assert tracker_module.DBUS_CALL_TIMEOUT <= 25  # never the libdbus default