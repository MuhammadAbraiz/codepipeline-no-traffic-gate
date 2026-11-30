"""The full-test roles must allow only what's in IAM-PROPOSALS.md and the plan."""
import json

from gate.full_template import CASES, build

T = json.loads(build(list(CASES)))
ROLES = {k: v["Properties"] for k, v in T["Resources"].items() if v["Type"] == "AWS::IAM::Role"}


def statements(role):
    return ROLES[role]["Policies"][0]["PolicyDocument"]["Statement"]


def test_exactly_three_roles_and_no_other_iam():
    assert set(ROLES) == {"AppRole", "PipelineRole", "CheckRole"}
    assert [r["Type"] for r in T["Resources"].values() if r["Type"].startswith("AWS::IAM::")] == ["AWS::IAM::Role"] * 3
    assert not any("ManagedPolicyArns" in r for r in ROLES.values())


def test_one_service_per_role():
    who = {k: r["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] for k, r in ROLES.items()}
    assert who == {"AppRole": {"Service": "lambda.amazonaws.com"}, "CheckRole": {"Service": "lambda.amazonaws.com"},
                   "PipelineRole": {"Service": "codepipeline.amazonaws.com"}}


def test_check_role_actions():
    actions = {a for s in statements("CheckRole") for a in s["Action"]}
    assert actions == {"logs:CreateLogStream", "logs:PutLogEvents", "lambda:InvokeFunction",
                       "codepipeline:PutJobSuccessResult", "codepipeline:PutJobFailureResult"}


def test_app_role_actions():
    assert {a for s in statements("AppRole") for a in s["Action"]} == {"logs:CreateLogStream", "logs:PutLogEvents"}


PUT_JOB = ["codepipeline:PutJobSuccessResult", "codepipeline:PutJobFailureResult"]


def test_only_reporting_a_check_result_uses_star():
    stars = [(role, s["Action"]) for role in ROLES for s in statements(role) if "*" in s["Resource"]]
    assert stars == [("CheckRole", PUT_JOB)]


def test_every_other_resource_is_this_run_except_reading_alarms():
    for role in ROLES:
        for s in statements(role):
            if s["Action"] == PUT_JOB:
                continue
            for r in s["Resource"]:
                text = r["Fn::Sub"]
                if s["Action"] == ["cloudwatch:DescribeAlarms"]:
                    assert text.endswith(":alarm:*")
                else:
                    assert "${Name}" in text and "*" not in text.replace(":*", "").replace("/*", "")


def test_pipeline_can_invoke_only_check_functions():
    s = [s for s in statements("PipelineRole") if "lambda:InvokeFunction" in s["Action"]]
    assert len(s) == 1 and all("${Name}-chk-" in r["Fn::Sub"] for r in s[0]["Resource"])


def test_check_functions_cannot_invoke_each_other():
    s = [s for s in statements("CheckRole") if "lambda:InvokeFunction" in s["Action"]][0]
    assert not any("-chk-" in r["Fn::Sub"] for r in s["Resource"])
