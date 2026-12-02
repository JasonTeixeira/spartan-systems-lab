"""Stateless multi-tenant sandbox lifecycle service: quotas, IDOR guards, durable store, TTL janitor & receipts."""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from datetime import UTC, datetime
from typing import Any, cast

from orchestrator.grader import get_scenario_spec
from orchestrator.models import (
    LAB_TEMPLATES,
    TIER_QUOTAS,
    ChaosInjectResponse,
    ProvisionRequest,
    SandboxSession,
    VerifySandboxResponse,
)
from orchestrator.runtime import (
    FlyMachinesRuntime,
    SandboxRuntime,
    create_terminal_token,
    security_profile_summary,
)
from orchestrator.store import InMemorySessionStore, SessionStore, StoredSandboxRecord
from tools.war_room import ChaosFault, compute_receipt_sha256, select_blind_fault


class QuotaExceededError(Exception):
    pass


class SandboxNotFoundError(Exception):
    pass


class SandboxAccessDeniedError(Exception):
    pass


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def _extract_volume_id(security_profile: list[str]) -> str | None:
    for item in security_profile:
        if item.startswith("persistent-volume="):
            val = item.split("=", 1)[1].strip()
            if val:
                return val
    return None


def _extract_compute_tier(security_profile: list[str]) -> str:
    for item in security_profile:
        if item.startswith("compute-tier="):
            val = item.split("=", 1)[1].strip()
            if val in {"tier_a", "tier_b"}:
                return val
    return "tier_a"


def _record_to_session(rec: StoredSandboxRecord, *, include_token: bool = False) -> SandboxSession:
    return SandboxSession(
        sandbox_id=rec.sandbox_id,
        tenant_id=rec.tenant_id,
        user_id=rec.user_id,
        template_id=rec.template_id,  # type: ignore[arg-type]
        module=rec.module_id,
        tier=rec.tier,  # type: ignore[arg-type]
        compute_tier=_extract_compute_tier(rec.security_profile),  # type: ignore[arg-type]
        status=rec.status,  # type: ignore[arg-type]
        backend=rec.backend,
        fly_machine_id=rec.fly_machine_id,
        region=rec.region,
        volume_id=_extract_volume_id(rec.security_profile),
        container_name=rec.container_name,
        network_name=rec.network_name,
        cpu_limit=rec.cpu_limit,
        memory_mb=rec.memory_mb,
        pids_limit=rec.pids_limit,
        created_at=datetime.fromtimestamp(rec.created_epoch, UTC).isoformat(),
        expires_at=datetime.fromtimestamp(rec.expires_epoch, UTC).isoformat(),
        terminal_ws_url=rec.terminal_ws_url,
        terminal_token=rec.terminal_token if include_token else None,
        blind_fault_armed=rec.blind_fault_armed,
        blind_symptom=rec.blind_symptom,
        security_profile=list(rec.security_profile),
    )


class SandboxOrchestratorService:
    def __init__(
        self,
        *,
        runtime: SandboxRuntime,
        signing_secret: str,
        ws_base_url: str = "wss://sandbox.sageideas.dev/ws",
        store: SessionStore | None = None,
        max_global_sandboxes: int = 150,
        health_count_cache_ttl_sec: float = 5.0,
    ) -> None:
        if len(signing_secret) < 16:
            raise ValueError("signing_secret must be at least 16 characters")
        self.runtime = runtime
        self._signing_secret = signing_secret
        self._ws_base_url = ws_base_url.rstrip("/")
        self._store: SessionStore = store or InMemorySessionStore()
        self._max_global_sandboxes = max(1, int(max_global_sandboxes))
        self._health_count_cache_ttl_sec = max(0.0, float(health_count_cache_ttl_sec))
        self._provision_lock = threading.Lock()
        self._reap_lock = threading.Lock()
        self._inflight_global = 0
        self._inflight_per_user: dict[tuple[str, str], int] = {}
        self._count_cache: tuple[float, int] | None = None

    @property
    def store_name(self) -> str:
        return getattr(self._store, "store_name", "memory")

    @property
    def max_global_sandboxes(self) -> int:
        return self._max_global_sandboxes

    def _now(self) -> float:
        return time.time()

    def _invalidate_count_cache(self) -> None:
        self._count_cache = None

    def reap_expired(self, now_epoch: float | None = None, limit: int = 50) -> list[str]:
        now = self._now() if now_epoch is None else now_epoch
        reaped: list[str] = []
        claimed_any = False
        with self._reap_lock:
            try:
                list_exp = getattr(self._store, "list_expired", None)
                candidates = (
                    list_exp(now_epoch=now, limit=limit)
                    if callable(list_exp)
                    else [r for r in self._store.list_running() if now >= r.expires_epoch][:limit]
                )
                claim_fn = getattr(self._store, "claim_for_reap", None)
                for rec in candidates:
                    if now < rec.expires_epoch:
                        continue
                    if callable(claim_fn):
                        # Atomic multi-replica CAS claim so two replicas never double-stop the same VM
                        won = claim_fn(rec.sandbox_id, now_epoch=now)
                        if not won:
                            continue
                    else:
                        rec.status = "expired"
                        rec.terminal_token = None
                        self._store.upsert(rec)
                    claimed_any = True
                    try:
                        self.runtime.stop_sandbox(
                            container_name=rec.container_name,
                            network_name=rec.network_name,
                            machine_id=rec.fly_machine_id,
                        )
                        reaped.append(rec.sandbox_id)
                    except Exception:
                        # Isolate per-VM teardown failures so remaining expired sandboxes still reap
                        continue
            finally:
                if claimed_any:
                    self._invalidate_count_cache()
        return reaped

    def active_count(self, *, use_cache: bool = False) -> int:
        now = self._now()
        if use_cache and self._count_cache is not None:
            cached_at, cached_val = self._count_cache
            if (now - cached_at) < self._health_count_cache_ttl_sec:
                return cached_val
        count_fn = getattr(self._store, "count_running", None)
        if callable(count_fn):
            total = int(count_fn(now_epoch=now))
        else:
            total = sum(1 for r in self._store.list_running() if now < r.expires_epoch)
        self._count_cache = (now, total)
        return total

    def authenticate_terminal_record(
        self, *, sandbox_id: str, token: str
    ) -> StoredSandboxRecord | None:
        rec = self._store.get(sandbox_id)
        if (
            rec is None
            or rec.status != "running"
            or self._now() >= rec.expires_epoch
            or not token
            or not rec.terminal_token
            or not hmac.compare_digest(token, rec.terminal_token)
        ):
            return None
        return rec

    def authenticate_terminal(self, *, sandbox_id: str, token: str) -> SandboxSession | None:
        rec = self.authenticate_terminal_record(sandbox_id=sandbox_id, token=token)
        return _record_to_session(rec, include_token=True) if rec is not None else None

    def list_user_sandboxes(self, *, tenant_id: str, user_id: str) -> list[SandboxSession]:
        now = self._now()
        return [
            _record_to_session(r, include_token=False)
            for r in self._store.list_running(tenant_id=tenant_id, user_id=user_id)
            if now < r.expires_epoch
        ]

    def list_all_active(self) -> list[SandboxSession]:
        now = self._now()
        return [
            _record_to_session(r, include_token=False)
            for r in self._store.list_running()
            if now < r.expires_epoch
        ]

    def provision(self, req: ProvisionRequest) -> SandboxSession:
        now_check = self._now()
        quota = TIER_QUOTAS[req.tier]
        if req.compute_tier == "tier_b" and (quota.monthly_tier_b_hours <= 0 or quota.tier_b_memory_mb < 4096):
            raise QuotaExceededError(
                f"Tier '{req.tier}' does not include metered Tier-B (4-8 GB) compute hours. "
                f"Upgrade to Pro (45h Tier A + 15h Tier B) or Enterprise (140h Tier A + 60h Tier B)."
            )

        user_key = (req.tenant_id, req.user_id)
        with self._provision_lock:
            current_global = self.active_count(use_cache=False) + self._inflight_global
            if current_global >= self._max_global_sandboxes:
                raise QuotaExceededError(
                    f"Global sandbox fleet capacity reached ({self._max_global_sandboxes} active MicroVMs). "
                    f"Please retry in a moment."
                )
            active_for_user = [
                r
                for r in self._store.list_running(tenant_id=req.tenant_id, user_id=req.user_id)
                if now_check < r.expires_epoch
            ]
            inflight_user = self._inflight_per_user.get(user_key, 0)
            if len(active_for_user) + inflight_user >= quota.max_concurrent:
                raise QuotaExceededError(
                    f"Tier '{req.tier}' allows at most {quota.max_concurrent} concurrent "
                    f"sandbox(es). Terminate an active sandbox before starting a new one."
                )
            self._inflight_global += 1
            self._inflight_per_user[user_key] = inflight_user + 1

        try:
            return self._provision_reserved(req=req, quota=quota)
        finally:
            with self._provision_lock:
                self._inflight_global = max(0, self._inflight_global - 1)
                rem = self._inflight_per_user.get(user_key, 1) - 1
                if rem <= 0:
                    self._inflight_per_user.pop(user_key, None)
                else:
                    self._inflight_per_user[user_key] = rem

    def _provision_reserved(self, *, req: ProvisionRequest, quota: Any) -> SandboxSession:
        effective_cpu = quota.tier_b_cpu_limit if req.compute_tier == "tier_b" else quota.cpu_limit
        effective_mem = quota.tier_b_memory_mb if req.compute_tier == "tier_b" else quota.memory_mb

        template = LAB_TEMPLATES[req.template_id]
        sandbox_id = f"sbx_{secrets.token_hex(8)}"
        container_name = f"spartan-{sandbox_id}"
        network_name = f"net-{sandbox_id}"
        now_epoch = self._now()
        expires_epoch = int(now_epoch + quota.ttl_minutes * 60)

        # Generate a single-use per-VM secret so ZERO global secrets ever enter any Firecracker MicroVM!
        use_per_vm_secret = isinstance(self.runtime, FlyMachinesRuntime) and (
            self.runtime.http_sender is None or self.runtime.vm_http_sender is not None
        )
        vm_secret = secrets.token_urlsafe(32) if use_per_vm_secret else None

        resolved_spec = (
            get_scenario_spec(template.id, scenario_id=req.scenario_id)
            if req.arm_blind_chaos
            else None
        )
        start_kwargs: dict[str, Any] = {
            "sandbox_id": sandbox_id,
            "tenant_id": req.tenant_id,
            "container_name": container_name,
            "network_name": network_name,
            "template": template,
            "quota": quota,
            "expires_epoch": expires_epoch,
            "vm_secret": vm_secret or "",
            "arm_blind_chaos": req.arm_blind_chaos,
        }
        effective_scenario_id = resolved_spec.scenario_id if resolved_spec else req.scenario_id
        if effective_scenario_id and self.runtime.backend_name in {"fly", "linux-pty"}:
            start_kwargs["scenario_id"] = effective_scenario_id
        if self.runtime.backend_name == "fly":
            start_kwargs["user_id"] = req.user_id
            start_kwargs["persist_volume"] = bool(req.persist_volume and req.tier in {"pro", "enterprise"})
            start_kwargs["compute_tier"] = req.compute_tier
            if req.region:
                start_kwargs["region"] = req.region
        start_res = self.runtime.start_sandbox(**start_kwargs)
        machine_id = start_res.machine_id if start_res else None
        region = start_res.region if start_res else None
        private_ip = start_res.private_ip if start_res else None
        volume_id = start_res.volume_id if start_res else None

        token_secret = vm_secret or self._signing_secret
        token = create_terminal_token(
            secret=token_secret,
            sandbox_id=sandbox_id,
            tenant_id=req.tenant_id,
            user_id=req.user_id,
            expires_epoch=expires_epoch,
        )

        fault: ChaosFault | None = None
        if req.arm_blind_chaos:
            # Reuse the EXACT resolved scenario passed into the Firecracker VM so UI Brief & VM Fault never diverge
            spec = resolved_spec or get_scenario_spec(template.id, scenario_id=req.scenario_id)
            if self.runtime.backend_name in {"fly", "linux-pty"}:
                fault = ChaosFault(
                    id=spec.scenario_id,
                    category=template.module,
                    symptom=spec.symptom,
                    remediation_hint=spec.remediation_hint,
                )
            else:
                injector = getattr(self.runtime, "inject_fault", None)
                if callable(injector):
                    real_fault = injector(
                        container_name=container_name,
                        machine_id=machine_id,
                        vm_secret=vm_secret,
                    )
                    if real_fault is not None:
                        fault = ChaosFault(
                            id=real_fault.fault_id,
                            category=template.module,
                            symptom=real_fault.symptom,
                            remediation_hint=real_fault.remediation_hint,
                        )
            if fault is None:
                fault = select_blind_fault()

        rec = StoredSandboxRecord(
            sandbox_id=sandbox_id,
            tenant_id=req.tenant_id,
            user_id=req.user_id,
            template_id=req.template_id,
            module_id=template.module,
            tier=req.tier,
            backend=self.runtime.backend_name,
            status="running",
            container_name=container_name,
            network_name=network_name,
            fly_machine_id=machine_id,
            private_ip=private_ip,
            region=region,
            vm_secret=vm_secret,
            terminal_token=token,
            terminal_ws_url=f"{self._ws_base_url}/{sandbox_id}",
            cpu_limit=effective_cpu,
            memory_mb=effective_mem,
            pids_limit=quota.pids_limit,
            blind_fault_armed=fault is not None,
            blind_fault_id=fault.id if fault else None,
            blind_symptom=fault.symptom if fault else None,
            blind_remediation=fault.remediation_hint if fault else None,
            fault_started_epoch=now_epoch if fault else None,
            created_epoch=now_epoch,
            expires_epoch=expires_epoch,
            security_profile=security_profile_summary(
                template, quota, backend=self.runtime.backend_name
            )
            + [f"compute-tier={req.compute_tier}"]
            + ([f"persistent-volume={volume_id}"] if volume_id else []),
        )
        self._store.upsert(rec)
        self._invalidate_count_cache()
        return _record_to_session(rec, include_token=True)

    def _require_owned_record(
        self, *, sandbox_id: str, tenant_id: str, user_id: str
    ) -> StoredSandboxRecord:
        rec = self._store.get(sandbox_id)
        if rec is None:
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' not found")
        if rec.tenant_id != tenant_id or rec.user_id != user_id:
            raise SandboxAccessDeniedError("Cross-tenant or cross-user sandbox access denied")
        if rec.status == "running" and self._now() >= rec.expires_epoch:
            self.runtime.stop_sandbox(
                container_name=rec.container_name,
                network_name=rec.network_name,
                machine_id=rec.fly_machine_id,
            )
            rec.status = "expired"
            rec.terminal_token = None
            self._store.upsert(rec)
            self._invalidate_count_cache()
        return rec

    def issue_terminal_token(
        self, *, sandbox_id: str, tenant_id: str, user_id: str
    ) -> dict[str, Any]:
        """Re-issue a valid terminal WebSocket token for an already-running owned sandbox (fixes browser refresh)."""
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is no longer running ({rec.status})")
        token_secret = rec.vm_secret or self._signing_secret
        token = create_terminal_token(
            secret=token_secret,
            sandbox_id=rec.sandbox_id,
            tenant_id=rec.tenant_id,
            user_id=rec.user_id,
            expires_epoch=rec.expires_epoch,
        )
        rec.terminal_token = token
        self._store.upsert(rec)
        return {
            "sandbox_id": rec.sandbox_id,
            "terminal_token": token,
            "terminal_ws_url": rec.terminal_ws_url,
            "expires_at": _iso_from_epoch(rec.expires_epoch),
            "ttl_remaining_seconds": max(0, int(rec.expires_epoch - self._now())),
        }

    def extend_sandbox(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        extra_minutes: int = 60,
    ) -> dict[str, Any]:
        """Extend an active sandbox's TTL by up to +60m (capped at 6 hours continuous lifetime)."""
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is no longer running ({rec.status})")
        add_min = max(15, min(60, int(extra_minutes)))
        max_epoch = int(rec.created_epoch + 6 * 3600)
        new_expires = min(max_epoch, int(max(rec.expires_epoch, self._now()) + add_min * 60))
        rec.expires_epoch = new_expires
        token_secret = rec.vm_secret or self._signing_secret
        new_token = create_terminal_token(
            secret=token_secret,
            sandbox_id=rec.sandbox_id,
            tenant_id=rec.tenant_id,
            user_id=rec.user_id,
            expires_epoch=new_expires,
        )
        rec.terminal_token = new_token
        self._store.upsert(rec)
        ext_fn = getattr(self.runtime, "extend_vm_ttl", None)
        if callable(ext_fn) and rec.fly_machine_id:
            try:
                ext_fn(
                    machine_id=rec.fly_machine_id,
                    vm_secret=rec.vm_secret,
                    private_ip=rec.private_ip,
                    expires_epoch=new_expires,
                )
            except Exception:
                pass
        return {
            "sandbox_id": rec.sandbox_id,
            "expires_at": _iso_from_epoch(new_expires),
            "ttl_remaining_seconds": max(0, int(new_expires - self._now())),
            "terminal_token": new_token,
            "extended_minutes": add_min,
        }

    def get_sandbox(
        self, *, sandbox_id: str, tenant_id: str, user_id: str
    ) -> SandboxSession:
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        return _record_to_session(rec, include_token=False)

    def get_metrics(
        self, *, sandbox_id: str, tenant_id: str, user_id: str
    ) -> dict[str, Any]:
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        getter = getattr(self.runtime, "get_metrics", None)
        if callable(getter):
            return cast(
                dict[str, Any],
                getter(
                    container_name=rec.container_name,
                    machine_id=rec.fly_machine_id,
                    vm_secret=rec.vm_secret,
                    private_ip=rec.private_ip,
                ),
            )
        return {
            "sandbox_id": rec.sandbox_id,
            "template_id": rec.template_id,
            "backend": rec.backend,
            "real_daemons": False,
            "daemons": {},
            "ttl_remaining_seconds": max(0, int(rec.expires_epoch - self._now())),
            "fault_armed": rec.blind_fault_armed,
        }

    def inject_blind_fault(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        seed: int | None = None,
        scenario_id: str | None = None,
    ) -> ChaosInjectResponse:
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fault: ChaosFault | None = None
        injector = getattr(self.runtime, "inject_fault", None)
        if callable(injector):
            real_fault = injector(
                container_name=rec.container_name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
                scenario_id=scenario_id,
                seed=seed,
            )
            if real_fault is not None:
                fault = ChaosFault(
                    id=real_fault.fault_id,
                    category=rec.module_id,
                    symptom=real_fault.symptom,
                    remediation_hint=real_fault.remediation_hint,
                )
        if fault is None:
            fault = select_blind_fault(seed=seed)
        now = self._now()
        rec.blind_fault_armed = True
        rec.blind_fault_id = fault.id
        rec.blind_symptom = fault.symptom
        rec.blind_remediation = fault.remediation_hint
        rec.fault_started_epoch = now
        self._store.upsert(rec)
        return ChaosInjectResponse(
            sandbox_id=sandbox_id,
            status="armed",
            symptom=fault.symptom,
            started_at=datetime.fromtimestamp(now, UTC).isoformat(),
        )

    def control_loadgen(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        enabled: bool,
        rps: int = 50,
        duration_s: int = 60,
    ) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "control_loadgen", None)
        if not callable(fn):
            return {"ok": True, "loadgen": {"active": False, "target_rps": 0}}
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                enabled=enabled,
                rps=rps,
                duration_s=duration_s,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def run_project_action(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        action: str,
        project_id: str,
        use_reference: bool = False,
    ) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "run_project_action", None)
        if not callable(fn):
            raise ValueError("Project runner not supported by current backend")
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                action=action,
                project_id=project_id,
                use_reference=use_reference,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def list_files(self, *, sandbox_id: str, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "list_files", None)
        if not callable(fn):
            return []
        return cast(
            list[dict[str, Any]],
            fn(
                container_name=rec.container_name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def read_file(
        self, *, sandbox_id: str, tenant_id: str, user_id: str, path: str
    ) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "read_file", None)
        if not callable(fn):
            raise FileNotFoundError("File editor not supported by current backend")
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                path=path,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def write_file(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        path: str,
        content: str,
        reload: bool = False,
    ) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "write_file", None)
        if not callable(fn):
            raise ValueError("File editor not supported by current backend")
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                path=path,
                content=content,
                reload=reload,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def list_snapshots(self, *, sandbox_id: str, tenant_id: str, user_id: str) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "list_snapshots", None)
        if not callable(fn):
            return {"snapshots": [], "persistent_volume": False}
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def create_snapshot(self, *, sandbox_id: str, tenant_id: str, user_id: str, name: str) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "create_snapshot", None)
        if not callable(fn):
            raise ValueError("Snapshots not supported by current backend")
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                name=name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def restore_snapshot(self, *, sandbox_id: str, tenant_id: str, user_id: str, name: str) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "restore_snapshot", None)
        if not callable(fn):
            raise ValueError("Snapshots not supported by current backend")
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                name=name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def reset_sandbox(self, *, sandbox_id: str, tenant_id: str, user_id: str) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "reset_workspace", None)
        if not callable(fn):
            raise ValueError("Workspace reset not supported by current backend")
        res = fn(
            container_name=rec.container_name,
            machine_id=rec.fly_machine_id,
            vm_secret=rec.vm_secret,
            private_ip=rec.private_ip,
        )
        rec.blind_fault_armed = False
        rec.blind_symptom = None
        self._store.upsert(rec)
        return cast(dict[str, Any], res)

    def preview_port(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        port: int,
        subpath: str = "",
    ) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "preview_port", None)
        if not callable(fn):
            raise ValueError("Live port preview is only supported on live Firecracker VMs.")
        return cast(
            dict[str, Any],
            fn(
                container_name=rec.container_name,
                port=port,
                subpath=subpath,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            ),
        )

    def check_steps(
        self,
        *,
        sandbox_id: str,
        tenant_id: str,
        user_id: str,
        task_id: str,
    ) -> dict[str, Any]:
        rec = self._require_owned_record(sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id)
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")
        fn = getattr(self.runtime, "check_steps", None)
        if callable(fn):
            return cast(
                dict[str, Any],
                fn(
                    container_name=rec.container_name,
                    task_id=task_id,
                    machine_id=rec.fly_machine_id,
                    vm_secret=rec.vm_secret,
                    private_ip=rec.private_ip,
                ),
            )
        return {"task_id": task_id, "passed": False, "passed_count": 0, "total_count": 0, "steps": []}

    def verify_and_issue_receipt(
        self, *, sandbox_id: str, tenant_id: str, user_id: str
    ) -> VerifySandboxResponse:
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        if rec.status != "running":
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' is not running")

        probe_checks = getattr(self.runtime, "exec_health_probe_checks", None)
        granular_checks: list[dict[str, Any]] = []
        if callable(probe_checks):
            healthy, detail, granular_checks = probe_checks(
                container_name=rec.container_name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            )
        else:
            healthy, detail = self.runtime.exec_health_probe(
                container_name=rec.container_name,
                machine_id=rec.fly_machine_id,
                vm_secret=rec.vm_secret,
                private_ip=rec.private_ip,
            )

        start_ts = rec.fault_started_epoch or rec.created_epoch
        elapsed = max(0.0, round(self._now() - start_ts, 2))
        revealed = rec.blind_fault_id if (healthy and rec.blind_fault_id) else None
        hint = rec.blind_remediation if (healthy and rec.blind_remediation) else None

        checks_payload: list[dict[str, Any]] = [
            {
                "name": "sandbox_sla_probe",
                "status": "pass" if healthy else "fail",
                "detail": detail,
            }
        ]
        for gc in granular_checks:
            checks_payload.append(
                {
                    "name": str(gc.get("id") or gc.get("label") or "check"),
                    "label": str(gc.get("label") or gc.get("id") or "Check"),
                    "status": "pass" if gc.get("passed") else "fail",
                    "detail": str(gc.get("detail") or ""),
                }
            )

        receipt: dict[str, Any] = {
            "schemaVersion": 1,
            "module": rec.module_id,
            "sandboxId": sandbox_id,
            "templateId": rec.template_id,
            "passed": healthy,
            "passedAt": datetime.now(UTC).isoformat(),
            "elapsedSeconds": elapsed,
            "checks": checks_payload,
            "verifiedSkillIds": [],
        }
        receipt["sha256"] = compute_receipt_sha256(receipt)

        if healthy:
            rec.blind_fault_armed = False
            rec.blind_fault_id = None
            rec.blind_symptom = None
            rec.blind_remediation = None
            rec.fault_started_epoch = None
            self._store.upsert(rec)

        return VerifySandboxResponse(
            sandbox_id=sandbox_id,
            passed=healthy,
            elapsed_seconds=elapsed,
            revealed_fault=revealed,
            remediation_hint=hint,
            receipt=receipt,
        )

    def terminate(self, *, sandbox_id: str, tenant_id: str, user_id: str) -> SandboxSession:
        rec = self._require_owned_record(
            sandbox_id=sandbox_id, tenant_id=tenant_id, user_id=user_id
        )
        if rec.status == "running":
            self.runtime.stop_sandbox(
                container_name=rec.container_name,
                network_name=rec.network_name,
                machine_id=rec.fly_machine_id,
            )
            rec.status = "terminated"
            rec.terminal_token = None
            self._store.upsert(rec)
            self._invalidate_count_cache()
        return _record_to_session(rec, include_token=False)

    def admin_force_terminate(self, *, sandbox_id: str) -> SandboxSession:
        rec = self._store.get(sandbox_id)
        if rec is None:
            raise SandboxNotFoundError(f"Sandbox '{sandbox_id}' not found")
        if rec.status == "running":
            self.runtime.stop_sandbox(
                container_name=rec.container_name,
                network_name=rec.network_name,
                machine_id=rec.fly_machine_id,
            )
            rec.status = "terminated"
            rec.terminal_token = None
            self._store.upsert(rec)
            self._invalidate_count_cache()
        return _record_to_session(rec, include_token=False)
