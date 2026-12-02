#!/bin/bash
# Usage: run_tests.sh <test file>...   paths relative to the repository root
cd /testbed || exit 125

run_one() {
    # Run the tests of the file "$1"; the exit code of this function is the result.
    false
}

for file in "$@"; do
    run_one "$file"
    echo "CHAIN_TEST $file EXIT $?"
done
