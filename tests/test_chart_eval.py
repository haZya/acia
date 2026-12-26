from __future__ import annotations

import json
from pathlib import Path

import chart_eval


def _summary() -> dict:
    return {
        "run_metadata": {"label": "unit", "region": "us-east-1"},
        "arms": ["model", "kb", "context"],
        "headline": {
            "context": {
                "all_attempts": {
                    "runs_total": 2,
                    "runs_completed": 2,
                    "correctness_gt": 1.0,
                    "goal_success": 0.5,
                    "faithfulness": 1.0,
                    "numeric_pass_rate": None,
                    "source_hit_rate": 1.0,
                    "citation_validity": 1.0,
                    "avg_est_cost_usd": 0.12,
                    "p50_latency_ms": 42000.0,
                    "p95_latency_ms": 90000.0,
                    "avg_tool_calls": 4.0,
                }
            },
            "kb": {
                "all_attempts": {
                    "runs_total": 2,
                    "runs_completed": 1,
                    "correctness_gt": 0.5,
                    "goal_success": None,
                    "faithfulness": 0.5,
                    "numeric_pass_rate": 0.5,
                    "source_hit_rate": 0.0,
                    "citation_validity": 0.75,
                    "avg_est_cost_usd": 0.08,
                    "p50_latency_ms": 30000.0,
                    "p95_latency_ms": None,
                    "avg_tool_calls": 12.0,
                }
            },
            "model": {
                "all_attempts": {
                    "runs_total": 2,
                    "runs_completed": 2,
                    "correctness_gt": 0.0,
                    "goal_success": 0.0,
                    "faithfulness": 1.0,
                    "numeric_pass_rate": 0.0,
                    "source_hit_rate": 0.0,
                    "citation_validity": 0.5,
                    "avg_est_cost_usd": 0.004,
                    "p50_latency_ms": 10000.0,
                    "p95_latency_ms": 20000.0,
                    "avg_tool_calls": 0.0,
                }
            },
        },
        "by_category": {
            "structured_financial": {
                "context": {"all_attempts": {"runs_total": 1, "correctness_gt": 1.0}},
                "kb": {"all_attempts": {"runs_total": 1, "correctness_gt": 0.5}},
                "model": {"all_attempts": {"runs_total": 1, "correctness_gt": None}},
            },
            "definitions_rules": {
                "context": {"all_attempts": {"runs_total": 1, "correctness_gt": 0.0}},
                "kb": {"all_attempts": {"runs_total": 1, "correctness_gt": 1.0}},
            },
        },
    }


def test_render_charts_writes_all_formats(tmp_path: Path):
    out_dir = tmp_path / "charts"
    written = chart_eval.render_charts(_summary(), "unit-run", out_dir, formats=("svg", "png"), dpi=72)
    expected = {
        f"{name}.{fmt}" for name in chart_eval.CHART_BUILDERS for fmt in ("svg", "png")
    }
    assert {path.name for path in written} == expected
    for name in expected:
        path = out_dir / name
        assert path.stat().st_size > 1000
    assert "<svg" in (out_dir / "headline_metrics.svg").read_text(encoding="utf-8")


def test_main_uses_latest_run_and_default_out_dir(tmp_path: Path):
    reports_root = tmp_path / "reports"
    run_dir = reports_root / "demo"
    run_dir.mkdir(parents=True)
    (run_dir / "summary.json").write_text(json.dumps(_summary()), encoding="utf-8")

    rc = chart_eval.main(["--reports-root", str(reports_root), "--formats", "svg", "--dpi", "72"])
    assert rc == 0
    charts = sorted(p.name for p in (run_dir / "charts").glob("*.svg"))
    assert charts == sorted(f"{name}.svg" for name in chart_eval.CHART_BUILDERS)


def test_main_accepts_direct_run_directory(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "summary.json").write_text(json.dumps(_summary()), encoding="utf-8")

    rc = chart_eval.main(["--reports-root", str(run_dir), "--formats", "png", "--dpi", "72"])
    assert rc == 0
    assert (run_dir / "charts" / "cost_accuracy.png").exists()


def test_main_validates_formats_and_missing_runs(tmp_path: Path, capsys):
    assert chart_eval.main(["--formats", "pdf"]) == 2
    assert "unsupported format" in capsys.readouterr().err
    assert chart_eval.main(["--reports-root", str(tmp_path / "missing"), "--formats", "svg"]) == 2
    assert "No scored runs found" in capsys.readouterr().err
    missing_run_root = tmp_path / "reports"
    missing_run_root.mkdir()
    assert chart_eval.main(["--reports-root", str(missing_run_root), "--run-id", "nope", "--formats", "svg"]) == 2
    assert "Missing" in capsys.readouterr().err
