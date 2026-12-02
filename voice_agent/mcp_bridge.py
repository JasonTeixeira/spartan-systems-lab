"""
Read-only spartan-mcp tool bridge for the Pipecat LiveKit Voice Bar-Raiser worker.

Security boundary:
  - Exposes ONLY allowlisted read-only / dry-run Principal tools during live calls.
  - NEVER exposes filesystem writes or live chaos execution to voice participants.
"""

from __future__ import annotations

from typing import Any

from mcp_server.core import (
    analyze_folded_flamegraph,
    lookup_toolbelt_and_runbook_safe,
    plan_toxiproxy_fault,
    run_finops_estimate,
)

VOICE_ALLOWED_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "finops_estimate",
        "toolbelt_and_runbook_lookup",
        "analyze_flamegraph_stacks",
        "toxiproxy_fault_plan_preview",
    }
)


def get_voice_mcp_tool_schemas() -> list[dict[str, Any]]:
    """Return OpenAI/Pipecat function-calling tool definitions backed by spartan-mcp."""
    return [
        {
            "type": "function",
            "function": {
                "name": "finops_estimate",
                "description": (
                    "Verify a candidate's back-of-the-envelope capacity, LLM FinOps cost savings, "
                    "or GPU H100 KV-cache VRAM calculation using deterministic Principal math."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": ["system", "llm", "gpu"]},
                        "params": {"type": "object"},
                    },
                    "required": ["mode", "params"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "toolbelt_and_runbook_lookup",
                "description": (
                    "Search Crucible's 40 Failure-Mode Triage Runbooks and Principal Tool Belt "
                    "to ground follow-up Bar-Raiser probes in exact Postgres/Linux/K8s commands."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "scope": {
                            "type": "string",
                            "enum": ["all", "toolbelt", "failures", "ai", "frameworks"],
                            "default": "failures",
                        },
                        "max_matches": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 8,
                            "default": 4,
                        },
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "analyze_flamegraph_stacks",
                "description": (
                    "Parse folded Brendan Gregg stackcollapse-perf.pl CPU stacks to verify which "
                    "function owns the hot bottleneck before grading a candidate's root-cause call."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "folded_stacks": {"type": "string"},
                    },
                    "required": ["folded_stacks"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "toxiproxy_fault_plan_preview",
                "description": (
                    "Read-only preview of a Shopify Toxiproxy network fault preset (latency, "
                    "reset_peer, bandwidth, slicer, blackhole) for designing oral chaos curveballs."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "preset_id": {
                            "type": "string",
                            "enum": [
                                "pg_latency_jitter",
                                "redis_tcp_reset_peer",
                                "upstream_bandwidth_starve",
                                "slicer_fragmentation",
                                "blackhole_partition",
                            ],
                        },
                    },
                    "required": ["preset_id"],
                },
            },
        },
    ]


def dispatch_voice_mcp_tool(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute an allowlisted spartan-mcp tool safely on behalf of the Pipecat LLM turn."""
    if tool_name not in VOICE_ALLOWED_MCP_TOOLS:
        raise PermissionError(
            f"Tool '{tool_name}' is not allowlisted for live voice sessions. "
            f"Allowed: {sorted(VOICE_ALLOWED_MCP_TOOLS)}"
        )

    if tool_name == "finops_estimate":
        mode = str(arguments.get("mode", "system"))
        params = arguments.get("params")
        if not isinstance(params, dict):
            raise ValueError("finops_estimate requires a dict 'params' argument.")
        return run_finops_estimate(mode=mode, params=params)  # type: ignore[arg-type]

    if tool_name == "toolbelt_and_runbook_lookup":
        query = str(arguments.get("query", "")).strip()
        scope = str(arguments.get("scope", "failures"))
        max_matches = max(1, min(8, int(arguments.get("max_matches", 4))))
        return lookup_toolbelt_and_runbook_safe(query=query, scope=scope, max_matches=max_matches)

    if tool_name == "analyze_flamegraph_stacks":
        folded = str(arguments.get("folded_stacks", ""))
        return analyze_folded_flamegraph(folded_stacks=folded)

    # toxiproxy_fault_plan_preview — ALWAYS dry_run=True, confirm_chaos=False (read-only guarantee)
    preset_id = str(arguments.get("preset_id", ""))
    return plan_toxiproxy_fault(preset_id=preset_id, dry_run=True, confirm_chaos=False)
