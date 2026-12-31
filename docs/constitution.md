# Constitution

One page. What must never break in this project. If a plan or a task conflicts with this page, this page wins.

## Problem
NEEDS CLARIFICATION: what are we building, for whom, and why?

## Must always be true
1. NEEDS CLARIFICATION: for example, "an acknowledged write is never lost".

## Out of scope
- NEEDS CLARIFICATION

## Limits
- NEEDS CLARIFICATION: memory, cost, latency, platforms.

## Fixed for every project
- `./verify` decides what is done. A failing check is fixed, never weakened.
- No secrets or personal data in Git. Test data is synthetic.
- The agent never merges. The owner does, or the autopilot when `harness.yaml` says `auto_merge: on`, and then only when the gate is green and an independent review accepted the change (`acceptance: on`).
- A confirmed security finding is fixed before any other work.
