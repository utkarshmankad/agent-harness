# Agent rules

## Read first
1. `docs/constitution.md`: what must never break.
2. Your milestone's section in `plan.md`, not the whole file.
3. `docs/design.md`: how it is built. Update it in the same PR when your work changes it.
4. `docs/plans/mNN-*.md` for that milestone, if it exists.

Read any other document only when the milestone names it.

## Work
1. One milestone per session: the lowest-numbered `PENDING` one in `plan.md` whose dependencies are all `DONE`.
2. Start from the latest `origin/main` on a branch named `feat/mNN-slug`. Other work uses `fix/`, `docs/`, `test/`, `refactor/`, `ci/` or `chore/`.
3. Write the failing test first, then the code.
4. Run `./verify`. Work is done only when it prints `VERIFIED`. Never claim a result you did not see.
5. Commit, push and open a PR titled `feat(mNN): summary`. Fill every section of the PR template so the owner can judge it without reading the code, with the `./verify` result under `## Verification`.
6. Push one more commit that sets the milestone to `DONE` in `plan.md`, adds `PR #<n>` and ticks its boxes.
7. Stop. The owner merges.

If something is unclear, or a rule and the code disagree, write it down and stop. Do not guess.
If the same problem beats you twice, set the milestone to `BLOCKED` with the reason and stop.

## Never
- Merge a PR, push to `main`, or change repository settings.
- Edit the gate (`.harness/`, `.github/`, `.claude/settings.json`, `verify`, `harness.yaml`, this file, the constitution) outside a `harness/*` branch.
- Create a `harness/*` branch unless the owner asked for that change.
- Skip, delete or loosen a test to get a pass.
- Read or commit `.env` files, keys, or real personal data.
- Reword an approved milestone. Propose scope changes in a `docs/` PR.

## Superpowers
These lines take priority over the skills:
- Save plans to `docs/plans/mNN-slug.md`.
- Use inline execution (executing-plans) unless the owner asks for subagents.
- The test command for `task-done` is always `./verify`.
- When finishing a branch, always push and open a PR. Do not show the options menu.
- Skip brainstorming for docs, settings and one-file fixes.

## Layout
- Python: code in `src/`, tests in `tests/`, a `dev` extra in `pyproject.toml`.
- Java: Maven, `src/main/java` and `src/test/java`. Classes named `*IT` need the failsafe plugin.
- List every code folder under `modules` in `harness.yaml`. Unlisted code fails the gate.
