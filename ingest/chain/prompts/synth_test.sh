#!/bin/bash
# Verifier: applies the solver's committed diff, puts the hidden and the restored B tests in place, rebuilds, runs
# test.sh base and new, and grades per test id (tests/grader.py): reward 1 when every graded id passes.
set -u
mkdir -p /logs/verifier
cd /testbed || { echo 0 > /logs/verifier/reward.txt; exit 0; }
python3 /tests/grader.py prepare || exit 0
if [ -f /tests/rebuild.sh ]; then
    bash /tests/rebuild.sh > /logs/verifier/rebuild.log 2>&1 || { echo "[verifier] rebuild.sh failed with the solver's changes"; tail -c 2000 /logs/verifier/rebuild.log; python3 /tests/grader.py reward0 "rebuild.sh failed"; exit 0; }
fi
mapfile -t P2P < <(python3 /tests/grader.py p2p-files)
if [ ${#P2P[@]} -gt 0 ]; then
    TEST_REPORT=/logs/verifier/base bash test.sh base "${P2P[@]}" > /logs/verifier/base.log 2>&1
fi
TEST_REPORT=/logs/verifier/new bash test.sh new > /logs/verifier/new.log 2>&1
python3 /tests/grader.py grade
tail -c 20000 /logs/verifier/new.log
