"""Run cases from the full test in one stack. Each case has its own pipeline.

Usage: python -m gate.full RUN_NAME CASE [CASE...]
Saves evidence only: it doesn't decide whether a result is good. Cleanup and leftover checks are the same as the trial's.
"""
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from gate import trial
from gate.aws import PREFIX, PROJECT
from gate.full_template import CASES, build


def log_messages(c, group, pattern):
    pages = c["logs"].get_paginator("filter_log_events").paginate(logGroupName=group, filterPattern=pattern)
    return [e["message"].strip() for p in pages for e in p["events"]]


def live_code(c, app):
    """The version that live points to, and its code hash. A rollback can publish the old code as a new version."""
    r = c["lambda"].get_function_configuration(FunctionName=app, Qualifier="live")
    return {"version": r["Version"], "sha256": r["CodeSha256"]}


def snapshot(c, name, case, execution_id):
    app, cfg = f"{name}-{case}", CASES[case]
    runs = trial.executions(c, app)
    shot = {
        "execution_id": execution_id,
        "executions": runs,
        "rules": trial.rule_runs(c, app, execution_id),
        # Includes any rollback's own rule results.
        "rules_by_execution": {e["pipelineExecutionId"]: trial.rule_runs(c, app, e["pipelineExecutionId"]) for e in runs},
        "live_code": live_code(c, app),
        "state": c["codepipeline"].get_pipeline_state(name=app)["stageStates"],
        "alias_version": c["lambda"].get_alias(FunctionName=app, Name="live")["FunctionVersion"],
        "log_invocations": trial.invocations(c, app),
    }
    if cfg.get("check"):
        # Only the lines the check prints itself. They hold field names and results, never event values.
        shot["check_log"] = [m for p in ("SHAPE", "MODE", "RESULT", "REPORTED")
                             for m in log_messages(c, f"/aws/lambda/{name}-chk-{case}", p)]
    else:
        shot["alarm"] = c["cloudwatch"].describe_alarms(AlarmNames=[app])["MetricAlarms"]
        shot["alarm_history"] = c["cloudwatch"].describe_alarm_history(
            AlarmName=app, HistoryItemType="StateUpdate")["AlarmHistoryItems"]
    return shot


def call_live(c, app):
    r = c["lambda"].invoke(FunctionName=app, Qualifier="live", Payload=b"{}")
    r["Payload"].read()
    return {"version": r.get("ExecutedVersion"), "function_error": r.get("FunctionError")}


def wait_for_new_version(c, app, before, timeout=300):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = c["lambda"].get_alias(FunctionName=app, Name="live")["FunctionVersion"]
        if v != before:
            return v
        time.sleep(2)
    raise TimeoutError("live didn't move to a new version")


def release(c, name, case, kind, raw):
    app = f"{name}-{case}"
    before = c["lambda"].get_alias(FunctionName=app, Name="live")["FunctionVersion"]
    code_before = live_code(c, app)
    c["s3"].put_object(Bucket=name, Key=f"source/{case}.zip", Body=trial.package(kind))
    ex = c["codepipeline"].start_pipeline_execution(name=app)["pipelineExecutionId"]
    traffic = []
    if case == "traffic" and kind == "broken":
        wait_for_new_version(c, app, before)
        traffic = [call_live(c, app) for _ in range(5)]
    try:
        # A check that never reports can take about 20 minutes to fail. Allow for that twice, in case a rollback waits too.
        trial.wait_until_idle(c, app, ex, timeout=3600)
        label = f"{case}-{kind}"
    except TimeoutError:
        label = f"{case}-{kind}-TIMED-OUT"  # keep the evidence, then still fail the case
        raise
    finally:
        shot = {"live_before": before, "code_before": code_before, "test_calls": traffic,
                **snapshot(c, name, case, ex)}
        trial.save(raw, label if "label" in locals() else f"{case}-{kind}-ERROR", shot)
    return shot


def set_check_mode(c, name, case, mode):
    """Changes the check function's setting, not the pipeline, so rollback targets stay valid."""
    fn = f"{name}-chk-{case}"
    env = c["lambda"].get_function_configuration(FunctionName=fn)["Environment"]["Variables"]
    c["lambda"].update_function_configuration(FunctionName=fn, Environment={"Variables": {**env, "MODE": mode}})
    c["lambda"].get_waiter("function_updated_v2").wait(FunctionName=fn)


def wait_for_ok(c, app, raw, timeout=420):
    """The warm case only means something if the alarm was OK first. Save what was seen, and stop if it never got there."""
    end = time.monotonic() + timeout
    while True:
        alarms = c["cloudwatch"].describe_alarms(AlarmNames=[app])["MetricAlarms"]
        if alarms and alarms[0]["StateValue"] == "OK":
            trial.save(raw, "warm-alarm-before-broken", alarms)
            return
        if time.monotonic() >= end:
            trial.save(raw, "warm-alarm-NOT-OK", alarms)
            raise RuntimeError("the warm alarm never reached OK, so the broken release was not started")
        time.sleep(10)


def run_case(c, name, case, raw):
    app = f"{name}-{case}"
    trial.save(raw, f"{case}-first-automatic-run", trial.wait_until_idle(c, app))
    release(c, name, case, "good", raw)
    if case == "warm":
        # Give the alarm real data first, so it isn't a new alarm with no history.
        for _ in range(3):
            call_live(c, app)
        wait_for_ok(c, app, raw)
    if case == "checkcrash":
        set_check_mode(c, name, case, "crash")
    if case == "checkcrash":
        # Ship a GOOD version while the check is broken, so only the check's failure can stop it.
        (raw / f"{case}-good.json").rename(raw / f"{case}-baseline.json")
        release(c, name, case, "good", raw)
    else:
        release(c, name, case, "broken", raw)
    trial.save(raw, f"{case}-final-live-call", call_live(c, app))


def work_for(cases):
    def work(c, name, raw):
        tags = [{"Key": "project", "Value": PROJECT}, {"Key": "owner", "Value": os.environ["OWNER_TAG"]},
                {"Key": "run-id", "Value": name.removeprefix(PREFIX)}]
        body = build(cases)
        (raw / "template.json").write_text(body + "\n")
        c["cloudformation"].create_stack(
            StackName=name, TemplateBody=body, Tags=tags, Capabilities=["CAPABILITY_IAM"],
            Parameters=[{"ParameterKey": "Name", "ParameterValue": name}])
        c["cloudformation"].get_waiter("stack_create_complete").wait(
            StackName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 180})
        errors = {}
        with ThreadPoolExecutor(len(cases)) as pool:
            jobs = {k: pool.submit(run_case, c, name, k, raw) for k in cases}
            for k, job in jobs.items():
                try:
                    job.result()
                except Exception as e:  # keep the other cases, and report this one
                    errors[k] = f"{type(e).__name__}: {e}"
        # Error messages can contain ARNs, so mask account IDs before saving.
        trial.save(raw, "case-errors", {k: re.sub(r"\d{12}", "<ACCOUNT>", v) for k, v in errors.items()})
        print("cases:", {k: errors[k].split(":")[0] if k in errors else "saved" for k in cases})
        return 4 if errors else 0
    return work


if __name__ == "__main__":
    chosen = sys.argv[2:]
    if not chosen or set(chosen) - set(CASES):
        sys.exit("choose from: " + " ".join(CASES))
    sys.exit(trial.main(sys.argv[1], work_for(chosen)))
