ARG BASE_IMAGE=node:24-bookworm-slim@sha256:a5f4366e834695d5f363b920c104953a535d3a9864d1bdf74566a0ebe01daee5
FROM ${BASE_IMAGE}

ARG CODEX_VERSION=0.163.0
ARG GROK_VERSION=1.0.62
ARG UV_VERSION=0.11.19
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates python3 python3-venv \
    && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/uv \
    && /opt/uv/bin/pip install --no-cache-dir --index-url https://pypi.org/simple "uv==${UV_VERSION}"
RUN npm install --global "@openai/codex@${CODEX_VERSION}" "@xai-official/grok@${GROK_VERSION}" \
    && npm cache clean --force

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY scripts ./scripts
RUN /opt/uv/bin/uv sync --frozen --extra mcp --no-dev --no-editable --no-managed-python

ENV PATH=/app/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    HOME=/state/home TZ=Asia/Shanghai \
    CODEX_HOME=/state/home/.codex GROK_HOME=/state/home/.grok
USER node
ENTRYPOINT ["aip-web-search"]
CMD ["mcp", "--transport", "streamable-http", "--host", "0.0.0.0", "--allowed-host", "search:*", "--token-file", "/run/search-token"]
