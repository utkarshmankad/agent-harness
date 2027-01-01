# Hardening plan

Makes the autopilot safe to leave alone. Same format and rules as `plan.md`: one milestone, one branch (`harness/mNN-slug`), one pull request, merged by the owner. The threats and gaps (G1 to G24) are in [threat-model.md](threat-model.md).

## Progress
| Priority | Milestone | Status |
|---|---|---|
| P0 Isolation and credentials | M02 | DONE |
| P1 Independent acceptance | M04 | DONE |
| P1 Logging | M03 | DONE |
| P2 CI evidence | M05 | DONE |
| P2 Pagination and recovery | M06 | DONE |
| P2 Metrics | M07 | PENDING |
| Deployment: check of the Docker image | M09 | DONE |
| Deployment: signed release image | M10 | PENDING |
| Deployment: Kubernetes | M11 | PENDING |

## For every milestone
- The gap's test is turned around first and seen failing, then the fix. No other assertion gets weaker.
- `./verify`, the fast tests and the end-to-end tests of all four stacks pass, and a fresh reviewer finds nothing critical or high that is left open.
- `threat-model.md`, `README.md`, `CHANGELOG.md` and `VERSION` say what is true afterwards.
- **Rollback:** revert the one pull request. A milestone that changes `state.json` must read the old form, and say how to go back.

## Milestones

### M01 — Threat model and baseline tests
- **Status:** DONE
- **Depends on:** —
- **PR:** PR #16

Says what is protected and what is not, and proves both by running it. Changes one behaviour: the review found that `.gitattributes` could hide a secret from the gate, and a security finding is fixed first.

**Done when:**
- [x] Every guarantee and every gap in the threat model names a test that exists, or says that it has none
- [x] Each of the six findings is confirmed or corrected against `main`

### M02 — Isolation and separate credentials
- **Status:** DONE
- **Depends on:** M01
- **PR:** PR #17

The agent runs in a disposable container without any GitHub login. The autopilot pushes and opens pull requests for it.

**Done when:**
- [x] First, by experiment: a session in a container survives its container and is resumed in a new one
- [x] In a real container: host files, the environment, the controller's folder, the Docker socket and unlisted names on the network cannot be reached (G1, G2, G3)
- [x] The virtual machine shares no folder with the Mac. One that does is refused
- [x] The container holds no GitHub login, so pushing, merging, releasing and changing settings fail (G4)
- [x] Nothing that touches a protected path is pushed, so no workflow of the agent ever runs on GitHub (G21). Rules for `v*` tags are prepared for the owner to apply
- [x] The host runs neither Git nor Claude in the agent's clone. A planted hook, filter, link or oversized file has no effect (G20)
- [x] The autopilot uses a token for this one repository with only the rights it needs, and refuses the owner's full login (G23). GitHub gives the right to merge together with the right to release, so rules for `v*` tags must not make an exception for this token, and what they do not stop is documented
- [x] The container does not hold the login for the model. If that proves impossible: how long it is valid, what it allows and how to revoke it is documented
- [x] Plugins and tools have fixed versions in the image (G24)
- [x] Nothing the agent started is left after the session (G5)
- [x] No container, no image or no proxy: the autopilot stops with the reason. Only `isolation: none` on `main` uses the old way, and each session says so in the log
- [x] Milestone, repair, usage limit, crash and resume pass with isolation, for all four stacks

### M03 — Logging
- **Status:** DONE
- **Depends on:** M02
- **PR:** PR #18

One module through which every log line, message and notification goes.

**Done when:**
- [x] Made-up secrets (headers, tokens, keys, passwords, URLs, environment values), also split over lines and inside JSON, appear in no file, console output or notification (G6)
- [x] By default the log holds one short line for each event, not the transcript
- [x] Files are 0600, folders 0700; size, number and age have limits that can be set (G7)
- [x] When the log cannot be written, nothing unredacted is written elsewhere and no merge happens
- [x] What detection cannot find is documented

### M04 — Independent acceptance
- **Status:** DONE
- **Depends on:** M02, M03
- **PR:** PR #19

A separate stage between a green gate and a merge.

**Done when:**
- [x] Criteria come from the milestone, constitution and design on the base commit. A pull request that changes any of them waits for the owner (G9)
- [x] An acceptance test written without the author rejects a change that passes its own tests but behaves wrongly (G8)
- [x] The reviewer is a new session in its own container that sees the change and the evidence, not the author's conclusions
- [x] A result counts only for its exact head, base and criteria. A new commit, a new base or an edited criterion makes it stale
- [x] Failed, missing, unreadable or late review: no merge
- [x] A correct change still merges by itself. The reviewer is one command that can be replaced

### M05 — Trusted CI evidence and provenance
- **Status:** DONE
- **Depends on:** M04
- **PR:** PR #20

**Done when:**
- [x] A test of the project that attacks the gate's process, tools or result files cannot make the verdict green (G14). What stays possible is accepted by the owner in the threat model
- [x] The evidence names head, base, workflow and harness version, and a mismatch refuses the merge (G10)
- [x] Caches and dependency installation cannot carry anything into a job that is trusted
- [x] The autopilot checks that the run used `main`'s `gate.yml`, and reads the real rules of `main` before it merges. Weaker or unreadable rules: no merge (G11, G13)
- [x] `/new-project` compares the rules themselves, not the name (G12)
- [x] Releases carry an attestation, and an exchanged file is detected (G15)
- [x] What needs a GitHub organization or a paid plan is documented

### M06 — Pagination, reconciliation and recovery
- **Status:** DONE
- **Depends on:** M05
- **PR:** PR #THIS

**Done when:**
- [x] More than 100 open and 200 merged pull requests and 50 runs are handled (G16, G17)
- [x] Every outside call has a time limit. Failures are repeated a limited number of times, with growing, slightly random pauses, and GitHub's own waiting time is respected (G18)
- [x] A stop at any point between two steps, followed by a restart, repeats no merge and no milestone and deletes nothing that was not merged
- [x] Without a finished gate run on `main` nothing new starts, and titles and commits that make GitHub skip a run are refused (G22)
- [x] A push during the decision, a cancelled or repeated run and a changed target never lead to a merge

### M07 — Metrics
- **Status:** PENDING
- **Depends on:** M06
- **PR:** —

**Done when:**
- [ ] `autopilot.py metrics FOLDER` and `--json` report the values asked for, each marked measured, estimated or unavailable (G19)
- [ ] The same event processed twice counts once, also after a crash
- [ ] No secrets, nothing is sent anywhere, and old events are removed

### M08 — Everything together
- **Status:** PENDING
- **Depends on:** M07
- **PR:** —

**Done when:**
- [ ] The fourteen scenarios of the assignment run in one suite, together with the four stacks
- [ ] A project from before this work is updated by following the migration guide, and works
- [ ] A last independent review leaves nothing critical or high open
- [ ] `KnownGaps` is empty, or each gap that is left is accepted by the owner in the threat model

### M09 — Docker image check
- **Status:** DONE
- **Depends on:** M05
- **PR:** PR #21

Asked for by the owner on 2027-01-02, to come before M06.

**Done when:**
- [x] Each listed image that has a Dockerfile is built, scanned, started and tested on a machine of its own, and the gate needs its success
- [x] An image that runs as administrator, holds a secret or has a known vulnerability with a fix is refused, and so is a test that an empty image passes
- [x] The image's test cannot change the result of any other check
- [x] Base images are fixed by a digest and renewed by Dependabot. A Dockerfile that is not listed fails
- [x] Tests that need Docker, such as with a database, have a place

### M10 — Signed release image
- **Status:** PENDING
- **Depends on:** M09
- **PR:** —

**Done when:**
- [ ] A release builds each image once from the tagged commit, tests exactly that one, and stores it under its digest
- [ ] It is signed, in private repositories too, and an exchanged image is detected
- [ ] The job that may publish runs no code of the project

### M11 — Kubernetes template
- **Status:** PENDING
- **Depends on:** M10
- **PR:** —

**Done when:**
- [ ] A throwaway cluster in CI deploys the image by its digest, and an unsigned one is refused
- [ ] A broken version is stopped before it replaces the running one, and going back is shown to work
- [ ] The product has its own namespace, rights, limits and network rules, and a test shows that it cannot reach a neighbour

## Needed from the owner
1. **Before the first pull request can merge:** GitHub Actions has given this account no machine since 2026-12-30 17:49 UTC. Without it no check can run.
2. **For M02, once:** create a GitHub token for one repository, and perhaps a model token with `claude setup-token`. M02 will say exactly how, and where to store them.
3. **For M02:** permission to start a separate Colima virtual machine, with its own profile. Yours stay untouched.
4. **For M04:** the independent review uses extra model usage for every pull request.
