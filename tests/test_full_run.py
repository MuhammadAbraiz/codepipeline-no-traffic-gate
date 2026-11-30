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
