# Threat model

What the harness protects, against whom, and what it does not protect. Written for version 2.7.0 (`377e96a`) and kept up to date since. Now: 3.0.0.
A row under "Enforced" or "Gaps" names the test that shows it. `Documents` in `test_security_baseline.py` fails when such a test does not exist.

## What is worth protecting
| | Asset | Where it is today |
|---|---|---|
| A1 | The owner's computer: files, SSH and cloud keys, other repositories | the account that runs the autopilot. The agent runs in a container |
| A2 | The owner's GitHub login, which can merge, release and change settings, and the autopilot's token for one repository | the keychain, through `gh`; the token in `~/.local/state/agent-harness/<project>/github-token` |
| A3 | `main`: what is merged, and by whose decision | GitHub |
| A4 | The decision itself: the gate, `harness.yaml`, the plan, the constitution, the autopilot's `state.json` and `control` clone | repository and `~/.local/state/agent-harness/` |
| A5 | What is released | GitHub Actions and the draft release |
| A6 | The login for the model | `~/.local/state/agent-harness/claude-token`, and in the memory of the proxy while a session runs |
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
  subgraph mac["The owner's account"]
    pilot["autopilot: checks, pushes, merges"] --> state[("state.json, control clone, logs, logins")]
    keys[("keychain, SSH, cloud keys, environment")]
  end
  subgraph vm["Virtual machine that shares no folder (macOS), or Docker (Linux)"]
    subgraph box["Container without network, login or rights"]
      agent["claude and all it starts"]
    end
    proxy["proxy: adds the model login"]
  end
  pilot -->|"branches, failed logs"| box
  box -->|"commits and text, checked first"| pilot
  agent --> proxy --> model["Anthropic: model requests only"]
  proxy --> registries["package registries of the stacks"]
  pilot --> github["GitHub: ruleset, Actions"]
```
With `isolation: none` on `main`, the agent runs in the owner's account instead, and E17 to E26 do not hold. `test_security_baseline.WithoutIsolation` shows what that means.

`hook.py` reads the text of commands. It stops slips, and is **best effort**: a script that does the same passes it. No row below relies on it.

## Enforced
| | Guarantee | Shown by |
|---|---|---|
| E1 | The autopilot merges only when the newest gate run for exactly this commit and pull request passed | `test_autopilot.AutopilotTest.test_never_merges_what_is_not_green`, `test_autopilot.AutopilotTest.test_an_older_green_run_does_not_count`, `test_autopilot.AutopilotTest.test_a_green_run_of_another_branch_does_not_count` |
| E2 | It does not merge changes to the gate or the approved plan | `test_autopilot.AutopilotTest.test_gate_and_plan_changes_wait_for_the_owner` |
| E3 | It does not merge drafts, other people's work, or a branch that was ever aimed elsewhere | `test_autopilot.AutopilotTest.test_drafts_and_other_people_are_left_alone`, `test_autopilot.AutopilotTest.test_a_branch_that_was_aimed_elsewhere_waits_for_the_owner` |
| E4 | It applies the pull request rules again right before a merge | `test_autopilot.AutopilotTest.test_the_pull_request_rules_are_checked_again_before_merging` |
| E5 | A branch behind `main` is updated and judged again first | `test_autopilot.AutopilotTest.test_an_outdated_branch_is_updated_before_it_merges` |
| E6 | Hooks, moved branches and replaced objects in the agent's clone neither run nor change what the autopilot decides. This is about `isolation: none`; otherwise see E22 | `test_autopilot.AutopilotTest.test_the_agents_clone_cannot_influence_a_merge` |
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
| E17 | The agent cannot reach files, variables or programs of the host, nor the Docker socket (was G1, G2, G3) | `test_isolation.RealContainer.test_nothing_of_this_computer_can_be_reached` |
| E18 | It can open TLS connections to the listed registries and send requests to the model. No other name, address or port, not even of the virtual machine. The proxy also refuses a TLS greeting for another site behind a registry's address; what is left of that is described below | `test_isolation.RealContainer.test_the_network_ends_at_the_proxy`, `test_isolation.Proxy.test_only_listed_names_get_a_tunnel`, `test_isolation.Proxy.test_the_tunnel_leads_only_to_the_name_it_was_opened_for`, `test_isolation.Proxy.test_an_encrypted_or_doubled_name_is_refused`, `test_isolation.Proxy.test_a_listed_name_cannot_lead_into_a_private_network` |
| E19 | Through the model's service it cannot open addresses either, and the login is good for model requests of this session only | `test_isolation.Proxy.test_the_model_cannot_be_used_as_a_way_out`, `test_isolation.Proxy.test_the_login_is_good_for_nothing_but_the_model`, `test_isolation.Proxy.test_only_this_session_may_use_the_login` |
| E20 | It has no login: none for GitHub, and the one for the model stays in the proxy (was G4) | `test_isolation.RealContainer.test_nothing_of_this_computer_can_be_reached`, `test_isolation.RealContainer.test_the_proxys_login_is_out_of_reach` |
| E21 | A commit with a new version of a gate file never reaches GitHub, also when a later commit or a merge takes it back (was G21). A merge can bring back a version that was on `main` before, but only if a later one undoes that | `test_isolation.WithContainer.test_a_workflow_never_reaches_github`, `test_isolation.WithContainer.test_nor_does_one_that_a_later_commit_takes_back`, `test_isolation.WithContainer.test_nor_one_that_is_written_while_merging`, `test_isolation.WithContainer.test_nor_one_that_was_added_in_a_merge_and_removed_later` |
| E22 | Hooks, filters, links, oversized or invented answers from the container have no effect on the host (was G20) | `test_isolation.RealContainer.test_links_filters_and_hooks_end_in_the_container`, `test_isolation.RealContainer.test_an_oversized_answer_is_refused`, `test_isolation.WithContainer.test_hostile_answers_of_the_container`, `test_isolation.FailsClosed.test_a_container_that_never_answers_is_given_up` |
| E26 | The agent cannot change a branch or pull request that is not its own, nor a draft. Its own are: branches it created, a branch it was told to repair, and `feat/mNN-` of its milestone | `test_isolation.WithContainer.test_the_agent_cannot_take_over_a_branch_that_is_not_its_own`, `test_isolation.WithContainer.test_a_colleagues_pull_request_for_the_same_milestone_is_left_alone`, `test_isolation.WithContainer.test_its_own_draft_is_left_alone` |
| E23 | Nothing the agent started runs on after its session, also when the autopilot was killed (was G5) | `test_isolation.RealContainer.test_nothing_is_left_after_a_session`, `test_isolation.RealContainer.test_what_a_killed_autopilot_left_is_ended_before_the_next_session` |
| E24 | Without a sound container nothing runs. Only `isolation: none` on `main` changes that, and each such session says so in the log | `test_isolation.WithContainer.test_without_a_container_nothing_runs`, `test_isolation.WithContainer.test_only_main_can_switch_the_container_off`, `test_isolation.FailsClosed.test_a_shared_folder_is_refused`, `test_isolation.FailsClosed.test_what_cannot_be_checked_is_refused` |
| E25 | The autopilot refuses the owner's full GitHub login, and logins that others may read (was G23). Claude, its plugin and the tools have fixed versions (was G24) | `test_isolation.WithContainer.test_logins_must_be_there_private_and_of_the_right_kind`, `test_isolation.RealContainer.test_the_image_brings_the_fixed_versions` |
| E27 | The kinds of secrets listed in `test_journal.SECRETS`, the values of the autopilot's own logins, and variables of the host whose name says they are secret, do not reach the autopilot's logs, state, output or notifications. Also not when they are split over lines, nested in JSON, or encoded in Base64 or for an address (was G6) | `test_journal.Redaction.test_no_kind_of_secret_is_left`, `test_journal.WholeAutopilot.test_no_secret_in_any_file_output_or_notification`, `test_journal.WholeAutopilot.test_nor_any_of_the_second_quarter`, `test_journal.WholeAutopilot.test_nor_any_of_the_third_quarter`, `test_journal.WholeAutopilot.test_nor_any_of_the_fourth_quarter`, `test_journal.Redaction.test_variables_of_this_computer_are_known_whatever_they_look_like`, `test_journal.WholeAutopilot.test_messages_are_cleaned_before_they_are_cut`, `test_journal.WholeAutopilot.test_nor_when_git_or_the_autopilot_itself_fails`, `test_journal.WholeAutopilot.test_a_secret_is_not_cut_in_two_before_it_is_found`, `test_journal.WholeAutopilot.test_an_error_that_is_split_over_lines` |
| E28 | `agent.log` holds what happened, not what was said, unless the owner asks for the transcript | `test_journal.Events.test_an_event_is_described_without_its_content`, `test_journal.WholeAutopilot.test_the_log_is_not_the_transcript`, `test_journal.WholeAutopilot.test_a_transcript_only_when_asked_and_still_redacted` |
| E29 | Only the owner can read the autopilot's folder and logs, and their size, number and age are limited (was G7) | `test_journal.Files.test_only_the_owner_can_read_them`, `test_journal.WholeAutopilot.test_files_are_private`, `test_journal.Files.test_size_and_number_are_limited`, `test_journal.Files.test_nothing_is_older_than_the_limit` |
| E31 | A secret in the description of a pull request, or in the name of a branch, is not published. The agent is told, and describes it in other words or takes another name. The text is never changed behind its back | `test_isolation.WithContainer.test_a_secret_in_a_description_does_not_reach_github`, `test_isolation.WithContainer.test_a_description_that_only_mentions_secrets_is_published_as_it_is`, `test_journal.WholeAutopilot.test_a_secret_as_the_name_of_a_branch_is_refused` |
| E30 | When the log cannot be written, the autopilot stops, tells the owner, and merges nothing. The agent and what it started are ended, also when they ignore the request; with `isolation: none`, a program that moved to a session of its own can escape this. When nothing at all can be stored, such as on a full disk, it says so about once an hour | `test_journal.WholeAutopilot.test_nor_does_a_program_it_left_in_the_background`, `test_journal.WholeAutopilot.test_also_when_git_fails_first`, `test_journal.WholeAutopilot.test_nor_when_it_ignores_the_request_to_end`, `test_journal.WholeAutopilot.test_the_owner_hears_of_a_full_disk`, `test_journal.WholeAutopilot.test_without_a_log_nothing_is_merged_or_started`, `test_journal.WholeAutopilot.test_a_log_that_breaks_during_a_run_stops_it`, `test_journal.WholeAutopilot.test_a_merge_is_written_down_before_it_happens` |
| E32 | A change with a green gate that behaves wrongly is not merged when a test that its author did not write fails: the reviewer's, or the owner's in `docs/acceptance/`. The autopilot runs it in a container of its own, and the opinion of the reviewer cannot overrule it (was G8) | `test_acceptance.Acceptance.test_a_wrong_change_with_a_green_gate_is_rejected_by_the_test`, `test_acceptance.Acceptance.test_the_tests_of_the_owner_decide_first`, `test_acceptance.Acceptance.test_a_change_that_stays_wrong_ends_with_the_owner` |
| E33 | Milestone, constitution, design and the owner's tests are read from `main`. A pull request that changes any of them waits for the owner; of the milestone, only its status and ticks may change (was G9) | `test_acceptance.Rules.test_what_the_work_is_judged_by_waits_for_the_owner`, `test_acceptance.Acceptance.test_criteria_come_from_main_and_the_author_is_not_heard` |
| E34 | The reviewer is a new session in a new container, without a tool that runs code, so that the change cannot write its verdict. Its verdict counts only together with a test that ended the way it needs; otherwise it sees the result and decides again. That test is out of reach of the change's files. It gets no pull request text, commit message or ticked box of the author. Comments and other files in the change it does see | `test_acceptance.Acceptance.test_criteria_come_from_main_and_the_author_is_not_heard`, `test_isolation.RealContainer.test_the_real_claude_reviews_without_running_anything`, `test_acceptance.Acceptance.test_the_verdict_comes_after_the_result_and_for_the_same_test`, `test_acceptance.Acceptance.test_the_change_cannot_rewrite_the_test_that_judges_it` |
| E35 | A result counts only for its exact commit, `main` and criteria. A rejection also counts for every later commit with the same files, and the next reviewer is told of it | `test_acceptance.Acceptance.test_everything_it_was_judged_by_is_part_of_the_result`, `test_acceptance.Acceptance.test_a_rejection_stays_until_the_files_change`, `test_acceptance.Acceptance.test_the_next_reviewer_is_told_what_the_last_one_found`, `test_acceptance.Acceptance.test_a_new_commit_needs_a_new_review`, `test_acceptance.Acceptance.test_a_new_base_needs_a_new_review`, `test_acceptance.Acceptance.test_an_edited_criterion_needs_a_new_review` |
| E36 | A review that failed, is missing, incomplete, unreadable or late merges nothing, and neither does a milestone's test that also passes without the change. With `acceptance: tests` the owner's tests take the place of the review, and without one for the milestone the owner decides. Only `acceptance: off` on `main` merges with neither, and the log says so each time | `test_acceptance.Acceptance.test_a_missing_or_unreadable_review_merges_nothing`, `test_acceptance.Acceptance.test_an_incomplete_review_merges_nothing`, `test_acceptance.Acceptance.test_a_failed_review_or_a_test_that_proves_nothing_merges_nothing`, `test_acceptance.Acceptance.test_a_late_review_merges_nothing`, `test_acceptance.Acceptance.test_a_late_test_merges_nothing`, `test_acceptance.Acceptance.test_without_a_container_there_is_no_review_and_no_merge`, `test_acceptance.Acceptance.test_off_is_the_owners_choice_and_is_said` |
| E37 | The autopilot merges only on a run of `main`'s own `gate.yml` that names this commit and this `main`. GitHub writes both into the name of the run, and no job can change it. Commit, `main`, workflow, run and harness version go into the log. The `VERIFIED` line in a description is the author's word and decides nothing (was G10) | `test_protection.Merging.test_a_run_that_belongs_to_something_else`, `test_protection.Merging.test_an_older_gate_on_main`, `test_protection.Merging.test_a_merge_rests_on_a_run_that_is_written_down` |
| E38 | Before each merge it reads the rules that are active on `main`. When one is missing, weaker than `.harness/ruleset.json`, open to a bypass by its login, or unreadable, nothing merges (was G13) | `test_protection.Merging.test_rules_that_are_weaker_or_unreadable_stop_every_merge`, `test_protection.Merging.test_main_without_a_rule`, `test_protection.Merging.test_a_login_that_may_bypass_the_rules`, `test_protection.Merging.test_a_private_repository_on_the_free_plan` |
| E39 | `/new-project` calls `main` protected only after reading the active rules back (was G12) | `test_protection.NewProject.test_protection_is_not_believed_by_its_name`, `test_protection.NewProject.test_new_rules_are_read_back` |
| E40 | In CI, code of the project cannot become administrator, see or stop the gate, or change anything outside the folder of its module: not the gate, its tools, its results or `.git`. It also cannot hide a vulnerable package from the scanner, or use a nested repository to start a program outside. When this protection cannot be set up, nothing runs and the gate is red. What the code says about itself is still its own word: decision 5 (was G14) | `test_sandbox.RealSandbox.test_it_cannot_become_administrator`, `test_sandbox.RealSandbox.test_it_sees_no_other_process`, `test_sandbox.RealSandbox.test_it_cannot_change_what_judges_it`, `test_sandbox.RealSandbox.test_it_cannot_undo_the_box`, `test_sandbox.RealSandbox.test_a_nested_repository_starts_nothing_outside`, `test_sandbox.Rules.test_the_scanner_reads_the_files_as_they_were`, `test_sandbox.Rules.test_the_scanner_takes_no_settings_from_code_of_the_project`, `test_sandbox.Rules.test_when_it_cannot_start_the_command_does_not_run`, `test_gate.RealPython.test_all_outcomes` |
| E41 | In a public repository, GitHub signs which workflow, tag and commit the released files come from. The draft is created only when each file passes that check, and `release.py verify` repeats it for a download (was G15) | `test_release.ReleaseWorkflow.test_the_draft_script`, `test_release.Downloads.test_an_exchanged_file_is_detected` |
| E42 | No cache is shared between runs of the gate or a release | `test_sandbox.Rules.test_no_run_leaves_a_cache_for_another` |
| E43 | A listed Docker image is scanned for vulnerabilities and secrets and does not run as administrator. Its own test runs after these checks, and only when they passed, so it cannot hide what they found | `test_images.Image.test_its_test_starts_only_after_everything_else_passed`, `test_images.RealImage.test_all_outcomes` |
| E44 | Every image that a Dockerfile builds on is fixed by a digest, a file named like a Dockerfile that nobody listed fails, and a pull request cannot drop a listed one | `test_images.Dockerfiles.test_everything_taken_from_elsewhere_has_a_digest`, `test_images.Guard.test_a_dockerfile_that_is_not_listed`, `test_images.Guard.test_a_pull_request_cannot_switch_the_check_off` |
| E45 | Lists are read to the end: open and merged pull requests, gate runs, events. A list that GitHub shows only in part decides nothing (was G16, G17) | `test_recovery.LongLists.test_an_old_pull_request_behind_150_others_is_found`, `test_recovery.LongLists.test_a_branch_merged_before_250_others_is_cleaned`, `test_recovery.LongLists.test_a_red_run_behind_120_others_is_found`, `test_recovery.LongLists.test_a_list_that_github_does_not_show_in_full_decides_nothing` |
| E46 | Every call to another program has a time limit, and its children end with it. A question is asked up to three times, an order once. Pauses between failed rounds grow and are slightly random, GitHub's own waiting time is kept, and after 30 rounds the owner is asked (was G18) | `test_recovery.Failures.test_no_call_in_the_source_goes_without_a_limit`, `test_recovery.Failures.test_what_a_hanging_call_started_ends_too`, `test_recovery.Failures.test_a_failure_that_stays_is_given_up_and_pauses_grow`, `test_recovery.Failures.test_an_order_that_github_carried_out_unheard_is_not_given_twice`, `test_recovery.Failures.test_githubs_limit_is_waited_for` |
| E47 | Killed right before or after any step that changes something, it continues after a restart: one pull request, one merge, one session for the milestone, and no branch lost that was not merged | `test_recovery.Crashes.test_first_quarter`, `test_recovery.Crashes.test_second_quarter`, `test_recovery.Crashes.test_third_quarter`, `test_recovery.Crashes.test_fourth_quarter` |
| E48 | Nothing new starts on a `main` without a finished gate run, or while GitHub does not show a merge or a pull request everywhere yet (was G22) | `test_recovery.Main.test_nothing_starts_on_a_main_that_was_never_judged`, `test_recovery.Main.test_a_merge_that_main_does_not_show_yet_starts_nothing_twice`, `test_recovery.Main.test_a_pull_request_that_the_list_does_not_show_yet_starts_nothing_twice` |
| E49 | Words that make GitHub skip a run are refused in titles and commit messages, before the push, in the gate and before the merge | `test_recovery.SkippedRuns.test_every_form_is_known`, `test_recovery.SkippedRuns.test_such_a_commit_is_not_published`, `test_recovery.SkippedRuns.test_such_a_pull_request_is_not_merged` |
| E50 | A push, another target, title, text, state or gate run, or a newer `main` during the decision does not lead to a merge | `test_recovery.LateChanges.test_a_push`, `test_recovery.LateChanges.test_another_target_title_text_or_state`, `test_recovery.LateChanges.test_a_cancelled_repeated_or_other_run`, `test_recovery.LateChanges.test_a_newer_main` |
| E51 | A gate run started by hand passes only for `main`, so it cannot give a pull request a green check without the pull request rules | `test_gate.StartedByHand.test_only_a_run_for_main_can_pass` |
| E52 | What only the owner can solve is told once and costs no session: a draft, a pushed commit with the words of E49, a merge that GitHub refuses, a missing `gate.yml`, a run that never ends, a damaged `state.json`. A lock file of a killed Git is removed | `test_recovery.Stuck.test_a_draft_waits_for_the_owner_without_a_session`, `test_recovery.Stuck.test_a_pushed_commit_that_skips_runs_waits_for_the_owner_without_a_session`, `test_recovery.Stuck.test_a_merge_that_github_refuses_is_told_at_once`, `test_recovery.Stuck.test_a_missing_gate_is_told_in_the_second_round`, `test_recovery.Stuck.test_a_run_that_never_ends_is_told_once`, `test_recovery.Stuck.test_a_damaged_state_is_told`, `test_recovery.Stuck.test_a_lock_that_a_killed_git_left_is_removed` |
| E53 | Metrics count each event once, also when it is written twice, when the autopilot is killed while it stores its state or changes something, or when a session is continued (was G19) | `test_metrics.Events.test_the_same_event_counts_once`, `test_metrics.WholeWay.test_a_recovery_that_was_cut_off_counts_once`, `test_metrics.Reviews.test_a_review_after_a_usage_limit_counts`, `test_metrics.Report.test_a_continued_session_is_not_paid_twice`, `test_recovery.Crashes.test_first_quarter`, `test_recovery.Crashes.test_second_quarter`, `test_recovery.Crashes.test_third_quarter`, `test_recovery.Crashes.test_fourth_quarter`, `test_isolation.RealContainer.test_the_real_claude_continues_its_session_in_a_new_container` |
| E54 | Each value says whether it is measured, estimated or unavailable, and what it leaves out | `test_metrics.Report.test_without_events_everything_is_unavailable`, `test_metrics.Report.test_what_is_missing_is_said`, `test_metrics.Report.test_what_cannot_be_known_is_not_zero` |
| E55 | Metrics hold only numbers, ids and words from fixed lists, in a private file. They reach no network, are dropped after a year while the autopilot runs (not the start of an open milestone), and neither a file that cannot be read or written nor an odd answer to a question asked only for them stops the autopilot | `test_metrics.Events.test_only_values_that_fit_are_kept`, `test_metrics.Report.test_checks_come_from_a_fixed_list`, `test_metrics.WholeWay.test_nothing_goes_out`, `test_metrics.Events.test_old_events_and_too_many_are_dropped`, `test_metrics.WholeWay.test_metrics_that_cannot_be_written_stop_nothing`, `test_metrics.WholeWay.test_nor_does_a_file_that_cannot_be_read`, `test_metrics.WholeWay.test_a_question_for_the_metrics_is_never_in_the_way`, `test_journal.WholeAutopilot.test_no_secret_in_any_file_output_or_notification` |

E7 and E13 are checked by reading the workflow file, not by running it. The tests in `RealContainer` run in CI on Linux, and need `HARNESS_E2E=isolation` elsewhere. Those in `RealSandbox` need `HARNESS_E2E=sandbox` and a Linux machine that may be thrown away.

### What is left with a container
- **What the agent can read, it can send** to a listed registry or put into a model request. It can read the project, so keep secrets out of the project.
- **A registry's operator could pass a request on to another site.** The proxy checks the name in the TLS greeting, but the request itself is encrypted. Large networks such as Cloudflare's refuse when the two differ, which is not in our hands.
- **A hole in the Linux kernel** would let it out of the container. On macOS it would then be in the virtual machine, next to the proxy and the model login, but not on the Mac. On Linux it would be on the host itself.
- **The autopilot's token can merge, and with that also release and tag.** GitHub has one permission for all of these [3]. The token stays on the host. `.harness/ruleset-tags.json` stops moving and deleting `v*` tags for everybody, but nothing can tell the owner's new tag from one made with the owner's token.
- **The model login is valid for one year** [4]. The agent cannot read it, but it can spend its usage while a session runs. To revoke it, remove it in the settings of claude.ai.
- **The Linux packages in the image** come from Ubuntu's archive on the day it is built. Everything else is fixed by a digest, checksum, version or commit.
- **The base images and packages are trusted** as much as the tools in CI.

### What redaction cannot find
Redaction is a net with holes. What keeps the logs clean first of all is that they do not hold what the agent says.
- **A secret without a known form or name:** a password in a sentence such as "the token is x", or `-p secret` and `-u user:secret` on a command line.
- **In the gate's own logs, the log of a failed run and the transcript, some ways to write a named secret:** a second word after `password:` without quotes, a value on the next line that is not indented, one that follows its name by other words, a value inside an expression, or one that a failing test shows, as in `assert 'x' == 'y'`. The autopilot's own log lines, messages and notifications are stricter: after a word such as `password` and a sign such as `:` or `=` they show nothing more of the line.
- **A secret that was changed:** reversed, compressed, encrypted, in hexadecimal, or in Base64 when its value is not known.
- **A secret in small pieces,** such as one part in each of two messages.
- **The other way round, harmless text can be hidden** when it looks like a secret, and a description can be refused for it. The agent then has to reword it.
- **Values shorter than 8 characters,** because ordinary words would vanish too.
- **What is outside these logs:** the agent's own session file in its container, the project's files, what the agent sends to the model, and GitHub's CI logs. The text of its pull requests is checked with the same patterns, its commits are not: there CI scans for secrets.
- **Logs from before version 3.1.0.** The transcript in `agent.log` is deleted at the first new entry. `autopilot.log` stays until it is too old, and `status` cleans what it shows.

### What is left of crashes and late changes
- **Between the last look and the merge** there is a moment. GitHub itself refuses a newer commit, and with the rules of E37 also a branch behind `main`. A title or text changed in that moment goes unseen.
- **An agent session that is cut off at its very end is continued,** which costs a little usage although the work was finished. So is one whose pull request the owner has merged in the meantime.
- **`isolation: none`:** there the agent pushes by itself, so E47 and the check before the push do not cover it. A program that the agent starts in a session of its own no longer holds up the autopilot, but it keeps running.
- **A merge with GitHub's button** can use the text of the pull request as its message, which E49 does not search. If it makes GitHub skip the run, nothing new starts, and the owner is told (E48).

### What the metrics cannot tell
- **Tokens and cost are what Claude Code says.** In the container the agent's own programs could falsify its output, so they are no basis for a bill. The cost is its guess at the prices of the API; a subscription is billed differently.
- **Blocked network requests of the agent are not counted:** the proxy beside it does not report them.
- **With `isolation: none`** the agent publishes by itself, so broken rules are not counted. The log of a failed gate run is not read either, so the failed checks have no names. Claude Code before 2.1.277 starts again at zero when a session is continued, so tokens and cost come out too low there.
- **A merge by the owner** counts for pull requests that the autopilot worked on or judged. Other work of the owner is not recorded.
- **A session that is cut off** has no end, so its time is missing. Its cost is included when it was continued.

## Gaps
Each test passes **while the gap exists**. The milestone that closes it turns the test around.

| | Gap | Closed by | Shown by |
|---|---|---|---|
| G11 | A pull request that replaces `gate.yml` runs its own version. A job with the right name satisfies GitHub's merge button. The autopilot does not merge it (E2), but by then it has run: see G21 | M05, partly: GitHub's remedy needs an organization (decision 8) | `test_security_baseline.KnownGaps.test_the_required_check_is_only_a_name` |

## The six findings of the assignment
As they were on 2026-12-30. M02 has closed G1 to G5, G20, G21, G23 and G24 since, M03 G6 and G7, M05 G10 and G12 to G15, M06 G16 to G18 and G22, and M07 G19.

| Finding | Result | Gaps |
|---|---|---|
| Isolation and credentials | Confirmed, and wider than reported: workflows (G21) and Git settings (G20) are ways out as well | G1 to G5, G20, G21, G23, G24 |
| Independent acceptance | Closed by M04 | E32 to E36 |
| Logging | Confirmed, also for `autopilot.log` | G6, G7 |
| CI evidence | Confirmed in part. Ordinary pull requests are judged by `main`'s gate, a verdict counts only for its commit, and releases ship what was tested (E1, E7, E14) | G10 to G15 |
| Pagination and recovery | Confirmed in part. Interrupted sessions and cleaning up are sound (E11, E12) | Closed by M06: E45 to E50 |
| Metrics | Closed by M07 | E53 to E55 |

## Decisions for the design
**1. The agent works in a container (M02, done).**

| Option | Verdict |
|---|---|
| Claude Code's built-in Bash sandbox | Not enough: it limits commands only. File tools, MCP servers and hooks run outside it, and Anthropic says it is not sufficient for fully unattended runs [1] |
| Anthropic's sandbox runtime | Wraps the whole process without Docker, but is a beta preview, and reading is allowed everywhere unless denied [1][2]. A list of what to deny is the wrong way round for "may read nothing else" |
| **Container** (Colima or Docker Desktop on macOS, Docker on Linux) | **Chosen.** Sees only what is mounted. On macOS it runs in a virtual machine. By default Colima gives that machine write access to the whole home folder, so the harness uses a profile of its own that shares nothing, and refuses to work if it does. The same image runs in Linux CI |
| One virtual machine per session | Strongest. Slower and heavier; possible later behind the same interface |

Mounted: one Docker volume for each task, with its clone and Claude's session, so that it can be resumed. No folder of the host, and never the Docker socket. Files go in and out as streams. Not root, no capabilities, no new privileges, limits on memory and processes, removed after each session.

**2. The agent gets no GitHub login at all (M02).** A token that may push a branch needs "Contents: write", and the same permission merges a pull request [3]. So no token can push but not merge. Instead, the agent commits in its clone and writes the title and text of the pull request to a file. The autopilot does the rest, by these rules:
- It never runs Git or Claude in the agent's clone. The container itself packs the commits into a bundle.
- It treats every answer of the container as hostile. It is a stream, not a file, so there is no link to follow, and it is limited in size and time.
- It checks **before** it pushes. Commits that touch a protected path never reach GitHub, because a workflow there would run at once with rights of its own (G21).
- It uses a token of its own for this one repository, not the owner's login, and passes on the logs of failed runs. **Left over:** the right to merge also allows creating releases and tags [3]. That stays with the autopilot, never in the container.

**3. Network (M02).** Only through a proxy, and only to listed names: the model, and the package registries of the project's stacks. Plugins and tools are built into the image in fixed versions, so `github.com` is not on the list. **Left over:** what the agent can read, it can send to a listed name. That is why it must not be able to read secrets.

**4. Login for the model (M02).** The proxy adds the login, so the container never holds it. Claude Code's documentation describes this way for gateways [6]. Requests that would make Anthropic open an address are refused, because that would be a way out.

**5. Project code in CI (M05).** On GitHub's machines every process may become administrator. Each command that can run code of the project therefore runs in a closed box (`.harness/sandbox.py`): same user, but no administrator rights, no groups, a process list of its own, and everything read-only except its module, its reports, and a copy of the home and temporary folders that the gate never reads. The scanner for vulnerable packages runs outside, on a copy of the files from before any of that code ran. Secrets are searched on another machine. **Left over, and accepted with this version:**
- **Tests report about themselves.** The code under test runs in the same process as pytest, Vitest, JUnit or Rust's test program, so code that sets out to deceive can still write a false report and end with success. The same goes for a build script and the linters and coverage that run after it in the same module. Judging on another machine would not help: the report would still come from that code. What helps is a test by somebody else (decision 7) and reading the change.
- **In Java, packages can lie about packages.** The scanner needs the descriptions that Maven downloaded, so a build plugin or `mvnw` could change those. Only these descriptions are taken over, no settings. The tests cannot: they run later.
- **It can use the network,** as it can on your machine. There is no login in that job to steal.
- **Docker is out of reach,** because it is as good as administrator. A project whose tests start containers fails in CI. The exception is the `image-test.sh` of a Docker image (decision 11).

**6. No silent way back.** Without a working container the autopilot stops and says why. The old way needs `isolation: none` in `harness.yaml` on `main`, which only the owner can merge.

**7. Two kinds of acceptance (M04).** Tests that somebody other than the author wrote are **deterministic** and can prove a failure. A review by a separate model session is **probabilistic**: it can block a merge, but its approval is never the only reason for one. Left over:
- **A reviewer can be wrong,** and so can the test it writes. It is the same kind of model as the author, so both may misread a criterion in the same way. Only `docs/acceptance/` does not depend on a model.
- **The change can speak to the reviewer** through its comments and files. The reviewer is told not to obey, which is no protection by itself. What protects is the test, and that it must fail without the change.
- **Code that sets out to deceive can still win:** it runs in the container of the test, as the same user, so it could end the test with a false result, or notice that it is being tested. It cannot write the verdict, because nothing of it runs beside Claude as the reviewer. A reviewer of your own has to see to that itself.
- **To save usage,** a smaller model reviews by default, it does not see the result of its test when that is as expected, and changes to nothing but documentation are not reviewed. `reviewer: opus` is the stronger choice.
- **An author can try again** with small changes, up to 4 times in all, and a later reviewer may miss what an earlier one found, although it is told.
- **For a change without a milestone** the only statement of purpose is its title, which the author wrote, and its test need not fail without the change.

**8. A required workflow that lives outside the repository** would close G11 on GitHub itself. GitHub offers it only at organization or enterprise level [5], so a personal account cannot use it. There, the autopilot is the one that checks.

**9. What depends on GitHub's plan (M05).**

| | Public repository, any plan | Private, Free | Private, Pro or Team | Organization with Enterprise |
|---|---|---|---|---|
| Rules on `main` | yes | **no**: the autopilot does not merge | yes | yes |
| Signed releases | yes | **no**: the notes say so | **no**: the notes say so | with Enterprise Cloud, but `release.yml` skips it for private repositories |
| A required workflow outside the repository | **no** | **no** | **no** | yes, not set up by the harness |

**10. From pull request to release (M05).** The pull request's text and code are not trusted. `main`'s gate judges them, in jobs that may only read and hold no login. A job passes on nothing but success or failure. The autopilot then compares the run with the commit and `main`, reads the rules, asks for the independent review, and merges exactly that commit. A release starts from a tag on `main` whose gate passed, and runs the gate again. Build, smoke test and packing are separate machines, and only the list of checksums ties them together. The two jobs with more rights run nothing of the project. **Left over:** the smoke test's record comes from a machine where the product ran, so a product that sets out to deceive can also falsify that.

**11. Docker images (M09).** Each has a job, and so a virtual machine, of its own, because its test needs Docker. The order matters: build, settings and scan come first, and the test starts only when they passed. Left over:
- **The test can lie about itself,** as every test can (decision 5), and nothing that runs after it on that machine could be believed. So nothing does. A release must build the image again on another machine and must never take one from this job.
- **It can probably reach the two short-lived logins of its job,** because it may become administrator. One can only read the repository. The other stores files for the same run, which nothing in a gate run uses. In a release it could reach the files that are about to ship, so there the test does not run again: the gate of `main` ran it for the same commit.
- **What a build step downloads is not checked,** for example with `curl` or `apk add`. Only the images it builds on are fixed by a digest. The finished image is scanned.
- **The scanner can be misled:** it reads the list of packages inside the image, and a build step can change that list. It knows common kinds of secrets, not every one, and leaves out some folders, such as documentation.
- **The image on your machine is another one** than the image in CI, often also for another kind of processor.

## Sources
Read on 2026-12-30.
1. https://code.claude.com/docs/en/sandbox-environments
2. https://github.com/anthropic-experimental/sandbox-runtime
3. https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens
4. https://code.claude.com/docs/en/authentication
5. https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets
6. https://code.claude.com/docs/en/llm-gateway-protocol and https://code.claude.com/docs/en/agent-sdk/secure-deployment (read on 2026-12-31)

**Not verified:** G21 on the real GitHub (the test uses a stand-in, the rest follows from GitHub's documentation), the live rules of any repository (reading them is blocked for the agent by `hook.py`; the owner can run `python3 .harness/protection.py OWNER/REPO`), whether GitHub tells the autopilot's token that it may not bypass them, the signing of a real release, whether GitHub names the newest `main` in a run right after "Update branch" (if not, the pull request waits for the owner), the container with the real model service (the tests use a stand-in for Anthropic), the autopilot's token on the real GitHub, and the tag rules. The first run with the owner's two logins will show the last three.
