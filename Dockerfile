FROM node:22-bookworm-slim AS codex
RUN npm install --prefix /opt/codex @openai/codex@0.180.0 \
    && cp "$(find /opt/codex -type f -name codex)" /usr/local/bin/codex \
    && codex --version

# One image for every service; each service runs one script (see compose.yaml).
FROM python:3.12-slim

# git, curl, tzdata for the agent's own work; dbus/libsecret/gnome-keyring for
# persistent headless OAuth token storage in Linux (used by agy CLI).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git tzdata dbus-x11 libsecret-1-0 gnome-keyring \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Everything runs as an ordinary user, never root.
RUN useradd --create-home --uid 1000 agent \
    && mkdir -p /run/agent-secrets && chown agent /run/agent-secrets
# Owned by root, so the agent can't change how secrets get used (see the file).
COPY --chmod=755 bin/with-secrets /usr/local/bin/with-secrets
# For a side session to see what a background task is doing (worker.py).
COPY --chmod=755 bin/progress /usr/local/bin/progress
# Agent discovery / status CLI (harness/agent_sdk.py).
COPY --chmod=755 bin/agents /usr/local/bin/agents
# `claude` for the agent's own terminal, logged in (see the file). Root's, like with-secrets.
COPY --chmod=755 bin/claude /usr/local/lib/agent-bin/claude
# For every claude in the container, the agent's own and any it starts: no bypassing permissions,
# so a `claude -p` it runs can't skip the approvals. Root's, so the agent can't change it.
RUN install -d -m 755 /etc/claude-code
COPY --chmod=644 config/managed-settings.json /etc/claude-code/managed-settings.json
COPY --from=codex /usr/local/bin/codex /usr/local/bin/codex
USER agent
WORKDIR /app
# Mount points for the volumes, created as `agent` so the volumes are writable by it.
RUN mkdir -p data/agent-home data/workspace.git agent/sites agent/sites-data agent/history

# Agent CLIs (agy and claude), installed for that user in /home/agent/.local/bin.
RUN curl -fsSL https://antigravity.google/cli/install.sh | bash \
    && curl -fsSL https://claude.ai/install.sh | bash
ENV PATH=/app/.venv/bin:/home/agent/.local/bin:$PATH \
    PYTHONUNBUFFERED=1

COPY --chown=agent pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --python-preference only-system
COPY --chown=agent . .
