# Threat model

What the harness protects, against whom, and what it does not protect. Written against version 2.7.0 (`377e96a`), with the one fix of 2.7.1.
A row under "Enforced" or "Gaps" names the test that shows it. `Documents` in `test_security_baseline.py` fails when such a test does not exist.

## What is worth protecting
| | Asset | Where it is today |
|---|---|---|
| A1 | The owner's computer: files, SSH and cloud keys, other repositories | the account that also runs the agent |
| A2 | The owner's GitHub login, which can merge, release and change settings | the keychain, through `gh` |
| A3 | `main`: what is merged, and by whose decision | GitHub |
| A4 | The decision itself: the gate, `harness.yaml`, the plan, the constitution, the autopilot's `state.json` and `control` clone | repository and `~/.local/state/agent-harness/` |
| A5 | What is released | GitHub Actions and the draft release |
| A6 | The login for the model | the keychain, through `claude` |
| A7 | What logs and reports reveal | `~/.local/state/agent-harness/<project>/` |

## Who is not trusted
1. **The agent.** Usually helpful, sometimes wrong, and it can be talked into things by text it reads.
2. **Everything the agent runs:** project code, tests, build scripts, `conftest.py`, `mvnw`, npm scripts, plugins.
3. **Dependencies,** at install, build and test time.
4. **Text from outside:** web pages, issues, pull requests by others, tool output.
5. **The network and GitHub's answers:** late, missing, cut off, repeated or out of date. Not hostile.

Trusted: the owner, the owner's account and operating system, GitHub, Anthropic, and the pinned actions and scanners.
**Not covered:** an attacker who already runs code as the owner outside the harness, and a compromised GitHub or Anthropic.

## Boundaries today
```mermaid
flowchart LR
  subgraph mac["The owner's account: ONE boundary, everything inside can reach everything"]
    pilot["autopilot (decides, merges)"] --> state[("state.json, control clone, logs")]
    pilot --> agent["claude and all it starts"]
    keys[("keychain, SSH, cloud keys, environment")]
    agent -.->|"nothing stops this"| keys
    agent -.->|"nothing stops this"| state
  end
  pilot --> github["GitHub: ruleset, Actions"]
  agent --> github
```

`hook.py` reads the text of commands. It stops slips, and is **best effort**: a script that does the same passes it. No row below relies on it.

## Enforced
| | Guarantee | Shown by |
|---|---|---|
| E1 | The autopilot merges only when the newest gate run for exactly this commit and pull request passed | `test_autopilot.AutopilotTest.test_never_merges_what_is_not_green`, `test_autopilot.AutopilotTest.test_an_older_green_run_does_not_count`, `test_autopilot.AutopilotTest.test_a_green_run_of_another_branch_does_not_count` |
| E2 | It does not merge changes to the gate or the approved plan | `test_autopilot.AutopilotTest.test_gate_and_plan_changes_wait_for_the_owner` |
| E3 | It does not merge drafts, other people's work, or a branch that was ever aimed elsewhere | `test_autopilot.AutopilotTest.test_drafts_and_other_people_are_left_alone`, `test_autopilot.AutopilotTest.test_a_branch_that_was_aimed_elsewhere_waits_for_the_owner` |
| E4 | It applies the pull request rules again right before a merge | `test_autopilot.AutopilotTest.test_the_pull_request_rules_are_checked_again_before_merging` |
| E5 | A branch behind `main` is updated and judged again first | `test_autopilot.AutopilotTest.test_an_outdated_branch_is_updated_before_it_merges` |
| E6 | Hooks, moved branches and replaced objects in the agent's clone neither run nor change what the autopilot decides. Other settings there do run: see G20 | `test_autopilot.AutopilotTest.test_the_agents_clone_cannot_influence_a_merge` |
| E7 | With an unchanged `gate.yml`, an ordinary pull request is judged by the gate on `main` | `test_gate.Workflow.test_pull_requests_cannot_bring_their_own_judge` |
| E8 | The gate refuses changes to gate files outside `harness/*` branches | `test_gate.PullRequests.test_gate_is_locked`, `test_gate.Protected.test_agent_settings_and_gate_files` |
| E9 | A job that failed, was cancelled, skipped or is missing makes the verdict red | `test_gate.FinalVerdict.test_jobs` |
| E10 | A milestone pull request cannot reword its milestone | `test_gate.PullRequests.test_milestone_rules` |
| E11 | A session that hits a limit or crashes continues with its work and its session | `test_autopilot.AutopilotTest.test_a_usage_limit_keeps_the_work_and_resumes_the_same_session`, `test_autopilot.AutopilotTest.test_a_killed_autopilot_continues_the_same_session` |
| E12 | Cleaning up keeps commits that were not merged | `test_autopilot.AutopilotTest.test_unmerged_commits_and_checked_out_branches_survive_cleaning` |
| E13 | Only the job that creates the draft may write to GitHub, and it runs nothing of the project | `test_release.ReleaseWorkflow.test_only_the_draft_job_may_write_and_it_runs_nothing_of_the_project` |
| E14 | A release contains exactly the files that passed the smoke test | `test_release.Files.test_ships_only_what_was_tested`, `test_release.Files.test_checksums` |
| E15 | The smoke test gets no GitHub token | `test_release.Files.test_the_smoke_test_sees_no_github_token` |
| E16 | `.gitattributes`, a file that looks binary, or a merge cannot hide a secret from the scan (since 2.7.1). The scanner still finds only the kinds of secrets it knows | `test_gate.Guards.test_git_attributes_cannot_hide_a_secret`, `test_gate.Guards.test_a_binary_file_or_a_merge_cannot_hide_a_secret`, `test_gate.Protected.test_agent_settings_and_gate_files` |

E7 and E13 are checked by reading the workflow file, not by running it.

E1 to E6 are decisions of the autopilot. They hold against mistakes. Until G1 to G4 are closed they do not hold against an agent that attacks, because it runs in the same account.

## Gaps
Each test passes **while the gap exists**. The milestone that closes it turns the test around.

| | Gap | Closed by | Shown by |
|---|---|---|---|
| G1 | The agent reads any file of the owner, such as an SSH key | M02 | `test_security_baseline.KnownGaps.test_agent_reads_files_of_the_host` |
| G2 | The agent gets every environment variable | M02 | `test_security_baseline.KnownGaps.test_agent_inherits_every_environment_variable` |
| G3 | The agent can change the clone, and in the same way the state and the program, that decide about merging | M02 | `test_security_baseline.KnownGaps.test_agent_can_rewrite_the_clone_that_decides_about_merging` |
| G4 | The agent can merge with the owner's login. On GitHub the ruleset, where it exists, still asks for a green gate | M02 | `test_security_baseline.KnownGaps.test_agent_can_merge_with_the_owners_login` |
| G5 | What the agent started outlives its session, and can hold up the autopilot | M02 | `test_security_baseline.KnownGaps.test_a_program_the_agent_left_behind_keeps_running` |
| G6 | Secrets in the agent's output reach `agent.log` and `autopilot.log` as they are, and other accounts may read both | M03 | `test_security_baseline.KnownGaps.test_secrets_reach_the_logs_which_everyone_may_read` |
| G7 | `agent.log` grows without limit | M03 | `test_security_baseline.KnownGaps.test_the_agent_log_grows_without_limit` |
| G8 | Nobody but the author checks whether a change does what the milestone asks | M04 | `test_security_baseline.KnownGaps.test_a_green_gate_is_the_only_judge` |
| G9 | The author may change `docs/design.md`, which its work is judged by, and the autopilot merges that | M04 | `test_security_baseline.KnownGaps.test_the_author_may_change_the_design_it_is_judged_by` |
| G10 | The `VERIFIED` line in a pull request names a commit that nobody compares. CI's own run is what counts | M05 | `test_security_baseline.KnownGaps.test_evidence_in_a_pull_request_is_bound_to_nothing` |
| G11 | A pull request that replaces `gate.yml` runs its own version. A job with the right name satisfies GitHub's merge button. The autopilot does not merge it (E2), but by then it has run: see G21 | M05, partly: GitHub's remedy needs an organization (decision 8) | `test_security_baseline.KnownGaps.test_the_required_check_is_only_a_name` |
| G12 | `/new-project` believes a ruleset by its name, even when it is switched off | M05 | `test_security_baseline.KnownGaps.test_protection_is_believed_by_its_name` |
| G13 | The autopilot merges without checking that `main` is protected | M05 | `test_security_baseline.KnownGaps.test_the_autopilot_merges_without_looking_at_the_protection` |
| G14 | Code of the project runs on the same CI machine, as the same user, as the gate that judges it, and could print a false result | M05 | **no test**: read in `gate.yml`, job `stack` |
| G15 | A release has checksums, but nothing that proves which workflow built it | M05 | **no test**: read in `release.yml` |
| G16 | Only the newest 100 open pull requests are seen, so finished work can be started again | M06 | `test_security_baseline.KnownGaps.test_the_101st_open_pull_request_is_invisible` |
| G17 | Also cut off: 50 gate runs for a commit, 200 merged pull requests, 30 pull requests for a branch | M06 | **no test**: read in `autopilot.py` |
| G18 | Calls to `git` and `gh` have no time limit, and failures are repeated every two minutes without slowing down | M06 | **no test**: read in `autopilot.py`, `run` and `tick` |
| G19 | How often it succeeds, what it costs and why it stops is not recorded | M07 | **no test**: there is nothing to run |
| G20 | Settings in the agent's clone, such as a Git filter, run programs on the host, because the autopilot uses Git there. `status` even tells the owner to start Claude in that folder | M02 | `test_security_baseline.KnownGaps.test_settings_in_the_agents_clone_run_programs_on_the_host` |
| G21 | A workflow file on any pushed branch runs at once, with the permissions it asks for itself. So whoever can push a branch can write to GitHub: release, tag, or bring a false "Harness gate" and merge | M02 | `test_security_baseline.KnownGaps.test_a_pushed_workflow_gets_a_login_that_may_write` |
| G22 | Work continues on a `main` that no gate run has judged | M06 | `test_security_baseline.KnownGaps.test_a_main_that_was_never_judged_is_built_upon` |
| G23 | The autopilot uses the owner's full GitHub login, for every repository and every right | M02 | **no test**: read in `autopilot.py`, every call to `gh` |
| G24 | The Superpowers plugin is installed in the version the marketplace names that day | M02 | **no test**: read in `agent_plugins.py` |

## The six findings of the assignment
Checked against `main` on 2026-12-30.

| Finding | Result | Gaps |
|---|---|---|
| Isolation and credentials | Confirmed, and wider than reported: workflows (G21) and Git settings (G20) are ways out as well | G1 to G5, G20, G21, G23, G24 |
| Independent acceptance | Confirmed | G8, G9 |
| Logging | Confirmed, also for `autopilot.log` | G6, G7 |
| CI evidence | Confirmed in part. Ordinary pull requests are judged by `main`'s gate, a verdict counts only for its commit, and releases ship what was tested (E1, E7, E14) | G10 to G15 |
| Pagination and recovery | Confirmed in part. Interrupted sessions and cleaning up are sound (E11, E12) | G16 to G18, G22 |
| Metrics | Confirmed: there are none | G19 |

## Decisions for the design
**1. The agent works in a container (M02).**

| Option | Verdict |
|---|---|
| Claude Code's built-in Bash sandbox | Not enough: it limits commands only. File tools, MCP servers and hooks run outside it, and Anthropic says it is not sufficient for fully unattended runs [1] |
| Anthropic's sandbox runtime | Wraps the whole process without Docker, but is a beta preview, and reading is allowed everywhere unless denied [1][2]. A list of what to deny is the wrong way round for "may read nothing else" |
| **Container** (Colima or Docker Desktop on macOS, Docker on Linux) | **Chosen.** Sees only what is mounted. On macOS it runs in a virtual machine. By default Colima gives that machine write access to the whole home folder, so the harness uses a profile of its own that shares only the session's folders, and refuses any other. The same image runs in Linux CI |
| One virtual machine per session | Strongest. Slower and heavier; possible later behind the same interface |

Mounted: the project's own clone, and the session's Claude folder so that it can be resumed. Nothing else, and never the Docker socket. Not root, no capabilities, no new privileges, limits on memory and processes, removed after each session.

**2. The agent gets no GitHub login at all (M02).** A token that may push a branch needs "Contents: write", and the same permission merges a pull request [3]. So no token can push but not merge. Instead, the agent commits in its clone and writes the title and text of the pull request to a file. The autopilot does the rest, by these rules:
- It never runs Git or Claude in the agent's clone. The container itself packs the commits into a bundle.
- It treats every file from the container as hostile: a regular file, no links followed, limited in size.
- It checks **before** it pushes. Commits that touch a protected path never reach GitHub, because a workflow there would run at once with rights of its own (G21).
- It uses a token of its own for this one repository, not the owner's login, and passes on the logs of failed runs. **Left over:** the right to merge also allows creating releases and tags [3]. That stays with the autopilot, never in the container.

**3. Network (M02).** Only through a proxy, and only to listed names: the model, and the package registries of the project's stacks. Plugins and tools are built into the image in fixed versions, so `github.com` is not on the list. **Left over:** what the agent can read, it can send to a listed name. That is why it must not be able to read secrets.

**4. Login for the model (M02).** M02 first tries to let the proxy add the login, so that the container never holds it. If Claude Code does not allow that, the container gets a token from `claude setup-token`. It is valid for one year [4], the agent can read it, and the owner must know how to revoke it. That would be **left over**, and named as such.

**5. Project code can lie about its own tests (G14).** On GitHub's machines it may become administrator, so nothing on the same machine is safe from it. M05 has to judge on a machine where that code never ran, or say openly that this is left.

**6. No silent way back.** Without a working container the autopilot stops and says why. The old way needs `isolation: none` in `harness.yaml` on `main`, which only the owner can merge.

**7. Two kinds of acceptance (M04).** Tests that somebody other than the author wrote are **deterministic** and can prove a failure. A review by a separate model session is **probabilistic**: it can block a merge, but its approval is never the only reason for one.

**8. A required workflow that lives outside the repository** would close G11 on GitHub itself. GitHub offers it only at organization or enterprise level [5], so a personal account cannot use it. There, the autopilot is the one that checks.

## Sources
Read on 2026-12-30.
1. https://code.claude.com/docs/en/sandbox-environments
2. https://github.com/anthropic-experimental/sandbox-runtime
3. https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens
4. https://code.claude.com/docs/en/authentication
5. https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets

**Not verified:** G21 on the real GitHub (the test uses a stand-in, the rest follows from GitHub's documentation), the live ruleset of any repository (reading it is blocked for the agent by `hook.py`), and that a session in a container can be resumed. M02 starts with the second.
