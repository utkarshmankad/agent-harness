# agent-harness

A project template where an AI agent does the work and a gate decides whether it is done.

## Start a project

Once per machine, in the folder where you cloned this repository:

```bash
mkdir -p ~/.claude/skills
ln -s "$PWD/.harness/skills/new-project" ~/.claude/skills/new-project
```

Then, in Claude Code:

```text
/new-project <your problem statement>
```

It asks a few questions, writes the constitution, the design and the milestone plan, creates the repository beside this one and opens one pull request.
**Merging that pull request is your approval of the plan.** Then start the autopilot, or open the new folder in Claude Code and say "Do the next milestone."

The new project uses the [Superpowers](https://github.com/obra/superpowers) plugin for planning, test-first work and debugging. `.claude/settings.json` enables it, and `/new-project` and the autopilot install it for their folder. If you clone a project yourself, run this once in it, then start Claude there:

```bash
python3 .harness/agent_plugins.py
```

New projects always use the version on this repository's `main`, never unmerged local edits.

## The stack decides the CI stages

`harness.yaml` maps each code folder to a profile. `/new-project` fills it in from your answers.

```yaml
modules:
  api: java
  web: javascript
```

CI then runs **Plan**, **Guards**, one job for each module with that stack's own tools, and finally **Harness gate**, the only check `main` requires. If any job fails or is skipped, the gate fails. A project without code shows one job named "No code yet".

| | python | java | javascript (and TypeScript) | rust |
|---|---|---|---|---|
| Format | | google-java-format | | cargo fmt |
| Lint and bugs | Ruff | SpotBugs | ESLint | Clippy |
| Types | | compiler | tsc, strict | compiler |
| Tests | pytest | Maven, JUnit | Vitest | cargo test |
| Coverage | lines, branches | lines, branches | lines, branches | lines |
| Vulnerable dependencies | yes | yes | yes | yes |

**Docker images** that you deploy are listed there too, and get a job each:

```yaml
images:
  api: services/api
```

That job builds the image, scans it for known vulnerabilities and secrets, refuses one that runs as administrator, and then starts it with your `image-test.sh`. [docs/images.md](docs/images.md) explains it. Images are checked, but not published yet.

**Adding a stack:** write `.harness/profiles/<name>.py` on a `harness/*` branch, add its tools to `install-tools.sh` and its setup step to `gate.yml`, and add a `Real...` test with planted failures. Code in a language without a profile always fails.

## What `./verify` checks

| Check | Fails when |
|---|---|
| Source ownership | Any code file has no profile that tests it, or sits where its tools ignore it |
| Tests | One fails, one is skipped, none ran, or a test in the source did not run. Rust: also in the release build, with overflow checks on |
| Lint | A finding remains, also when the project's own settings or a comment for a whole file hide it |
| Coverage | Any module is under the floor (default 80%), or any code is hidden from the measurement |
| Dependencies | A HIGH or CRITICAL vulnerability has a fix you haven't taken. All others are listed as `WARN` and in the CI summary |
| Locked packages (Python) | `requirements-dev.txt` is missing, lacks an exact version or hash, or does not match `pyproject.toml` |
| Dependency updates | `.github/dependabot.yml` leaves out a module |
| Guards | Secrets, personal data, forbidden files, broken or unpinned GitHub Actions |
| Constitution and design | Code exists while `NEEDS CLARIFICATION` is still there |
| Plan | `plan.md` is malformed, or a milestone is `DONE` with open boxes |

`./verify --only web` checks one module. `./verify --guards` runs only the shared checks. Work is done when plain `./verify` passes.

The result is saved to `.harness/results/verify.json` with the commit it ran on.
On pull requests CI also checks the branch, title, one-milestone scope and that the gate itself was not touched. In addition:

- **Evidence:** `## Verification` must hold the last line of a passing `./verify`, and no failed one. It is a pasted text, so CI's own run is the proof.
- **Code without a test:** refused on `feat/` and `fix/`. On other branches, such as `refactor/`, the description needs a line `Behaviour unchanged because: ...`.
- **Dependabot** may change only dependency files, lock files and, in workflows, the version of an action.

### Python lock file

The gate installs exactly what `requirements-dev.txt` names, checked by hash, and only as wheels. `pytest`, `pytest-cov`, `ruff` and the build tool must be in it, so put them into the `dev` extra. Create it, and renew it after each change to `pyproject.toml`, with [uv](https://docs.astral.sh/uv/):

```bash
uv pip compile --universal --python-version 3.12 --all-extras --generate-hashes -o requirements-dev.txt pyproject.toml
```

Use the lowest Python version you support; without `requires-python`, take 3.12, which CI uses. With hatchling as the build tool, `dev` also needs `editables`.

- The gate owns `.venv` and builds it again when it differs from the lock file, so packages you installed there by hand disappear.
- A package without a ready-made wheel, one from a web address, and another module of the same repository cannot be locked. The gate refuses them.
- The vulnerability scan reads the whole lock file, also packages for other systems.

### Hidden tests and findings

The gate does not trust a project's settings to say what was checked.

- **Tests:** it reads the tests from the source and compares them with the ones that ran. Whatever hid one (a setting, `conftest.py`, `cfg`, a condition, a wrong file name) does not matter.
- **Findings:** settings may add rules, never remove the baseline: Ruff's `E4 E7 E9 F`, the lints rustc and Clippy have on by default, ESLint's recommended rules, and SpotBugs without filters.
- **Results:** a test must pass the first time, so retries fail. Running the tests may not change files in the project, such as stored snapshots.
- **Exceptions:** accept one named rule on one line or item: `# noqa: F401`, `#[allow(clippy::too_many_arguments)]`, `// eslint-disable-next-line no-empty`, `@SuppressFBWarnings("NP_ALWAYS_NULL")` on a method or field. For unused names on purpose, ESLint's ignore patterns may be `^_` or `^[A-Z_]`. In Rust test files, `#![allow(dead_code)]` for a whole file is fine too.

**What the gate cannot catch.** These need a reviewer:

- a test rewritten to assert nothing, or to expect the wrong result
- a test deleted together with its code, or a check that was never written
- tests made by a macro or a loop, when some of them are left out: their names are not in the source
- code that attacks the gate on purpose: tests, build scripts, `conftest.py`, `mvnw`, Maven extensions and tool configs written in JavaScript all run as code, and could print a false result. Unusual spellings that hide code from the gate belong here too; the known ones are refused
- a named exception on one line that is not justified
- a weak reason after `Behaviour unchanged because:`, or a test change that has nothing to do with the code change
- Rust code that only one of the two builds contains, when a build script decides it
- examples in the documentation of a Rust program: Cargo runs them only for libraries

## Autopilot

Works through the plan without you. macOS only, on a Mac that is switched on and logged in.

```bash
brew install colima docker        # once: the agent works in a container
alias autopilot="$PWD/.harness/skills/autopilot/autopilot.py"
autopilot login ../my-project     # once: explains and stores the two logins it needs
autopilot start ../my-project     # also: status, resume, stop, clean, log, metrics
```

The first session builds the container, which takes a few minutes and about 5 GB.

**Isolation.** The agent runs in a container, in a virtual machine called `agent-harness` that shares no folder with your Mac. It has the project, the model and the package registries of the project's stacks. It has no files of yours, no logins, no web and no way to push. It hands over its commits, and the autopilot checks them, pushes them and opens the pull request. If the container does not work, the autopilot stops and tells you why. Only the line `isolation: none` in `harness.yaml` on `main` lets the agent work on your Mac itself, with all your rights.

**Logs.** They are in `~/.local/state/agent-harness/`, and only you can read them. `autopilot.log` holds what the autopilot decided, `agent.log` one short line for each thing the agent did. Known kinds of secrets are taken out, but no filter finds every secret, so look at a log before you share it. Each log takes at most 5 MB in a file, 3 older files and 30 days. Change that with `autopilot log ../my-project --mb 5 --files 3 --days 30`, or add `--transcript` to keep everything the agent says. When a log cannot be written, the autopilot stops and merges nothing.

**Metrics.** `autopilot metrics ../my-project` shows how many milestones it finished with and without you, why sessions stopped, which checks failed, how long it took, and how many tokens it used. Each value says whether it is measured, estimated or unavailable. The cost is always an estimate: what the tokens would cost at the prices of the API, not what your subscription costs. `--json` gives the same for programs. Everything stays in `metrics.jsonl` beside the logs, without texts, names of files or branches, and is dropped after a year while the autopilot runs, except the start of a milestone that is still open. Nothing is sent anywhere. Delete the file to start again.

**Independent acceptance.** A green gate shows that a change passes its author's tests, not that it does what you asked. So before the autopilot merges, a second Claude session reviews the change in a container of its own:

- It judges by the milestone, the constitution and the design on `main`. It gets the change as one commit, without the description, the ticked boxes or anything else the author says about it. Comments in the code it does see.
- It can read and write files but run nothing, so the change cannot interfere with it. It has to write a test, unless only Markdown files changed. The autopilot runs that test in other new containers, with and without the change. The test must pass with the change and, for a milestone, fail without it. If the test fails, nothing is merged, whatever the reviewer thinks.
- The result counts for exactly this commit, this `main` and these criteria. Anything new needs a new review, and the next reviewer is told what the last one found. A rejection stays until the files change. A change with more than 2 million characters is not reviewed and waits for you.
- If the review rejects the change, the author gets the reasons and repairs it. After 4 attempts, or 3 reviews without a usable answer, the autopilot stops and asks you. If you think the review is wrong, merge the pull request yourself, or run `autopilot resume FOLDER` for another review.

**What it costs.** Usually one short session of a smaller model for each pull request: Sonnet with medium effort. The tests themselves run on your computer and use no model. A second turn is needed only when the test ends otherwise than the verdict needs. Changes to nothing but `docs/*.md` (without `docs/plans/`), `README.md` and `CHANGELOG.md` use no model. To use none at all, write your own tests and set `acceptance: tests`. The review runs only with `auto_merge: on` and in the container.

| In `harness.yaml` on `main` | |
|---|---|
| `acceptance: on`, or no such line | as above |
| `acceptance: tests` | no model. Only your own tests decide, see below. A pull request without a test for its milestone, or without a milestone, waits for you |
| `reviewer: haiku`, `sonnet` or `opus` | which model reviews. `sonnet` when the line is missing |
| `acceptance: off` | no review, and the log says so at every merge |
| `reviewer: .harness/review.sh` | your own reviewer instead of Claude. A Bash script that is started for each turn, does what `/work/task/request.md` says, and writes `acceptance.sh` and `verdict.json` beside it. `CLAUDE` in `acceptance.py` is the example. It must not run code of the change itself |

**Your own acceptance tests** are optional: without them, the review above decides alone. Put a Bash script in `docs/acceptance/m01.sh` that ends with 0 when milestone M01 works. It runs in a new container, started in the project's folder, before M01 is merged and for every later pull request. With `acceptance: tests` it must also fail without the change. Only you can change these files, on a `harness/*` branch. Add one before its milestone starts. This is the strongest check, because no model decides anything in it.

**Auto-merge on or off.** Set it in `harness.yaml`. A change takes effect once it is on `main`:

| | Green pull requests | Everything else below |
|---|---|---|
| `auto_merge: on` | the autopilot merges them | same |
| `auto_merge: off`, or no such line | wait for you, with a notification; the next milestone starts after you merge | same |

Every two minutes it does the first of these that applies:

1. Continue work that was interrupted.
2. With `auto_merge: on`, merge a pull request whose gate is green on its newest commit, that is up to date with `main`, and that the independent review accepted. If the gate is red, Claude repairs it.
3. Repair `main` when its gate is red, for example because of a new vulnerability. The gate also runs on `main` every night.
4. Start the next milestone in a new Claude session, but only when the gate has passed on the newest `main`.

**Usage limits.** It commits unfinished work locally, remembers the session, and resumes that same session when the limit resets. The same happens after a crash or a restart. If you turned on paid usage credits, Claude may use them before it reaches a limit.

**When GitHub or the network fails.** It asks again, with growing pauses of up to an hour, and waits as long as GitHub asks it to. After 30 failed rounds in a row, about a day, it stops and tells you; `autopilot resume FOLDER` goes on. It can be killed at any moment: a later round looks at what GitHub has and carries on from there. If Git itself was killed, that can take ten to twenty minutes, because its lock files are not removed before.

**Branches.** After a merge, by it or by you, it deletes the branch on GitHub and in your folder. A branch with commits that were not merged stays, and so does the one you have checked out. To look through all old pull requests again, run `autopilot clean FOLDER`.

**What still waits for you.** You get a notification, and `status` says why:

- every green pull request when `auto_merge` is `off`
- pull requests that change the gate, including `harness.yaml`, `AGENTS.md`, `CLAUDE.md`, `.claude/`, `.codex/`, `.agents/`, `.mcp.json`, `.gitattributes`, the constitution and `docs/acceptance/`, or that change the plan or `docs/design.md`
- with `isolation: none`, every green pull request, unless `acceptance` is `off`
- a pull request that could not be reviewed
- pull requests whose branch was ever aimed at a branch other than `main`
- a leaked secret, or a question only you can answer
- every green pull request when `main` is not protected as `.harness/ruleset.json` asks, also on GitHub's free plan in a private repository, or when its gate run does not name this commit and this `main`
- a task that is not solved after 4 attempts, or a pull request you closed

To hold any other pull request, make it a draft.

The agent never merges. The autopilot does, and decides from a clone that the agent cannot reach. [docs/harness/threat-model.md](docs/harness/threat-model.md) lists what is enforced and what is not, and [docs/harness/hardening.md](docs/harness/hardening.md) is the plan to close the gaps. The plan's "Done when" boxes and the constitution are what every change is judged by, so they carry more weight.

## Releases

Push a tag such as `v1.2.3`. `release.yml` checks it, runs the whole gate again, builds what ships for each module, starts exactly those files on another Linux machine, and creates a **draft** release with checksums and the notes from `CHANGELOG.md`. In a public repository, GitHub also signs where the files come from. You publish it by hand; that is the approval. Started by hand, it is a dry run without the draft.

[docs/releasing.md](docs/releasing.md) explains how to cut a release, what each stack ships and how to roll back.

## Protecting `main`

`/new-project` applies `.harness/ruleset.json`: pull request required, **Harness gate** green, squash only, no force push, no bypass.
GitHub's free plan allows this only on public repositories. Without it, the rules about merging are only instructions and local hooks, and the autopilot does not merge.

`python3 .harness/protection.py OWNER/REPO` tells you what is really active. The autopilot reads the same before every merge.

**In CI, code of the project is shut off from the gate:** it cannot become administrator, use Docker, or write outside its own module. A test that needs one of these fails in CI. Only the `image-test.sh` of a Docker image may use Docker, on a machine of its own. Code can still lie about its own result; the [threat model](docs/harness/threat-model.md) says what helps.

## Changing or updating the gate

Use a `harness/*` branch. Those PRs run their own copy of the gate, so read them line by line.
Treat **any** other PR that touches `.harness/` or `.github/` as suspect, even if it is green: GitHub runs the PR's own `gate.yml`, so nothing in this repository can fully police a change to that file.
From before 3.4.0, a `Dockerfile` has to be listed under `images` in `harness.yaml`, or the gate fails. [docs/images.md](docs/images.md) says what it needs; copy that file as well.
To update an existing project, replace its `.harness/` (without `skills`) and `.github/workflows/gate.yml` with the newer ones, and add `.github/workflows/release.yml` and `docs/releasing.md`. Nothing in them is project-specific. Copy `AGENTS.md`, `.claude/settings.json` and `.github/pull_request_template.md` too, and write `.github/dependabot.yml` with `python3 .harness/gate.py dependabot > .github/dependabot.yml`.

From before 2.5.0, a Python module also needs `requirements-dev.txt`, and a Rust module `overflow-checks = true` under `[profile.release]`. Add these in a normal `chore/` pull request before the gate update. To let the autopilot merge, also add `auto_merge: on` to its `harness.yaml`.

`./verify` needs Git 2.41 or newer. The scanners always run in CI, and are only noted when missing on your machine. To run them locally too: `brew install gitleaks actionlint trivy`, plus `google-java-format` for Java or `cargo-llvm-cov` for Rust.

A new vulnerability can turn a project red overnight. Upgrade the package. If that isn't possible yet, accept it (this is the only way; `.trivyignore`, `trivy.yaml`, `.gitleaksignore` and `gitleaks:allow` comments are refused) for at most 90 days in `.trivyignore.yaml`, on a `harness/*` branch:

```yaml
vulnerabilities:
  - id: CVE-2099-0001
    statement: Why it cannot hurt this project
    expired_at: 2099-01-31
```

```bash
python3 -m unittest discover -s .harness/tests                             # fast
HARNESS_E2E=rust python3 -m unittest discover -s .harness/tests -k Real    # builds a real project; any stack
```
