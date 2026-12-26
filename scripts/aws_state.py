"""Read/write ACIA stack outputs and small AWS/CDK helpers (no secrets printed)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from common import PROJECT_ROOT, redact_aws_text, utc_now, write_json

STACK_NAME = "corp-intel-poc-data"
CDK_STACK_ID = "PocDataStack"
INFRA_DIR = PROJECT_ROOT / "infra"
STACK_OUTPUTS_PATH = PROJECT_ROOT / "artifacts" / "stack-outputs.json"

REQUIRED_OUTPUTS = (
    "RawBucketName",
    "KbBucketName",
    "TableBucketName",
    "TableBucketArn",
    "GlueS3TablesCatalogArn",
    "DynamoDbTableName",
    "DynamoDbTableArn",
    "GlueDatabaseName",
    "GlueConnectionName",
    "GlueConnectionArn",
    "KnowledgeBaseId",
    "KnowledgeBaseArn",
    "PublicDataSourceId",
    "RestrictedDataSourceId",
    "KbRoleArn",
    "ContextKbIngestRoleArn",
    "ContextGlueIngestRoleArn",
    "ContextDataAccessRoleArn",
)


def fetch_and_save_stack_outputs(session, stack_name: str = STACK_NAME, output_path: Path = STACK_OUTPUTS_PATH) -> dict[str, str]:
    cfn = session.client("cloudformation")
    try:
        resp = cfn.describe_stacks(StackName=stack_name)
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        raise RuntimeError(f"stack {stack_name} not available ({code}); deploy it first with `make up`") from exc
    stacks = resp.get("Stacks", [])
    if not stacks:
        raise RuntimeError(f"stack {stack_name} not found")
    stack = stacks[0]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", []) if "OutputKey" in o}
    write_json(
        output_path,
        {
            "stack_name": stack_name,
            "stack_status": stack.get("StackStatus"),
            "fetched_at": utc_now(),
            "outputs": outputs,
        },
    )
    return outputs


def load_stack_outputs(path: Path = STACK_OUTPUTS_PATH) -> dict[str, str]:
    if not path.exists():
        raise FileNotFoundError(
            f"missing {path}; run `python scripts/up.py --apply` or deploy the stack and export outputs first"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    outputs = data.get("outputs", data)
    return {str(k): str(v) for k, v in outputs.items()}


def get_stack(cfn, stack_name: str) -> dict | None:
    """Return a CloudFormation stack dict, or None when the stack does not exist."""
    try:
        stacks = cfn.describe_stacks(StackName=stack_name).get("Stacks", [])
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
        if code == "ValidationError" or "does not exist" in str(exc):
            return None
        raise
    return stacks[0] if stacks else None


def require_outputs(outputs: dict[str, str], keys: tuple[str, ...] = REQUIRED_OUTPUTS) -> None:
    missing = [k for k in keys if not outputs.get(k)]
    if missing:
        raise KeyError(f"stack outputs missing required keys: {missing}")


def cdk_env(region: str, profile: str | None, overrides: dict[str, str | None] | None = None) -> dict[str, str]:
    """Base CDK environment; None values in overrides remove the variable."""
    env = os.environ.copy()
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["AWS_DEFAULT_REGION"] = region
    env["CDK_DEFAULT_REGION"] = region
    env.pop("CDK_DEFAULT_ACCOUNT", None)
    for key, value in (overrides or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def run_cdk_cli(action: str, stack_id: str, *, env: dict[str, str], label: str, tail_lines: int = 25) -> None:
    """Run local CDK deploy/destroy for one stack via node and infra/node_modules."""
    cdk_bin = INFRA_DIR / "node_modules" / "aws-cdk" / "bin" / "cdk"
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node executable not found in PATH")
    if not cdk_bin.exists():
        raise RuntimeError(f"CDK CLI not found at {cdk_bin}; run `npm ci` in acia/infra")
    if action == "deploy":
        cmd = [node, str(cdk_bin), "deploy", stack_id, "--require-approval", "never", "--output", "cdk.out"]
    elif action == "destroy":
        cmd = [node, str(cdk_bin), "destroy", stack_id, "--force", "--output", "cdk.out"]
    else:
        raise ValueError(action)
    print(f"Running CDK {action} for {label}...")
    proc = subprocess.run(
        cmd, cwd=str(INFRA_DIR), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    tail = "\n".join(combined.splitlines()[-tail_lines:])
    if proc.returncode != 0:
        print(redact_aws_text(tail))
        raise RuntimeError(f"cdk {action} failed with exit code {proc.returncode}")
    print(f"CDK {action} completed.")
