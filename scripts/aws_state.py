"""Read/write ACIA stack outputs and small AWS helpers (no secrets printed)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from common import PROJECT_ROOT, utc_now, write_json

STACK_NAME = "corp-intel-poc-data"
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
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    outputs = data.get("outputs", data)
    return {str(k): str(v) for k, v in outputs.items()}


def require_outputs(outputs: dict[str, str], keys: tuple[str, ...] = REQUIRED_OUTPUTS) -> None:
    missing = [k for k in keys if not outputs.get(k)]
    if missing:
        raise KeyError(f"stack outputs missing required keys: {missing}")
