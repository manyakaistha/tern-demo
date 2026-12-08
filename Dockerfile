# Hosted Tern demo: one container, one public port. Built for GitHub Codespaces, Hugging Face Spaces and
# any host that runs a Dockerfile and routes $PORT (GitHub Codespaces via .devcontainer, Cloud Run, a VPS).
# Note: HF Docker Spaces need a PRO subscription since 2026; Codespaces is the free route (docs/hosting.md).
#
#   docker build -t tern-demo . && docker run --rm -p 7860:7860 tern-demo     # then open http://localhost:7860
#
# Inside: scripts/demo.py --public starts the 9 MCP servers, amberd and the demo-control service on 127.0.0.1, builds
# Mission Control with this boot's token and serves it with `vite preview` on 0.0.0.0:$PORT, which proxies /api and
# /demo. Deterministic replay, scripted chat (AMBER_ASSISTANT_PROVIDER=demo): no model key, 0 paid model calls.
# State lives in /tmp/tern-demo and is wiped on every restart (and by "Reset demo").
FROM python:3.13-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.8.2 /uv /uvx /bin/
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng ca-certificates curl git procps \
 && rm -rf /var/lib/apt/lists/*

# Hugging Face runs the container as uid 1000; match it everywhere so the app dir and /tmp are writable.
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    UV_LINK_MODE=copy \
    UV_HTTP_TIMEOUT=300 \
    UV_CONCURRENT_DOWNLOADS=4 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PATH=/home/user/app/.venv/bin:$PATH \
    PORT=7860 \
    MC_UI_HOST=0.0.0.0 \
    MC_ALLOWED_HOSTS=all \
    AMBER_ASSISTANT_PROVIDER=demo
WORKDIR /home/user/app

# Dependencies first so code edits reuse the cached layers.
COPY --chown=user pyproject.toml uv.lock .python-version ./
COPY --chown=user packages packages
COPY --chown=user apps/amberd apps/amberd
COPY --chown=user servers servers
RUN uv sync --all-packages --frozen
COPY --chown=user apps/mission_control/package.json apps/mission_control/package-lock.json apps/mission_control/
RUN cd apps/mission_control && npm ci --no-audit --no-fund

COPY --chown=user . .
RUN uv sync --all-packages --frozen

EXPOSE 7860
CMD ["python", "scripts/demo.py", "--public", "--fresh", "--dir", "/tmp/tern-demo"]
