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

## What `./verify` checks

| Check | Fails when |
|---|---|
| Source ownership | Any code file has no profile that tests it |
| Tests | One fails, one is skipped, or none ran |
| Coverage | Any module is under the floor for lines or branches (default 80%) |
| Lint | Ruff finds a problem (Python only for now) |
| Dependencies | A HIGH or CRITICAL vulnerability has a fix you haven't taken |
| Guards | Secrets, personal data, forbidden files, broken or unpinned GitHub Actions |
| Constitution and design | Code exists while `NEEDS CLARIFICATION` is still there |
| Plan | `plan.md` is malformed, or a milestone is `DONE` with open boxes |

The result is saved to `.harness/results/verify.json` with the commit it ran on.
On pull requests CI also checks the branch, title, evidence, one-milestone scope and that the gate itself was not touched.

## Protecting `main`

`/new-project` applies `.harness/ruleset.json`: pull request required, **Harness gate** green, squash only, no force push, no bypass.
GitHub's free plan allows this only on public repositories. Without it, the rules about merging are only instructions and local hooks.

## Changing or updating the gate

Use a `harness/*` branch. Those PRs run their own copy of the gate, so read them line by line.
To update an existing project, replace its `.harness/` and `.github/workflows/gate.yml` with the newer ones. Nothing in them is project-specific.

The scanners (gitleaks, actionlint, trivy) always run in CI. To run them locally too: `brew install gitleaks actionlint trivy`.

A new vulnerability can turn a project red overnight. Upgrade the package. If that isn't possible yet, accept it for at most 90 days in `.trivyignore.yaml`, on a `harness/*` branch:

```yaml
vulnerabilities:
  - id: CVE-2099-0001
    statement: Why it cannot hurt this project
    expired_at: 2099-01-31
```

```bash
python3 -m unittest discover -s .harness/tests                             # fast
HARNESS_E2E=python,java python3 -m unittest discover -s .harness/tests     # builds real projects
```
