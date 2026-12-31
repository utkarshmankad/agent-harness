# Changelog

Each release has one section, `## 1.2.3`. `release.yml` uses it as the release notes.

## 3.0.0

- **The autopilot's agent works in a container.** It sees the project and nothing else of your computer: no files, no variables, no logins. It reaches the model and the package registries of the project's stacks, and nothing else, so it cannot search the web either.
- **The agent cannot push.** It hands its commits to the autopilot, which checks them first. A commit that touches the gate never reaches GitHub, and neither does a change to somebody else's branch or to a draft.
- **Two logins of its own.** The autopilot uses a GitHub token for one repository instead of your login, and a separate Claude login. `autopilot login FOLDER` explains and stores both.
- Without a working container the autopilot stops and says why. `isolation: none` in `harness.yaml` on `main` brings the old way back, and every session then says so in the log.
- `.harness/ruleset-tags.json` stops anybody from moving or deleting a `v*` tag, once you apply it.

**Before you update,** let the autopilot finish or push its open work: the new version does not use the old clone in `repo`, but does not delete it either, and stops if a task was unfinished there. README.md, "Autopilot", has the steps. To go back, set `isolation: none`. The project's own gate must have this version first, because an older one does not know the line.

## 2.7.1

- **Security: three ways to hide a secret from the gate are closed.** One line in `.gitattributes`, a file that looks binary, and a change written while merging were left out of the secret scan. Only the owner can now approve a change to `.gitattributes`. The scan needs Git 2.41 or newer.

To update a project, also copy `AGENTS.md`. The next run scans the whole history again, and may find a secret that was hidden before.

## 2.7.0

- **Superpowers is really on.** The rules for it were there, but no project enabled it. Now `.claude/settings.json` does, and `/new-project` and the autopilot install it for their folder. For a folder you cloned yourself, run `python3 .harness/agent_plugins.py`.
- An approved milestone needs no brainstorming, and work stays in the project folder instead of a worktree.

To update a project, also copy `.claude/settings.json`.

## 2.6.0

- **Releases.** A tag such as `v1.2.3` starts `release.yml`: it checks the tag, runs the gate again, builds what ships, installs and starts exactly those files on another Linux machine, and creates a draft release with checksums. You publish it. `docs/releasing.md` explains it.
- Agents may not push version tags or create, change or delete releases.

To update a project, see "Changing or updating the gate" in `README.md`. New files: `.github/workflows/release.yml` and `docs/releasing.md`.

## 2.5.0

- Pull requests must show a passing `./verify`, and explain code that changes without a test.
- Python installs only what a lock file names, checked by hash. Rust tests also run in the release build.
- Every module needs Dependabot, and Dependabot may change only dependencies. Vulnerabilities that do not fail the gate are listed.

## 2.4.0

- The gate fails when a test did not run or a finding is hidden, whatever hid it.
