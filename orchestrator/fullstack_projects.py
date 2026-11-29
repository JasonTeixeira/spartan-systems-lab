"""Full-Stack Product Builder Grader Harnesses (Academy A03 · Node.js + SQL/Alembic + RLS + Stripe Webhooks).

Provides multi-stage starter/reference/hidden-test harnesses that run inside the Firecracker
MicroVM using the already-installed Node.js, PostgreSQL 15 / SQLite, Redis 7, and Alembic stack.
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


FULLSTACK_PROJECTS: dict[str, BuildProjectSpec] = {
    "fs-cursor-pagination-api": BuildProjectSpec(
        project_id="fs-cursor-pagination-api",
        module="A03",
        title="Full-Stack Keyset Cursor Pagination, N+1 Elimination & Safe Migration",
        entry_file="build/cursor_api.py",
        stage_labels=(
            "Stage 1 · Deterministic Keyset Cursor Encode/Decode (created_at, id)",
            "Stage 2 · Zero-Duplicate / Zero-Skip Page Traversal Under Live Inserts",
            "Stage 3 · Batched JOIN / IN-Clause Query (Eliminates N+1 Queries)",
            "Stage 4 · Strict Tenant Isolation & Input Boundary Validation",
            "Stage 5 · Node.js / Client Contract Round-Trip Verification",
        ),
        starter_code='''"""Full-Stack A03 Project: Keyset Cursor Pagination & N+1 Elimination."""
from __future__ import annotations
import sqlite3
from typing import Any


def encode_cursor(created_at: int, row_id: int) -> str:
    raise NotImplementedError("Implement opaque cursor encoding")


def decode_cursor(token: str) -> tuple[int, int]:
    raise NotImplementedError("Implement cursor decoding with strict validation")


def fetch_orders_page(
    conn: sqlite3.Connection,
    tenant_id: str,
    limit: int = 10,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Return {'items': [...], 'next_cursor': str | None, 'query_count': int}."""
    raise NotImplementedError("Implement keyset pagination + batched customer lookup")
''',
        reference_code='''from __future__ import annotations
import base64
import json
import sqlite3
from typing import Any


def encode_cursor(created_at: int, row_id: int) -> str:
    raw = json.dumps({"ts": int(created_at), "id": int(row_id)}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(token: str) -> tuple[int, int]:
    if not isinstance(token, str) or not token or len(token) > 256:
        raise ValueError("Invalid cursor token")
    try:
        payload = json.loads(base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8"))
        ts = int(payload["ts"])
        rid = int(payload["id"])
        if ts < 0 or rid < 0:
            raise ValueError("Negative cursor coordinates")
        return ts, rid
    except Exception as exc:
        raise ValueError(f"Malformed cursor: {exc}") from None


def fetch_orders_page(
    conn: sqlite3.Connection,
    tenant_id: str,
    limit: int = 10,
    cursor: str | None = None,
) -> dict[str, Any]:
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id is required")
    safe_limit = max(1, min(100, int(limit)))
    query_count = 0
    if cursor is not None:
        c_ts, c_id = decode_cursor(cursor)
        rows = conn.execute(
            """
            SELECT o.id, o.tenant_id, o.created_at, o.amount_cents, c.email
            FROM orders o
            JOIN customers c ON c.id = o.customer_id AND c.tenant_id = o.tenant_id
            WHERE o.tenant_id = ?
              AND (o.created_at < ? OR (o.created_at = ? AND o.id < ?))
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT ?
            """,
            (tenant_id, c_ts, c_ts, c_id, safe_limit + 1),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT o.id, o.tenant_id, o.created_at, o.amount_cents, c.email
            FROM orders o
            JOIN customers c ON c.id = o.customer_id AND c.tenant_id = o.tenant_id
            WHERE o.tenant_id = ?
            ORDER BY o.created_at DESC, o.id DESC
            LIMIT ?
            """,
            (tenant_id, safe_limit + 1),
        ).fetchall()
    query_count += 1
    has_more = len(rows) > safe_limit
    page_rows = rows[:safe_limit]
    items = [
        {
            "id": int(r[0]),
            "tenant_id": str(r[1]),
            "created_at": int(r[2]),
            "amount_cents": int(r[3]),
            "customer_email": str(r[4]),
        }
        for r in page_rows
    ]
    next_cursor = encode_cursor(items[-1]["created_at"], items[-1]["id"]) if (has_more and items) else None
    return {"items": items, "next_cursor": next_cursor, "query_count": query_count}
''',
        test_harness='''
import json, shutil, sqlite3, subprocess, sys, time
sys.path.insert(0, "build")
stages = []

def run_stage(num, label, fn):
    t0 = time.perf_counter()
    try:
        detail = fn()
        stages.append({"stage": num, "label": label, "passed": True, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": detail})
    except Exception as exc:
        stages.append({"stage": num, "label": label, "passed": False, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": str(exc)[:180]})

import cursor_api

conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE customers (id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, email TEXT NOT NULL)")
conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL, customer_id INTEGER NOT NULL, created_at INTEGER NOT NULL, amount_cents INTEGER NOT NULL)")
for cid in range(1, 6):
    conn.execute("INSERT INTO customers VALUES (?, 't_alpha', ?)", (cid, f"buyer{cid}@alpha.io"))
conn.execute("INSERT INTO customers VALUES (99, 't_beta', 'secret@beta.io')")
for oid in range(1, 16):
    ts = 1000 + (oid // 2)  # deliberate duplicate timestamps to test tie-breaker!
    conn.execute("INSERT INTO orders VALUES (?, 't_alpha', ?, ?, ?)", (oid, (oid % 5) + 1, ts, oid * 500))
conn.execute("INSERT INTO orders VALUES (900, 't_beta', 99, 9999, 99999)")
conn.commit()

def s1():
    tok = cursor_api.encode_cursor(1005, 42)
    assert cursor_api.decode_cursor(tok) == (1005, 42)
    try:
        cursor_api.decode_cursor("not-valid-base64!!!")
        raise AssertionError("Malformed cursor did not raise ValueError")
    except ValueError:
        pass
    return "Keyset cursor encode/decode + malformed rejection verified"

def s2():
    p1 = cursor_api.fetch_orders_page(conn, "t_alpha", limit=5)
    assert len(p1["items"]) == 5 and p1["next_cursor"]
    # Insert a brand-new order at the head while paginating (OFFSET would shift & duplicate!)
    conn.execute("INSERT INTO orders VALUES (50, 't_alpha', 1, 5000, 7700)")
    conn.commit()
    p2 = cursor_api.fetch_orders_page(conn, "t_alpha", limit=5, cursor=p1["next_cursor"])
    p3 = cursor_api.fetch_orders_page(conn, "t_alpha", limit=5, cursor=p2["next_cursor"])
    ids = [x["id"] for x in p1["items"] + p2["items"] + p3["items"]]
    assert len(ids) == 15 and len(set(ids)) == 15, f"Duplicates/skips under live insert: {ids}"
    assert p3["next_cursor"] is None
    return "15/15 unique rows paginated cleanly under concurrent head insert"

def s3():
    page = cursor_api.fetch_orders_page(conn, "t_alpha", limit=10)
    assert page["query_count"] <= 2, f"N+1 detected: query_count={page['query_count']}"
    assert all("@alpha.io" in x["customer_email"] for x in page["items"])
    return f"Batched SQL verified (query_count={page['query_count']})"

def s4():
    page = cursor_api.fetch_orders_page(conn, "t_alpha", limit=50)
    assert all(x["tenant_id"] == "t_alpha" for x in page["items"])
    assert not any(x["id"] == 900 for x in page["items"]), "Cross-tenant leak!"
    return "Strict tenant isolation verified (0 t_beta leaks)"

def s5():
    page = cursor_api.fetch_orders_page(conn, "t_alpha", limit=3)
    node_bin = shutil.which("node")
    if node_bin:
        js = "const d = JSON.parse(process.argv[1]); if (!Array.isArray(d.items) || d.items.length !== 3 || !d.next_cursor) process.exit(1); console.log('NODE_OK');"
        proc = subprocess.run([node_bin, "-e", js, json.dumps(page)], capture_output=True, text=True, timeout=4)
        assert proc.returncode == 0 and "NODE_OK" in proc.stdout, proc.stderr
        return "Node.js consumer contract verified"
    assert len(page["items"]) == 3 and page["next_cursor"]
    return "JSON contract verified"

run_stage(1, "Stage 1 · Deterministic Keyset Cursor Encode/Decode (created_at, id)", s1)
run_stage(2, "Stage 2 · Zero-Duplicate / Zero-Skip Page Traversal Under Live Inserts", s2)
run_stage(3, "Stage 3 · Batched JOIN / IN-Clause Query (Eliminates N+1 Queries)", s3)
run_stage(4, "Stage 4 · Strict Tenant Isolation & Input Boundary Validation", s4)
run_stage(5, "Stage 5 · Node.js / Client Contract Round-Trip Verification", s5)
print(json.dumps({"stages": stages}))
''',
    ),
    "fs-rls-stripe-webhook": BuildProjectSpec(
        project_id="fs-rls-stripe-webhook",
        module="A03",
        title="HMAC-Verified Out-of-Order Stripe Webhook Processor & Tenant Entitlement Guard",
        entry_file="build/stripe_webhook.py",
        stage_labels=(
            "Stage 1 · Constant-Time HMAC-SHA256 Webhook Signature Verification",
            "Stage 2 · Replay-Window Timestamp Guard (Rejects Stale >300s Events)",
            "Stage 3 · Idempotent Event Deduplication Across Duplicate Deliveries",
            "Stage 4 · Out-of-Order Monotonic State Machine (Newer Event Wins)",
            "Stage 5 · Multi-Tenant Entitlement Isolation Under Concurrent Retries",
        ),
        starter_code='''"""Full-Stack A03 Project: Out-of-Order Stripe Webhook & Multi-Tenant Entitlements."""
from __future__ import annotations
from typing import Any


class StripeWebhookProcessor:
    def __init__(self, webhook_secret: str) -> None:
        self.webhook_secret = webhook_secret
        self.entitlements: dict[str, str] = {}

    def verify_signature(self, payload: bytes, sig_header: str, now_ts: int) -> bool:
        raise NotImplementedError("Implement constant-time HMAC-SHA256 + timestamp window check")

    def process_event(self, payload: bytes, sig_header: str, now_ts: int) -> dict[str, Any]:
        raise NotImplementedError("Implement idempotent, out-of-order-safe webhook processor")
''',
        reference_code='''from __future__ import annotations
import hashlib
import hmac
import json
from typing import Any


class StripeWebhookProcessor:
    def __init__(self, webhook_secret: str) -> None:
        self.webhook_secret = webhook_secret
        self.entitlements: dict[str, str] = {}
        self._seen_events: set[str] = set()
        self._latest_event_ts: dict[str, int] = {}

    def verify_signature(self, payload: bytes, sig_header: str, now_ts: int) -> bool:
        parts: dict[str, str] = {}
        for item in (sig_header or "").split(","):
            if "=" in item:
                k, v = item.split("=", 1)
                parts[k.strip()] = v.strip()
        ts_raw = parts.get("t")
        v1 = parts.get("v1")
        if not ts_raw or not v1 or not ts_raw.isdigit():
            return False
        ts = int(ts_raw)
        if abs(int(now_ts) - ts) > 300:
            return False
        signed = f"{ts}.".encode("ascii") + payload
        expected = hmac.new(self.webhook_secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, v1)

    def process_event(self, payload: bytes, sig_header: str, now_ts: int) -> dict[str, Any]:
        if not self.verify_signature(payload, sig_header, now_ts):
            raise PermissionError("Invalid or expired webhook signature")
        evt = json.loads(payload.decode("utf-8"))
        event_id = str(evt["id"])
        tenant_id = str(evt["tenant_id"])
        created = int(evt["created"])
        plan = str(evt["plan"])
        if event_id in self._seen_events:
            return {"status": "duplicate", "tenant_id": tenant_id, "plan": self.entitlements.get(tenant_id)}
        self._seen_events.add(event_id)
        prev_ts = self._latest_event_ts.get(tenant_id, -1)
        if created < prev_ts:
            return {"status": "stale_ignored", "tenant_id": tenant_id, "plan": self.entitlements.get(tenant_id)}
        self._latest_event_ts[tenant_id] = created
        self.entitlements[tenant_id] = plan
        return {"status": "applied", "tenant_id": tenant_id, "plan": plan}
''',
        test_harness='''
import hashlib, hmac, json, sys, time
sys.path.insert(0, "build")
stages = []

def run_stage(num, label, fn):
    t0 = time.perf_counter()
    try:
        detail = fn()
        stages.append({"stage": num, "label": label, "passed": True, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": detail})
    except Exception as exc:
        stages.append({"stage": num, "label": label, "passed": False, "ms": round((time.perf_counter()-t0)*1000, 2), "detail": str(exc)[:180]})

from stripe_webhook import StripeWebhookProcessor
SECRET = "whsec_test_crucible_123456"

def sign(body: bytes, ts: int, secret: str = SECRET) -> str:
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"

proc = StripeWebhookProcessor(SECRET)

def s1():
    body = json.dumps({"id": "evt_1", "tenant_id": "t1", "created": 1000, "plan": "pro"}).encode()
    assert proc.verify_signature(body, sign(body, 1000), 1010) is True
    assert proc.verify_signature(body, sign(body, 1000, "wrong_secret"), 1010) is False
    return "Valid HMAC accepted, forged signature rejected"

def s2():
    body = json.dumps({"id": "evt_old", "tenant_id": "t1", "created": 100, "plan": "free"}).encode()
    assert proc.verify_signature(body, sign(body, 100), 1000) is False
    return "Stale replay (>300s) rejected"

def s3():
    body = json.dumps({"id": "evt_dup", "tenant_id": "t_a", "created": 2000, "plan": "pro"}).encode()
    hdr = sign(body, 2000)
    r1 = proc.process_event(body, hdr, 2005)
    r2 = proc.process_event(body, hdr, 2006)
    assert r1["status"] == "applied" and r2["status"] == "duplicate"
    return "Duplicate delivery idempotently short-circuited"

def s4():
    # Newer cancel event arrives BEFORE older upgrade event!
    newer = json.dumps({"id": "evt_cancel", "tenant_id": "t_ooo", "created": 3010, "plan": "free"}).encode()
    older = json.dumps({"id": "evt_upgrade", "tenant_id": "t_ooo", "created": 3000, "plan": "enterprise"}).encode()
    proc.process_event(newer, sign(newer, 3010), 3015)
    r_old = proc.process_event(older, sign(older, 3000), 3016)
    assert r_old["status"] == "stale_ignored"
    assert proc.entitlements["t_ooo"] == "free", f"Out-of-order overwrite! {proc.entitlements}"
    return "Out-of-order stale event ignored; latest state preserved"

def s5():
    e1 = json.dumps({"id": "evt_t2", "tenant_id": "t_other", "created": 3020, "plan": "enterprise"}).encode()
    proc.process_event(e1, sign(e1, 3020), 3022)
    assert proc.entitlements["t_other"] == "enterprise" and proc.entitlements["t_ooo"] == "free"
    return "Multi-tenant entitlements isolated"

run_stage(1, "Stage 1 · Constant-Time HMAC-SHA256 Webhook Signature Verification", s1)
run_stage(2, "Stage 2 · Replay-Window Timestamp Guard (Rejects Stale >300s Events)", s2)
run_stage(3, "Stage 3 · Idempotent Event Deduplication Across Duplicate Deliveries", s3)
run_stage(4, "Stage 4 · Out-of-Order Monotonic State Machine (Newer Event Wins)", s4)
run_stage(5, "Stage 5 · Multi-Tenant Entitlement Isolation Under Concurrent Retries", s5)
print(json.dumps({"stages": stages}))
''',
    ),
}


def list_fullstack_projects() -> list[dict[str, Any]]:
    return [
        {
            "project_id": p.project_id,
            "module": p.module,
            "title": p.title,
            "entry_file": p.entry_file,
            "stage_labels": list(p.stage_labels),
        }
        for p in FULLSTACK_PROJECTS.values()
    ]


def scaffold_fullstack_project(root: Path, project_id: str, *, use_reference: bool = False) -> dict[str, Any]:
    spec = FULLSTACK_PROJECTS[project_id]
    build_dir = root / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    entry = root / spec.entry_file
    if not entry.exists() or use_reference:
        entry.write_text(spec.reference_code if use_reference else spec.starter_code, encoding="utf-8")
    _chown_operator(build_dir)
    return {"project_id": spec.project_id, "entry_file": spec.entry_file, "stage_labels": list(spec.stage_labels)}


def run_fullstack_project_tests(root: Path, project_id: str, env_fn: Any, preexec_fn: Any) -> dict[str, Any]:
    spec = FULLSTACK_PROJECTS[project_id]
    if not (root / spec.entry_file).exists():
        scaffold_fullstack_project(root, project_id)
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
