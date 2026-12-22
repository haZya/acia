from __future__ import annotations

import json

import run_agentcore_eval as rae


def test_ground_truth_entry_maps_golden_fields():
    cq = {
        "id": "A1",
        "category": "structured_financial",
        "question": "What were net sales?",
        "expected_response": "FY2025 net sales were $716.924 billion.",
        "assertions": ["States $716.924 billion", "Cites the FY2025 10-K"],
    }
    session = {"session_id": "12345678-1234-1234-1234-123456789012", "arm": "context", "repeat": 1}
    entry = rae._ground_truth_entry(session, cq)
    assert entry["sessionId"] == session["session_id"]
    assert entry["testScenarioId"] == "A1"
    assert entry["metadata"]["arm"] == "context"
    inline = entry["groundTruth"]["inline"]
    assert inline["assertions"] == [{"text": "States $716.924 billion"}, {"text": "Cites the FY2025 10-K"}]
    assert inline["turns"][0]["input"]["prompt"] == "What were net sales?"
    assert inline["turns"][0]["expectedResponse"]["text"] == "FY2025 net sales were $716.924 billion."


def test_parse_result_events_groups_and_averages_scores():
    events = []
    for score, label in ((1.0, "Perfectly Correct"), (0.5, "Partially Correct")):
        events.append(
            {
                "message": json.dumps(
                    {
                        "name": "gen_ai.evaluation.result",
                        "traceId": "trace-1",
                        "spanId": "span-1",
                        "attributes": {
                            "gen_ai.evaluation.name": "Builtin.Correctness",
                            "session.id": "session-1",
                            "aws.bedrock_agentcore.evaluation_level": "TRACE",
                            "gen_ai.evaluation.score.value": score,
                            "gen_ai.evaluation.score.label": label,
                            "gen_ai.evaluation.explanation": "explanation",
                        },
                    }
                )
            }
        )
    events.append(
        {
            "message": json.dumps(
                {
                    "name": "gen_ai.evaluation.result",
                    "attributes": {
                        "gen_ai.evaluation.name": "Builtin.GoalSuccessRate",
                        "session.id": "session-1",
                        "aws.bedrock_agentcore.evaluation_level": "SESSION",
                        "gen_ai.evaluation.score.value": 1.0,
                        "gen_ai.evaluation.score.label": "Yes",
                    },
                }
            )
        }
    )
    events.append({"message": "not-json"})
    parsed = rae.parse_result_events(
        events,
        {"session-1": {"cq_id": "A1", "repeat": 1}},
    )
    assert parsed["unparsed_events"] == 1
    sess = parsed["results_by_session"]["session-1"]
    assert sess["cq_id"] == "A1"
    assert sess["evaluators"]["Builtin.Correctness"]["value"] == 0.75
    assert sess["evaluators"]["Builtin.Correctness"]["event_count"] == 2
    assert sess["evaluators"]["Builtin.GoalSuccessRate"]["value"] == 1.0


def test_safe_names_and_log_group():
    assert rae._safe_name("2026-12-22T18:00:00Z") == "2026_12_22T18_00_00Z"[:24]
    lg = rae._log_group_for_run("20261222T180000Z")
    assert lg.startswith("/acia/phase3/eval-")
    assert ":" not in lg
