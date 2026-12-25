from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))
import toggle_tracing as tt  # noqa: E402


class FakeXray:
    def __init__(self, destination: str = "XRay"):
        self.destination = destination
        self.updates: list[str] = []

    def get_trace_segment_destination(self):
        return {"Destination": self.destination, "Status": "ACTIVE"}

    def update_trace_segment_destination(self, Destination: str):  # noqa: N803
        self.updates.append(Destination)
        self.destination = Destination
        return {"Destination": self.destination, "Status": "ACTIVE"}


class FakeLogs:
    def __init__(self, policies: dict[str, str] | None = None, log_groups: set[str] | None = None):
        self.policies = dict(policies or {})
        self.log_groups = set(log_groups or set())
        self.deleted_groups: list[str] = []

    def describe_resource_policies(self, **kwargs):
        return {"resourcePolicies": [{"policyName": n} for n in self.policies]}

    def put_resource_policy(self, policyName: str, policyDocument: str):  # noqa: N803
        self.policies[policyName] = policyDocument
        return {"resourcePolicy": {"policyName": policyName}}

    def delete_resource_policy(self, policyName: str):  # noqa: N803
        self.policies.pop(policyName, None)
        return {}

    def describe_log_groups(self, logGroupNamePrefix: str = "", **kwargs):  # noqa: N803
        groups = [g for g in self.log_groups if g.startswith(logGroupNamePrefix) or logGroupNamePrefix.startswith(g)]
        return {"logGroups": [{"logGroupName": g} for g in groups]}

    def delete_log_group(self, logGroupName: str):  # noqa: N803
        self.deleted_groups.append(logGroupName)
        self.log_groups.discard(logGroupName)
        return {}


def _write_pre_state(root: Path, destination: str = "XRay") -> None:
    path = root / tt.PRE_STATE_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"source": "preflight_checks", "region": "us-east-1", "destination": destination, "status": "ACTIVE"}),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("pre", "current", "expected"),
    [
        ("XRay", "XRay", "enable"),
        ("XRay", "CloudWatchLogs", "noop-already-enabled"),
        ("CloudWatchLogs", "CloudWatchLogs", "leave-account-setting"),
        ("CloudWatchLogs", "XRay", "leave-account-setting"),
    ],
)
def test_plan_on(pre: str, current: str, expected: str) -> None:
    assert tt.plan_on(pre, current) == expected


@pytest.mark.parametrize(
    ("pre", "current", "expected"),
    [
        ("XRay", "CloudWatchLogs", "disable"),
        ("XRay", "XRay", "noop-already-off"),
        ("CloudWatchLogs", "CloudWatchLogs", "leave-account-setting"),
        ("CloudWatchLogs", "XRay", "leave-account-setting"),
    ],
)
def test_plan_off(pre: str, current: str, expected: str) -> None:
    assert tt.plan_off(pre, current) == expected


def test_resource_policy_shape_matches_docs() -> None:
    policy = tt.build_resource_policy("us-east-1", "111122223333")
    stmt = policy["Statement"][0]
    assert stmt["Principal"] == {"Service": "xray.amazonaws.com"}
    assert stmt["Action"] == "logs:PutLogEvents"
    assert "log-group:aws/spans:*" in stmt["Resource"][0]
    assert "log-group:/aws/application-signals/data:*" in stmt["Resource"][1]
    assert stmt["Condition"]["StringEquals"]["aws:SourceAccount"] == "111122223333"
    assert tt.SPANS_LOG_GROUP == "aws/spans"


def test_enable_dry_run_does_not_mutate(tmp_path: Path) -> None:
    _write_pre_state(tmp_path)
    logs, xray = FakeLogs(), FakeXray()
    rc, state = tt.apply_on(
        logs_client=logs,
        xray_client=xray,
        account_id="111122223333",
        region="us-east-1",
        pre_dest="XRay",
        apply=False,
        wait_seconds=0,
        root=tmp_path,
    )
    assert rc == 0
    assert xray.destination == "XRay"
    assert logs.policies == {}
    assert state["last_on_action"] == "enable"
    assert not (tmp_path / tt.STATE_REL).exists()


def test_enable_then_disable_round_trip(tmp_path: Path) -> None:
    _write_pre_state(tmp_path)
    logs = FakeLogs(log_groups={tt.APP_SIGNALS_LOG_GROUP})
    xray = FakeXray()
    rc, state = tt.apply_on(
        logs_client=logs,
        xray_client=xray,
        account_id="111122223333",
        region="us-east-1",
        pre_dest="XRay",
        apply=True,
        wait_seconds=0,
        root=tmp_path,
    )
    assert rc == 0
    assert xray.destination == "CloudWatchLogs"
    assert tt.POLICY_NAME in logs.policies
    assert state["created_resource_policy"] is True
    assert state["preexisting_log_groups"] == [tt.APP_SIGNALS_LOG_GROUP]
    assert (tmp_path / tt.STATE_REL).exists()

    rc, post = tt.apply_off(
        logs_client=logs,
        xray_client=xray,
        region="us-east-1",
        pre_dest="XRay",
        apply=True,
        wait_seconds=0,
        root=tmp_path,
        delete_owned_log_groups=True,
    )
    assert rc == 0
    assert xray.destination == "XRay"
    assert tt.POLICY_NAME not in logs.policies
    # Only the spans group was absent before enabling; the pre-existing signals group is untouched.
    assert logs.deleted_groups == [tt.SPANS_LOG_GROUP]
    assert post["last_off_action"] == "disable"
    assert post["created_resource_policy"] is False


def test_off_leaves_account_alone_when_preexisting_on(tmp_path: Path) -> None:
    _write_pre_state(tmp_path, "CloudWatchLogs")
    logs, xray = FakeLogs(policies={tt.POLICY_NAME: "{}"}), FakeXray("CloudWatchLogs")
    rc, state = tt.apply_off(
        logs_client=logs,
        xray_client=xray,
        region="us-east-1",
        pre_dest="CloudWatchLogs",
        apply=True,
        wait_seconds=0,
        root=tmp_path,
    )
    assert rc == 0
    assert xray.destination == "CloudWatchLogs"
    assert xray.updates == []
    assert tt.POLICY_NAME in logs.policies
    assert state["last_off_action"] == "leave-account-setting"


def test_on_leaves_account_alone_when_preexisting_on(tmp_path: Path) -> None:
    _write_pre_state(tmp_path, "CloudWatchLogs")
    logs, xray = FakeLogs(), FakeXray("CloudWatchLogs")
    rc, state = tt.apply_on(
        logs_client=logs,
        xray_client=xray,
        account_id="111122223333",
        region="us-east-1",
        pre_dest="CloudWatchLogs",
        apply=True,
        wait_seconds=0,
        root=tmp_path,
    )
    assert rc == 0
    assert xray.updates == []
    assert logs.policies == {}
    assert state["last_on_action"] == "leave-account-setting"


def test_load_pre_state_requires_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        tt.load_pre_state(tmp_path)
