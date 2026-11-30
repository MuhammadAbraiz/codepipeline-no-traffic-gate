"""Build the full-test template: one function, alarm and pipeline per case, and exactly three roles."""
import json

CHECK_CODE = '''import json, os
import boto3

def shape(value, depth=0):
    """Field names only. The event can contain credentials, so never log its values."""
    if isinstance(value, dict) and depth < 5:
        return {k: shape(v, depth + 1) for k, v in value.items()}
    return type(value).__name__

def check():
    r = boto3.client("lambda").invoke(FunctionName=os.environ["TARGET"], Qualifier="live", Payload=b"{}")
    body = r["Payload"].read().decode()
    ok = r.get("FunctionError") is None and json.loads(body).get("statusCode") == 200
    print("RESULT " + json.dumps({"ok": ok, "version": r.get("ExecutedVersion")}))
    return ok

def handler(event, context):
    mode = os.environ["MODE"]
    print("SHAPE " + json.dumps(shape(event)))
    print("MODE " + mode)
    if mode == "crash":  # stops before it can report a result
        raise RuntimeError("the check itself failed")
    job, cp = event["CodePipeline.job"]["id"], boto3.client("codepipeline")
    if check():
        cp.put_job_success_result(jobId=job)
        print("REPORTED success")
    else:
        cp.put_job_failure_result(jobId=job, failureDetails={
            "type": "JobFailed", "message": "the live version gave a bad response"})
        print("REPORTED failure")
'''

# case: alarm settings, or a Lambda check. "wait" is WaitTime in minutes.
CASES = {
    "missing": {"missing": "missing"},
    "notbreaching": {"missing": "notBreaching"},
    "breaching": {"missing": "breaching"},
    "ignore": {"missing": "ignore"},
    "warm": {"missing": "missing"},
    "states": {"missing": "missing", "states": "ALARM,INSUFFICIENT_DATA"},
    "traffic": {"missing": "missing", "wait": "4"},
    "check": {"check": True},
    "checkcrash": {"check": True},
}


def sub(s):
    return {"Fn::Sub": s}


def arn(s):
    return sub("arn:${AWS::Partition}:" + s)


def trust(service, **condition):
    s = {"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole"}
    if condition:
        s["Condition"] = condition
    return {"Version": "2012-10-17", "Statement": [s]}


def role(service, statements, **condition):
    return {"Type": "AWS::IAM::Role", "Properties": {
        "AssumeRolePolicyDocument": trust(service, **condition),
        "Policies": [{"PolicyName": "run", "PolicyDocument": {"Version": "2012-10-17", "Statement": statements}}]}}


def allow(actions, resources):
    return {"Effect": "Allow", "Action": actions, "Resource": resources}


def log_arn(group):
    return arn("logs:${AWS::Region}:${AWS::AccountId}:log-group:" + group)


def function_arn(name):
    return arn("lambda:${AWS::Region}:${AWS::AccountId}:function:" + name)


def build(cases):
    checks = [k for k in cases if CASES[k].get("check")]
    apps = ["${Name}-" + k for k in cases]
    check_names = ["${Name}-chk-" + k for k in checks]
    same_account = {"StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}}}
    res = {
        "Bucket": {"Type": "AWS::S3::Bucket", "Properties": {
            "BucketName": {"Ref": "Name"}, "VersioningConfiguration": {"Status": "Enabled"},
            "PublicAccessBlockConfiguration": {k: True for k in (
                "BlockPublicAcls", "BlockPublicPolicy", "IgnorePublicAcls", "RestrictPublicBuckets")}}},
        "AppRole": role("lambda.amazonaws.com", [
            allow(["logs:CreateLogStream", "logs:PutLogEvents"], [log_arn(f"/aws/lambda/{a}:*") for a in apps])]),
        "PipelineRole": role("codepipeline.amazonaws.com", [
            allow(["s3:GetBucketVersioning", "s3:GetBucketLocation", "s3:GetBucketAcl", "s3:ListBucket"],
                  [arn("s3:::${Name}")]),
            allow(["s3:GetObject", "s3:GetObjectVersion", "s3:PutObject"], [arn("s3:::${Name}/*")]),
            allow(["lambda:GetAlias", "lambda:GetFunctionConfiguration", "lambda:GetProvisionedConcurrencyConfig",
                   "lambda:PublishVersion", "lambda:UpdateAlias", "lambda:UpdateFunctionCode"],
                  [function_arn(a + s) for a in apps for s in ("", ":*")]),
            # The alarm rule calls DescribeAlarms on alarm:* (trial-1).
            allow(["cloudwatch:DescribeAlarms"], [arn("cloudwatch:${AWS::Region}:${AWS::AccountId}:alarm:*")]),
            allow(["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                  [log_arn(f"/aws/codepipeline/{a}{s}") for a in apps for s in ("", ":*")]),
            *([allow(["lambda:InvokeFunction"], [function_arn(n) for n in check_names])] if checks else []),
        ], **same_account),
    }
    if checks:
        res["CheckRole"] = role("lambda.amazonaws.com", [
            allow(["logs:CreateLogStream", "logs:PutLogEvents"], [log_arn(f"/aws/lambda/{n}:*") for n in check_names]),
            allow(["lambda:InvokeFunction"], [function_arn("${Name}-" + k + s) for k in checks for s in ("", ":*")]),
            # The rule waits for this call (probe-check-1). AWS's sample policy uses "*" for these two actions.
            allow(["codepipeline:PutJobSuccessResult", "codepipeline:PutJobFailureResult"], ["*"]),
        ])
    for k in cases:
        res.update(case_resources(k, CASES[k]))
    return json.dumps({"AWSTemplateFormatVersion": "2010-09-09", "Description": "Full test of release checks with no traffic",
                       "Parameters": {"Name": {"Type": "String", "AllowedPattern": "^no-traffic-gate-[0-9a-f]{12}$"}},
                       "Resources": res}, indent=1)


def case_resources(k, cfg):
    i, app = "".join(x.capitalize() for x in k.split("-")), "${Name}-" + k
    out = {
        i + "Logs": {"Type": "AWS::Logs::LogGroup", "Properties": {
            "LogGroupName": sub("/aws/lambda/" + app), "RetentionInDays": 1}},
        i + "Function": {"Type": "AWS::Lambda::Function", "DependsOn": i + "Logs", "Properties": {
            "FunctionName": sub(app), "Runtime": "python3.13", "Handler": "index.handler", "Timeout": 5,
            "Role": {"Fn::GetAtt": ["AppRole", "Arn"]},
            "Code": {"ZipFile": 'def handler(event, context):\n    return {"statusCode": 200, "body": "initial"}\n'}}},
        i + "Version": {"Type": "AWS::Lambda::Version", "Properties": {"FunctionName": {"Ref": i + "Function"}}},
        i + "Alias": {"Type": "AWS::Lambda::Alias", "Properties": {
            "Name": "live", "FunctionName": {"Ref": i + "Function"},
            "FunctionVersion": {"Fn::GetAtt": [i + "Version", "Version"]}}},
    }
    deps = [i + "Alias"]
    if cfg.get("check"):
        chk = "${Name}-chk-" + k
        out[i + "CheckLogs"] = {"Type": "AWS::Logs::LogGroup", "Properties": {
            "LogGroupName": sub("/aws/lambda/" + chk), "RetentionInDays": 1}}
        out[i + "Check"] = {"Type": "AWS::Lambda::Function", "DependsOn": i + "CheckLogs", "Properties": {
            "FunctionName": sub(chk), "Runtime": "python3.13", "Handler": "index.handler", "Timeout": 20,
            "Role": {"Fn::GetAtt": ["CheckRole", "Arn"]}, "Code": {"ZipFile": CHECK_CODE},
            "Environment": {"Variables": {"MODE": "check", "TARGET": sub(app)}}}}
        deps.append(i + "Check")
        rule = {"Name": "Check", "RuleTypeId": {"Category": "Rule", "Owner": "AWS", "Provider": "LambdaInvoke",
                                                "Version": "1"},
                "Configuration": {"FunctionName": sub(chk)}}
    else:
        out[i + "Alarm"] = {"Type": "AWS::CloudWatch::Alarm", "Properties": {
            "AlarmName": sub(app), "Namespace": "AWS/Lambda", "MetricName": "Errors",
            "Dimensions": [{"Name": "FunctionName", "Value": sub(app)},
                           {"Name": "Resource", "Value": sub(app + ":live")}],
            "Statistic": "Sum", "Period": 60, "EvaluationPeriods": 1, "Threshold": 1,
            "ComparisonOperator": "GreaterThanOrEqualToThreshold", "TreatMissingData": cfg["missing"]}}
        deps.append(i + "Alarm")
        conf = {"AlarmName": sub(app), "WaitTime": cfg.get("wait", "1")}
        if cfg.get("states"):
            conf["AlarmStates"] = cfg["states"]
        rule = {"Name": "ErrorAlarm", "RuleTypeId": {"Category": "Rule", "Owner": "AWS",
                                                     "Provider": "CloudWatchAlarm", "Version": "1"},
                "Configuration": conf}

    def action(name, category, provider, **kw):
        return {"Name": name, "ActionTypeId": {"Category": category, "Owner": "AWS", "Provider": provider,
                                               "Version": "1"}, **kw}
    out[i + "Pipeline"] = {"Type": "AWS::CodePipeline::Pipeline", "DependsOn": deps, "Properties": {
        "Name": sub(app), "PipelineType": "V2", "ExecutionMode": "QUEUED",
        "RoleArn": {"Fn::GetAtt": ["PipelineRole", "Arn"]},
        "ArtifactStore": {"Type": "S3", "Location": {"Ref": "Bucket"}},
        "Stages": [
            {"Name": "Source", "Actions": [action("Source", "Source", "S3", OutputArtifacts=[{"Name": "App"}],
             Configuration={"S3Bucket": {"Ref": "Bucket"}, "S3ObjectKey": f"source/{k}.zip",
                            "PollForSourceChanges": "false"})]},
            {"Name": "Deploy", "Actions": [action("Deploy", "Deploy", "Lambda", InputArtifacts=[{"Name": "App"}],
             Configuration={"FunctionName": sub(app), "FunctionAlias": "live", "DeployStrategy": "AllAtOnce"})],
             "OnSuccess": {"Conditions": [{"Result": "ROLLBACK", "Rules": [rule]}]}}]}}
    return out
