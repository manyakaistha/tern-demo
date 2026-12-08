# Hosted Tern demo: one container, one public port. Built for GitHub Codespaces, Render (render.yaml), Hugging Face
# Spaces and any host that runs a Dockerfile and routes $PORT (Cloud Run, a VPS).
#
#   docker build -t tern-demo . && docker run --rm -p 7860:7860 tern-demo     # then open http://localhost:7860
#
# Inside: scripts/demo.py --public starts amberd, the demo-control service and the 9 MCP servers (as threads of ONE
# process, scripts/mcp_host.py) on 127.0.0.1, and serves the Mission Control bundle built below on 0.0.0.0:$PORT,
# proxying /api and /demo. No Node at runtime. Deterministic replay, scripted chat (AMBER_ASSISTANT_PROVIDER=demo): no
# model key, 0 paid model calls. Fits Render free (512 MB, 0.1 CPU): see docs/hosting.md for the measurements.
# State lives in /tmp/tern-demo and is wiped on every restart (and by "Reset demo").

# Mission Control, built once with a token placeholder that demo.py swaps for the boot's token when serving.
FROM node:22-bookworm-slim AS ui
WORKDIR /ui
COPY apps/mission_control/package.json apps/mission_control/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY apps/mission_control ./
RUN VITE_PUBLIC_DEMO=1 VITE_AMBER_TOKEN=__TERN_DEMO_TOKEN__ node node_modules/vite/bin/vite.js build \
 && grep -rq __TERN_DEMO_TOKEN__ dist/assets

FROM python:3.13-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.8.2 /uv /uvx /bin/
RUN apt-get update \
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
    AMBER_ASSISTANT_PROVIDER=demo \
    MALLOC_ARENA_MAX=2 \
    TERN_START_TIMEOUT=300 \
    TERN_CALL_TIMEOUT_S=600 \
    TERN_STATE_TIMEOUT_S=900 \
    MC_DIST_DIR=/home/user/app/apps/mission_control/dist
WORKDIR /home/user/app

# Dependencies first so code edits reuse the cached layers.
COPY --chown=user pyproject.toml uv.lock .python-version ./
COPY --chown=user packages packages
COPY --chown=user apps/amberd apps/amberd
COPY --chown=user servers servers
RUN uv sync --all-packages --frozen --no-dev

COPY --chown=user . .
RUN uv sync --all-packages --frozen --no-dev
COPY --from=ui --chown=user /ui/dist apps/mission_control/dist

EXPOSE 7860
# demo.py reads $PORT (Render, Cloud Run and HF set it; 7860 by default).
CMD ["python", "scripts/demo.py", "--public", "--fresh", "--dir", "/tmp/tern-demo"]
