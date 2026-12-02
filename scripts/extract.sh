#!/usr/bin/env bash
# Extract the changes of each transition from its release notes: `ingest chain extract` on one model endpoint.
#   BASE_URL=http://127.0.0.1:8000/v1 MODEL=<model> bash scripts/extract.sh [ingest chain extract options]
# BASE_URL is the API root: with /v1 for codex (Responses API), without it for claudecode (Anthropic Messages API).
# Optional: API_KEY (EMPTY), SCAFFOLD (codex), CONCURRENCY (20), EFFORT (high), TIMEOUT (1800 seconds).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

: "${BASE_URL:?set BASE_URL to the model API, e.g. http://127.0.0.1:8000/v1}"
: "${MODEL:?set MODEL to the model name the endpoint serves}"
SCAFFOLD=${SCAFFOLD:-codex}
CONCURRENCY=${CONCURRENCY:-20}
EFFORT=${EFFORT:-high}
TIMEOUT=${TIMEOUT:-1800}

export INGEST_API_KEY=${API_KEY:-${INGEST_API_KEY:-EMPTY}}   # in the environment, not on the command line
exec uv run ingest chain extract --base-url "$BASE_URL" --model "$MODEL" --scaffold "$SCAFFOLD" \
    --concurrency "$CONCURRENCY" --effort "$EFFORT" --timeout "$TIMEOUT" "$@"
