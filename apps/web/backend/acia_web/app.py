"""FastAPI backend for the ACIA local React UI.

Serves ``/api/status``, ``/api/ask`` and ``/api/compare`` using the same
service layer as the ``corp-intel`` CLI, and serves the built React SPA from
``apps/web/dist`` when present. Requests are stateless; no AWS call happens
until the user submits a question (paid harness invocation).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# Make ``scripts`` and the sibling CLI package importable when the backend is
# launched directly (tests add these paths via pyproject pythonpath too).
_APP_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _APP_DIR.parents[3]
for _extra in (str(_PROJECT_ROOT / "scripts"),):
    if _extra not in sys.path:
        sys.path.insert(0, _extra)

import harness_service as service  # noqa: E402

WEB_DIR = _PROJECT_ROOT / "apps" / "web"
DEFAULT_DIST_DIR = WEB_DIR / "dist"


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=service.MAX_QUESTION_CHARS)
    arm: str | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=128)


class CompareRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=service.MAX_QUESTION_CHARS)
    arms: list[str] | str | None = None
    model: str | None = Field(default=None, max_length=128)


def _redact_error(exc: BaseException) -> str:
    return service.redact_aws_text(str(exc))[:600]


def _clean_question(question: str) -> str:
    try:
        return service.validate_question(question)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _public_result(result: dict[str, Any]) -> dict[str, Any]:
    """Strip anything not meant for the browser (defensive allowlist)."""
    return {
        "arm": result.get("arm"),
        "arm_label": result.get("arm_label"),
        "harness": result.get("harness"),
        "harness_version": result.get("harness_version"),
        "model_id": result.get("model_id"),
        "model_override": bool(result.get("model_override")),
        "question": result.get("question"),
        "answer": result.get("answer") or "",
        "citations": result.get("citations") or [],
        "latency_ms": int(result.get("latency_ms") or 0),
        "harness_latency_ms": int(result.get("harness_latency_ms") or 0),
        "tokens": result.get("tokens")
        or {"input": 0, "output": 0, "total": 0, "cache_read": 0, "cache_write": 0},
        "tool_calls": result.get("tool_calls") or [],
        "tool_call_count": int(result.get("tool_call_count") or 0),
        "stop_reasons": result.get("stop_reasons") or [],
        "completed": bool(result.get("completed")),
        "ok": bool(result.get("ok")),
        "timed_out": bool(result.get("timed_out")),
        "abstention_suspected": bool(result.get("abstention_suspected")),
        "error": result.get("error"),
        "attempt_count": int(result.get("attempt_count") or 0),
    }


def _status_payload() -> dict[str, Any]:
    summary = service.service_status(include_ids=False)
    models = service.model_options()
    summary.update(
        {
            "banner": service.RESEARCH_BANNER,
            "auth_mode": "local-single-user-no-acl",
            "hosted": False,
            "demo_questions": service.demo_questions(),
            "models": models["options"],
            "default_model": models["default"],
            "configured_default_model": models["configured_default"],
            "max_question_chars": service.MAX_QUESTION_CHARS,
        }
    )
    # Never send IDs or URLs in the browser status payload.
    summary.pop("gateways", None)
    kb = summary.get("kb")
    if isinstance(kb, dict):
        present = kb.get("present") if "present" in kb else bool(kb.get("id") or kb.get("arn"))
        summary["kb"] = {"present": bool(present)}
    return summary


def create_app(*, static_dir: Path | None = None) -> FastAPI:
    app = FastAPI(title="ACIA local UI API", version="0.1.0", docs_url=None, redoc_url=None)
    dist_dir = Path(static_dir) if static_dir is not None else DEFAULT_DIST_DIR
    hosted_mode = os.environ.get("ACIA_HOSTED_MODE") == "true"

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "hosted": hosted_mode}

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        return _status_payload()

    @app.post("/api/ask")
    async def api_ask(payload: AskRequest, request: Request):
        if await request.is_disconnected():
            return Response(status_code=499)
        question = _clean_question(payload.question)
        try:
            result = await run_in_threadpool(
                service.ask_harness,
                question,
                arm=payload.arm or service.normalize_arm(None),
                model=payload.model,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except service.HarnessUnavailable as exc:
            raise HTTPException(status_code=503, detail=_redact_error(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - map unexpected failures to a sanitized 502
            raise HTTPException(status_code=502, detail=_redact_error(exc)) from exc
        if await request.is_disconnected():
            return Response(status_code=499)
        meta = service._snapshot_meta()
        return {
            "question": result.get("question") or question,
            "snapshot_id": meta["snapshot_id"],
            "as_of_date": meta["as_of_date"],
            "result": _public_result(result),
            "generated_at": service.utc_now(),
        }

    @app.post("/api/compare")
    async def api_compare(payload: CompareRequest, request: Request):
        if await request.is_disconnected():
            return Response(status_code=499)
        question = _clean_question(payload.question)
        try:
            response = await run_in_threadpool(
                service.compare_arms,
                question,
                arms=payload.arms,
                model=payload.model,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except service.HarnessUnavailable as exc:
            raise HTTPException(status_code=503, detail=_redact_error(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=_redact_error(exc)) from exc
        if await request.is_disconnected():
            return Response(status_code=499)
        response = dict(response)
        response["results"] = [_public_result(r) for r in response.get("results", [])]
        response.pop("profile", None)
        response["generated_at"] = service.utc_now()
        return response

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            payload = detail
        else:
            payload = {"detail": str(detail)}
        return JSONResponse(status_code=exc.status_code, content=payload)

    if dist_dir.exists() and (dist_dir / "index.html").exists():
        assets_dir = dist_dir / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="not found")
            candidate = (dist_dir / full_path).resolve()
            try:
                candidate.relative_to(dist_dir.resolve())
            except ValueError:
                raise HTTPException(status_code=404, detail="not found")
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(dist_dir / "index.html", headers={"Cache-Control": "no-cache"})
    else:

        @app.get("/")
        def root_info() -> dict[str, Any]:
            return {
                "service": "acia-web",
                "status": "/api/status",
                "ui_built": False,
                "hint": "Build the React UI with `make web-build` (or `corp-intel ui` auto-builds it).",
            }

    return app


app = create_app()
