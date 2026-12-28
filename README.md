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
**Merging that pull request is your approval of the plan.** Then open the new folder in Claude Code and say "Do the next milestone."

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

**Adding a stack:** write `.harness/profiles/<name>.py` on a `harness/*` branch, add its tools to `install-tools.sh` and its setup step to `gate.yml`, and add a `Real...` test with planted failures. Code in a language without a profile always fails.

## What `./verify` checks

| Check | Fails when |
|---|---|
| Source ownership | Any code file has no profile that tests it, or sits where its tools ignore it |
| Tests | One fails, one is skipped, or none ran |
| Coverage | Any module is under the floor (default 80%), or any code is hidden from the measurement |
| Dependencies | A HIGH or CRITICAL vulnerability has a fix you haven't taken |
| Guards | Secrets, personal data, forbidden files, broken or unpinned GitHub Actions |
| Constitution and design | Code exists while `NEEDS CLARIFICATION` is still there |
| Plan | `plan.md` is malformed, or a milestone is `DONE` with open boxes |

`./verify --only web` checks one module. `./verify --guards` runs only the shared checks. Work is done when plain `./verify` passes.

The result is saved to `.harness/results/verify.json` with the commit it ran on.
On pull requests CI also checks the branch, title, evidence, one-milestone scope and that the gate itself was not touched.

## Protecting `main`

`/new-project` applies `.harness/ruleset.json`: pull request required, **Harness gate** green, squash only, no force push, no bypass.
GitHub's free plan allows this only on public repositories. Without it, the rules about merging are only instructions and local hooks.

## Changing or updating the gate

Use a `harness/*` branch. Those PRs run their own copy of the gate, so read them line by line.
Treat **any** other PR that touches `.harness/` or `.github/` as suspect, even if it is green: GitHub runs the PR's own `gate.yml`, so nothing in this repository can fully police a change to that file.
To update an existing project, replace its `.harness/` and `.github/workflows/gate.yml` with the newer ones. Nothing in them is project-specific.

The scanners always run in CI, and are only noted when missing on your machine. To run them locally too: `brew install gitleaks actionlint trivy`, plus `google-java-format` for Java or `cargo-llvm-cov` for Rust.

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
