# Crucible Pipecat LiveKit Voice Worker (`voice_agent/`)

Production **Pipecat (BSD-2-Clause)** Python voice worker wired directly into:
1. LiveKit WebRTC rooms minted by `spartan-academy/app/api/voice/route.ts` (`persona=spartan_principal`, `mcpServer=spartan-mcp`).
2. Read-only `spartan-mcp` tool bridge (`finops_estimate`, `toolbelt_and_runbook_lookup`, `analyze_flamegraph_stacks`, `toxiproxy_fault_plan_preview`).
3. Commercial-safe **Kokoro Apache-2.0** (`kokoro_am_puck` / `kokoro_af_kore`) or Cartesia TTS, plus strict `<untrusted_candidate_submission>` prompt-injection shielding.

## Local Readiness Check (Zero Credentials Needed)
```bash
cd /Users/Sage/code/spartan-systems-lab
uv run python -m voice_agent.worker --check
```

## Required Production Secrets (Env Only — Never Committed)
- `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`
- `DEEPGRAM_API_KEY`
- `DEEPSEEK_API_KEY` or `OPENAI_API_KEY`
- Optional: `VOICE_TTS_PROVIDER=kokoro_local|cartesia|openai_tts`, `SAGE_VOICE_URL`
