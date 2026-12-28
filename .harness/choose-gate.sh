#!/usr/bin/env bash
# CI only. A pull request is judged by the gate already on main, so it cannot weaken its own judge.
# harness/* branches exist to change the gate, so they run their own copy; review those by hand.
set -euo pipefail
gate="$GITHUB_WORKSPACE/.harness/gate.py"
if [[ -n "${BASE_SHA:-}" && "$HEAD_REF" != harness/* ]] && git cat-file -e "$BASE_SHA:.harness/gate.py" 2>/dev/null; then
  mkdir -p "$RUNNER_TEMP/base"
  git archive "$BASE_SHA" .harness | tar -x -C "$RUNNER_TEMP/base"
  gate="$RUNNER_TEMP/base/.harness/gate.py"
fi
echo "GATE=$gate" >>"$GITHUB_ENV"
