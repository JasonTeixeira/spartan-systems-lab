"""
Stage 3 Chaos & Kernel Forensics Engine for Crucible Firecracker MicroVMs:
  1. Shopify Toxiproxy (MIT) TCP fault injection between FastAPI, Postgres & Redis.
  2. Brendan Gregg FlameGraph (CDDL-1.0) folded-stack collector & SVG generator.

Security & Isolation Invariants:
  - Runs exclusively inside the root-owned /opt/crucible-grader VM agent (chmod 700).
  - Never uses shell=True; every subprocess uses explicit argv + allowlisted presets.
  - Falls back cleanly when PMU perf counters or toxiproxy-server are absent locally.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal

ToxiproxyPresetId = Literal[
    "pg_latency_jitter",
    "redis_tcp_reset_peer",
    "upstream_bandwidth_starve",
    "slicer_fragmentation",
    "blackhole_partition",
]


@dataclass(frozen=True)
class ToxiproxyPreset:
    preset_id: ToxiproxyPresetId
    proxy_name: str
    listen: str
    upstream: str
    toxic_name: str
    toxic_type: str
    stream: Literal["upstream", "downstream"]
    toxicity: float
    attributes: dict[str, Any]
    symptom: str


TOXIPROXY_PRESETS: dict[ToxiproxyPresetId, ToxiproxyPreset] = {
    "pg_latency_jitter": ToxiproxyPreset(
        preset_id="pg_latency_jitter",
        proxy_name="pg_main",
        listen="127.0.0.1:15432",
        upstream="127.0.0.1:5432",
        toxic_name="pg_tail_latency",
        toxic_type="latency",
        stream="downstream",
        toxicity=1.0,
        attributes={"latency": 420, "jitter": 180},
        symptom=(
            "Postgres proxy injecting 420ms ± 180ms tail latency, "
            "triggering PgBouncer cl_waiting saturation."
        ),
    ),
    "redis_tcp_reset_peer": ToxiproxyPreset(
        preset_id="redis_tcp_reset_peer",
        proxy_name="redis_cache",
        listen="127.0.0.1:16379",
        upstream="127.0.0.1:6379",
        toxic_name="redis_rst_storm",
        toxic_type="reset_peer",
        stream="downstream",
        toxicity=0.35,
        attributes={"timeout": 150},
        symptom=(
            "35% of Redis cache reads hit abrupt TCP RST after 150ms, "
            "causing cache stampede to Postgres."
        ),
    ),
    "upstream_bandwidth_starve": ToxiproxyPreset(
        preset_id="upstream_bandwidth_starve",
        proxy_name="fastapi_upstream",
        listen="127.0.0.1:18000",
        upstream="127.0.0.1:8000",
        toxic_name="api_bw_cap",
        toxic_type="bandwidth",
        stream="downstream",
        toxicity=1.0,
        attributes={"rate": 32},
        symptom="Upstream API throttled to 32 KB/s, driving NGINX proxy_read_timeout 504 spikes.",
    ),
    "slicer_fragmentation": ToxiproxyPreset(
        preset_id="slicer_fragmentation",
        proxy_name="fastapi_upstream",
        listen="127.0.0.1:18000",
        upstream="127.0.0.1:8000",
        toxic_name="tcp_slicer",
        toxic_type="slicer",
        stream="downstream",
        toxicity=1.0,
        attributes={"average_size": 64, "size_variation": 32, "delay": 25000},
        symptom=(
            "Responses sliced into 64B chunks with 25ms inter-packet delay "
            "(slow-loris / Nagle stall)."
        ),
    ),
    "blackhole_partition": ToxiproxyPreset(
        preset_id="blackhole_partition",
        proxy_name="raft_peer",
        listen="127.0.0.1:19100",
        upstream="127.0.0.1:9100",
        toxic_name="silent_blackhole",
        toxic_type="timeout",
        stream="upstream",
        toxicity=1.0,
        attributes={"timeout": 0},
        symptom=(
            "Silent TCP blackhole partition (0ms timeout = drop forever) "
            "isolating peer without FIN/RST."
        ),
    ),
}


def build_toxiproxy_plan(preset_id: str) -> dict[str, Any]:
    """Return validated Toxiproxy Admin API payloads and CLI argv lists for a named fault preset."""
    if preset_id not in TOXIPROXY_PRESETS:
        valid = ", ".join(sorted(TOXIPROXY_PRESETS.keys()))
        raise ValueError(f"Unknown toxiproxy preset '{preset_id}'. Valid presets: {valid}")
    p = TOXIPROXY_PRESETS[preset_id]  # type: ignore[index]
    proxy_payload = {
        "name": p.proxy_name,
        "listen": p.listen,
        "upstream": p.upstream,
        "enabled": True,
    }
    toxic_payload = {
        "name": p.toxic_name,
        "type": p.toxic_type,
        "stream": p.stream,
        "toxicity": p.toxicity,
        "attributes": p.attributes,
    }
    cli_create_argv = [
        "toxiproxy-cli",
        "create",
        p.proxy_name,
        "--listen",
        p.listen,
        "--upstream",
        p.upstream,
    ]
    cli_toxic_argv = [
        "toxiproxy-cli",
        "toxic",
        "add",
        p.proxy_name,
        "--toxicName",
        p.toxic_name,
        "--type",
        p.toxic_type,
        "--toxicity",
        str(p.toxicity),
    ]
    for k, v in p.attributes.items():
        cli_toxic_argv.extend(["--attribute", f"{k}={v}"])

    return {
        "preset_id": p.preset_id,
        "proxy_name": p.proxy_name,
        "proxy_payload": proxy_payload,
        "toxic_payload": toxic_payload,
        "cli_create_argv": cli_create_argv,
        "cli_toxic_argv": cli_toxic_argv,
        "symptom": p.symptom,
    }


def _http_json(
    url: str, method: str, payload: dict[str, Any] | None = None, timeout: float = 2.0
) -> tuple[int, str]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def apply_toxiproxy_preset(
    preset_id: str,
    admin_url: str = "http://127.0.0.1:8474",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply (or clear) a Toxiproxy fault preset against the local Toxiproxy Admin API."""
    clean_admin = admin_url.rstrip("/")
    if not clean_admin.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise ValueError("Toxiproxy admin_url must target loopback (127.0.0.1 or localhost).")

    if preset_id == "clear":
        if dry_run:
            return {"ok": True, "mode": "dry_run", "action": "clear", "cleared": True}
        try:
            code, raw = _http_json(f"{clean_admin}/reset", "POST")
            return {
                "ok": 200 <= code < 300,
                "mode": "live",
                "action": "clear",
                "status_code": code,
                "detail": raw[:200],
            }
        except Exception as exc:
            return {"ok": False, "mode": "unavailable", "action": "clear", "error": str(exc)}

    plan = build_toxiproxy_plan(preset_id)
    if dry_run:
        return {"ok": True, "mode": "dry_run", "plan": plan}

    try:
        # Ensure proxy exists (409 Conflict means already created — safe to update toxic)
        _http_json(f"{clean_admin}/proxies", "POST", plan["proxy_payload"])
        proxy_name = plan["proxy_name"]
        toxic_name = plan["toxic_payload"]["name"]
        # Remove old toxic with same name before adding fresh parameters
        _http_json(f"{clean_admin}/proxies/{proxy_name}/toxics/{toxic_name}", "DELETE")
        code, raw = _http_json(
            f"{clean_admin}/proxies/{proxy_name}/toxics", "POST", plan["toxic_payload"]
        )
        return {
            "ok": 200 <= code < 300,
            "mode": "live",
            "status_code": code,
            "plan": plan,
            "detail": raw[:300],
        }
    except Exception as exc:
        return {
            "ok": False,
            "mode": "unavailable",
            "plan": plan,
            "error": f"toxiproxy-server unreachable at {clean_admin}: {exc}",
        }


def parse_folded_stacks(folded_text: str) -> dict[str, Any]:
    """Parse Brendan Gregg stackcollapse-perf.pl folded lines into top hot leaf/inclusive frames."""
    total_samples = 0
    leaf_counts: dict[str, int] = {}
    inclusive_counts: dict[str, int] = {}
    valid_lines = 0

    for raw_line in folded_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.rsplit(" ", 1)
        if len(parts) != 2:
            continue
        stack_str, count_str = parts
        try:
            count = int(count_str)
        except ValueError:
            continue
        if count <= 0:
            continue
        frames = [f.strip() for f in stack_str.split(";") if f.strip()]
        if not frames:
            continue
        valid_lines += 1
        total_samples += count
        leaf = frames[-1]
        leaf_counts[leaf] = leaf_counts.get(leaf, 0) + count
        for frame in set(frames):
            inclusive_counts[frame] = inclusive_counts.get(frame, 0) + count

    hot_functions = [
        {
            "function": fn,
            "selfSamples": samples,
            "selfPct": round((samples / total_samples) * 100.0, 1) if total_samples > 0 else 0.0,
            "inclusivePct": round((inclusive_counts.get(fn, samples) / total_samples) * 100.0, 1)
            if total_samples > 0
            else 0.0,
        }
        for fn, samples in sorted(leaf_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]

    return {
        "totalSamples": total_samples,
        "stackLines": valid_lines,
        "hotFunctions": hot_functions,
    }


def render_flamegraph_svg(folded_text: str, title: str = "Crucible CPU FlameGraph") -> str | None:
    """Invoke Brendan Gregg's flamegraph.pl safely (stdin -> stdout, no shell) if installed."""
    fg_bin = shutil.which("flamegraph.pl") or (
        "/opt/flamegraph/flamegraph.pl" if os.path.exists("/opt/flamegraph/flamegraph.pl") else None
    )
    if not fg_bin or not folded_text.strip():
        return None
    try:
        proc = subprocess.run(
            ["perl", fg_bin, "--title", title, "--width", "1100", "--bgcolors", "#0B0E14"],
            input=folded_text,
            text=True,
            capture_output=True,
            timeout=8,
            check=False,
        )
        if proc.returncode == 0 and "<svg" in proc.stdout:
            return proc.stdout
    except Exception:
        return None
    return None


def capture_live_folded_stacks(duration_sec: int = 2) -> dict[str, Any]:
    """
    Collect real folded CPU stacks inside the Firecracker MicroVM.
    Prefers Linux `perf record` + `stackcollapse-perf.pl`; gracefully falls back to live
    process CPU sampling via `ps` when hardware PMU perf_event counters are restricted.
    """
    clamped = max(1, min(10, int(duration_sec)))
    perf_bin = shutil.which("perf")
    collapse_bin = shutil.which("stackcollapse-perf.pl") or (
        "/opt/flamegraph/stackcollapse-perf.pl"
        if os.path.exists("/opt/flamegraph/stackcollapse-perf.pl")
        else None
    )

    if perf_bin and collapse_bin:
        perf_data = "/tmp/crucible-perf.data"
        try:
            rec = subprocess.run(
                [
                    perf_bin,
                    "record",
                    "-F",
                    "99",
                    "-a",
                    "-g",
                    "-o",
                    perf_data,
                    "--",
                    "sleep",
                    str(clamped),
                ],
                capture_output=True,
                text=True,
                timeout=clamped + 6,
                check=False,
            )
            if rec.returncode == 0 and os.path.exists(perf_data):
                script_proc = subprocess.run(
                    [perf_bin, "script", "-i", perf_data],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                if script_proc.returncode == 0 and script_proc.stdout.strip():
                    col_proc = subprocess.run(
                        ["perl", collapse_bin],
                        input=script_proc.stdout,
                        text=True,
                        capture_output=True,
                        timeout=8,
                        check=False,
                    )
                    if col_proc.returncode == 0 and col_proc.stdout.strip():
                        folded = col_proc.stdout.strip()
                        summary = parse_folded_stacks(folded)
                        return {
                            "source": "linux-perf",
                            "foldedStacks": folded,
                            "svg": render_flamegraph_svg(folded),
                            **summary,
                        }
        except Exception:
            pass
        finally:
            if os.path.exists(perf_data):
                try:
                    os.remove(perf_data)
                except OSError:
                    pass

    # Live OS process telemetry fallback (always works inside restricted containers/microVMs)
    lines: list[str] = []
    try:
        ps_proc = subprocess.run(
            ["ps", "-eo", "comm=,pcpu="],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if ps_proc.returncode == 0:
            for row in ps_proc.stdout.splitlines():
                parts = row.strip().rsplit(None, 1)
                if len(parts) != 2:
                    continue
                comm, pcpu = parts
                try:
                    weight = max(1, int(round(float(pcpu) * 10)))
                except ValueError:
                    weight = 1
                clean_comm = comm.replace(";", "_").replace(" ", "_")
                lines.append(f"kernel_sched;user_space;{clean_comm} {weight}")
    except Exception:
        pass

    if not lines:
        lines = ["kernel_sched;idle;cpu_idle 100"]

    folded = "\n".join(lines[:40])
    summary = parse_folded_stacks(folded)
    return {
        "source": "proc-ps-sampler",
        "foldedStacks": folded,
        "svg": render_flamegraph_svg(folded, title="Crucible Process CPU Breakdown"),
        **summary,
    }
