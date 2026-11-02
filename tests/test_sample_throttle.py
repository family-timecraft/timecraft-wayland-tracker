"""Signal-burst coalescing: SampleThrottle + PollSession.notify wiring.

The throttle is a pure state machine (schedule is injected), so the GLib loop
is not needed here: the fake scheduler queue plays the role of the idle /
timeout sources and the fake clock plays ``time.monotonic``.
"""


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_throttle(tracker_module, min_interval=0.05):
    clock = FakeClock()
    queue = []
    runs = []

    def schedule(delay, fn):
        queue.append((delay, fn))

    throttle = tracker_module.SampleThrottle(
        lambda: runs.append(round(clock.t, 6)),
        schedule,
        min_interval=min_interval,
        clock=clock,
    )
    return throttle, queue, runs, clock


def pump(queue, clock, limit=50):
    """Run queued sources, advancing the fake clock by each scheduled delay."""
    fired = 0
    while queue and fired < limit:
        delay, fn = queue.pop(0)
        clock.t += delay
        fn()
        fired += 1
    return fired


def test_burst_folds_into_one_leading_sample(tracker_module):
    """N requests before the first drain cost exactly one sample."""
    throttle, queue, runs, _clock = make_throttle(tracker_module)
    for _ in range(5):
        throttle.request()
    assert len(queue) == 1  # idle source queued once, not once per signal
    pump(queue, _clock)
    assert runs == [0.0]
    assert queue == []  # no trailing sample: the burst was already observed
    assert throttle.runs == 1


def test_request_during_sample_schedules_trailing_sample(tracker_module):
    """A signal raised while sampling must still produce one more sample."""
    throttle, queue, runs, clock = make_throttle(tracker_module)

    def sample():
        runs.append(round(clock.t, 6))
        if throttle.runs == 1:  # focus changed again mid-sample
            throttle.request()

    throttle._sample = sample  # inject re-entrant signal
    throttle.request()
    pump(queue, clock)
    assert len(runs) == 2  # leading + trailing
    assert runs[1] - runs[0] == 0.05  # trailing run honours the rate cap
    assert queue == []


def test_rate_cap_limits_consecutive_samples(tracker_module):
    """One signal per drain still cannot exceed min_interval between samples."""
    throttle, queue, runs, clock = make_throttle(tracker_module, min_interval=0.05)
    for _ in range(5):
        throttle.request()
        pump(queue, clock)
    assert runs == [0.0, 0.05, 0.1, 0.15, 0.2]
    assert clock.t == 0.2


def test_zero_min_interval_samples_every_drain(tracker_module):
    throttle, queue, runs, clock = make_throttle(tracker_module, min_interval=0.0)
    for _ in range(3):
        throttle.request()
        pump(queue, clock)
    assert len(runs) == 3


def test_notify_without_loop_uses_wakeup_flag(tracker_module, conn, collector):
    """Blocking driver: a signal degrades to the coalescing wakeup flag."""
    session = tracker_module.PollSession(conn, collector, 2.0, 10.0, 30)
    assert session.loop is None
    session.notify("FocusChanged")
    assert session.wakeup.wait(0) is True  # set, and wait() clears it
    assert session.wakeup.wait(0) is False


def test_notify_with_loop_queues_one_step_for_a_burst(
    tracker_module, conn, collector, monkeypatch
):
    """Under a loop, a signal burst queues exactly one non-reentrant step."""
    session = tracker_module.PollSession(conn, collector, 2.0, 10.0, 30)

    class FakeLoop:
        def __init__(self):
            self.quit_called = False

        def quit(self):
            self.quit_called = True

    session.loop = FakeLoop()
    pending = []

    class FakeGLib:
        @staticmethod
        def idle_add(fn):  # sources are queued, never run re-entrantly
            pending.append(fn)
            return 1

        @staticmethod
        def timeout_add(_ms, fn):
            pending.append(fn)
            return 1

    monkeypatch.setattr(tracker_module, "GLib", FakeGLib, raising=False)
    steps = []
    session.step = lambda: steps.append(1)

    for _ in range(3):
        session.notify("FocusChanged")
    assert len(pending) == 1  # three signals, one queued step
    pending.pop(0)()  # flush the idle source
    assert steps == [1]
    assert session.throttle.runs == 1
    assert not session.loop.quit_called


def test_sample_min_interval_is_configurable(tracker_module):
    assert tracker_module.SAMPLE_MIN_INTERVAL > 0
    throttle, _queue, _runs, _clock = make_throttle(tracker_module, min_interval=1.0)
    assert throttle._min == 1.0