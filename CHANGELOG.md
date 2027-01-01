# Changelog

Each release has one section, `## 1.2.3`. `release.yml` uses it as the release notes.

## 3.6.0

- **`autopilot metrics FOLDER` shows how well the autopilot works:** milestones finished with and without you, sessions and why they stopped, failed checks, rejected reviews, time, tokens, and an estimate of the cost. `--json` gives the same for programs.
- **Each value says how it is known:** measured, estimated or unavailable. What was not recorded is shown as unavailable, with the reason, and not as 0.
- **It stays on your computer.** The file holds only numbers, ids and words from fixed lists. Events older than a year are dropped while the autopilot runs, except the start of a milestone that is still open.

Counting starts with this version. Going back to an older one needs no change; it leaves the file `metrics.jsonl` alone.

## 3.5.0

- **The autopilot reads GitHub's lists to the end.** Before, finished work behind 100 other pull requests was started again, and old merged branches were never cleaned up. A list that GitHub shows only in part decides nothing.
- **Every call to Git and GitHub has a time limit.** A question is asked up to three times, an order only once: the next round looks what became of it. When rounds keep failing, the pauses grow to an hour, and after 30 in a row the autopilot stops and asks you. When GitHub names a time to wait, it waits that long.
- **Nothing new starts on a `main` that no gate run has judged.** After half an hour without a run it tells you.
- **The words that make GitHub skip a run are refused** in the title of a pull request and in commit messages, for example `[skip ci]`. After the merge they would leave `main` unjudged.
- **One more look right before a merge:** a new commit, another target, title or text, another gate run or a newer `main` means that everything is judged again.
- **A cancelled gate run is repeated at most twice.** Then the pull request waits for you.
- **What needs you is told at once,** and costs no session: a milestone whose pull request is a draft, a merge that GitHub refuses, a repository without `gate.yml`, a gate run that has not finished for 6 hours.
- The message of a merge holds the title and the commits, no longer the text of the pull request.
- `gate.yml` can be started by hand: `gh workflow run gate.yml --ref main`. For any other branch or tag such a run fails, because it skips the pull request rules.

**Before you update:** a commit or title with `[skip ci]` or one of its other forms now fails the gate. After a day without a connection, the autopilot needs `resume`. Going back to an older version needs no change to its files.

## 3.4.0

- **Docker images are part of the gate.** List them under `images` in `harness.yaml`. Each one is built on a CI machine of its own, scanned for known vulnerabilities and secrets, and refused when it runs as administrator. Then your `image-test.sh` starts it and checks a real answer.
- **That test may use Docker,** for example to start a database beside the image. All other tests still cannot. It runs last, so it cannot hide what the other checks found.
- **Base images need a digest,** and Dependabot renews them.
- Images are checked, but not published yet.

**Before you update:** a `Dockerfile` that is not listed fails the gate. `docs/images.md` says what a listed one needs. Write `.github/dependabot.yml` again with `python3 .harness/gate.py dependabot > .github/dependabot.yml`.

## 3.3.0

- **The autopilot merges only when `main` is really protected.** It reads the active rules before every merge. Missing, weaker or unreadable rules, or a login that may bypass them: the pull request waits for you. `python3 .harness/protection.py OWNER/REPO` shows you the same.
- **A gate run counts only for its commit and its `main`.** GitHub writes both into the name of the run, and the log keeps them.
- **In CI, code of the project is shut off from the gate.** It cannot become administrator, use Docker, stop the gate, or write outside its own module.
- **Releases of public repositories are signed by GitHub,** and `release.py verify v1.2.3 FOLDER` detects an exchanged file.
- **No caches between CI runs.** Java builds download their packages each time, and build once more for the package scan.
- `/new-project` reads the rules back instead of believing their name.

**Before you update:**
- On GitHub's free plan, a private repository has no rules for `main`, so the autopilot no longer merges there. Make it public, upgrade the plan, or merge by hand.
- To let the autopilot merge, the project's own `gate.yml` must have this version. Copy it together with `.harness/`.
- Tests that start Docker containers, use `sudo` or write outside the folder of their module fail in CI.
- Git submodules are refused, everywhere. Nothing in them was ever checked.

## 3.2.0

- **A second session checks every change before the autopilot merges it.** It judges by the milestone, the constitution and the design on `main`, does not see what the author says about the work, and has to write a test. The autopilot runs that test itself: it must pass with the change and, for a milestone, fail without it.
- **A result counts for exactly one commit, one `main` and one set of criteria.** Without a usable result nothing is merged.
- **Your own acceptance tests:** `docs/acceptance/m01.sh` and so on. Only you can change them.
- **A pull request that changes `docs/design.md` waits for you,** because work is judged by it.
- **It is kept cheap:** usually one session of Sonnet for each pull request, and none when only documentation changed. `reviewer:` chooses haiku, sonnet, opus or a script of your own. `acceptance: tests` uses no model: only your own tests decide.
- `acceptance: off` in `harness.yaml` on `main` brings the old way back.

**Before you update:** the review needs the container. With `isolation: none`, every green pull request now waits for you, unless you also set `acceptance: off`. It uses extra model usage for each pull request. The project's own gate must have this version before its `harness.yaml` may use the two new lines, because an older one does not know them.

## 3.1.0

- **No secrets in the autopilot's logs.** Known kinds of secrets, and the values of its own logins, are taken out of its logs, state, output and notifications. A pull request whose description holds one is not opened until the agent has reworded it. `docs/harness/threat-model.md` lists what this cannot find.
- **`agent.log` holds one short line for each event** instead of everything the agent says. `autopilot log FOLDER --transcript` brings the full text back, with known kinds of secrets removed.
- **The logs have limits:** 5 MB in a file, 3 older files and 30 days. `autopilot log FOLDER --mb 5 --files 3 --days 30` changes them. Only you can read them.
- **Without a log nothing happens.** When the log cannot be written, the autopilot ends the agent, stops, tells you and merges nothing.
- The gate's own logs use the same, stronger patterns.

The first round deletes the old `agent.log`, because it holds everything the agent ever said. Copy it first if you still need it.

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
