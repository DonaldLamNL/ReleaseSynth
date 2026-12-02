#!/usr/bin/env bash
# Install docker/docker_shim.py as ~/bin/docker, keeping a timestamped backup of what was there.
#   bash docker/install_docker_shim.sh          # install or upgrade
#   bash docker/install_docker_shim.sh --check  # report the state, change nothing
# ~/bin must come before /usr/bin on PATH in non-interactive shells too (export it above the interactive guard of
# ~/.bashrc), or a stage started from such a shell runs the plain client.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

src=docker/docker_shim.py
dest="$HOME/bin/docker"

report() {
    echo "resolved docker : $(command -v docker || echo '(none)')"
    echo "installed shim  : $([ -f "$dest" ] && echo "$dest" || echo '(absent)')"
    if [ -f "$dest" ]; then
        echo "matches repo    : $(cmp -s "$src" "$dest" && echo yes || echo 'no — run without --check')"
    fi
    echo -n "non-interactive : "
    bash -c 'command -v docker' </dev/null
}

if [ "${1:-}" = --check ]; then
    report
    exit 0
fi

[ -f "$src" ] || { echo "missing $src (run from the repo root)" >&2; exit 1; }
mkdir -p "$HOME/bin"

if [ -f "$dest" ] && ! cmp -s "$src" "$dest"; then
    backup="$dest.bak.$(date +%Y%m%d-%H%M%S)"
    cp -a "$dest" "$backup"
    echo "backed up previous shim -> $backup"
fi

# Rename into place: stages call the shim constantly, and a half-written file would fail a build.
install -m 755 "$src" "$dest.new"
mv -f "$dest.new" "$dest"
echo "installed $src -> $dest"

# A broken shim would break every docker call on the host, so prove it works before leaving.
if ! "$dest" --version >/dev/null 2>&1; then
    echo "SELFTEST FAILED: shim cannot exec the real docker" >&2
    exit 1
fi
python3 - "$src" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location('shim', sys.argv[1])
shim = importlib.util.module_from_spec(spec); spec.loader.exec_module(shim)
out = shim.transform('FROM ubuntu:22.04\nRUN make\n', 4)
assert shim.MARKER in out and 'ARG MAKEFLAGS=-j4' in out, 'transform produced nothing'
print('selftest: transform ok')
PY
report
