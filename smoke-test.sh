#!/usr/bin/env bash
# Runs in an empty folder that holds only the released files. release.py starts it; docs/releasing.md explains it.
set -euo pipefail
./verify --help >/dev/null # fails when the product is not here
git init -q -b main .
git add -A
env -u CI ./verify --guards # CI has the scanners in other jobs
[[ "$(python3 -I .harness/gate.py modules)" == *'"none"'* ]]
