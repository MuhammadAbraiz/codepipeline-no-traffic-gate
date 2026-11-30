"""Safety checks, the run ID and AWS clients."""
import os
import re

import boto3
from botocore.config import Config

REGION = "us-west-2"
PREFIX = "no-traffic-gate-"
PROJECT = "codepipeline-no-traffic-gate"
SERVICES = ("sts", "s3", "lambda", "cloudwatch", "codepipeline", "cloudformation", "logs", "iam")


def run_name():
    run_id = os.environ.get("RUN_ID", "")
    if not re.fullmatch(r"[0-9a-f]{12}", run_id):
        raise RuntimeError("Set RUN_ID to 12 hex characters")
    return PREFIX + run_id


def make_clients():
    if os.environ.get("CONFIRM_REAL_AWS") != "yes":
        raise RuntimeError("Real AWS costs money. Set CONFIRM_REAL_AWS=yes to continue")
    expected = os.environ.get("EXPECTED_ACCOUNT_ID", "")
    if not re.fullmatch(r"\d{12}", expected):
        raise RuntimeError("Set EXPECTED_ACCOUNT_ID to the 12-digit test account ID")
    if any(k.startswith("AWS_ENDPOINT_URL") for k in os.environ):
        raise RuntimeError("An AWS endpoint override is set")
    cfg = Config(retries={"mode": "standard", "total_max_attempts": 4}, ignore_configured_endpoint_urls=True)
    session = boto3.Session(region_name=REGION)
    clients = {s: session.client(s, config=cfg) for s in SERVICES}
    if clients["sts"].get_caller_identity()["Account"] != expected:
        raise RuntimeError("These credentials are for a different AWS account")
    return clients


def require_create_approval():
    """Needed to create resources. Cleanup must still work without it."""
    if os.environ.get("IAM_ROLES_APPROVED") != "yes":
        raise RuntimeError("The stack creates IAM roles. Get approval, then set IAM_ROLES_APPROVED=yes")
    if not os.environ.get("OWNER_TAG"):
        raise RuntimeError("Set OWNER_TAG")
