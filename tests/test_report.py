import copy
import json
from pathlib import Path

import pytest

from report.extract import release
from report.summarize import check, lines

ROOT = Path(__file__).resolve().parent.parent
RUNS = [json.loads(p.read_text()) for p in sorted((ROOT / "results/public").glob("full-[234].json"))]


def changed(edit):
    runs = copy.deepcopy(RUNS)
    edit(runs[1])
    return runs


def test_saved_runs_match_and_timing_may_differ():
    assert len(RUNS) == 3
    check(RUNS)
    check(changed(lambda r: r["cases"]["check"]["second"]["rule"].update(seconds=99)))


@pytest.mark.parametrize("edit,text", [
    (lambda r: r["cases"].pop("check"), "missing cases"),
    (lambda r: r["cases"]["warm"].update(alarm_before_second="INSUFFICIENT_DATA"), "wasn't OK"),
    (lambda r: r["code"].update(x="1"), "different code"),
    (lambda r: r["cases"]["check"]["second"]["rollback"].update(status="Failed"), "different results"),
], ids=["missing case", "warm alarm not OK", "other code", "other result"])
def test_bad_sets_are_refused(edit, text):
    with pytest.raises(ValueError, match=text):
        check(changed(edit))


def test_one_run_is_refused():
    with pytest.raises(ValueError, match="at least 2"):
        check(RUNS[:1])


def rule(status, text):
    return {"status": status, "startTime": "2026-11-30 10:00:00+00:00", "lastUpdateTime": "2026-11-30 10:00:05+00:00",
            "output": {"executionResult": {"errorDetails": {"message": text}}}}


def shot():
    """An older rollback is also listed. It must not be counted for this release."""
    return {
        "execution_id": "new", "log_invocations": 5,
        "code_before": {"version": "2", "sha256": "a"}, "live_code": {"version": "4", "sha256": "a"},
        "executions": [
            {"pipelineExecutionId": "rb", "executionType": "ROLLBACK", "status": "Failed",
             "trigger": {"triggerDetail": '{"FailedPipelineExecutionId":"new"}'}},
            {"pipelineExecutionId": "old-rb", "executionType": "ROLLBACK", "status": "Succeeded",
             "trigger": {"triggerDetail": '{"FailedPipelineExecutionId":"older"}'}},
            {"pipelineExecutionId": "new", "status": "Failed", "trigger": {"triggerDetail": ""}}],
        "rules_by_execution": {"new": [rule("Failed", "being in an 'ALARM' state.")],
                               "rb": [rule("Failed", "being in an 'ALARM' state.")],
                               "old-rb": [rule("Succeeded", "being in an 'OK' state.")]}}


def test_rollback_is_matched_to_its_release():
    got = release(shot(), "x")
    assert got["rollback"] == {"status": "Failed", "rule": {"status": "Failed", "seconds": 5, "said": "ALARM"}}
    assert got["version"] == [2, 4] and got["same_code_as_before"]


def test_missing_rule_result_is_an_error():
    s = shot()
    s["rules_by_execution"]["rb"] = []
    with pytest.raises(ValueError, match="expected 1 rule result"):
        release(s, "x")


def test_summary_says_when_a_rollback_failed_but_the_code_works():
    text = "\n".join(lines("rollbacks", RUNS))
    assert "rollback: Failed, its rule Failed in 1-2 s, saw ALARM" in text
