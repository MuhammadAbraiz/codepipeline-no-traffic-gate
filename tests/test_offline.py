"""Offline tests. They use fakes and never call AWS."""
import copy
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from gate import aws, cleanup, trial

NAME = "no-traffic-gate-0123456789ab"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k in ("CONFIRM_REAL_AWS", "IAM_ROLES_APPROVED", "AWS_ENDPOINT_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("RUN_ID", "0123456789ab")
    monkeypatch.setenv("OWNER_TAG", "test")
    monkeypatch.setenv("EXPECTED_ACCOUNT_ID", "111111111111")
    # Any real session would be a bug in these tests.
    monkeypatch.setattr(aws.boto3, "Session", mock.Mock(side_effect=AssertionError("tried to use AWS")))


def test_create_needs_iam_approval():
    with pytest.raises(RuntimeError, match="IAM roles"):
        trial.main("x")


def test_aws_needs_confirmation():
    with pytest.raises(RuntimeError, match="CONFIRM_REAL_AWS"):
        aws.make_clients()


def test_wrong_account_stops(monkeypatch):
    monkeypatch.setenv("CONFIRM_REAL_AWS", "yes")
    client = mock.Mock()
    client.get_caller_identity.return_value = {"Account": "222222222222"}
    session = mock.Mock(client=mock.Mock(return_value=client))
    monkeypatch.setattr(aws.boto3, "Session", mock.Mock(return_value=session))
    with pytest.raises(RuntimeError, match="different AWS account"):
        aws.make_clients()


def test_does_not_delete_another_stack():
    cfn = mock.Mock()
    cfn.describe_stacks.return_value = {"Stacks": [{"Tags": [
        {"Key": "project", "Value": aws.PROJECT}, {"Key": "run-id", "Value": "ffffffffffff"}]}]}
    with pytest.raises(RuntimeError, match="isn't from this run"):
        cleanup.down({"cloudformation": cfn}, NAME)
    cfn.delete_stack.assert_not_called()


def test_empties_versions_and_delete_markers():
    s3 = mock.Mock()
    s3.get_paginator.return_value.paginate.return_value = [
        {"Versions": [{"Key": "a", "VersionId": "1"}], "DeleteMarkers": [{"Key": "a", "VersionId": "2"}]}]
    cleanup.empty_bucket(s3, "b")
    assert [x.kwargs["VersionId"] for x in s3.delete_object.call_args_list] == ["1", "2"]


def fake_clients(**pages):
    c = {s: mock.Mock() for s in aws.SERVICES}
    for s in c.values():
        s.get_paginator.return_value.paginate.return_value = [
            {"StackSummaries": [], "logGroups": [], **pages}]
    return c


def test_leftovers_all_clear():
    assert cleanup.leftovers(fake_clients())[0] is True


def test_leftover_role_is_found():
    ok, report = cleanup.leftovers(fake_clients(Roles=[{"RoleName": NAME + "-AppRole-X"}]))
    assert not ok and report["roles"] == [NAME + "-AppRole-X"]


def test_leftover_check_that_fails_is_a_problem():
    c = fake_clients()
    c["iam"].get_paginator.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "ListRoles")
    ok, report = cleanup.leftovers(c)
    assert not ok and "CHECK FAILED" in report["roles"]


GOOD = {"execution_id": "g", "alias_version": "2", "executions": [{"pipelineExecutionId": "g", "status": "Succeeded"}]}
BROKEN = {"execution_id": "b", "alias_version": "3", "log_invocations": 0, "rules": [{"status": "Succeeded"}],
          "executions": [{"pipelineExecutionId": "b", "status": "Succeeded"}]}
CALL = {"version": "3", "function_error": "Unhandled"}


def test_verdict_continue():
    assert trial.verdict(GOOD, BROKEN, CALL, 1)[0] is True


@pytest.mark.parametrize("change", [
    {"rules": []},
    {"rules": [{"status": "Failed"}]},
    {"alias_version": "2"},
    {"log_invocations": 1},
    {"executions": [{"pipelineExecutionId": "b", "status": "Failed"}]},
    {"executions": BROKEN["executions"] + [
        {"pipelineExecutionId": "r", "status": "Succeeded", "executionType": "ROLLBACK"}]},
], ids=["no-rule-result", "rule-failed", "alias-unchanged", "had-traffic", "release-failed", "rolled-back"])
def test_verdict_stop(change):
    assert trial.verdict(GOOD, {**copy.deepcopy(BROKEN), **change}, CALL, 1)[0] is False


def test_verdict_stops_if_call_count_or_error_is_wrong():
    assert trial.verdict(GOOD, BROKEN, CALL, 0)[0] is False
    assert trial.verdict(GOOD, BROKEN, {"version": "3", "function_error": None}, 1)[0] is False


@pytest.mark.parametrize("down_error,clear_after,expected", [
    (None, True, 0), (None, False, 1), (RuntimeError("delete failed"), True, RuntimeError)])
def test_cleanup_problem_fails_the_run(monkeypatch, tmp_path, down_error, clear_after, expected):
    monkeypatch.setenv("IAM_ROLES_APPROVED", "yes")
    monkeypatch.setattr(trial, "ROOT", tmp_path)
    monkeypatch.setattr(trial, "make_clients", lambda: {})
    monkeypatch.setattr(trial, "run_trial", lambda *a: 0)
    monkeypatch.setattr(trial.signal, "signal", lambda *a: None)
    monkeypatch.setattr(trial, "down", mock.Mock(side_effect=down_error))
    monkeypatch.setattr(trial, "leftovers", mock.Mock(side_effect=[(True, {}), (clear_after, {})]))
    if expected is RuntimeError:
        with pytest.raises(RuntimeError):
            trial.main("run")
    else:
        assert trial.main("run") == expected
    assert (tmp_path / "results/raw/run/leftovers-after.json").exists()


def test_cleanup_runs_after_a_trial_error(monkeypatch, tmp_path):
    monkeypatch.setenv("IAM_ROLES_APPROVED", "yes")
    monkeypatch.setattr(trial, "ROOT", tmp_path)
    monkeypatch.setattr(trial, "make_clients", lambda: {})
    monkeypatch.setattr(trial, "run_trial", mock.Mock(side_effect=TimeoutError))
    monkeypatch.setattr(trial.signal, "signal", lambda *a: None)
    down = mock.Mock()
    monkeypatch.setattr(trial, "down", down)
    monkeypatch.setattr(trial, "leftovers", mock.Mock(return_value=(True, {})))
    with pytest.raises(TimeoutError):
        trial.main("run")
    down.assert_called_once()
