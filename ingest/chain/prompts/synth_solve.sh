#!/bin/bash
# Reference solution: the mask reverted, committed like a solver's submission (only committed work is collected).
set -u
cd /testbed
git apply --whitespace=nowarn /solution/solution.patch
git checkout -b feature/solution 2>/dev/null || true
git add -A
git -c user.name=oracle -c user.email=oracle@local commit -q --no-verify -m "Apply reference solution" || true
