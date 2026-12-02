#!/usr/bin/env bash
# Build one Docker environment per matched transition: `ingest chain build` on one model endpoint.
#   BASE_URL=http://127.0.0.1:8000/v1 MODEL=<model> bash scripts/build.sh [ingest chain build options]
# BASE_URL is the API root: with /v1 for codex (Responses API), without it for claudecode (Anthropic Messages API).
# Optional: API_KEY (EMPTY), SCAFFOLD (codex), CONCURRENCY (5), EFFORT (high), TIMEOUT (10800 seconds).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

: "${BASE_URL:?set BASE_URL to the model API, e.g. http://127.0.0.1:8000/v1}"
: "${MODEL:?set MODEL to the model name the endpoint serves}"
SCAFFOLD=${SCAFFOLD:-codex}
CONCURRENCY=${CONCURRENCY:-5}
EFFORT=${EFFORT:-high}
TIMEOUT=${TIMEOUT:-10800}

export INGEST_API_KEY=${API_KEY:-${INGEST_API_KEY:-EMPTY}}   # in the environment, not on the command line
exec uv run ingest chain build --base-url "$BASE_URL" --model "$MODEL" --scaffold "$SCAFFOLD" \
    --concurrency "$CONCURRENCY" --effort "$EFFORT" --timeout "$TIMEOUT" "$@"
