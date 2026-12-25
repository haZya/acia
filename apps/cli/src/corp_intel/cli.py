"""corp-intel command-line interface (Typer)."""
from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Annotated, Any

import typer

from . import PROJECT_ROOT, __version__
from .render import render_compare, render_result, render_status

try:  # keep unicode answers printable on Windows consoles/pipes
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:  # noqa: BLE001 - test capture streams may not support reconfigure
    pass

app = typer.Typer(
    name="corp-intel",
    help="Amazon Corporate Intelligence Assistant PoC - CLI and local React UI.",
    no_args_is_help=True,
    add_completion=False,
)
eval_app = typer.Typer(help="Evaluation wrappers (dry-run by default; paid calls require confirmation).")
snapshot_app = typer.Typer(help="Snapshot pipeline wrappers (local/network only; no AWS writes).")
app.add_typer(eval_app, name="eval")
app.add_typer(snapshot_app, name="snapshot")

WEB_DIR = PROJECT_ROOT / "apps" / "web"
ProfileOption = Annotated[str | None, typer.Option("--profile", help="AWS profile (defaults to env/local config; never committed).")]
ModelOption = Annotated[str | None, typer.Option("--model", help="Override model id for this invocation (default from config).")]


def _echo(text: str = "", *, err: bool = False) -> None:
    typer.echo(text, err=err)


def _service():
    import harness_service

    return harness_service


def _print_json(obj: Any) -> None:
    _echo(json.dumps(obj, indent=2, ensure_ascii=False))


def _error_json(exc: BaseException, code: str) -> dict[str, Any]:
    svc = _service()
    return {"ok": False, "error": {"type": type(exc).__name__, "code": code, "message": svc.redact_aws_text(str(exc))[:600]}}


# ---------------------------------------------------------------------------
# ask / compare / status / ui / demo
# ---------------------------------------------------------------------------
@app.command("ask")
def ask(
    question: Annotated[str, typer.Argument(help="Question to ask the frozen snapshot.")],
    arm: Annotated[str, typer.Option("--arm", "-a", help="context (default) | kb | model (aliases A/B/C accepted).")] = "context",
    model: ModelOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")] = False,
    region: Annotated[str, typer.Option("--region", help="AWS region.")] = "us-east-1",
    profile: ProfileOption = None,
    max_attempts: Annotated[int, typer.Option("--max-attempts", min=1, max=4, help="Retries for transient errors.")] = 2,
) -> None:
    """Ask one harness arm a question (invokes the deployed harness; paid AWS call)."""
    svc = _service()
    try:
        response = svc.ask_response(
            question,
            arm=arm,
            model=model,
            region=region,
            profile=profile,
            max_attempts=max_attempts,
        )
    except svc.HarnessUnavailable as exc:
        if as_json:
            _print_json(_error_json(exc, "harness_unavailable"))
        else:
            _echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=3)
    except ValueError as exc:
        if as_json:
            _print_json(_error_json(exc, "invalid_input"))
        else:
            _echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)
    except Exception as exc:  # noqa: BLE001
        if as_json:
            _print_json(_error_json(exc, "invocation_failed"))
        else:
            _echo(f"Error: {svc.redact_aws_text(str(exc))[:600]}", err=True)
        raise typer.Exit(code=1)

    result = response["result"]
    if as_json:
        _print_json(response)
    else:
        _echo(render_result(result, snapshot_id=response.get("snapshot_id"), show_question=True))
    if not result.get("ok"):
        raise typer.Exit(code=1)


@app.command("compare")
def compare(
    question: Annotated[str, typer.Argument(help="Question to ask all selected arms.")],
    arms: Annotated[str, typer.Option("--arms", help="all | comma list: context,kb,model (default all).")] = "all",
    model: ModelOption = None,
    layout: Annotated[str, typer.Option("--layout", help="columns (side-by-side, default) | stacked.")] = "columns",
    as_json: Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")] = False,
    region: Annotated[str, typer.Option("--region", help="AWS region.")] = "us-east-1",
    profile: ProfileOption = None,
    max_attempts: Annotated[int, typer.Option("--max-attempts", min=1, max=4, help="Retries for transient errors.")] = 2,
) -> None:
    """Run selected arms for one question and print a clearly labelled comparison (paid)."""
    if layout not in ("columns", "stacked"):
        _echo("Error: --layout must be 'columns' or 'stacked'", err=True)
        raise typer.Exit(code=2)
    svc = _service()
    try:
        response = svc.compare_arms(
            question,
            arms=arms,
            model=model,
            region=region,
            profile=profile,
            max_attempts=max_attempts,
        )
    except svc.HarnessUnavailable as exc:
        if as_json:
            _print_json(_error_json(exc, "harness_unavailable"))
        else:
            _echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=3)
    except ValueError as exc:
        if as_json:
            _print_json(_error_json(exc, "invalid_input"))
        else:
            _echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)
    except Exception as exc:  # noqa: BLE001
        if as_json:
            _print_json(_error_json(exc, "invocation_failed"))
        else:
            _echo(f"Error: {svc.redact_aws_text(str(exc))[:600]}", err=True)
        raise typer.Exit(code=1)

    if as_json:
        _print_json(response)
    else:
        _echo(render_compare(response, layout=layout))
    results = response.get("results") or []
    if results and not any(r.get("ok") for r in results):
        raise typer.Exit(code=1)


@app.command("status")
def status(
    as_json: Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")] = False,
) -> None:
    """Show local deployment status from untracked artifacts (no AWS calls)."""
    svc = _service()
    summary = svc.service_status(include_ids=True)
    summary["demo_questions"] = svc.demo_questions()
    if as_json:
        _print_json(summary)
    else:
        _echo(render_status(summary))


def _ensure_web_build(*, rebuild: bool = False) -> Path:
    dist_index = WEB_DIR / "dist" / "index.html"
    if dist_index.exists() and not rebuild:
        return dist_index
    npm = shutil.which("npm")
    if not npm:
        raise RuntimeError(
            "npm not found in PATH; install Node.js >= 20.12 and run `cd apps/web && npm ci && npm run build`"
        )
    if not (WEB_DIR / "node_modules").exists():
        _echo("Installing web dependencies (npm ci)...")
        proc = subprocess.run([npm, "ci"], cwd=str(WEB_DIR))
        if proc.returncode != 0:
            raise RuntimeError("`npm ci` failed in apps/web")
    if rebuild or not dist_index.exists():
        _echo("Building React UI (npm run build)...")
        proc = subprocess.run([npm, "run", "build"], cwd=str(WEB_DIR))
        if proc.returncode != 0:
            raise RuntimeError("`npm run build` failed in apps/web")
    if not dist_index.exists():
        raise RuntimeError("web build did not produce apps/web/dist/index.html")
    return dist_index


def _launch_ui(*, host: str, port: int, no_browser: bool, rebuild: bool, profile: str | None, region: str) -> None:
    if host not in ("127.0.0.1", "localhost", "::1"):
        _echo(
            f"Warning: binding to {host} exposes the local single-user UI (operator AWS credentials) on your network.",
            err=True,
        )
    try:
        _ensure_web_build(rebuild=rebuild)
    except RuntimeError as exc:
        _echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)
    if profile:
        os.environ["AWS_PROFILE"] = profile
    if region:
        os.environ["AWS_REGION"] = region
        os.environ["AWS_DEFAULT_REGION"] = region
    import uvicorn

    from acia_web.app import create_app

    url = f"http://{host}:{port}/"
    svc = _service()
    questions = svc.demo_questions()
    _echo(f"ACIA local UI: {url}")
    _echo("Research PoC only - not investment advice. Local single-user UI; managed harness path is public-corpus only.")
    _echo("No AWS calls are made until you submit a question or comparison; harness invocations are paid.")
    if questions:
        _echo("Demo questions (also available as buttons in the UI):")
        for q in questions:
            _echo(f"  [{q['id']} {q['category']}] {q['question']}")
    if not no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(), host=host, port=port, log_level="info")


@app.command("ui")
def ui(
    host: Annotated[str, typer.Option("--host", help="Bind address (localhost by default).")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Local port.")] = 8000,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Do not open a browser window.")] = False,
    rebuild: Annotated[bool, typer.Option("--rebuild", help="Force a fresh React UI build.")] = False,
    region: Annotated[str, typer.Option("--region", help="AWS region.")] = "us-east-1",
    profile: ProfileOption = None,
) -> None:
    """Start the local FastAPI backend and serve the React UI on localhost (zero hosting cost)."""
    _launch_ui(host=host, port=port, no_browser=no_browser, rebuild=rebuild, profile=profile, region=region)


@app.command("demo")
def demo(
    host: Annotated[str, typer.Option("--host", help="Bind address (localhost by default).")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Local port.")] = 8000,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Do not open a browser window.")] = False,
    rebuild: Annotated[bool, typer.Option("--rebuild", help="Force a fresh React UI build.")] = False,
    region: Annotated[str, typer.Option("--region", help="AWS region.")] = "us-east-1",
    profile: ProfileOption = None,
) -> None:
    """Start the local demo (React UI with curated demo questions; no AWS calls until used)."""
    _launch_ui(host=host, port=port, no_browser=no_browser, rebuild=rebuild, profile=profile, region=region)


# ---------------------------------------------------------------------------
# eval wrappers
# ---------------------------------------------------------------------------
def _script_main(module_name: str, argv: list[str]) -> int:
    mod = importlib.import_module(module_name)
    rc = mod.main(argv)
    return int(rc or 0)


@eval_app.command("run")
def eval_run(
    arms: Annotated[str, typer.Option("--arms", help="all | comma list: model,kb,context.")] = "all",
    cqs: Annotated[str, typer.Option("--cqs", help="core | all | comma list of CQ ids.")] = "core",
    model: ModelOption = None,
    repeat: Annotated[int, typer.Option("--repeat", min=1)] = 1,
    run_id: Annotated[str | None, typer.Option("--run-id")] = None,
    label: Annotated[str | None, typer.Option("--label")] = None,
    apply: Annotated[bool, typer.Option("--apply", help="Actually invoke harnesses (paid). Without it: dry run.")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm paid invocation without an interactive prompt.")] = False,
    region: Annotated[str, typer.Option("--region")] = "us-east-1",
    profile: ProfileOption = None,
) -> None:
    """Wrapper around scripts/run_eval.py (dry-run unless --apply; confirmation required)."""
    argv: list[str] = ["--arms", arms, "--cqs", cqs, "--repeat", str(repeat), "--region", region]
    if model:
        argv += ["--model", model]
    if run_id:
        argv += ["--run-id", run_id]
    if label:
        argv += ["--label", label]
    if profile:
        argv += ["--profile", profile]
    if not apply:
        argv.append("--dry-run")
    else:
        if not yes:
            typer.confirm("This will invoke paid AgentCore harnesses. Continue?", abort=True)
        argv.append("--apply")
    rc = _script_main("run_eval", argv)
    if rc:
        raise typer.Exit(code=rc)


@eval_app.command("score")
def eval_score(
    run_id: Annotated[str, typer.Option("--run-id", help="Evaluation run id under artifacts/eval/.")],
) -> None:
    """Deterministic scoring wrapper around scripts/score_runs.py (local)."""
    rc = _script_main("score_runs", ["--run-id", run_id])
    if rc:
        raise typer.Exit(code=rc)


@eval_app.command("report")
def eval_report(
    run_id: Annotated[str | None, typer.Option("--run-id", help="Evaluation run id (default: latest).")] = None,
) -> None:
    """Generate a sanitized report via scripts/report.py (local)."""
    argv = ["--run-id", run_id] if run_id else []
    rc = _script_main("report", argv)
    if rc:
        raise typer.Exit(code=rc)


@eval_app.command("agentcore")
def eval_agentcore(
    run_id: Annotated[str, typer.Option("--run-id", help="Scored evaluation run id.")],
    arms: Annotated[str, typer.Option("--arms", help="all | comma list.")] = "all",
    apply: Annotated[bool, typer.Option("--apply", help="Start paid AgentCore evaluation jobs (default dry run).")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm paid evaluation without an interactive prompt.")] = False,
    region: Annotated[str, typer.Option("--region")] = "us-east-1",
    profile: ProfileOption = None,
) -> None:
    """Wrapper around scripts/run_agentcore_eval.py (paid; explicit confirmation required)."""
    argv: list[str] = ["--run-id", run_id, "--arms", arms, "--region", region]
    if profile:
        argv += ["--profile", profile]
    if not apply:
        _echo("DRY RUN: would start AgentCore Evaluations (paid). Re-run with --apply after explicit approval.")
        rc = _script_main("run_agentcore_eval", argv)
    else:
        if not yes:
            typer.confirm("This will start paid AgentCore batch evaluation jobs. Continue?", abort=True)
        argv.append("--apply")
        rc = _script_main("run_agentcore_eval", argv)
    if rc:
        raise typer.Exit(code=rc)


# ---------------------------------------------------------------------------
# snapshot wrappers (local/network only; no AWS writes)
# ---------------------------------------------------------------------------
@snapshot_app.command("plan")
def snapshot_plan() -> None:
    """Build/print the deterministic snapshot plan for review (no downloads)."""
    rc = _script_main("plan_snapshot", [])
    if rc:
        raise typer.Exit(code=rc)


@snapshot_app.command("fetch")
def snapshot_fetch(
    metadata_only: Annotated[bool, typer.Option("--metadata-only", help="Only fetch SEC metadata (submissions/companyfacts).")] = False,
) -> None:
    """Fetch SEC and press/news pages for the reviewed plan (public network; no AWS writes)."""
    argv = ["--metadata-only"] if metadata_only else []
    rc = _script_main("fetch_sec", argv)
    if rc:
        raise typer.Exit(code=rc)
    if not metadata_only:
        rc = _script_main("fetch_press", [])
        if rc:
            raise typer.Exit(code=rc)


@snapshot_app.command("build")
def snapshot_build() -> None:
    """Build structured data/KB docs, validate, and build draft golden-set artifacts (local)."""
    for name in ("build_structured", "build_kb_docs", "validate_data", "build_ground_truth"):
        rc = _script_main(name, [])
        if rc:
            raise typer.Exit(code=rc)


@snapshot_app.command("all")
def snapshot_all() -> None:
    """Run the full local snapshot pipeline (metadata -> plan -> fetch -> build)."""
    steps = [
        ("fetch_sec", ["--metadata-only"]),
        ("plan_snapshot", []),
        ("fetch_sec", []),
        ("fetch_press", []),
        ("build_structured", []),
        ("build_kb_docs", []),
        ("validate_data", []),
        ("build_ground_truth", []),
    ]
    for name, argv in steps:
        rc = _script_main(name, argv)
        if rc:
            raise typer.Exit(code=rc)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
