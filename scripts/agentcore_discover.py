#!/usr/bin/env python3
"""Discover gateway tool names and optionally smoke-test gateway retrieval tools.

Default mode is a DRY RUN. With --apply it signs MCP requests (SigV4 service
bedrock-agentcore) to the deployed gateway URLs and records tools/list results
under artifacts/phase3/gateway_tools.json. --call-smoke additionally invokes one
retrieval tool per gateway (paid data-plane calls; requires approval).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

import requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from agentcore_state import (
    AGENTCORE_STATE_PATH,
    PHASE3_ARTIFACTS,
    load_agentcore_state,
    resolve_acia_inputs,
)
from common import (
    PROJECT_ROOT,
    load_config,
    make_boto3_session,
    redact_aws_text,
    resolve_aws_profile,
    utc_now,
    write_json,
)

REGION = "us-east-1"


def _parse_mcp_response(resp: requests.Response) -> list[dict[str, Any]]:
    content_type = resp.headers.get("Content-Type", "")
    text = resp.text or ""
    messages: list[dict[str, Any]] = []
    if resp.status_code in (202, 204) or not text.strip():
        return messages
    if "text/event-stream" in content_type or text.lstrip().startswith(("event:", "data:")):
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                data = line[5:].strip()
                if data and data != "[DONE]":
                    try:
                        messages.append(json.loads(data))
                    except json.JSONDecodeError:
                        pass
    else:
        try:
            messages.append(resp.json())
        except ValueError:
            messages.append({"raw": text[:500]})
    return messages


def mcp_post(
    url: str,
    service: str,
    region: str,
    payload: dict[str, Any],
    creds,
    session_id: str | None = None,
    timeout: int = 120,
) -> tuple[requests.Response, str | None]:
    body = json.dumps(payload)
    host = url.split("/")[2]
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", "Host": host}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = AWSRequest(method="POST", url=url, data=body, headers=headers)
    SigV4Auth(creds, service, region).add_auth(req)
    prepared = req.prepare()
    resp = requests.post(url, data=body, headers=dict(prepared.headers), timeout=timeout)
    sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or session_id
    return resp, sid


def mcp_connect(url: str, service: str, region: str, creds, client_name: str):
    last = (None, [], 0, "")
    for proto in ("2025-03-26", "2025-06-18", "2024-11-05"):
        resp, sid = mcp_post(
            url,
            service,
            region,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": proto,
                    "capabilities": {},
                    "clientInfo": {"name": client_name, "version": "0.1"},
                },
            },
            creds,
        )
        msgs = _parse_mcp_response(resp)
        last = (sid, msgs, resp.status_code, resp.text[:600])
        if resp.status_code == 200 and any("result" in m for m in msgs):
            mcp_post(url, service, region, {"jsonrpc": "2.0", "method": "notifications/initialized"}, creds, session_id=sid)
            return sid, msgs, resp.status_code, ""
    return last


def mcp_rpc(url: str, service: str, region: str, creds, sid: str | None, method: str, params: dict[str, Any] | None, rid: int):
    resp, new_sid = mcp_post(
        url,
        service,
        region,
        {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
        creds,
        session_id=sid,
        timeout=180,
    )
    msgs = _parse_mcp_response(resp)
    msg = next((m for m in msgs if isinstance(m, dict) and ("result" in m or "error" in m)), msgs[0] if msgs else None)
    return msg, new_sid, resp.status_code, resp.text[:600]


def mcp_list_tools(url: str, service: str, region: str, creds, sid: str | None) -> tuple[list[dict[str, Any]], str | None, int]:
    tools: list[dict[str, Any]] = []
    cursor = None
    pages = 0
    status = 0
    while True:
        pages += 1
        params = {"cursor": cursor} if cursor else {}
        msg, sid, status, raw = mcp_rpc(url, service, region, creds, sid, "tools/list", params, 100 + pages)
        if not msg or "result" not in msg:
            print("tools/list error:", redact_aws_text(str(msg or raw)[:400]), file=sys.stderr)
            return tools, sid, status
        result = msg["result"]
        tools.extend(result.get("tools", []) or [])
        cursor = result.get("nextCursor")
        if not cursor or pages >= 30:
            return tools, sid, status


def mcp_call(url: str, service: str, region: str, creds, sid: str | None, tool_name: str, arguments: dict[str, Any], rid: int = 200) -> dict[str, Any]:
    started = time.time()
    msg, new_sid, status, raw = mcp_rpc(
        url, service, region, creds, sid, "tools/call", {"name": tool_name, "arguments": arguments}, rid
    )
    out: dict[str, Any] = {
        "http_status": status,
        "tool": tool_name,
        "session_id_present": bool(new_sid),
        "latency_ms": int((time.time() - started) * 1000),
    }
    if isinstance(msg, dict) and "result" in msg:
        result = msg["result"]
        out["isError"] = bool(result.get("isError"))
        texts = [c.get("text", "") for c in (result.get("content") or []) if isinstance(c, dict) and c.get("type") == "text"]
        out["text_preview"] = redact_aws_text("\n".join(texts))[:1500]
    elif isinstance(msg, dict) and "error" in msg:
        out["isError"] = True
        out["rpc_error"] = redact_aws_text(str(msg["error"]))[:800]
    else:
        out["isError"] = True
        out["raw_preview"] = redact_aws_text(str(msg or raw))[:800]
    return out


def _expected_selector_check(tools: list[str], arm_cfg: dict[str, Any], gateway_logical: str) -> dict[str, Any]:
    tool_name = arm_cfg.get("gateway_tool_name")
    expected = []
    for selector in arm_cfg.get("allowed_tools", []):
        if selector.startswith(f"@{tool_name}/"):
            expected.append(selector.split("/", 1)[1])
    return {
        "gateway": gateway_logical,
        "tool_name": tool_name,
        "expected_allowed_gateway_tools": expected,
        "missing": [t for t in expected if t not in tools],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Discover/smoke AgentCore Gateway tools over SigV4 MCP")
    parser.add_argument("--apply", action="store_true", help="call the gateways (default: dry run)")
    parser.add_argument("--call-smoke", action="store_true", help="with --apply: invoke one retrieval tool per gateway")
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--profile", default=None)
    args = parser.parse_args(argv)

    if not args.apply:
        print("DRY RUN: would connect to deployed gateway URLs with SigV4 (service bedrock-agentcore),")
        print("call tools/list on each gateway, compare names with config/arms.yaml, and write")
        print(f"  {PHASE3_ARTIFACTS / 'gateway_tools.json'} and update {AGENTCORE_STATE_PATH}.")
        if args.call_smoke:
            print("With --apply --call-smoke it would also call kb___Retrieve and context___context___SearchAgentContext.")
        return 0

    state = load_agentcore_state()
    inputs = resolve_acia_inputs(PROJECT_ROOT)
    arms_cfg = load_config("arms")
    session = make_boto3_session(args.region, args.profile)
    creds = session.get_credentials().get_frozen_credentials()
    service = "bedrock-agentcore"

    results: dict[str, Any] = {"at": utc_now(), "gateways": {}, "checks": {}, "smoke": {}}
    for logical, gateway in state.get("gateways", {}).items():
        url = gateway.get("url")
        if not url:
            raise RuntimeError(f"gateway {logical} has no URL in state; refresh agentcore-state.json")
        sid, init_msgs, status, raw = mcp_connect(url, service, args.region, creds, "acia-phase3-discover")
        if status != 200 or not any(isinstance(m, dict) and "result" in m for m in init_msgs):
            raise RuntimeError(f"MCP initialize failed for {logical}: status={status} body={redact_aws_text(raw)[:300]}")
        tools, sid, _ = mcp_list_tools(url, service, args.region, creds, sid)
        names = [t.get("name") for t in tools]
        results["gateways"][logical] = {
            "url_present": True,
            "tool_count": len(names),
            "tool_names": names,
            "tool_schemas": [
                {
                    "name": t.get("name"),
                    "description": (t.get("description") or "")[:300],
                    "required": ((t.get("inputSchema") or {}).get("required") or []),
                    "properties": sorted(((t.get("inputSchema") or {}).get("properties") or {}).keys()),
                }
                for t in tools
            ],
        }
        print(f"{logical}: {len(names)} tools: {names[:12]}{'...' if len(names) > 12 else ''}")

        arm_key = "kb" if logical == "corp-intel-kb-gw" else "context"
        check = _expected_selector_check(names, arms_cfg["arms"][arm_key], logical)
        results["checks"][logical] = check
        if check["missing"]:
            print(f"WARNING: {logical} missing expected tools from arms.yaml: {check['missing']}", file=sys.stderr)

        if args.call_smoke:
            if logical == "corp-intel-kb-gw":
                call = mcp_call(
                    url,
                    service,
                    args.region,
                    creds,
                    sid,
                    "kb___Retrieve",
                    {"retrievalQuery": {"text": "What were Amazon's consolidated net sales for fiscal year 2025?"}},
                    rid=301,
                )
            else:
                call = mcp_call(
                    url,
                    service,
                    args.region,
                    creds,
                    sid,
                    "context___context___SearchAgentContext",
                    {
                        "agentContextId": inputs["agent_context_id"],
                        "query": "net sales",
                        "searchType": "SEMANTIC",
                        "maxResults": 3,
                    },
                    rid=302,
                )
            results["smoke"][logical] = call
            print(f"  smoke {logical}: tool={call.get('tool')} isError={call.get('isError')} http={call.get('http_status')} latency_ms={call.get('latency_ms')}")

    write_json(PHASE3_ARTIFACTS / "gateway_tools.json", results)
    state["tools"] = {k: v["tool_names"] for k, v in results["gateways"].items()}
    state["tools_discovered_at"] = results["at"]
    write_json(AGENTCORE_STATE_PATH, state)

    missing_any = any(c["missing"] for c in results["checks"].values())
    smoke_errors = any(s.get("isError") for s in results["smoke"].values())
    if missing_any:
        print("Tool name mismatch: update config/arms.yaml and harness allowedTools before harness smoke/eval.", file=sys.stderr)
        return 1
    if smoke_errors:
        print("Gateway smoke call returned isError=true; inspect artifacts/phase3/gateway_tools.json.", file=sys.stderr)
        return 1
    print(f"Gateway discovery complete; saved {PHASE3_ARTIFACTS / 'gateway_tools.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
