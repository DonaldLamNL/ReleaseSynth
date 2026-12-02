#!/bin/bash
# Build the agent container image (see Dockerfile in this directory).
#   docker/agent_image/build.sh [tag]        # default tag: ingest-runtime:v1
# CODEX_VERSION defaults to the host's installed codex so container and host stay in lockstep.
set -euo pipefail

cd "$(dirname "$0")"
TAG="${1:-ingest-runtime:v1}"
CODEX_VERSION="${CODEX_VERSION:-$(codex --version 2>/dev/null | awk '{print $2}')}"
if [ -z "$CODEX_VERSION" ]; then
    echo "codex not on PATH and CODEX_VERSION unset; pass CODEX_VERSION=x.y.z" >&2
    exit 1
fi
NPM_REGISTRY="${NPM_REGISTRY:-https://registry.npmjs.org/}"

cp ../docker_shim.py docker_shim.py
trap 'rm -f docker_shim.py' EXIT

docker build \
    --build-arg CODEX_VERSION="$CODEX_VERSION" \
    --build-arg NPM_REGISTRY="$NPM_REGISTRY" \
    -t "$TAG" .
echo "Built $TAG (codex $CODEX_VERSION)"
