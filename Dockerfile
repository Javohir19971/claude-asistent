# Debian (glibc), not Alpine.
FROM python:3.12-slim

# The CLI flags and the built-in plugin list in assistant/claude_cli.py were checked
# against this version. After changing it, run: python bot.py --check-claude
ARG CLAUDE_VERSION=2.1.345

# TZ: Claude is told the current time, and containers default to UTC.
# Override it with a Railway variable named TZ.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    TZ=Asia/Tashkent \
    PATH="/root/.local/bin:${PATH}"

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates bash tzdata \
    && rm -rf /var/lib/apt/lists/*

# Without pipefail a failed download would look like a successful step.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
RUN curl -fsSL https://claude.ai/install.sh | bash -s "${CLAUDE_VERSION}" \
    && claude --version

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Runs as root on purpose: Railway mounts volumes owned by root.
CMD ["python", "bot.py", "--settings-from-env"]
