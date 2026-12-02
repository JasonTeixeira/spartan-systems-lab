# Crucible Stage 4 Pipecat LiveKit Principal Voice Bar-Raiser Worker
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    ffmpeg \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 1001 voiceworker

WORKDIR /app
COPY voice_agent/requirements.txt /app/voice_agent/requirements.txt
RUN pip install --no-cache-dir -r /app/voice_agent/requirements.txt

COPY mcp_server /app/mcp_server
COPY orchestrator/toxiproxy_chaos.py /app/orchestrator/toxiproxy_chaos.py
COPY docs /app/docs
COPY voice_agent /app/voice_agent

RUN chown -R voiceworker:voiceworker /app
USER voiceworker

ENTRYPOINT ["python", "-m", "voice_agent.worker"]
CMD ["--check"]
