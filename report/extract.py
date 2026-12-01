"""Keep only the fields the summary needs from one raw run. Raw files contain account IDs, so they aren't published.

Usage: python -m report.extract RAW_FOLDER OUT.json
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

CASES = ("missing", "ignore", "notbreaching", "warm", "breaching", "states", "traffic", "check", "checkcrash")


def load(folder, name):
    return json.loads((folder / f"{name}.json").read_text())


def rule(r):
    result = r.get("output", {}).get("executionResult", {})
    text = result.get("errorDetails", {}).get("message") or result.get("externalExecutionSummary") or ""
    state = re.search(r"'(OK|ALARM|INSUFFICIENT_DATA)' state", text)
    took = datetime.fromisoformat(r["lastUpdateTime"]) - datetime.fromisoformat(r["startTime"])
    if state:
        said = state.group(1)
    elif "failed to return a result" in text:
        said = "no reply from the check"
    elif "bad response" in text:
        said = "bad response"
    else:
        said = ""
    return {"status": r["status"], "seconds": round(took.total_seconds()), "said": said}


def one_rule(rules, what):
    if len(rules) != 1:
        raise ValueError(f"{what}: expected 1 rule result, found {len(rules)}")
    return rule(rules[0])


def release(shot, what):
    mine = [e for e in shot["executions"] if e["pipelineExecutionId"] == shot["execution_id"]]
    if len(mine) != 1:
        raise ValueError(f"{what}: release not found")
    # Only count a rollback that names this release as the one that failed.
    rollbacks = [e for e in shot["executions"] if e.get("executionType") == "ROLLBACK"
                 and shot["execution_id"] in e["trigger"]["triggerDetail"]]
    if len(rollbacks) > 1:
        raise ValueError(f"{what}: more than one rollback")
    return {
        "status": mine[0]["status"],
        "rule": one_rule(shot["rules_by_execution"][shot["execution_id"]], what),
        "rollback": {"status": rollbacks[0]["status"],
                     "rule": one_rule(shot["rules_by_execution"][rollbacks[0]["pipelineExecutionId"]], what + " rollback")}
        if rollbacks else None,
        "version": [int(shot["code_before"]["version"]), int(shot["live_code"]["version"])],
        "same_code_as_before": shot["code_before"]["sha256"] == shot["live_code"]["sha256"],
        "calls_in_log": shot["log_invocations"],
    }


def extract(folder):
    if load(folder, "case-errors") != {}:
        raise ValueError("a case had an error")
    out = {"code": load(folder, "code-hashes"), "cases": {}}
    for case in CASES:
        first, second = ("baseline", "good") if case == "checkcrash" else ("good", "broken")
        a, b = load(folder, f"{case}-{first}"), load(folder, f"{case}-{second}")
        row = {"first": release(a, f"{case} {first}"), "second": release(b, f"{case} {second}"),
               "second_code": second, "final_call_failed": load(folder, f"{case}-final-live-call")["function_error"] is not None}
        if case == "warm":
            row["alarm_before_second"] = load(folder, "warm-alarm-before-broken")[0]["StateValue"]
            if row["alarm_before_second"] != "OK":
                raise ValueError("warm: the alarm wasn't OK before the broken release")
        out["cases"][case] = row
    return out


if __name__ == "__main__":
    data = extract(Path(sys.argv[1]))
    text = json.dumps(data, indent=1, sort_keys=True) + "\n"
    if re.search(r"\barn:aws|(?<![0-9a-f])\d{12}(?![0-9a-f])", text):
        sys.exit("The output looks like it contains an ARN or account ID. Not saving it.")
    Path(sys.argv[2]).write_text(text)
