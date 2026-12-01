"""Offline tests for the full-test runner. They use fakes and never call AWS."""
from unittest import mock

import pytest

from gate import full


def setup(monkeypatch, wait):
    c = {"lambda": mock.Mock(), "s3": mock.Mock(), "codepipeline": mock.Mock()}
    c["lambda"].get_alias.return_value = {"FunctionVersion": "2"}
    c["codepipeline"].start_pipeline_execution.return_value = {"pipelineExecutionId": "ex"}
    monkeypatch.setattr(full, "live_code", lambda *a: {"version": "2", "sha256": "abc"})
    monkeypatch.setattr(full, "snapshot", lambda *a: {"rules": []})
    monkeypatch.setattr(full.trial, "package", lambda kind: b"")
    monkeypatch.setattr(full.trial, "wait_until_idle", wait)
    saved = {}
    monkeypatch.setattr(full.trial, "save", lambda raw, name, data: saved.update({name: data}))
    return c, saved


def test_a_timeout_saves_its_evidence_and_still_fails(monkeypatch):
    c, saved = setup(monkeypatch, mock.Mock(side_effect=TimeoutError("slow")))
    with pytest.raises(TimeoutError):
        full.release(c, "no-traffic-gate-0123456789ab", "checkcrash", "good", None)
    assert list(saved) == ["checkcrash-good-TIMED-OUT"]


def test_other_errors_are_not_labelled_as_a_normal_result(monkeypatch):
    c, saved = setup(monkeypatch, mock.Mock(side_effect=ValueError("boom")))
    with pytest.raises(ValueError):
        full.release(c, "no-traffic-gate-0123456789ab", "check", "good", None)
    assert list(saved) == ["check-good-ERROR"]


def test_a_normal_result_records_the_code_before_and_waits_long_enough(monkeypatch):
    wait = mock.Mock()
    c, saved = setup(monkeypatch, wait)
    full.release(c, "no-traffic-gate-0123456789ab", "check", "good", None)
    assert saved["check-good"]["code_before"] == {"version": "2", "sha256": "abc"}
    assert wait.call_args.kwargs["timeout"] == 3600


def warm_run(monkeypatch, states):
    """Run the warm case with fake alarm states and a fake clock. The last state repeats."""
    now, releases, saved, left = [0.0], [], {}, list(states)
    c = {"cloudwatch": mock.Mock()}
    c["cloudwatch"].describe_alarms.side_effect = lambda **_: {
        "MetricAlarms": [{"StateValue": left.pop(0) if len(left) > 1 else left[0]}]}
    monkeypatch.setattr(full.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(full.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(full.trial, "wait_until_idle", lambda *a, **k: [])
    monkeypatch.setattr(full.trial, "save", lambda raw, name, data: saved.update({name: data}))
    monkeypatch.setattr(full, "call_live", lambda *a: {})
    monkeypatch.setattr(full, "release", lambda c, name, case, kind, raw: releases.append(kind))
    try:
        full.run_case(c, "no-traffic-gate-0123456789ab", "warm", None)
        error = None
    except RuntimeError as e:
        error = str(e)
    return releases, saved, error


def test_warm_case_stops_before_the_broken_release_if_the_alarm_is_never_ok(monkeypatch):
    releases, saved, error = warm_run(monkeypatch, ["INSUFFICIENT_DATA"])
    assert releases == ["good"] and "never reached OK" in error
    assert saved["warm-alarm-NOT-OK"] == [{"StateValue": "INSUFFICIENT_DATA"}]
    assert "warm-alarm-before-broken" not in saved


def test_warm_case_saves_the_ok_state_it_saw_then_releases_broken_code(monkeypatch):
    releases, saved, error = warm_run(monkeypatch, ["INSUFFICIENT_DATA", "OK", "ALARM"])
    assert releases == ["good", "broken"] and error is None
    assert saved["warm-alarm-before-broken"] == [{"StateValue": "OK"}]
