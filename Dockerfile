# Lorekeeper: upload portal, MCP server and ingest, in one image.
# The code is bind-mounted at /app at runtime (deploy/compose.yaml), so
# `git pull` + restart updates it; rebuild only when dependencies change.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    DISABLE_AUTOUPDATER=1 \
    PATH=/opt/venv/bin:$PATH

# git: the memory is a git repository. LibreOffice: page images of Office files.
# ripgrep, tree, jq: commands Claude can use through `run`.
RUN apt-get update && apt-get install -y --no-install-recommends \
      git ca-certificates curl ripgrep tree jq libglib2.0-0 libgl1 \
      libreoffice-writer-nogui libreoffice-impress-nogui libreoffice-calc-nogui \
 && rm -rf /var/lib/apt/lists/*

# Claude Code, for summaries: each call runs on the uploader's own token.
RUN curl -fsSL https://claude.ai/install.sh | bash \
 && cp -L /root/.local/bin/claude /usr/local/bin/claude \
 && rm -rf /root/.local /root/.claude

COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src

EXPOSE 8000
CMD ["python", "-m", "lorekeeper", "serve", "/state/memory", "--http", \
     "--host", "0.0.0.0", "--port", "8000", "--data", "/state/accounts"]
