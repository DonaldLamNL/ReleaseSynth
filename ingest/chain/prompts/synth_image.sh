#!/bin/bash
# Builds the task image from the B image (environment/Dockerfile and G6 run it): setup.sh, the clean.txt deletions, the
# mask, then the history cut to one commit. Paths clean.txt deleted go to .git/info/exclude; B's tracked files that the
# ignore rules match, and the files the mask writes, are force-added so that they stay tracked.
set -euo pipefail
S=/tmp/synth
cd /testbed
git config --global --add safe.directory /testbed
bash "$S/setup.sh"
python3 "$S/clean.py" "$S/clean.txt" "$S/clean.json" --exclude-out "$S/exclude.txt"
git apply --whitespace=nowarn "$S/mask.patch"
git ls-files -z --cached --ignored --exclude-standard > "$S/ignored.z"   # tracked at B, matched by the ignore rules
git apply --numstat -z "$S/mask.patch" > "$S/masked.z"
rm -rf .git && git init -q && cat "$S/exclude.txt" >> .git/info/exclude
git add -A
python3 - "$S" <<'PY'
import os, subprocess, sys
s = sys.argv[1]
ignored = [p for p in open(f'{s}/ignored.z', 'rb').read().split(b'\0') if p]
masked = [row.split(b'\t')[-1] for row in open(f'{s}/masked.z', 'rb').read().split(b'\0') if row]
paths = [os.fsdecode(p) for p in dict.fromkeys(ignored + masked) if os.path.lexists(os.fsdecode(p))]
for i in range(0, len(paths), 200):
    subprocess.run(['git', 'add', '-f', '--', *paths[i:i + 200]], check=True)
PY
git -c user.name=base -c user.email=base@local commit -q --no-verify -m "base"
git checkout -q -B main
rm -rf "$S"
