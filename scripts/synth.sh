#!/usr/bin/env bash
# Synthesize one task per seed: `ingest chain synth` on one model endpoint; BATCH labels the records it writes.
#   BASE_URL=http://127.0.0.1:8000 MODEL=<model> BATCH=<label> bash scripts/synth.sh [ingest chain synth options]
# BASE_URL is the API root: with /v1 for codex (Responses API), without it for claudecode (Anthropic Messages API).
# Optional: API_KEY (EMPTY), SCAFFOLD (claudecode), CONCURRENCY (5), EFFORT (high), TIMEOUT (10800 seconds).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

: "${BASE_URL:?set BASE_URL to the model API, e.g. http://127.0.0.1:8000 (with /v1 for SCAFFOLD=codex)}"
: "${MODEL:?set MODEL to the model name the endpoint serves}"
: "${BATCH:?set BATCH to the label of this synth batch}"
SCAFFOLD=${SCAFFOLD:-claudecode}
CONCURRENCY=${CONCURRENCY:-5}
EFFORT=${EFFORT:-high}
TIMEOUT=${TIMEOUT:-10800}

export INGEST_API_KEY=${API_KEY:-${INGEST_API_KEY:-EMPTY}}   # in the environment, not on the command line
exec uv run ingest chain synth --base-url "$BASE_URL" --model "$MODEL" --scaffold "$SCAFFOLD" \
    --concurrency "$CONCURRENCY" --effort "$EFFORT" --timeout "$TIMEOUT" --batch "$BATCH" "$@"
