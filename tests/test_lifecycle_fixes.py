"""Offline regression tests for preflight/teardown/context/agentcore lifecycle bugs.

Uses fake boto3 sessions and monkeypatched subprocess only; makes no AWS calls.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import agentcore_deploy
import common
import context_provision as cp
import preflight_checks
import run_agentcore_eval as rae
import teardown


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
class _FakePaginator:
    def __init__(self, pages):
        self._pages = pages

    def paginate(self, **kwargs):
        yield from self._pages


class _PreflightFakeClient:
    def __init__(self, service: str):
        self.service = service

    def get_caller_identity(self):
        return {
            "Account": "111122223333",
            "Arn": "arn:aws:sts::111122223333:assumed-role/ExampleRole/session",
        }

    def get_trace_segment_destination(self):
        return {"Destination": "XRay", "Status": "ACTIVE"}

    def describe_resource_policies(self, **kwargs):
        return {"resourcePolicies": []}

    def get_catalog_discovery(self):
        return {"Mode": "OPTED_OUT"}

    def get_paginator(self, name):
        return _FakePaginator([])

    def __getattr__(self, name):
        def _unhandled(**kwargs):
            raise RuntimeError(f"fake offline stub for {self.service}.{name}")

        return _unhandled


class _PreflightFakeSession:
    region_name = "us-east-1"

    def __init__(self):
        self._clients = {}

    def client(self, service, **kwargs):
        if service not in self._clients:
            self._clients[service] = _PreflightFakeClient(service)
        return self._clients[service]


def test_preflight_collect_and_main_write_scrubbed_pre_states(tmp_path: Path, monkeypatch):
    fake = _PreflightFakeSession()
    report, pre = preflight_checks.collect(fake)
    assert report["region"] == "us-east-1"
    assert report["checks"]["tracing"]["value"]["destination"] == "XRay"
    assert pre["destination"] == "XRay"

    seen = {}

    def fake_session_factory(region, profile=None):
        seen["region"], seen["profile"] = region, profile
        return fake

    monkeypatch.setattr(common, "make_boto3_session", fake_session_factory)
    outdir = tmp_path / "artifacts" / "preflight"
    rc = preflight_checks.main(
        ["--region", "us-east-1", "--profile", "operator-test", "--output-dir", str(outdir)]
    )
    assert rc == 0
    assert seen == {"region": "us-east-1", "profile": "operator-test"}
    saved_pre = json.loads((outdir / "tracing-pre-state.json").read_text(encoding="utf-8"))
    assert saved_pre["destination"] == "XRay"
    glue_pre_path = tmp_path / "artifacts" / "context" / "glue-discovery-pre-state.json"
    saved_glue = json.loads(glue_pre_path.read_text(encoding="utf-8"))
    assert saved_glue["mode"] == "OPTED_OUT"


# ---------------------------------------------------------------------------
# Teardown verification and Glue discovery pre-state
# ---------------------------------------------------------------------------
class _TeardownFakeClient:
    def __init__(self, service: str, stacks_present: bool):
        self.service = service
        self.stacks_present = stacks_present

    def get_paginator(self, name):
        return _FakePaginator([{}])

    def describe_stacks(self, StackName):
        if self.stacks_present:
            return {"Stacks": [{"StackStatus": "CREATE_COMPLETE"}]}
        raise RuntimeError(f"ValidationError: Stack with id {StackName} does not exist")

    def __getattr__(self, name):
        def _call(**kwargs):
            empty_keys = {
                "list_buckets": "Buckets",
                "list_table_buckets": "tableBuckets",
                "list_tables": "TableNames",
                "get_connections": "ConnectionList",
                "get_databases": "DatabaseList",
                "list_knowledge_bases": "knowledgeBaseSummaries",
                "list_gateways": "items",
                "list_harnesses": "harnesses",
                "list_policy_engines": "policyEngines",
                "describe_log_groups": "logGroups",
            }
            if name in empty_keys:
                return {empty_keys[name]: []}
            if name == "list_distributions":
                return {"DistributionList": {"Items": []}}
            raise AssertionError(f"unexpected call {self.service}.{name}")

        return _call


class _TeardownFakeSession:
    def __init__(self, stacks_present: bool):
        self.stacks_present = stacks_present
        self.cloudformation = _TeardownFakeClient("cloudformation", stacks_present)

    def client(self, service, **kwargs):
        if service == "cloudformation":
            return self.cloudformation
        return _TeardownFakeClient(service, self.stacks_present)


@pytest.mark.parametrize("stacks_present", [True, False])
def test_teardown_verify_clean_checks_cloudformation_stacks(monkeypatch, stacks_present: bool):
    monkeypatch.setattr(teardown, "verify_context_clean", lambda c: {"context_clean": True})
    result = teardown.verify_clean(_TeardownFakeSession(stacks_present))
    assert result["verification_errors"] == {}
    assert result["agentcore_stack_present"] is stacks_present
    assert result["web_stack_present"] is stacks_present
    assert result["clean"] is (not stacks_present)


@pytest.mark.parametrize("key", ["mode", "Mode"])
def test_teardown_glue_post_state_accepts_both_key_cases(tmp_path: Path, key: str):
    pre_path = tmp_path / "glue-pre.json"
    pre_path.write_text(json.dumps({key: "OPTED_OUT"}), encoding="utf-8")

    class FakeGlue:
        def get_catalog_discovery(self):
            return {"Mode": "OPTED_OUT"}

    out = teardown.apply_glue_discovery_post_state(FakeGlue(), pre_path)
    assert out["ok"] is True and out["action"] == "noop-already-at-pre-state"


# ---------------------------------------------------------------------------
# context_provision CLI guards and read-only inspect
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "argv",
    [
        ["--apply", "--inspect-only"],  # default --stage all would otherwise run full mutating all
        ["--apply", "--import-only"],
        ["--import-only", "--stage", "ontology"],
        ["--stage", "grounding", "--import-only", "--inspect-only"],
    ],
)
def test_context_modifier_flags_rejected_before_clients(monkeypatch, argv):
    def forbidden_client(*args, **kwargs):
        raise AssertionError("client must not be created for invalid flag combinations")

    monkeypatch.setattr(cp, "make_context_client", forbidden_client)
    with pytest.raises(SystemExit) as exc:
        cp.main(argv)
    assert exc.value.code == 2


def test_context_inspect_without_apply_is_read_only(tmp_path: Path):
    state_path = tmp_path / "context-state.json"
    state_path.write_text(json.dumps({"agent_context": {"id": "ac-test-1"}}), encoding="utf-8")
    proposals_path = tmp_path / "proposals.json"
    calls: list[str] = []

    class FakeCtxClient:
        def list_curation_proposals(self, **kwargs):
            calls.append("list_curation_proposals")
            return {"items": []}

        def __getattr__(self, name):
            def _unexpected(**kwargs):
                calls.append(name)
                raise AssertionError(f"unexpected AWS call in inspect-only: {name}")

            return _unexpected

    p = cp.ContextProvisioner(
        FakeCtxClient(),
        region="us-east-1",
        outputs={},
        state_path=state_path,
        proposals_artifact=proposals_path,
        apply=False,
        sleep=lambda s: None,
        grounding_timeout=0.0,
    )
    out = p.stage_grounding(inspect_only=True)
    assert out == {"inspect_only": True, "pending": 0}
    assert calls == ["list_curation_proposals"]
    assert json.loads(proposals_path.read_text(encoding="utf-8"))["pending_count"] == 0


def test_context_main_dispatches_readonly_inspect_and_plumbs_poll(tmp_path: Path, monkeypatch):
    state_path = tmp_path / "context-state.json"
    state_path.write_text(json.dumps({"agent_context": {"id": "ac-test-1"}}), encoding="utf-8")
    captured: dict = {}

    class FakeProvisioner:
        def __init__(self, client, **kwargs):
            captured["init"] = kwargs
            self.proposals_artifact = tmp_path / "proposals.json"

        def stage_grounding(self, *, inspect_only=False):
            captured["inspect_only"] = inspect_only
            return {"inspect_only": inspect_only, "pending": 2}

        def run(self, stage):
            captured["run_stage"] = stage
            return {}

    class FakeSession:
        def client(self, name):
            return object()

    monkeypatch.setattr(cp, "ContextProvisioner", FakeProvisioner)
    monkeypatch.setattr(cp, "make_context_client", lambda region, profile: (FakeSession(), object()))
    monkeypatch.setattr(cp, "resolve_identity_store_arn", lambda **kw: None)
    monkeypatch.setattr(cp, "resolve_aws_profile", lambda p: None)

    rc = cp.main(
        [
            "--stage", "grounding", "--inspect-only",
            "--state-path", str(state_path),
            "--outputs-path", str(tmp_path / "missing-outputs.json"),
        ]
    )
    assert rc == 0
    assert captured["init"]["apply"] is False
    assert captured["inspect_only"] is True

    captured.clear()
    outputs_path = tmp_path / "outputs.json"
    outputs_path.write_text("{}", encoding="utf-8")
    rc = cp.main(
        ["--apply", "--stage", "all", "--grounding-poll", "22", "--outputs-path", str(outputs_path)]
    )
    assert rc == 0
    assert captured["init"]["poll_interval"] == 8.0
    assert captured["init"]["grounding_poll_interval"] == 22
    assert captured["run_stage"] == "all"


# ---------------------------------------------------------------------------
# run_agentcore_eval reuse filter and exit status
# ---------------------------------------------------------------------------
def test_find_existing_job_only_matches_completed_jobs():
    items = [
        {"batchEvaluationName": "pre_model_1", "batchEvaluationId": "running", "status": "IN_PROGRESS", "createdAt": "2026-12-26T03:00:00Z"},
        {"batchEvaluationName": "pre_model_2", "batchEvaluationId": "failed", "status": "FAILED", "createdAt": "2026-12-26T02:00:00Z"},
        {"batchEvaluationName": "pre_model_3", "batchEvaluationId": "done", "status": "COMPLETED", "createdAt": "2026-12-26T01:00:00Z"},
    ]

    class FakeEval:
        def list_batch_evaluations(self, **kwargs):
            return {"batchEvaluations": items, "items": [{"batchEvaluationName": "pre_model_9", "batchEvaluationId": "bad"}]}

    found = rae._find_existing_job(FakeEval(), "pre_model_")
    assert found is not None and found["batchEvaluationId"] == "done"

    class OnlyFailed:
        def list_batch_evaluations(self, **kwargs):
            return {"batchEvaluations": items[:2]}

    assert rae._find_existing_job(OnlyFailed(), "pre_model_") is None


def test_failed_arms_summary_logic():
    attempted = {"model": {}, "kb": {}, "context": {}, "context2": {}}
    summary = {
        "model": {"job": {"final_status": "COMPLETED"}},
        "kb": {"job": {"final_status": "COMPLETED_WITH_ERRORS"}},
        "context": {"status": "start_failed"},
        # context2 missing entirely -> treated as failed
    }
    assert rae._failed_arms(attempted, summary) == ["context", "context2"]
    assert rae._failed_arms({"model": {}}, summary) == []


# ---------------------------------------------------------------------------
# agentcore_deploy timeout handling
# ---------------------------------------------------------------------------
def test_run_agentcore_timeout_returns_failure_completed_process(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("shutil.which", lambda name: "/fake/bin/agentcore")

    def fake_run(cmd, **kwargs):
        assert kwargs.get("timeout") == 5
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(subprocess, "run", fake_run)
    proc = agentcore_deploy._run_agentcore(["deploy"], cwd=tmp_path, env={}, timeout=5)
    assert proc.returncode == 124
    assert "timed out after 5s" in proc.stderr


# ---------------------------------------------------------------------------
# Shared CDK env / stack lookup helpers
# ---------------------------------------------------------------------------
def test_cdk_env_overrides_and_pops(monkeypatch):
    from aws_state import cdk_env

    monkeypatch.setenv("CDK_DEFAULT_ACCOUNT", "111122223333")
    monkeypatch.setenv("ACIA_SKIP_KB_DATA_SOURCES", "true")
    env = cdk_env("us-east-1", "prof1", {"ENABLE_HOSTED_UI": "false", "ACIA_SKIP_KB_DATA_SOURCES": None})
    assert env["AWS_PROFILE"] == "prof1"
    assert env["AWS_REGION"] == "us-east-1"
    assert env["CDK_DEFAULT_REGION"] == "us-east-1"
    assert "CDK_DEFAULT_ACCOUNT" not in env
    assert "ACIA_SKIP_KB_DATA_SOURCES" not in env
    assert env["ENABLE_HOSTED_UI"] == "false"


def test_get_stack_handles_missing_and_reraises_other_errors():
    from aws_state import get_stack

    class Cfn:
        def describe_stacks(self, StackName):
            if StackName == "present":
                return {"Stacks": [{"StackStatus": "CREATE_COMPLETE"}]}
            if StackName == "absent":
                raise RuntimeError("ValidationError: does not exist")
            raise PermissionError("denied")

    assert get_stack(Cfn(), "present")["StackStatus"] == "CREATE_COMPLETE"
    assert get_stack(Cfn(), "absent") is None
    with pytest.raises(PermissionError):
        get_stack(Cfn(), "denied")


# ---------------------------------------------------------------------------
# agentcore_deploy scoped CLI config and dependency checks
# ---------------------------------------------------------------------------
def test_scoped_agentcore_config_restores_exact_bytes(monkeypatch, tmp_path: Path):
    cfg_path = tmp_path / ".agentcore" / "config.json"
    monkeypatch.setattr(agentcore_deploy, "_global_config_path", lambda: cfg_path)

    original = b'{"installationId": "abc-123", "transactionSearch": true, "other": 7}\n'
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_bytes(original)
    with agentcore_deploy._scoped_agentcore_config({"transactionSearch": False, "disableDependencyManagement": True}):
        during = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert during == {
            "installationId": "abc-123",
            "transactionSearch": False,
            "disableDependencyManagement": True,
            "other": 7,
        }
    assert cfg_path.read_bytes() == original

    with pytest.raises(RuntimeError):
        with agentcore_deploy._scoped_agentcore_config({"disableDependencyManagement": True}):
            raise RuntimeError("deploy failed")
    assert cfg_path.read_bytes() == original


def test_scoped_agentcore_config_removes_created_file(monkeypatch, tmp_path: Path):
    cfg_path = tmp_path / ".agentcore" / "config.json"
    monkeypatch.setattr(agentcore_deploy, "_global_config_path", lambda: cfg_path)
    with agentcore_deploy._scoped_agentcore_config({"disableDependencyManagement": True}):
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["disableDependencyManagement"] is True
    assert not cfg_path.exists()


def test_ensure_agentcore_cdk_deps_runs_npm_ci_only_when_missing(monkeypatch, tmp_path: Path):
    cdk_dir = tmp_path / "agentcore" / "cdk"
    cdk_dir.mkdir(parents=True)
    monkeypatch.setattr(agentcore_deploy, "ASSISTANT_DIR", tmp_path)

    def forbidden_run(*args, **kwargs):
        raise AssertionError("npm ci should not run when node_modules exists")

    (cdk_dir / "node_modules").mkdir()
    monkeypatch.setattr(subprocess, "run", forbidden_run)
    agentcore_deploy._ensure_agentcore_cdk_deps({})

    (cdk_dir / "node_modules").rmdir()
    calls = []
    monkeypatch.setattr("shutil.which", lambda name: "npm-fake")

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    agentcore_deploy._ensure_agentcore_cdk_deps({})
    assert len(calls) == 1
    assert calls[0][0] == ["npm-fake", "ci"]


def test_agentcore_deploy_dry_run_and_target_stack_name(capsys):
    assert agentcore_deploy.main([]) == 0
    out = capsys.readouterr().out
    assert "disableDependencyManagement=true" in out
    assert "transactionSearch=false" in out
    assert "stack AgentCore-CorpIntelAssistant-default" in out

    assert agentcore_deploy.main(["--target", "staging"]) == 0
    out = capsys.readouterr().out
    assert "stack AgentCore-CorpIntelAssistant-staging" in out
