# `spartan-mcp` — Personal Principal Engineer MCP Server

Your portable "handyman toolbelt" MCP server. Plug it into **Claude Code, Cursor, Antigravity, or any MCP-compatible AI client** so every AI session inherits your exact Tool Belt (Backend, Data, AI/ML, Infra, Security, React/React Native), your 40 Failure-Mode Runbooks, your FinOps calculators, your 6-gate QA reviewer, and instant Grafana/BI dashboard + IaC/CI-CD generators.

---

## Tool Catalog (Contract, Risk & Approval Boundaries)

| Tool Name | Risk Level | Permission Scope | What It Does | Failure Modes |
| :--- | :--- | :--- | :--- | :--- |
| **`finops_estimate`** | `read_only` | `local:compute` | Little's Law capacity, LLM semantic-cache/routing `$/yr` savings, and GPU VRAM/KV-cache sizing. | `ValueError` on negative numbers, rates outside `[0,1]`, or unknown mode. |
| **`toolbelt_and_runbook_lookup`** | `read_only` | `repo:docs:read` | Searches `docs/TOOLBELT.md`, `FAILURE_MODES_AND_PERFORMANCE.md`, `AI_ML_AND_LLM_MASTERY.md`, and all Principal frameworks. | `ValueError` on empty query or `max_matches` outside `1..50`. |
| **`qa_and_code_review`** | `read_only` | `repo:read+linters` | Runs `ruff`, `mypy`, `pytest`, and `gitleaks` safely via explicit argv lists (45s timeout) + returns the 5-Axis Principal Optimizer Rubric. | `ValueError` on missing directory; gate failures returned cleanly with exit code & stderr snippet. |
| **`generate_dashboard_pack`** | `local_write_guarded` | `repo:write:dashboards` | Generates Grafana JSON (RED + FinOps + AI TTFT/cache) + Executive SQL KPI view. **Defaults to `dry_run=True`**. | `PermissionError` if `dry_run=False` without explicit `confirm_write=True`; `ValueError` on path traversal (`..`). |
| **`visualize_infra_and_cicd`** | `read_only` | `repo:read` | Parses `docker-compose.yml` and `.github/workflows/*.yml` into Mermaid & D2 diagrams. | `ValueError` on path traversal outside workspace. |
| **`archos_canvas_lookup`** | `read_only` | `local:archos:read` | Searches all 120+ local ArchOS interactive canvases (`/Users/Sage/archos/knowledge/library.manifest.json`, including `Spartan Labs Infra`) by keyword or folder. | Returns `available: false` cleanly if ArchOS is not present on the host. |
| **`infra_to_archos_canvas`** | `local_write_guarded` | `repo:write:canvases` | Parses real `docker-compose.yml`, Terraform `.tf` directories, or GitHub Actions YAML into a schema v3 ArchOS `.canvas.json` blueprint. **Defaults to `dry_run=True`**. | `PermissionError` if `dry_run=False` without explicit `confirm_write=True`; `ValueError` on unsafe `diagram_id` or path traversal. |
| **`toxiproxy_fault_plan`** | `chaos_guarded` | `sandbox:chaos:toxiproxy` | Previews or applies Shopify Toxiproxy TCP fault presets (`pg_latency_jitter`, `redis_tcp_reset_peer`, `upstream_bandwidth_starve`, `slicer_fragmentation`, `blackhole_partition`, `clear`). **Defaults to `dry_run=True`**. | `PermissionError` if `dry_run=False` without explicit `confirm_chaos=True`; `ValueError` on non-loopback `admin_url` or unknown preset. |
| **`analyze_flamegraph_stacks`** | `read_only` | `local:perf:analyze` | Parses Brendan Gregg `stackcollapse-perf.pl` folded stacks into top 10 hot CPU leaf/inclusive frames + Staff bottleneck diagnosis. | `ValueError` on empty/malformed stacks or payload > 128 KB. |

---

## Quick Start & Client Configuration

### Run Locally (stdio transport)
```bash
cd /Users/Sage/code/spartan-systems-lab
make mcp
```

### Plug Into Claude Code / Cursor / Antigravity (`mcpServers` JSON)
```json
{
  "mcpServers": {
    "spartan-mcp": {
      "command": "uv",
      "args": [
        "--directory",
        "/Users/Sage/code/spartan-systems-lab",
        "run",
        "python",
        "-m",
        "mcp_server.server"
      ]
    }
  }
}
```
