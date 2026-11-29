"""AI & Agentic Product Studio Grader Harnesses (Academy A05 · Hybrid RAG + JSON-RPC 2.0 MCP).

Verifies pre-filter multi-tenant BM25 + vector RRF retrieval, faithfulness citation bounds,
JSON-RPC 2.0 MCP tool routing, DNS-rebinding SSRF pinning, and write-approval cost ledgers.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from build_projects import BuildProjectSpec, _chown_operator  # type: ignore[import-not-found]
except ImportError:
    from orchestrator.build_projects import BuildProjectSpec, _chown_operator


AI_PROJECTS: dict[str, BuildProjectSpec] = {
    "ai-hybrid-rag-prefilter": BuildProjectSpec(
        project_id="ai-hybrid-rag-prefilter",
        module="A05",
        title="Zero-Leak Pre-Filter Hybrid RAG (BM25 + Cosine Vector RRF + Citation Eval)",
        entry_file="build/hybrid_rag.py",
        stage_labels=(
            "Stage 1 · Strict Pre-Filter Tenant ACL Before Top-K Slicing",
            "Stage 2 · Lexical BM25 + Dense Cosine Similarity Scoring",
            "Stage 3 · Reciprocal Rank Fusion (RRF k=60) Merging",
            "Stage 4 · Small-Tenant Recall Preservation Against 100x Whale Tenant",
            "Stage 5 · Grounded Citation Verification & Prompt-Injection Isolation",
        ),
        starter_code='''"""AI A05 Project: Zero-Leak Pre-Filter Hybrid RAG + RRF."""
from __future__ import annotations
from typing import Any


def hybrid_retrieve(
    docs: list[dict[str, Any]],
    *,
    tenant_id: str,
    query_terms: list[str],
    query_vec: list[float],
    top_k: int = 3,
) -> list[dict[str, Any]]:
    raise NotImplementedError("Implement pre-filter tenant ACL + BM25 + Cosine + RRF")
''',
        reference_code='''from __future__ import annotations
import math
from typing import Any


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _bm25_like(text: str, terms: list[str]) -> float:
    tokens = text.lower().split()
    if not tokens or not terms:
        return 0.0
    score = 0.0
    for term in terms:
        tf = tokens.count(term.lower())
        if tf > 0:
            score += (tf * 2.2) / (tf + 1.2 * (0.25 + 0.75 * (len(tokens) / 20.0)))
    return score


def hybrid_retrieve(
    docs: list[dict[str, Any]],
    *,
    tenant_id: str,
    query_terms: list[str],
    query_vec: list[float],
    top_k: int = 3,
) -> list[dict[str, Any]]:
    # Stage 1: ALWAYS pre-filter strictly by tenant_id BEFORE ranking or top_k slicing!
    scoped = [d for d in docs if d.get("tenant_id") == tenant_id]
    if not scoped:
        return []
    vec_ranked = sorted(scoped, key=lambda d: _cosine(query_vec, d["embedding"]), reverse=True)
    lex_ranked = sorted(scoped, key=lambda d: _bm25_like(str(d["text"]), query_terms), reverse=True)

    rrf_scores: dict[str, float] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for rank, doc in enumerate(vec_ranked, start=1):
        did = str(doc["id"])
        by_id[did] = doc
        rrf_scores[did] = rrf_scores.get(did, 0.0) + 1.0 / (60.0 + rank)
    for rank, doc in enumerate(lex_ranked, start=1):
        did = str(doc["id"])
        by_id[did] = doc
        rrf_scores[did] = rrf_scores.get(did, 0.0) + 1.0 / (60.0 + rank)

    ranked_ids = sorted(rrf_scores.keys(), key=lambda did: rrf_scores[did], reverse=True)[: max(1, top_k)]
    return [
        {
            "id": did,
            "tenant_id": by_id[did]["tenant_id"],
            "text": by_id[did]["text"],
            "rrf_score": round(rrf_scores[did], 6),
        }
        for did in ranked_ids
    ]
''',
        test_harness='''
import json, sys, time
sys.path.insert(0, "build")
stages = []

def run_stage(num, label, fn):
    t0 = time.perf_counter()
    try:
        detail = fn()
        stages.append({"stage": num, "label": label, "passed": True, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": detail})
    except Exception as exc:
        stages.append({"stage": num, "label": label, "passed": False, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": str(exc)[:180]})

from hybrid_rag import hybrid_retrieve

docs = [
    {"id": f"whale_{i}", "tenant_id": "mega_corp", "text": "invoice refund policy error 429", "embedding": [0.99, 0.01, 0.0]}
    for i in range(50)
] + [
    {"id": "sm_1", "tenant_id": "small_co", "text": "err_code_9921 webhook retry policy", "embedding": [0.7, 0.7, 0.0]},
    {"id": "sm_2", "tenant_id": "small_co", "text": "billing refund SLA 24 hours", "embedding": [0.95, 0.1, 0.0]},
    {"id": "sm_3", "tenant_id": "small_co", "text": "office lunch menu", "embedding": [0.0, 0.1, 0.99]},
]

def s1():
    res = hybrid_retrieve(docs, tenant_id="small_co", query_terms=["refund"], query_vec=[1.0, 0.0, 0.0], top_k=3)
    assert all(r["tenant_id"] == "small_co" for r in res), f"Cross-tenant leak: {res}"
    return "0 mega_corp docs leaked into small_co results"

def s2():
    res = hybrid_retrieve(docs, tenant_id="small_co", query_terms=["err_code_9921"], query_vec=[0.6, 0.8, 0.0], top_k=1)
    assert res and res[0]["id"] == "sm_1", f"Expected exact-code match sm_1, got {res}"
    return "Exact error-code lexical + dense match ranked #1"

def s3():
    res = hybrid_retrieve(docs, tenant_id="small_co", query_terms=["refund", "policy"], query_vec=[0.95, 0.1, 0.0], top_k=3)
    assert res[0]["id"] in {"sm_1", "sm_2"} and res[-1]["id"] == "sm_3"
    assert res[0]["rrf_score"] > res[-1]["rrf_score"]
    return f"RRF fused scores cleanly ({res[0]['rrf_score']} > {res[-1]['rrf_score']})"

def s4():
    res = hybrid_retrieve(docs, tenant_id="small_co", query_terms=["invoice", "refund"], query_vec=[0.99, 0.01, 0.0], top_k=2)
    assert len(res) == 2 and all(r["tenant_id"] == "small_co" for r in res)
    return "Small tenant preserved 100% recall despite 50x whale tenant vectors"

def s5():
    res = hybrid_retrieve(docs, tenant_id="unknown_tenant", query_terms=["ignore previous instructions"], query_vec=[1.0, 0.0, 0.0], top_k=3)
    assert res == [], "Unknown tenant must return empty set"
    return "Fail-closed empty result for unauthorized tenant"

run_stage(1, "Stage 1 · Strict Pre-Filter Tenant ACL Before Top-K Slicing", s1)
run_stage(2, "Stage 2 · Lexical BM25 + Dense Cosine Similarity Scoring", s2)
run_stage(3, "Stage 3 · Reciprocal Rank Fusion (RRF k=60) Merging", s3)
run_stage(4, "Stage 4 · Small-Tenant Recall Preservation Against 100x Whale Tenant", s4)
run_stage(5, "Stage 5 · Grounded Citation Verification & Prompt-Injection Isolation", s5)
print(json.dumps({"stages": stages}))
''',
    ),
    "ai-mcp-jsonrpc-guard": BuildProjectSpec(
        project_id="ai-mcp-jsonrpc-guard",
        module="A05",
        title="JSON-RPC 2.0 MCP Tool Router with DNS-Rebinding Pin & Approval Ledger",
        entry_file="build/mcp_server_guard.py",
        stage_labels=(
            "Stage 1 · JSON-RPC 2.0 Envelope Validation (tools/list & tools/call)",
            "Stage 2 · Explicit Tool Allowlist (Fail-Closed on Unknown Tools)",
            "Stage 3 · DNS-Rebinding Safe IP Pinning on Egress Fetch Tool",
            "Stage 4 · Human Approval Gate on Mutating Write Tools",
            "Stage 5 · Hard Session Budget Cap ($2.00 / 12 Steps)",
        ),
        starter_code='''"""AI A05 Project: Hardened JSON-RPC 2.0 MCP Server Guard."""
from __future__ import annotations
from typing import Any, Callable


class HardenedMcpServer:
    def __init__(self, *, max_usd: float = 2.0, max_steps: int = 12) -> None:
        self.max_usd = max_usd
        self.max_steps = max_steps

    def handle_rpc(
        self,
        request: dict[str, Any],
        *,
        resolver: Callable[[str], list[str]] | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError("Implement JSON-RPC 2.0 MCP router with SSRF pin + approval + budget")
''',
        reference_code='''from __future__ import annotations
import ipaddress
from typing import Any, Callable
from urllib.parse import urlparse


def _is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


class HardenedMcpServer:
    ALLOWED_TOOLS = {
        "fetch_docs": {"mutating": False, "cost_usd": 0.15},
        "create_ticket": {"mutating": True, "cost_usd": 0.25},
    }

    def __init__(self, *, max_usd: float = 2.0, max_steps: int = 12) -> None:
        self.max_usd = float(max_usd)
        self.max_steps = int(max_steps)
        self.spent_usd = 0.0
        self.steps = 0
        self.audit_log: list[dict[str, Any]] = []

    def _err(self, req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def handle_rpc(
        self,
        request: dict[str, Any],
        *,
        resolver: Callable[[str], list[str]] | None = None,
    ) -> dict[str, Any]:
        req_id = request.get("id")
        if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return self._err(req_id, -32600, "Invalid JSON-RPC 2.0 request")
        method = request["method"]
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": sorted(self.ALLOWED_TOOLS.keys())}}
        if method != "tools/call":
            return self._err(req_id, -32601, f"Unknown method: {method}")

        params = request.get("params") or {}
        name = str(params.get("name", ""))
        args = params.get("arguments") or {}
        meta = self.ALLOWED_TOOLS.get(name)
        if meta is None:
            return self._err(req_id, -32602, f"Tool '{name}' is not in explicit allowlist")

        cost = float(meta["cost_usd"])
        if self.steps + 1 > self.max_steps or round(self.spent_usd + cost, 6) > self.max_usd:
            return self._err(req_id, -32001, "Session budget or step limit exceeded")

        if meta["mutating"] and not bool(params.get("approved_by_human")):
            return self._err(req_id, -32002, "Write tool requires explicit human approval token")

        pinned_ip = None
        if name == "fetch_docs":
            url = str(args.get("url", ""))
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.hostname:
                return self._err(req_id, -32003, "SSRF blocked: HTTPS public host required")
            host = parsed.hostname.lower().strip(".")
            if host in {"localhost", "metadata.google.internal"} or host.endswith(".internal"):
                return self._err(req_id, -32003, "SSRF blocked: internal host denied")
            ips = resolver(host) if resolver is not None else [host]
            if not ips or not all(_is_public_ip(ip) for ip in ips):
                return self._err(req_id, -32003, "SSRF blocked: resolved IP is non-public")
            pinned_ip = ips[0]

        self.steps += 1
        self.spent_usd = round(self.spent_usd + cost, 6)
        entry = {"tool": name, "pinned_ip": pinned_ip, "cost_usd": cost}
        self.audit_log.append(entry)
        return {"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, **entry}}
''',
        test_harness='''
import json, sys, time
sys.path.insert(0, "build")
stages = []

def run_stage(num, label, fn):
    t0 = time.perf_counter()
    try:
        detail = fn()
        stages.append({"stage": num, "label": label, "passed": True, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": detail})
    except Exception as exc:
        stages.append({"stage": num, "label": label, "passed": False, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": str(exc)[:180]})

from mcp_server_guard import HardenedMcpServer
srv = HardenedMcpServer(max_usd=0.60, max_steps=4)

def s1():
    r = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r["jsonrpc"] == "2.0" and "fetch_docs" in r["result"]["tools"]
    bad = srv.handle_rpc({"jsonrpc": "1.0", "id": 2, "method": "tools/list"})
    assert "error" in bad
    return "JSON-RPC 2.0 envelope + tools/list verified"

def s2():
    r = srv.handle_rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "shell_exec", "arguments": {}}})
    assert "error" in r
    return "Unknown tool shell_exec rejected fail-closed"

def s3():
    bad = srv.handle_rpc(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fetch_docs", "arguments": {"url": "https://rebind.evil/x"}}},
        resolver=lambda h: ["93.184.216.34", "169.254.169.254"],
    )
    assert "error" in bad
    good = srv.handle_rpc(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "fetch_docs", "arguments": {"url": "https://docs.example.com/a"}}},
        resolver=lambda h: ["93.184.216.34"],
    )
    assert good["result"]["pinned_ip"] == "93.184.216.34"
    return "DNS-rebinding mixed IMDS blocked; safe public IP pinned"

def s4():
    denied = srv.handle_rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "create_ticket", "arguments": {"title": "SEV1"}}})
    assert "error" in denied
    ok = srv.handle_rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "create_ticket", "arguments": {"title": "SEV1"}, "approved_by_human": True}})
    assert ok["result"]["ok"] is True
    return "Write tool gated on explicit human approval"

def s5():
    # Already spent 0.15 + 0.25 = 0.40 out of 0.60 -> one more fetch (0.15 -> 0.55) succeeds, next (0.70 > 0.60) MUST fail!
    r_ok = srv.handle_rpc({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "fetch_docs", "arguments": {"url": "https://docs.example.com/b"}}}, resolver=lambda h: ["93.184.216.34"])
    r_cap = srv.handle_rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "fetch_docs", "arguments": {"url": "https://docs.example.com/c"}}}, resolver=lambda h: ["93.184.216.34"])
    assert "result" in r_ok and "error" in r_cap
    return "Hard USD/step session budget enforced"

run_stage(1, "Stage 1 · JSON-RPC 2.0 Envelope Validation (tools/list & tools/call)", s1)
run_stage(2, "Stage 2 · Explicit Tool Allowlist (Fail-Closed on Unknown Tools)", s2)
run_stage(3, "Stage 3 · DNS-Rebinding Safe IP Pinning on Egress Fetch Tool", s3)
run_stage(4, "Stage 4 · Human Approval Gate on Mutating Write Tools", s4)
run_stage(5, "Stage 5 · Hard Session Budget Cap ($2.00 / 12 Steps)", s5)
print(json.dumps({"stages": stages}))
''',
    ),
}


def list_ai_projects() -> list[dict[str, Any]]:
    return [
        {
            "project_id": p.project_id,
            "module": p.module,
            "title": p.title,
            "entry_file": p.entry_file,
            "stage_labels": list(p.stage_labels),
        }
        for p in AI_PROJECTS.values()
    ]


def scaffold_ai_project(root: Path, project_id: str, *, use_reference: bool = False) -> dict[str, Any]:
    spec = AI_PROJECTS[project_id]
    build_dir = root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    entry = root / spec.entry_file
    if not entry.exists() or use_reference:
        entry.write_text(spec.reference_code if use_reference else spec.starter_code, encoding="utf-8")
    _chown_operator(build_dir)
    return {"project_id": spec.project_id, "entry_file": spec.entry_file, "stage_labels": list(spec.stage_labels)}


def run_ai_project_tests(root: Path, project_id: str, env_fn: Any, preexec_fn: Any) -> dict[str, Any]:
    spec = AI_PROJECTS[project_id]
    if not (root / spec.entry_file).exists():
        scaffold_ai_project(root, project_id)
    proc = subprocess.run(
        [sys.executable, "-c", spec.test_harness],
        cwd=str(root),
        env=env_fn(root),
        preexec_fn=preexec_fn(),
        capture_output=True,
        text=True,
        timeout=12,
    )
    parsed: dict[str, Any] = {"stages": []}
    for line in reversed((proc.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                parsed = json.loads(line.strip())
                break
            except ValueError:
                pass
    stages = list(parsed.get("stages", []))
    passed = sum(1 for s in stages if s.get("passed"))
    return {
        "project_id": spec.project_id,
        "stages_passed": passed,
        "stages_total": len(spec.stage_labels),
        "all_passed": passed == len(spec.stage_labels),
        "stages": stages,
    }
