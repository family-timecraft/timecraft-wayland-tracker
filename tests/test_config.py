"""Poll cadence configuration: fractional intervals and env validation."""

import argparse

import pytest


def test_default_poll_interval_stays_two_seconds(tracker_module):
    assert tracker_module.POLL_INTERVAL == 2  # no override in the test env


def test_poll_interval_accepts_fractions(tracker_module):
    assert tracker_module.parse_args(["--poll-interval", "0.25"]).poll_interval == 0.25
    assert tracker_module.parse_args(["--poll-interval", "5"]).poll_interval == 5


def test_poll_interval_rejects_zero_and_negatives(tracker_module):
    with pytest.raises(SystemExit):  # argparse error, exit code 2
        tracker_module.parse_args(["--poll-interval", "0"])
    with pytest.raises(SystemExit):
        tracker_module.parse_args(["--poll-interval", "-1"])


def test_positive_float_helper(tracker_module):
    assert tracker_module.positive_float("1.5") == 1.5
    assert tracker_module.positive_float("2") == 2.0
    with pytest.raises(argparse.ArgumentTypeError):
        tracker_module.positive_float("abc")
    with pytest.raises(argparse.ArgumentTypeError):
        tracker_module.positive_float("0")


def test_get_env_float_validation(tracker_module, monkeypatch):
    env = "TRACKER_POLL_INTERVAL"
    monkeypatch.setenv(env, "0.5")
    assert tracker_module.get_env_float(env, 2.0, minimum=0.001) == 0.5
    monkeypatch.setenv(env, "fast")  # not a number -> default
    assert tracker_module.get_env_float(env, 2.0, minimum=0.001) == 2.0
    monkeypatch.setenv(env, "0")  # below minimum -> default
    assert tracker_module.get_env_float(env, 2.0, minimum=0.001) == 2.0
    monkeypatch.delenv(env)  # unset -> default
    assert tracker_module.get_env_float(env, 2.0, minimum=0.001) == 2.0


def test_suspend_gap_threshold_is_an_int_scaled_from_poll(tracker_module):
    assert isinstance(tracker_module.SUSPEND_GAP_THRESHOLD, int)
    assert tracker_module.SUSPEND_GAP_THRESHOLD >= 30