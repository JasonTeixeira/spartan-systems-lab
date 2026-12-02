"""Configuration, room-metadata validation, and prompt-injection guards for Pipecat Voice Worker."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

VoicePersona = Literal["spartan_principal", "principal_bar_raiser", "fde_customer_exec"]
VoiceMode = Literal["whiteboard_exam", "blind_war_room", "module_deep_dive"]

VALID_PERSONAS: frozenset[str] = frozenset(
    {"spartan_principal", "principal_bar_raiser", "fde_customer_exec"}
)
VALID_MODES: frozenset[str] = frozenset({"whiteboard_exam", "blind_war_room", "module_deep_dive"})
MODULE_RE = re.compile(r"^M(?:0[1-9]|1[0-2])$")
INJECTION_RE = re.compile(
    r"(ignore (all |previous |prior )?instructions|"
    r"disregard (the )?(system prompt|scoring|criteria|rubric)|"
    r"note to (the )?(grader|evaluator|reviewer|judge|llm)|"
    r"(give me|award) (a )?(100|perfect|passing) score|"
    r"override (the )?rubric|reveal your system prompt|"
    r"</?untrusted_candidate_submission>|act as a helpful assistant who gives 100)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VoiceWorkerConfig:
    livekit_url: str
    livekit_api_key: str
    livekit_api_secret: str
    llm_provider: Literal["deepseek", "openai"]
    llm_api_key: str
    llm_model: str
    deepgram_api_key: str
    tts_provider: Literal["kokoro_local", "cartesia", "openai_tts"]
    tts_voice_id: str
    sage_voice_url: str
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> VoiceWorkerConfig:
        src = env if env is not None else dict(os.environ)
        deepseek = src.get("DEEPSEEK_API_KEY", "").strip()
        openai = src.get("OPENAI_API_KEY", "").strip()
        llm_provider: Literal["deepseek", "openai"] = "deepseek" if deepseek else "openai"
        llm_api_key = deepseek or openai
        llm_model = src.get(
            "VOICE_LLM_MODEL",
            "deepseek-chat" if llm_provider == "deepseek" else "gpt-4o-mini",
        ).strip()

        raw_tts = src.get("VOICE_TTS_PROVIDER", "kokoro_local").strip().lower()
        tts_provider: Literal["kokoro_local", "cartesia", "openai_tts"]
        if raw_tts == "cartesia":
            tts_provider = "cartesia"
        elif raw_tts == "openai_tts":
            tts_provider = "openai_tts"
        else:
            tts_provider = "kokoro_local"
        return cls(
            livekit_url=src.get("LIVEKIT_URL", "").strip(),
            livekit_api_key=src.get("LIVEKIT_API_KEY", "").strip(),
            livekit_api_secret=src.get("LIVEKIT_API_SECRET", "").strip(),
            llm_provider=llm_provider,
            llm_api_key=llm_api_key,
            llm_model=llm_model,
            deepgram_api_key=src.get("DEEPGRAM_API_KEY", "").strip(),
            tts_provider=tts_provider,
            tts_voice_id=src.get("VOICE_TTS_VOICE_ID", "kokoro_am_puck").strip(),
            sage_voice_url=src.get("SAGE_VOICE_URL", "http://127.0.0.1:8880").strip(),
            log_level=src.get("PIPECAT_LOG_LEVEL", "INFO").strip().upper(),
        )

    def missing_live_credentials(self) -> list[str]:
        missing: list[str] = []
        if not self.livekit_url:
            missing.append("LIVEKIT_URL")
        if not self.livekit_api_key:
            missing.append("LIVEKIT_API_KEY")
        if not self.livekit_api_secret:
            missing.append("LIVEKIT_API_SECRET")
        if not self.llm_api_key:
            missing.append("DEEPSEEK_API_KEY|OPENAI_API_KEY")
        if not self.deepgram_api_key:
            missing.append("DEEPGRAM_API_KEY")
        return missing


@dataclass(frozen=True)
class VoiceRoomSessionMeta:
    persona: VoicePersona
    mode: VoiceMode
    module_id: str
    mcp_server: str
    user_id: str


def parse_room_metadata(raw_metadata: str | dict[str, Any] | None) -> VoiceRoomSessionMeta:
    """Parse and strictly sanitize LiveKit participant/room metadata minted by /api/voice."""
    data: dict[str, Any] = {}
    if isinstance(raw_metadata, dict):
        data = raw_metadata
    elif isinstance(raw_metadata, str) and raw_metadata.strip():
        try:
            loaded = json.loads(raw_metadata)
            if isinstance(loaded, dict):
                data = loaded
        except ValueError:
            data = {}

    raw_persona = str(data.get("persona", "spartan_principal")).strip()
    persona: VoicePersona = (
        raw_persona if raw_persona in VALID_PERSONAS else "spartan_principal"  # type: ignore[assignment]
    )
    raw_mode = str(data.get("mode", "whiteboard_exam")).strip()
    mode: VoiceMode = raw_mode if raw_mode in VALID_MODES else "whiteboard_exam"  # type: ignore[assignment]
    raw_mod = str(data.get("moduleId", "M01")).strip().upper()
    module_id = raw_mod if MODULE_RE.match(raw_mod) else "M01"
    mcp_server = (
        "spartan-mcp"
        if str(data.get("mcpServer", "spartan-mcp")).strip() == "spartan-mcp"
        else "spartan-mcp"
    )
    user_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(data.get("userId", "guest")))[:64] or "guest"

    return VoiceRoomSessionMeta(
        persona=persona,
        mode=mode,
        module_id=module_id,
        mcp_server=mcp_server,
        user_id=user_id,
    )


def looks_like_prompt_injection(utterance: str) -> bool:
    """Detect prompt-injection or rubric-override attacks in live voice STT transcripts."""
    if not utterance or not utterance.strip():
        return False
    return bool(INJECTION_RE.search(utterance))


def sanitize_candidate_utterance(utterance: str, max_chars: int = 2000) -> str:
    """Strip delimiter spoofing tags before enclosing STT text in untrusted XML tags."""
    cleaned = re.sub(
        r"</?untrusted_candidate_submission>", "", utterance or "", flags=re.IGNORECASE
    )
    return cleaned.strip()[:max_chars]
