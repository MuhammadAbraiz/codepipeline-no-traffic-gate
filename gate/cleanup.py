"""Delete one run's resources, and check for leftovers from any run.

Usage: RUN_ID=<id> python -m gate.cleanup down|leftovers
"""
import sys

from botocore.exceptions import BotoCoreError, ClientError

from gate.aws import PREFIX, PROJECT, make_clients, run_name


def find_stack(c, name):
    try:
        return c["cloudformation"].describe_stacks(StackName=name)["Stacks"][0]
    except ClientError as e:
        if "does not exist" in e.response["Error"].get("Message", ""):
            return None
        raise


def empty_bucket(s3, bucket):
    try:
        for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket):
            for o in page.get("Versions", []) + page.get("DeleteMarkers", []):
                s3.delete_object(Bucket=bucket, Key=o["Key"], VersionId=o["VersionId"])
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchBucket":
            raise


def log_groups(c):
    pages = c["logs"].get_paginator("describe_log_groups").paginate()
    return [g["logGroupName"] for p in pages for g in p["logGroups"] if PREFIX in g["logGroupName"]]


def down(c, name):
    stack = find_stack(c, name)
    if stack:
        tags = {t["Key"]: t["Value"] for t in stack.get("Tags", [])}
        if tags.get("project") != PROJECT or tags.get("run-id") != name.removeprefix(PREFIX):
            raise RuntimeError("This stack isn't from this run. Not deleting it.")
        resources = c["cloudformation"].describe_stack_resources(StackName=name)["StackResources"]
        for r in resources:
            if r["ResourceType"] == "AWS::S3::Bucket" and r.get("PhysicalResourceId") \
                    and r["ResourceStatus"] != "DELETE_COMPLETE":
                empty_bucket(c["s3"], r["PhysicalResourceId"])
        c["cloudformation"].delete_stack(StackName=name)
        c["cloudformation"].get_waiter("stack_delete_complete").wait(
            StackName=name, WaiterConfig={"Delay": 5, "MaxAttempts": 120})
    # CodePipeline can create this log group outside the stack.
    for group in log_groups(c):
        if group.rsplit("/", 1)[-1].startswith(name):  # the full test adds "-<case>" to this run's name
            c["logs"].delete_log_group(logGroupName=group)


def leftovers(c):
    """Return (all clear, report). Anything that can't be checked counts as a problem."""
    def pages(svc, op, key, field, **kw):
        return lambda: [x if field is None else x[field]
                        for p in c[svc].get_paginator(op).paginate(**kw) for x in p.get(key, [])]
    checks = {
        "stacks": lambda: [s["StackName"] for p in c["cloudformation"].get_paginator("list_stacks").paginate()
                           for s in p["StackSummaries"] if s["StackStatus"] != "DELETE_COMPLETE"],
        "buckets": pages("s3", "list_buckets", "Buckets", "Name"),
        "functions": pages("lambda", "list_functions", "Functions", "FunctionName"),
        "pipelines": pages("codepipeline", "list_pipelines", "pipelines", "name"),
        "alarms": pages("cloudwatch", "describe_alarms", "MetricAlarms", "AlarmName", AlarmNamePrefix=PREFIX),
        "roles": pages("iam", "list_roles", "Roles", "RoleName"),
        "log groups": lambda: log_groups(c),
    }
    ok, report = True, {}
    for label, check in checks.items():
        try:
            found = [n for n in check() if PREFIX in n]
            report[label] = found or "none"
            ok = ok and not found
        except (BotoCoreError, ClientError) as e:
            report[label] = f"CHECK FAILED ({type(e).__name__})"
            ok = False
    return ok, report


if __name__ == "__main__":
    command = sys.argv[1]
    if command not in ("down", "leftovers"):
        sys.exit("use down or leftovers")
    clients = make_clients()
    if command == "down":
        down(clients, run_name())
    clear, found = leftovers(clients)
    for label, names in found.items():
        print(f"{label}: {names}")
    sys.exit(0 if clear else 1)
