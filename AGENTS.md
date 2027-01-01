# Agent rules

## Read first
1. `docs/constitution.md`: what must never break.
2. Your milestone's section in `plan.md`, not the whole file.
3. `docs/design.md`: how it is built. Update it in the same PR when your work changes it. That PR then waits for the owner, because work is judged by this file.
4. `docs/plans/mNN-*.md` for that milestone, if it exists.

Read any other document only when the milestone names it.

## Work
1. One milestone per session: the lowest-numbered `PENDING` one in `plan.md` whose dependencies are all `DONE`.
2. Start from the latest `origin/main` on a branch named `feat/mNN-slug`. Other work uses `fix/`, `docs/`, `test/`, `refactor/`, `ci/` or `chore/`.
3. Write the failing test first, then the code.
4. Run `./verify`. Work is done only when it prints `VERIFIED`. Never claim a result you did not see.
5. Commit, push and open a PR titled `feat(mNN): summary`. Fill every section of the PR template so the owner can judge it without reading the code, with the last line of a passing `./verify` under `## Verification`. If product code changes without a test on a branch other than `feat/` or `fix/`, add a line `Behaviour unchanged because: ...`.
6. Push one more commit that sets the milestone to `DONE` in `plan.md`, adds `PR #<n>` and ticks its boxes.
7. Stop. The owner merges, or the autopilot when `harness.yaml` says `auto_merge: on`.

Security findings come first. When CI, a scanner or a security review reports one, confirm it and fix it before other work: on the branch that caused it, or on a `fix/` branch when it is already on `main`. Report findings in gate files and any leaked secret to the owner.

If something is unclear, or a rule and the code disagree, write it down and stop. Do not guess.
If the same problem beats you twice, set the milestone to `BLOCKED` with the reason and stop.

## Never
- Merge a PR, push to `main`, push a version tag, publish or change a release, or change repository settings.
- Edit the gate (`.harness/`, `.github/`, `.claude/`, `CLAUDE.md`, `.codex/`, `.agents/`, `AGENTS.override.md`, `.mcp.json`, `.gitattributes`, `verify`, `harness.yaml`, this file, the constitution, `docs/acceptance/`) outside a `harness/*` branch.
- Create a `harness/*` branch unless the owner asked for that change.
- Skip, delete, hide or loosen a test to get a pass.
- Silence a finding for a whole file, module or project. Fix it, or accept one named rule on one line or item and say why.
- Read or commit `.env` files, keys, or real personal data.
- Reword an approved milestone. Propose scope changes in a `docs/` PR.

## Releases
Only when the owner or the milestone asks for one: set the version, add its section to `CHANGELOG.md`, keep `smoke-test.sh` in each module working, and run `python3 .harness/release.py try v1.2.3`. The owner pushes the tag. `docs/releasing.md` has the details.

## Superpowers
These lines take priority over the skills:
- Save plans to `docs/plans/mNN-slug.md`. A design belongs in `docs/design.md`, not in a file of its own.
- After saving a plan, start on it. The approved milestone is the approval, so do not wait for a review of the plan.
- Work on the branch in the project folder. Create a worktree only when the owner asks.
- Use inline execution (executing-plans) unless the owner asks for subagents. Its one final reviewer is the exception.
- The test command for `task-done` is always `./verify`.
- When finishing a branch, always push and open a PR. Do not show the options menu.
- Skip brainstorming for docs, settings, one-file fixes and milestones: an approved milestone is the result of it.

## Layout
Each folder under `modules` in `harness.yaml` uses one stack. Unlisted code fails the gate.
Every test in the source must run in CI, under the name it has there. A test the gate cannot see running fails, also when only a setting or an operating system leaves it out.
- **python:** code in `src/`, tests in `tests/`. The `dev` extra in `pyproject.toml` lists `pytest`, `pytest-cov`, `ruff` and the build tool, such as `setuptools`. Commit `requirements-dev.txt`, and renew it after every change to the dependencies: `uv pip compile --universal --python-version 3.12 --all-extras --generate-hashes -o requirements-dev.txt pyproject.toml` (with the lowest Python version you support).
- **java:** Maven, `src/main/java` and `src/test/java`, formatted with google-java-format. Classes named `*IT` need the failsafe plugin.
- **javascript** (and TypeScript): npm with a committed `package-lock.json`, ESLint, Vitest with `@vitest/coverage-v8`, `strict` TypeScript. Code in `src/`, tests in `tests/` or as `src/**/*.test.ts`.
- **Docker images:** each one you deploy is listed under `images` in `harness.yaml`. Its folder has a `Dockerfile` and an `image-test.sh`, described in `docs/images.md`. Only this test may use Docker; all others run where it is out of reach. Without Docker on your machine, CI runs it.
- **rust:** committed `Cargo.lock`, and a `rust-toolchain.toml` that pins an exact version with `clippy`, `rustfmt` and `llvm-tools`. `overflow-checks = true` under `[profile.release]`, because the tests also run in the release build. A test that needs `debug_assert!` gets `#[cfg(debug_assertions)]`. No `.cargo/config.toml` and no `rust-toolchain` file: they can replace the tools that check the code.
