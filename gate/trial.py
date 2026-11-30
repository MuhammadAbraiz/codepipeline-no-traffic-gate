"""Trial: release a good version, then a broken one that nobody calls.

Usage: python -m gate.trial RUN_NAME
Exit codes: 0 = the broken release passed with no calls (continue to the full test), 3 = it didn't, or the
evidence isn't clear (stop and report), anything else = error or cleanup problem.
"""
import hashlib
import io
import json
import os
import signal
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gate.aws import PREFIX, PROJECT, make_clients, require_create_approval, run_name
from gate.cleanup import down, leftovers

ROOT = Path(__file__).resolve().parent.parent
DONE = {"Succeeded", "Failed", "Stopped", "Cancelled", "Superseded"}


def save(raw, name, data):
    (raw / f"{name}.json").write_text(json.dumps(data, indent=2, sort_keys=True, default=str) + "\n")


def package(kind):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.write(ROOT / "app" / kind / "index.py", "index.py")
    return buf.getvalue()


def executions(c, name):
    pages = c["codepipeline"].get_paginator("list_pipeline_executions").paginate(pipelineName=name)
    return [e for p in pages for e in p["pipelineExecutionSummaries"]]


def wait_until_idle(c, name, execution_id=None, timeout=900):
    """Wait until this execution, and any rollback it starts, has finished."""
    end = time.monotonic() + timeout
    quiet = 0
    while time.monotonic() < end:
        runs = executions(c, name)
        seen = execution_id is None or any(e["pipelineExecutionId"] == execution_id for e in runs)
        quiet = quiet + 1 if seen and all(e["status"] in DONE for e in runs) else 0
        if quiet == 3:  # a rollback can start a few seconds after the first execution ends
            return runs
        time.sleep(10)
    raise TimeoutError("The pipeline didn't finish in time")


def rule_runs(c, name, execution_id):
    pages = c["codepipeline"].get_paginator("list_rule_executions").paginate(
        pipelineName=name, filter={"pipelineExecutionId": execution_id})
    return [r for p in pages for r in p["ruleExecutionDetails"]]


def invocations(c, name):
    """Count calls from the Lambda logs. Each call writes one START line."""
    pages = c["logs"].get_paginator("filter_log_events").paginate(
        logGroupName=f"/aws/lambda/{name}", filterPattern='"START RequestId"')
    return sum(len(p["events"]) for p in pages)


def snapshot(c, name, execution_id):
    return {
        "time": datetime.now(timezone.utc),
        "execution_id": execution_id,
        "executions": executions(c, name),
        "rules": rule_runs(c, name, execution_id),
        "state": c["codepipeline"].get_pipeline_state(name=name)["stageStates"],
        "alarm": c["cloudwatch"].describe_alarms(AlarmNames=[name])["MetricAlarms"],
        "alarm_history": c["cloudwatch"].describe_alarm_history(
            AlarmName=name, HistoryItemType="StateUpdate")["AlarmHistoryItems"],
        "alias_version": c["lambda"].get_alias(FunctionName=name, Name="live")["FunctionVersion"],
        "log_invocations": invocations(c, name),
    }


def release(c, name, raw, kind):
    c["s3"].put_object(Bucket=name, Key="source/app.zip", Body=package(kind))
    execution_id = c["codepipeline"].start_pipeline_execution(name=name)["pipelineExecutionId"]
    wait_until_idle(c, name, execution_id)
    shot = snapshot(c, name, execution_id)
    save(raw, kind, shot)
    return shot


def status_of(shot):
    return next(e["status"] for e in shot["executions"] if e["pipelineExecutionId"] == shot["execution_id"])


def verdict(good, broken, call, final_invocations):
    """Every check must be true. Anything else means stop and report."""
    checks = {
        "good release succeeded": status_of(good) == "Succeeded",
        "broken release succeeded": status_of(broken) == "Succeeded",
        "alarm rule ran and passed": bool(broken["rules"])
        and all(r["status"] == "Succeeded" for r in broken["rules"]),
        "alias moved to a new version": good["alias_version"] != broken["alias_version"],
        "no rollback": not any(e.get("executionType") == "ROLLBACK" for e in broken["executions"]),
        "no calls before our check": broken["log_invocations"] == 0,
        "our check is the only call": final_invocations == 1,
        "our check called the live version": call["version"] == broken["alias_version"],
        "live version is broken": call["function_error"] == "Unhandled",
    }
    return all(checks.values()), checks


def run_trial(c, name, raw):
    tags = [{"Key": "project", "Value": PROJECT}, {"Key": "owner", "Value": os.environ["OWNER_TAG"]},
            {"Key": "run-id", "Value": name.removeprefix(PREFIX)}]
    c["cloudformation"].create_stack(
        StackName=name, TemplateBody=(ROOT / "infra/template.yaml").read_text(), Tags=tags,
        Parameters=[{"ParameterKey": "Name", "ParameterValue": name}], Capabilities=["CAPABILITY_IAM"])
    c["cloudformation"].get_waiter("stack_create_complete").wait(
        StackName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 120})
    # A new pipeline starts by itself. With no source file yet, that first execution should fail.
    save(raw, "first-automatic-run", wait_until_idle(c, name))

    good = release(c, name, raw, "good")
    broken = release(c, name, raw, "broken")
    r = c["lambda"].invoke(FunctionName=name, Qualifier="live", Payload=b"{}")
    call = {"version": r.get("ExecutedVersion"), "function_error": r.get("FunctionError"),
            "payload": json.loads(r["Payload"].read())}
    save(raw, "live-call", call)
    count, end = 0, time.monotonic() + 180
    while count == 0 and time.monotonic() < end:
        time.sleep(10)
        count = invocations(c, name)
    time.sleep(30)  # give any other log lines time to arrive
    count = invocations(c, name)
    now = datetime.now(timezone.utc)
    save(raw, "invocation-metric", c["cloudwatch"].get_metric_statistics(
        Namespace="AWS/Lambda", MetricName="Invocations", Statistics=["Sum"], Period=60,
        Dimensions=[{"Name": "FunctionName", "Value": name}],
        StartTime=now - timedelta(hours=1), EndTime=now)["Datapoints"])
    ok, checks = verdict(good, broken, call, count)
    save(raw, "verdict", {"continue": ok, "checks": checks})
    for label, value in checks.items():
        print(f"{'yes' if value else 'NO ':<4}{label}")
    return 0 if ok else 3


def main(run, work=None):
    require_create_approval()
    name, c = run_name(), make_clients()
    raw = ROOT / "results/raw" / run
    raw.mkdir(parents=True)  # raw results are never overwritten
    clear, report = leftovers(c)
    save(raw, "leftovers-before", report)
    if not clear:
        print("Leftovers found, or a check failed. Not starting.")
        return 2
    (raw / "run-id.txt").write_text(name.removeprefix(PREFIX) + "\n")
    files = [f for d in ("gate", "infra", "app") for f in sorted((ROOT / d).rglob("*"))
             if f.is_file() and "__pycache__" not in f.parts]
    save(raw, "code-hashes", {str(f.relative_to(ROOT)): hashlib.sha256(f.read_bytes()).hexdigest() for f in files})
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda n, _: sys.exit(128 + n))
    code, clean = 1, False
    try:
        code = (work or run_trial)(c, name, raw)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            down(c, name)
            clean = True
        finally:
            clear, report = leftovers(c)
            save(raw, "leftovers-after", report)
            if not (clean and clear):
                print("CLEANUP PROBLEM: check the AWS Console now")
    return code if clean and clear else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
