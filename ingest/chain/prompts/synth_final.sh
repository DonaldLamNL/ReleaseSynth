#!/bin/bash
# G6: the task as it ships, graded by its own verifier with the reference solution; check.sh and the harness run it.
# Writes the package as export does, builds the task image as environment/Dockerfile does, runs solve.sh and
# [[verifier.collect]] offline, then tests/test.sh online under the verifier's limits; passes on reward 1.
# Environment: WS, H, OUT (the gates' output dir), IMAGE (the B image), NAME, TAG, GRADER, MIN_TESTS, LIMITS, TIMEOUT.
# Writes $OUT/final/: the package, logs, logs/verifier/reward.json and steps.txt (one G6 line).
set -u
F=$OUT/final; E=$F/environment; T=$F/tests
rm -rf "$F"; mkdir -p "$E" "$T" "$F/solution" "$F/logs/artifacts"
verdict() { echo "G6 $1${2:+ $2}" > "$F/steps.txt"; exit 0; }
cleanup() { docker rm -f "$NAME-img" "$NAME-sol" "$NAME-ver" > /dev/null 2>&1; docker rmi -f "$TAG" > /dev/null 2>&1; }
trap cleanup EXIT
pick() { for f in "$@"; do [ -f "$f" ] && { echo "$f"; return; }; done; }
tail_of() { tail -c 300 "$1" 2>/dev/null | tr '\n' ' '; }
cp "$WS/setup.sh" "$WS/mask.patch" "$H/clean.py" "$H/build_task_image.sh" "$E/" || verdict FAIL "the package could not be written"
if [ -f "$WS/clean.txt" ]; then cp "$WS/clean.txt" "$E/"; else : > "$E/clean.txt"; fi
python3 "$GRADER" join-tests "$WS/test.patch" "$(pick "$H/existed_tests.patch" "$OUT/existed_tests.patch" /dev/null)" "$T/test.patch" || verdict FAIL "test.patch could not be written"
cp "$H/verify.sh" "$T/test.sh" && cp "$GRADER" "$T/grader.py" && cp "$H/rebuild.sh" "$T/rebuild.sh" || verdict FAIL "the package could not be written"
python3 "$GRADER" config "$WS" "$OUT" "$MIN_TESTS" "$(pick "$H/restored.txt" "$WS/restored.txt" /dev/null)" > "$T/config.json" \
    || verdict FAIL "no graded ids to ship: $(tail_of "$T/config.json")"
cp "$WS/solution.patch" "$H/solve.sh" "$F/solution/" || verdict FAIL "the package could not be written"
chmod -R a+rwX "$F"
user=$(docker image inspect -f '{{.Config.User}}' "$IMAGE" 2>/dev/null)
case "${user:-root}" in root|0|0:*|root:*) ;; *) verdict FAIL "the B image runs as user $user: environment/Dockerfile runs build_task_image.sh as that user, who cannot write or remove the files COPY gives root";; esac
# shellcheck disable=SC2086
docker run --name "$NAME-img" $LIMITS -v "$E":/tmp/synth-in:ro "$IMAGE" bash -c 'mkdir -p /tmp/synth && cp -R /tmp/synth-in/. /tmp/synth/ && bash /tmp/synth/build_task_image.sh' \
    > "$F/image.log" 2>&1 || verdict FAIL "the task image does not build (environment/Dockerfile): $(tail_of "$F/image.log")"
docker commit --change 'WORKDIR /testbed' "$NAME-img" "$TAG" > /dev/null 2>> "$F/image.log" || verdict FAIL "the task image could not be committed: $(tail_of "$F/image.log")"
docker rm -f "$NAME-img" > /dev/null 2>&1
# shellcheck disable=SC2086
docker run --rm --name "$NAME-sol" $LIMITS --network none -v "$F/solution":/solution:ro -v "$F/logs":/logs "$TAG" bash -c "bash /solution/solve.sh && $(cat "$H/collect.sh")" \
    > "$F/solve.log" 2>&1 || verdict FAIL "the reference solution could not be committed and collected: $(tail_of "$F/solve.log")"
# shellcheck disable=SC2086
timeout "$TIMEOUT" docker run --rm --name "$NAME-ver" $LIMITS -v "$T":/tests:ro -v "$F/logs":/logs "$TAG" bash /tests/test.sh > "$F/verify.log" 2>&1
[ $? -eq 124 ] && verdict FAIL "the verifier ran over ${TIMEOUT}s, the task's limit"
[ "$(tr -d '[:space:]' < "$F/logs/verifier/reward.txt" 2>/dev/null)" = 1 ] && verdict PASS "the shipped verifier gives the reference solution reward 1"
verdict FAIL "$(python3 "$GRADER" explain "$F/logs/verifier/reward.json" "$F/verify.log")"
