# agent-harness

A project template where an AI agent does the work and a gate decides whether it is done.

## Start a project

```bash
gh repo create my-project --template utkarshmankad/agent-harness --private --clone
cd my-project
git switch -c harness/setup
```

1. `harness.yaml`: set the project name and list your code folders under `modules`.
2. `docs/constitution.md`: replace every `NEEDS CLARIFICATION`.
3. `plan.md`: add your milestones.
4. Run `./verify`, push, open a PR titled `harness: set up my-project` with the result under `## Verification`, and merge it. That merge is your approval of the plan.
5. In Claude Code, with Superpowers installed: "Do the next milestone."

List every folder you plan to use, even before it exists. Agents can't edit `harness.yaml` during a milestone.

## What `./verify` checks

| Check | Fails when |
|---|---|
| Source ownership | Any code file has no profile that tests it |
| Tests | One fails, one is skipped, or none ran |
| Coverage | Any module is under the floor for lines or branches (default 80%) |
| Lint | Ruff finds a problem (Python only for now) |
| Guards | Secrets, personal data, forbidden files, unpinned GitHub Actions |
| Constitution | Code exists while `NEEDS CLARIFICATION` is still there |
| Plan | `plan.md` is malformed, or a milestone is `DONE` with open boxes |

The result is saved to `.harness/results/verify.json` with the commit it ran on.
On pull requests CI also checks the branch, title, evidence, one-milestone scope and that the gate itself was not touched.

## One-time GitHub settings

On `main`, require a pull request and the status check **Harness gate**, and block force pushes.
Without this, the rules about merging are only instructions and local hooks.

## Changing or updating the gate

Use a `harness/*` branch. Those PRs run their own copy of the gate, so read them line by line.
To update an existing project, replace its `.harness/` folder with the newer one. Nothing in it is project-specific.

```bash
python3 -m unittest discover -s .harness/tests                             # fast
HARNESS_E2E=python,java python3 -m unittest discover -s .harness/tests     # builds real projects
```
