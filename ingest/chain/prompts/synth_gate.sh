#!/bin/bash
# Gates G1-G5 in containers of the B image. Mounts: /workspace (the agent's workspace) and /harness (this script, its
# helpers and lists), both read-only; /out for steps.txt and each run's report and log.
#   gate.sh setup   G1: setup.sh online, then the clean.txt deletions. The harness commits this container.
#   gate.sh rest    in that commit:
#     G2  mask.patch committed; G3.scan; rebuild.sh (G2.build); test.patch committed; r1: `base` on B's surviving tests
#     G4  the B tests the mask edited or deleted restored; r2: `new`, the hidden tests; r2b.N: each restored test file
#     G5  solution.patch; rebuild.sh (G5.build); r3: `new`; r3b.N; r4: `base`
#   gate.sh         both phases in one container;  gate.sh leak: stops after G3.scan
# Every run writes to the same report path. grader.py settle gives the verdicts; G6 is synth_final.sh.
set -u
W=/workspace; O=/out; R=/tmp/test-report
PHASE=${1:-all}
step() { echo "$1 $2${3:+ $3}" >> $O/steps.txt; }
run() {   # run <slot> <test.sh args...>: a fresh, identical report path; the report and log move to /out/<slot> afterwards
    local slot=$1 rc; shift
    rm -rf $R $R.log; mkdir -p $R
    TEST_REPORT=$R/report bash test.sh "$@" > $R.log 2>&1; rc=$?
    [ -e $R/report ] && mv $R/report $O/$slot
    mv $R.log $O/$slot.log
    step $slot EXIT $rc
}
pick() { for f in "$@"; do [ -f "$f" ] && { echo "$f"; return; }; done; }   # the first existing file of a list
DEPS='(^|/)(node_modules|\.pnpm-store|\.yarn|bower_components|\.venv|venv|\.tox|\.nox|vendor|\.bundle|\.gradle|\.m2|\.cargo|__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.cache|[^/]*\.egg-info)(/|$)'
LOCKS='(^|/)(package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|Cargo\.lock|go\.sum|composer\.lock|Gemfile\.lock|poetry\.lock|uv\.lock|Pipfile\.lock|\.pnp\.c?js|\.pnp\.loader\.mjs|.*\.pyc)$'

if [ "$PHASE" = setup ] || [ "$PHASE" = all ] || [ "$PHASE" = leak ]; then
    : > $O/steps.txt
    cd /testbed || { step G1.setup FAIL "no /testbed in the image"; exit 0; }
    git config --global --add safe.directory /testbed 2> /dev/null   # /testbed may belong to another uid than this container's user
    git status --porcelain --untracked-files=no > $O/status_before.txt 2>/dev/null   # the image may already show mode noise
    git status --porcelain --ignored --untracked-files=all -z 2>/dev/null | tr '\0' '\n' | sed -n 's/^\(??\|!!\) //p' > $O/untracked_before.txt
    bash $W/setup.sh > $O/setup.log 2>&1; rc=$?
    [ $rc -eq 0 ] || { step G1.setup FAIL "setup.sh exited $rc: $(tail -c 300 $O/setup.log | tr '\n' ' ')"; exit 0; }
    git status --porcelain --untracked-files=no > $O/status_after.txt 2>/dev/null
    changed=$(comm -13 <(sort $O/status_before.txt) <(sort $O/status_after.txt) | head -5 | tr '\n' ' ')
    [ -z "$changed" ] || { step G1.setup FAIL "setup.sh modified tracked files: $changed"; exit 0; }
    git status --porcelain --ignored --untracked-files=all -z 2>/dev/null | tr '\0' '\n' | sed -n 's/^\(??\|!!\) //p' > $O/untracked_after.txt
    built=$(comm -13 <(sort $O/untracked_before.txt) <(sort $O/untracked_after.txt) | grep -Ev "$DEPS" | grep -Ev "$LOCKS" | head -5 | tr '\n' ' ')
    [ -z "$built" ] || { step G1.setup FAIL "setup.sh produced build output from B (it belongs to rebuild.sh): $built"; exit 0; }
    command -v python3 > /dev/null || { step G1.setup FAIL "python3 is missing from the image; the verifier needs it, install it in setup.sh"; exit 0; }
    step G1.setup PASS
    if [ -f $W/clean.txt ] && grep -qvE '^[[:space:]]*(#|$)' $W/clean.txt; then   # G1.clean, as the task image does it
        python3 /harness/clean.py $W/clean.txt $O/clean.json --p2p /harness/p2p.txt --restored "$(pick /harness/restored.txt $W/restored.txt)" > $O/clean.log 2>&1 \
            && step G1.clean PASS "$(tail -n 1 $O/clean.log)" || { step G1.clean FAIL "$(tail -c 600 $O/clean.log | tr '\n' ' ')"; exit 0; }
    else
        step G1.clean SKIP "clean.txt lists nothing"
    fi
    [ "$PHASE" = setup ] && exit 0
fi

cd /testbed || { step G2.mask FAIL "no /testbed in the image"; exit 0; }
git config --global --add safe.directory /testbed 2> /dev/null
grep -q '^G1.setup PASS' $O/steps.txt 2>/dev/null && ! grep -q '^G1.clean FAIL' $O/steps.txt || exit 0   # the setup phase did not pass: nothing more to replay
apply() { git apply --check --whitespace=nowarn "$1" 2> $O/apply.err && git apply --whitespace=nowarn "$1"; }
apply $W/mask.patch || { step G2.mask FAIL "mask.patch does not apply to B: $(head -c 300 $O/apply.err | tr '\n' ' ')"; exit 0; }
RESTORED=()
list=$(pick /harness/restored.txt $W/restored.txt); [ -n "$list" ] && while IFS= read -r f; do [ -n "$f" ] && RESTORED+=("$f"); done < "$list"
EXISTED=$(pick /harness/existed_tests.patch $W/existed_tests.patch)
if [ -z "$EXISTED" ] && [ ${#RESTORED[@]} -gt 0 ]; then   # no recorded restoration: computed here against B, while HEAD still is B
    git diff -R --no-renames --binary HEAD -- "${RESTORED[@]}" > $O/existed_tests.patch 2> $O/apply.err; EXISTED=$O/existed_tests.patch
fi
commit() {   # commit [-p] <message> <patch>...: commit tracked changes plus the files the patches create
    local all=-a   # -p: only the patches' paths, so rebuilt output stays out (a later patch may touch it)
    [ "$1" = -p ] && { all=; shift; }
    local message=$1; shift
    for patch in "$@"; do
        [ -n "$patch" ] && [ -s "$patch" ] && sed -n 's#^diff --git [ab]/\(.*\) [ab]/.*#\1#p' "$patch" | while IFS= read -r p; do
            [ -n "$p" ] && [ -e "$p" ] && git add -f --ignore-errors -- "$p" > /dev/null 2>&1; done
    done
    git -c core.hooksPath=/dev/null -c commit.gpgsign=false -c user.name=gate -c user.email=gate@local commit -q $all --no-verify --allow-empty -m "$message" > $O/commit.log 2>&1
}
reset_tracked() {   # tracked files back to the last commit; untracked files stay, except where the patch creates one
    git checkout -q -- . 2> /dev/null
    if [ -n "${1:-}" ]; then
        git ls-files -z 2> /dev/null | tr '\0' '\n' > $O/tracked.txt
        [ -s $O/tracked.txt ] || return 0   # git could not list the tree: delete nothing
        sed -n 's#^diff --git [ab]/\(.*\) [ab]/.*#\1#p' "$1" | while IFS= read -r p; do   # `git diff -R` writes b/ a/
            [ -n "$p" ] && ! grep -qxF -- "$p" $O/tracked.txt && [ -e "$p" ] && rm -rf -- "$p" 2> /dev/null
        done
    fi
    return 0
}
clear_paths() {   # clear_paths <patch>: reset the patch's tracked paths to the last commit, delete its untracked ones
    git ls-files -z 2> /dev/null | tr '\0' '\n' > $O/tracked.txt
    [ -s $O/tracked.txt ] || return 0
    sed -n 's#^diff --git [ab]/\(.*\) [ab]/.*#\1#p' "$1" | while IFS= read -r p; do
        [ -n "$p" ] || continue
        if grep -qxF -- "$p" $O/tracked.txt; then git checkout -q -- "$p" 2> /dev/null; elif [ -e "$p" ]; then rm -rf -- "$p" 2> /dev/null; fi
    done
    return 0
}
commit masked $W/mask.patch || { step G2.mask FAIL "the masked tree could not be committed: $(tail -c 300 $O/commit.log | tr '\n' ' ')"; exit 0; }
step G2.mask PASS
leakscan() {   # G3.scan, settled by grader.py
    [ -f $O/answers.json ] || { step G3.scan SKIP "no answers to look for"; return 0; }
    [ -f /harness/leakscan.py ] || { step G3.scan FAIL "no leak scanner in the harness"; return 0; }
    python3 /harness/leakscan.py $O/answers.json $O/leaks.json > $O/G3.log 2>&1 && step G3.scan DONE || step G3.scan FAIL "the scan failed: $(tail -c 300 $O/G3.log | tr '\n' ' ')"
}
leakscan
[ "$PHASE" = leak ] && exit 0
REBUILD=$(pick /harness/rebuild.sh $W/reference/rebuild.sh)
rebuild() {   # rebuild <gate> <where>: build the tree as it is (the build stage proved it builds offline)
    [ -n "$REBUILD" ] || { step "$1" SKIP "no rebuild.sh"; return 0; }
    bash "$REBUILD" > $O/$1.log 2>&1; local rc=$?
    [ $rc -eq 0 ] && step "$1" PASS || { step "$1" FAIL "rebuild.sh exited $rc $2: $(tail -c 300 $O/$1.log | tr '\n' ' ')"; return 1; }
}
rebuild G2.build "on the masked tree" || exit 0
clear_paths $W/test.patch
apply $W/test.patch || { step G2.tests FAIL "test.patch does not apply to the masked tree: $(head -c 300 $O/apply.err | tr '\n' ' ')"; exit 0; }
[ -f test.sh ] || { step G2.tests FAIL "test.patch does not add test.sh at the repository root"; exit 0; }
commit -p tests $W/test.patch || { step G2.tests FAIL "the masked tree with the hidden tests could not be committed: $(tail -c 300 $O/commit.log | tr '\n' ' ')"; exit 0; }
step G2.tests PASS
restore() {   # B's tests (and test helpers) back, on top of the committed masked tree
    [ ${#RESTORED[@]} -gt 0 ] || { step G4.restore SKIP "no B test to restore"; return 0; }
    if [ -n "$EXISTED" ] && [ -s "$EXISTED" ]; then   # reset only B's test paths: r2b needs G2.build's masked build
        clear_paths "$EXISTED"
        apply "$EXISTED" && step G4.restore PASS "restored ${#RESTORED[@]} test path(s) from B" || { step G4.restore FAIL "the B tests do not restore on the masked tree: $(head -c 300 $O/apply.err | tr '\n' ' ')"; return 1; }
    else
        step G4.restore PASS "${#RESTORED[@]} test path(s) already at their B content"
    fi
    commit -p restored "${EXISTED:-}" || { step G4.restore FAIL "the restored tree could not be committed: $(tail -c 300 $O/commit.log | tr '\n' ' ')"; return 1; }
}
P2P=()
list=$(pick /harness/p2p.txt $W/p2p.txt)
[ -n "$list" ] && while IFS= read -r f; do [ -n "$f" ] && [ -e "$f" ] && { printf '%s\n' "${RESTORED[@]}" | grep -qxF -- "$f" || P2P+=("$f"); }; done < "$list"
: > $O/p2p_run.txt   # the files `test.sh base` grades B's surviving tests in, as the verifier will
[ ${#P2P[@]} -gt 0 ] && printf '%s\n' "${P2P[@]}" > $O/p2p_run.txt
: > $O/restored_runs.txt
run_restored() {   # run_restored <slot>: one run per restored test file, so that one file failing to import or compile
    local slot=$1 i=0   # on the masked tree does not make the other files' tests look like they need the feature
    [ ${#RUN[@]} -gt 0 ] || { step $slot SKIP "no restored test file to run"; return; }
    for f in "${RUN[@]}"; do i=$((i + 1)); echo "$slot.$i $f" >> $O/restored_runs.txt; run "$slot.$i" base "$f"; done
}
if [ ${#P2P[@]} -gt 0 ]; then run r1 base "${P2P[@]}"; else step r1 SKIP "no existing test file survives the mask"; fi
restore || exit 0
run r2 new
RUN=()   # restored test files to run: those in restored_run.txt and those the build ran
list=$(pick /harness/restored_run.txt $W/restored_run.txt)
for f in ${RESTORED[@]+"${RESTORED[@]}"}; do   # (bash before 4.4 calls an empty array unbound under set -u)
    [ -e "$f" ] || continue
    { [ -n "$list" ] && grep -qxF -- "$f" "$list"; } || { [ -f /harness/build_tests.txt ] && grep -qxF -- "$f" /harness/build_tests.txt; } && RUN+=("$f")
done
run_restored r2b
reset_tracked $W/solution.patch   # a rebuild may have re-created, untracked, a file the solution adds back
apply $W/solution.patch || { step G5.solution FAIL "solution.patch does not apply to the masked tree: $(head -c 300 $O/apply.err | tr '\n' ' ')"; exit 0; }
rebuild G5.build "with the reference solution" || exit 0
run r3 new
run_restored r3b
if [ ${#P2P[@]} -gt 0 ]; then run r4 base "${P2P[@]}"; else step r4 SKIP "no existing test file survives the mask"; fi
