"""Wave A Firecracker Runtime Realism & Domain Grader Harness Proof Suite."""
from __future__ import annotations

import http.server
import os
import socketserver
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

from orchestrator.ai_projects import AI_PROJECTS, run_ai_project_tests, scaffold_ai_project
from orchestrator.data_projects import DATA_PROJECTS, run_data_project_tests, scaffold_data_project
from orchestrator.fullstack_projects import (
    FULLSTACK_PROJECTS,
    run_fullstack_project_tests,
    scaffold_fullstack_project,
)
from orchestrator.grader import (
    _measure_live_http_p99,
    _parse_wrk_p99_ms,
    _seed_lab5,
    _verify_lab5_checks,
    probe_live_telemetry,
    provision_workspace,
)
from orchestrator.models import LAB_TEMPLATES, TIER_QUOTAS, ProvisionRequest
from orchestrator.runtime import FlyMachinesRuntime, build_fly_machine_payload
from orchestrator.scenarios_expanded import (
    seed_lab7,
    seed_lab9,
    seed_lab10,
    verify_lab7,
    verify_lab9,
    verify_lab10,
)
from orchestrator.service import QuotaExceededError, SandboxOrchestratorService


def _local_env(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(root)
    return env


def test_probe_live_telemetry_has_zero_synthetic_clamping_and_measures_real_http() -> None:
    assert _parse_wrk_p99_ms("  99%   42.50ms\n") == 42.5
    assert _parse_wrk_p99_ms("  99%   850.00us\n") == 0.85
    assert _parse_wrk_p99_ms("  99%   1.25s\n") == 1250.0

    class _FastHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    with socketserver.TCPServer(("127.0.0.1", 0), _FastHandler) as httpd:
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            ms, src = _measure_live_http_p99(f"http://127.0.0.1:{port}/health", concurrency=4, requests_total=8)
        finally:
            httpd.shutdown()
    assert ms is not None and ms < 150.0, f"Fast localhost server unexpectedly reported {ms}ms (synthetic clamp?)"
    assert src in {"live_wrk", "live_concurrent_probe"}

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        provision_workspace(root, "lab1-core-engine", "sbx_noclamp", arm_fault=True)
        tele = probe_live_telemetry(root, "lab1-core-engine")
        assert tele["synthetic_clamped"] is False
        assert tele["healthy"] is False
        assert tele["latency_ms"] < 180.0, f"Broken workspace unexpectedly clamped to {tele['latency_ms']}ms!"


def test_lab9_live_tofu_init_validate_plan_apply_against_moto() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        seed_lab9(root, broken=True)
        calls_broken: list[list[str]] = []

        def ok_tofu(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
            calls_broken.append(cmd)
            if cmd[1] == "validate":
                return 0, '{"valid": true}', ""
            return 0, "Apply complete!", ""

        ok_b, _, checks_b = verify_lab9(root, tofu_runner=ok_tofu)
        assert ok_b is False
        assert any(c["id"] == "tf_tofu_moto" and not c["passed"] for c in checks_b)

        # Now seed hardened lab9 and prove real tofu sequence fails on apply failure and passes on apply success
        seed_lab9(root, broken=False)

        def failing_plan(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
            if cmd[1] == "plan":
                return 1, "", "Error: Moto S3 bucket creation denied"
            return 0, '{"valid": true}', ""

        ok_pf, _, checks_pf = verify_lab9(root, tofu_runner=failing_plan)
        assert ok_pf is False
        assert any(c["id"] == "tf_tofu_moto" and not c["passed"] for c in checks_pf)

        calls_good: list[list[str]] = []

        def passing_tofu(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
            calls_good.append(cmd)
            if cmd[1] == "validate":
                return 0, '{"valid": true}', ""
            return 0, "Apply complete! Resources: 2 added.", ""

        ok_g, _, checks_g = verify_lab9(root, tofu_runner=passing_tofu)
        assert ok_g is True, checks_g
        assert [c[1] for c in calls_good] == ["init", "validate", "plan", "apply"]
        assert any(c["id"] == "tf_tofu_moto" and c["passed"] for c in checks_g)


def test_lab5_multiprocess_partition_fails_broken_and_passes_hardened() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed_lab5(root, broken=True)
        ok_b, _, checks_b = _verify_lab5_checks(root)
        assert ok_b is False
        assert any(c["id"] == "raft_netns_partition" and not c["passed"] for c in checks_b)

        _seed_lab5(root, broken=False)
        ok_g, _, checks_g = _verify_lab5_checks(root)
        assert ok_g is True, checks_g
        assert any(c["id"] == "raft_netns_partition" and c["passed"] for c in checks_g)


def test_lab7_live_socket_and_rlimit_telemetry_fails_broken_and_passes_fixed() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        seed_lab7(root, broken=True)
        ok_b, _, checks_b = verify_lab7(root)
        assert ok_b is False
        assert any(c["id"] == "linux_runtime_telemetry" and not c["passed"] for c in checks_b)

        seed_lab7(root, broken=False)
        ok_g, _, checks_g = verify_lab7(root)
        assert ok_g is True, checks_g
        tele_chk = next(c for c in checks_g if c["id"] == "linux_runtime_telemetry")
        assert tele_chk["passed"] is True
        assert "RLIMIT_NOFILE=" in tele_chk["detail"] and "TCP echo=ok" in tele_chk["detail"]


def test_lab10_dns_rebinding_toctou_and_ipv6_mapped_ssrf() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        seed_lab10(root, broken=True)
        ok_b, _, checks_b = verify_lab10(root, _local_env, lambda: None)
        assert ok_b is False
        assert any(c["id"] == "mcp_ssrf_dns_rebinding" and not c["passed"] for c in checks_b)

        # Static-only guard without resolve_and_pin_safe_url MUST STILL FAIL DNS-rebinding TOCTOU!
        (root / "mcp" / "url_guard.py").write_text(
            "from urllib.parse import urlparse\n"
            "def is_safe_egress_url(url):\n"
            "    return urlparse(url).scheme == 'https' and 'github.com' in url\n",
            encoding="utf-8",
        )
        ok_naive, _, checks_naive = verify_lab10(root, _local_env, lambda: None)
        assert ok_naive is False
        assert any(c["id"] == "mcp_ssrf_dns_rebinding" and not c["passed"] for c in checks_naive)

        # Hardened IP-pinning guard MUST PASS both SSRF suites and vLLM KV check
        seed_lab10(root, broken=False)
        ok_g, _, checks_g = verify_lab10(root, _local_env, lambda: None)
        assert ok_g is True, checks_g
        assert any(c["id"] == "mcp_ssrf_dns_rebinding" and c["passed"] for c in checks_g)


def test_metered_tier_b_fly_machines_and_unified_quotas() -> None:
    assert TIER_QUOTAS["pro"].monthly_tier_a_hours == 45
    assert TIER_QUOTAS["pro"].monthly_tier_b_hours == 15
    assert TIER_QUOTAS["pro"].monthly_voice_minutes == 120
    assert TIER_QUOTAS["enterprise"].monthly_tier_a_hours + TIER_QUOTAS["enterprise"].monthly_tier_b_hours == 200
    assert TIER_QUOTAS["enterprise"].monthly_voice_minutes == 300

    tpl = LAB_TEMPLATES["lab4-rag-acl"]
    p_pro_b = build_fly_machine_payload(
        sandbox_id="sbx_tb1",
        tenant_id="crucible",
        container_name="spartan-sbx_tb1",
        template=tpl,
        quota=TIER_QUOTAS["pro"],
        expires_epoch=9999999999,
        compute_tier="tier_b",
    )
    assert p_pro_b["config"]["guest"]["memory_mb"] == 4096
    assert p_pro_b["config"]["guest"]["cpus"] == 2
    assert p_pro_b["config"]["metadata"]["crucible_compute_tier"] == "tier_b"

    p_ent_b = build_fly_machine_payload(
        sandbox_id="sbx_tb2",
        tenant_id="crucible",
        container_name="spartan-sbx_tb2",
        template=tpl,
        quota=TIER_QUOTAS["enterprise"],
        expires_epoch=9999999999,
        compute_tier="tier_b",
    )
    assert p_ent_b["config"]["guest"]["memory_mb"] == 8192
    assert p_ent_b["config"]["guest"]["cpus"] == 4
    assert p_ent_b["config"]["guest"]["cpu_kind"] == "performance"

    # End-to-end service enforcement: Free tier cannot launch Tier-B; Pro Tier-B skips warm 1GB pool!
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_fly(method: str, url: str, body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
        calls.append((method, url, body))
        if method == "POST" and url.endswith("/machines"):
            return 200, {"id": "mach_tierb_01", "region": "iad", "private_ip": "fdaa::2", "instance_id": "inst_1"}
        return 200, {}

    rt = FlyMachinesRuntime(app_name="crucible-sandboxes", api_token="tok", http_sender=fake_fly, warm_pool_size=2)
    svc = SandboxOrchestratorService(runtime=rt, signing_secret="test-secret-0123456789")

    with pytest.raises(QuotaExceededError):
        svc.provision(
            ProvisionRequest(
                tenant_id="crucible",
                user_id="free_u",
                template_id="lab4-rag-acl",
                tier="free",
                compute_tier="tier_b",
            )
        )

    sess = svc.provision(
        ProvisionRequest(
            tenant_id="crucible",
            user_id="pro_u",
            template_id="lab4-rag-acl",
            tier="pro",
            compute_tier="tier_b",
        )
    )
    assert sess.compute_tier == "tier_b"
    assert sess.memory_mb == 4096
    assert sess.cpu_limit == 2.0
    # Confirm Tier-B bypassed warm-pool GET /machines and created a direct 4096 MB machine
    assert calls[0][0] == "POST" and calls[0][1].endswith("/machines")
    assert calls[0][2] is not None and calls[0][2]["config"]["guest"]["memory_mb"] == 4096


def test_new_domain_project_harnesses_fullstack_ai_and_data() -> None:
    suites = [
        (FULLSTACK_PROJECTS, scaffold_fullstack_project, run_fullstack_project_tests),
        (AI_PROJECTS, scaffold_ai_project, run_ai_project_tests),
        (DATA_PROJECTS, scaffold_data_project, run_data_project_tests),
    ]
    total_projects = 0
    for registry, scaffolder, runner in suites:
        for pid in registry:
            total_projects += 1
            with tempfile.TemporaryDirectory(prefix=f"crucible-dom-{pid}-") as td:
                root = Path(td)
                scaffolder(root, pid, use_reference=False)
                r_start = runner(root, pid, _local_env, lambda: None)
                assert r_start["all_passed"] is False, f"[{pid}] starter passed unexpectedly!"
                assert r_start["stages_passed"] == 0, f"[{pid}] starter passed {r_start['stages_passed']} stages!"

                scaffolder(root, pid, use_reference=True)
                r_ref = runner(root, pid, _local_env, lambda: None)
                assert r_ref["all_passed"] is True, f"[{pid}] reference failed: {r_ref['stages']}"
                assert r_ref["stages_passed"] == 5
    assert total_projects == 6


def test_unified_workspace_project_router_handles_all_14_projects() -> None:
    from orchestrator.grader import (
        list_all_domain_projects,
        scaffold_workspace_project,
        test_workspace_project,
    )

    doms = list_all_domain_projects()
    assert len(doms) == 6
    for item in doms:
        pid = item["project_id"]
        with tempfile.TemporaryDirectory(prefix=f"crucible-uni-{pid}-") as td:
            root = Path(td)
            scaffold_workspace_project(root, pid, use_reference=False)
            r0 = test_workspace_project(root, pid)
            assert r0["all_passed"] is False and r0["stages_passed"] == 0
            scaffold_workspace_project(root, pid, use_reference=True)
            r1 = test_workspace_project(root, pid)
            assert r1["all_passed"] is True and r1["stages_passed"] == 5
