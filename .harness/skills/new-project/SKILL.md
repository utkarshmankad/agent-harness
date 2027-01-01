---
name: new-project
description: Turn a problem statement into a new project repository with the agent harness, a constitution and a milestone plan, ready for the owner to review.
argument-hint: "<problem statement>"
disable-model-invocation: true
allowed-tools: Bash(python3 "${CLAUDE_SKILL_DIR}/new_project.py" *)
---

# New project

The owner's problem statement:

$ARGUMENTS

Turn it into a project they can approve by merging one pull request. You write the plan, not the product: **no product code in this session.** Do not use the Superpowers brainstorming or writing-plans skills here; this skill replaces them for project setup.

The tool is `python3 "${CLAUDE_SKILL_DIR}/new_project.py"`, called TOOL below.

## 1. Ask, once
If the statement is empty, ask for it and stop. Otherwise send one message with at most 5 questions, and only questions whose answer would change the plan. Give your suggested answer with each. Always include:
- **Name and stack:** suggest a repository name (lowercase, hyphens) and a stack, with one reason tied to the problem. Different folders may use different stacks. Offer only stacks the gate can test: what `TOOL stacks` prints. If the owner needs another, stop and say that a profile must be added to agent-harness first. Never write one here.
- **Private or public?** Suggest private. On a free GitHub plan the rules on `main` are enforced only for public repositories.

Wait for the answers. Do not ask a second round; write any remaining guess into the constitution under `## Assumptions`.

## 2. Create the folder
Run `TOOL scaffold <name>`. It prints the new folder, already on the branch `harness/setup`. If it also prints a `NOTE` about a plugin, continue, and repeat the note when you hand over. Work only inside that folder.

## 3. Write five files
- **`docs/constitution.md`**, one page. Replace every `NEEDS CLARIFICATION`. "Must always be true" holds 3 to 7 rules a test could prove false. Add a `## Assumptions` list with everything you guessed, the riskiest first.
- **`docs/design.md`**: how it will be built, sized to the problem: about one page for a small tool, three at most. Keep the headings.
  - "Shape" is one Mermaid diagram of the real parts, not a generic one.
  - "Parts" names real folders or files and gives each a boundary. "Data" has exact field names and types.
  - "Decisions" are the 3 to 7 choices that would be expensive to change later, each with a real alternative you rejected and why.
  - "Risks" name the milestone or rule that catches each one. If nothing catches it, fix the plan.
- **`harness.yaml`**: list every code folder the plan will use under `modules`, each with its stack. This decides which jobs CI runs. If the product will be deployed as a Docker image, list it under `images` too; `docs/images.md` says what its folder needs, and the plan needs a milestone that adds it. Agents cannot change this file during a milestone. Leave `tier`, `coverage` and `merge` alone unless the owner chose otherwise.
- **`plan.md`**: add the milestones under `## Milestones`, in the format shown in that file.
  - Usually 4 to 10. Each fits one session and ends in something that runs.
  - M01 is the thinnest working slice: build files, one real behaviour, one real test. Never "set up the project" alone.
  - Put the riskiest unknown as early as possible.
  - Every "Done when" box is a result someone can check, with an exact value or command. "Works well" is not a result.
  - A second session, which did not write the code, judges each box with a test of its own. So write what can be seen from the outside, not how it is built.
  - Every constitution rule is proven by at least one milestone; name the rule there.
- **`README.md`**: what this is, for whom, and how to run `./verify`. Do not describe features that do not exist yet.

## 4. Check
Read all of it once as a sceptical reviewer: what would the owner regret approving? Do the plan and the design agree on names and order? Fix it. Then run `TOOL check <folder>` and fix what it reports. It also writes `.github/dependabot.yml` from `harness.yaml`. Never edit the gate to get a pass.

## 5. Publish for review
Run `TOOL publish <folder> --private` (or `--public`, only if the owner chose it). It creates the GitHub repository, protects `main` where the plan allows, and opens the setup pull request. The tool builds the pull request description from your files, so if it reads badly (`TOOL describe <folder>` shows it), improve the files.

When the owner asks for a change before merging, edit the files and run the same `publish` command again. It updates the pull request.

If it fails halfway, fix the cause and run the same command again; it continues where it stopped.

## 6. Hand over, then stop
Reply with:
- the pull request link
- the milestones, one line each
- your assumptions, and the one you are least sure of
- whether `main` is protected, exactly as the tool reported it
- whether `auto_merge` in `harness.yaml` is `on` or `off`, and what that means
- the command that starts the autopilot, for the owner to run after merging: `python3 "${CLAUDE_SKILL_DIR}/../autopilot/autopilot.py" start <folder>`. Never run it yourself.

Finish with: "Merging this pull request approves the plan." Never merge it yourself, and do not start M01.
