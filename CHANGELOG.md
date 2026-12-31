# Changelog

Each release has one section, `## 1.2.3`. `release.yml` uses it as the release notes.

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
