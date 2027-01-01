# Handover 2027-01-01: agency robustness and autonomy

For the next coding agent (Freebuff with DeepSeek, Codex, or any other). Claude Code is close to its
weekly limit, so this file holds everything needed to go on without it.

State when written: master `7df58428`, live on Altare, version 6.0.0. Check before you start:
`git fetch origin && git log --oneline -5 origin/master` and
`curl -s https://autonomous-ai-agency.go.altare.global/api/health` (field `commit`).

## The goal

The agency takes a task, does the work, opens a pull request, gets it checked and reaches Done
without a person. The owner decided on 2026-12-31: with full autonomy on, **only spending money
waits for them**. Do not add new approval steps.

A Done counts only when it is real: a merged pull request, or an approved report that answers the
task. Some earlier Done cards had neither. The open burn-in target is ten real ones in a row
(row 55 in `.claude/state/active-tasks.md`).

## How to work

1. Read `CLAUDE.md` sections 1 and 2. They bind every agent.
2. Take the first task below that nobody has. Look at `gh pr list` first. Claim it by opening a
   **draft** PR that names the task number, e.g. `R4`.
3. Use a new worktree from fresh master: `git worktree add ../agency-r4 -b fix/r4-short-name origin/master`.
   Never work in, or switch the branch of, the main checkout: the home model proxy runs from it.
   Leave other worktrees alone, they may hold uncommitted work.
4. One task per PR. Write the failing test first, then the fix.
5. For a `feat:` or `fix:` commit, add one line under `## [Unreleased]` in `CHANGELOG.md` **and** the same line in `docs/changelog.md`.
6. Run the checks: the tests of what you changed, `python -m compileall -q .`,
   `python scripts/check_changelog_parity.py`, `python scripts/check_verification_rule.py`,
   `python agent/loop_registry.py audit --check`. Commit and push code with the repository's hooks:
   `git -c core.hooksPath=.claude/hooks commit` and `... push` (a clone may point to another hook folder).
   The push hook runs the full suite, which can take over 30 minutes. Let it finish; never use `--no-verify`.
   If `frontend/` changed, also `npm test` and `npm run build` there. After a code change run
   `graphify update .` and commit `graphify-out/GRAPH_REPORT.md` with it (rule 39).
   Before touching a file named in rule 15, do the review in the `risky-module-review` skill. Stop and ask
   the owner in the cases of rule 40.
7. Have a **separate, fresh session** that did not write the change try to break it (rule 49).
   It posts this PR comment, with the full id of the newest commit:
   `Verdict: PASS <sha>`, `Verdict: PASS+NOTES <sha>` or `Verdict: FAIL <sha>`.
   Every new commit, a merge of master included, needs a new verdict.
8. Mark the PR ready only after a PASS. Ready PRs can merge by themselves.

**Protected files.** A PR that touches a path in `config/autonomy.yaml` is merged only after the owner
says yes to that PR. Tasks marked 🔒 do. Never edit that list to get around it.

**Merges restart the backend** and interrupt the agents' running tasks. There were 14 on 2027-01-01, a
likely reason why so little reached Done. Collect finished PRs and merge them close together.

**Never:** enter, print or commit secrets; spend money; force-push; delete board tasks; retry many
failed tasks at once; resume the suspended Render service.

**Conflicts.** Nearly every merge conflicts in the two changelogs. Keep both sides' lines, then run the
parity check and confirm that `git diff origin/master -- CHANGELOG.md` shows only your own entry.
For `graphify-out/GRAPH_REPORT.md` take master's version and run `graphify update .`.

## Part 1: finish the open PRs

All need master merged in and a new verdict. Before taking one, check that its branch had no push in
the last few hours: another session may still be on it.

| Order | PR | State | What is left |
|---|---|---|---|
| P1 | #2373 🔒 tasks run in a separate worker | Passed its check at `8cfaec36`. **Owner approved the merge.** | Conflicts with master: `backend/server.py`, `HomePanels.jsx`, both changelogs (keep both sides). Run the frontend tests and build, new verdict, merge. Changes nothing until R1 |
| P2 | #2382 🔒 tasks from the "New task" form can open a PR | PASS+NOTES in its text, but no valid verdict on GitHub | Merge master, verdict, ask the owner. Then retry the board task "Credential rotation runbook": it should end with a PR |
| P3 | #2381 🔒 clean-up of repeated tasks (draft) | **FAIL** at `5b755a46`; a newer commit `a3a5fb8c` came after that check | Read that commit, compare with the finding below, new verdict. Must be live before R1 |
| P4 | #2368 🔒 Doctor "clear cooldowns" works | PASS+NOTES at `0ce0c33f` | Merge master, new verdict, ask the owner |
| P5 | #2379 🔒 SEO fixer no longer damages pages | Checked at `92a1b3c`, no valid verdict on GitHub | Merge master, new verdict, ask the owner |
| P6 | #2378 proof numbers | Text only | Update branch, check the numbers, verdict |

**P3, what the check of `5b755a46` found.** Two clean-ups running at once can delete every copy of a task. The
`source_id` rule keeps the oldest copy and the title rule keeps the newest, so each clean-up can delete
the copy the other one kept. Master has the same fault.
Fix: take the run claim on **both** copies, always in order of task id, read both again, then delete.
If a running agent holds the better copy, skip that pair this round.
Files: `tasks/startup_dedupe.py`, `services/self_heal.py`, `tasks/store.py`, `tests/test_startup_dedupe.py`.
Done when a test that runs two clean-ups together, many times and with 2, 3 and 5 copies sharing a
`source_id`, always leaves exactly one open task. Also cover a copy that goes from running back to
waiting between the two reads.

## Part 2: robustness and autonomy, in order

"Confirmed" means seen in the code at `7df58428`. "Reported" means noted by an earlier session: reproduce
it first, and close the task with your evidence if it is gone.

### R1. Move the running tasks to the separate worker (after P1 and P3; needs the owner)
Biggest gain: a merge then no longer interrupts tasks. Steps: section "Only the task worker" in
`docs/deploy/hoody.md` (comes with #2373). The owner fills in `worker.env` and changes
`RUN_BACKGROUND_IN_WEB` on Altare; an agent must not do either. An early version ran there in a trial,
the final one has not.
Done when `docker logs agency-worker` shows "worker is running", the Doctor row "Task worker" is green, a
task keeps running through a merge, and no task ran twice. Way back: set the variable to `true`, stop the worker.
Until then, the switch "Deploy only when no task is running" (`DEPLOY_WAIT_FOR_TASKS`) is an alternative.
It first needs "When you push: Do nothing" in Altare, so the owner decides.

### R2. Find out why the agency's own repair tasks get stuck (needs the owner's dashboard sign-in)
Four tasks on the board are the agency's repairs to how it finishes work, for example "the pull request
checks refuse the change". Read their logs and comments, and write down the cause of each with the log line.
Done when each has a cause and either a fix PR or a reason to close it. P2 may already solve some.

### R3. Stop offering agents tools that do not work (confirmed)
`agent/prompts.py` (about lines 245-253) offers `github_get_issue`, `github_comment_on_issue`,
`github_close_issue` and `github_merge_pull_request`. `_dispatch_tool_unguarded` in `agent/loop.py` handles
none of them, so an agent wastes steps on "Unsupported tool".
Connect `github_get_issue` (the method is in `agent/github_tools.py`). Remove the merge tool from the
prompt: agents may not merge. Remove the two that write, unless the owner wants them, and check the issue
instruction at about line 80 of the same file. `tests/test_code_mode_connectors.py` expects the comment tool in
the prompt, so update that test with the change.
Done when a test compares every tool named in the prompt with what the dispatcher accepts.

### R4. Three task texts ask for a GitHub issue that agents cannot create (confirmed)
Agents have no tool to create an issue, so the reviewer can reject their work for it. The texts are the council
review (`agent/agency.py`, about line 742), the release check (same file, about line 766) and the trend research
(`agent/trend_watcher.py`, about line 950). Ask for the findings in the report instead, as the "Health:" text does.
Done when a test checks that no task text the agency writes asks for a new issue.

### R5. Scans cannot read the company data (reported)
`website-health-scan`, `company-graph-sync` and `stack-change-detection` got 401/403 from the API, so their
reports mean little. They are paused. Give the task the data on the server side; do not hand an agent a
login or open an endpoint. Done when one run of each reports real data. Then ask the owner to resume them.

### R6. Large model calls get no answer (reported)
About 11 of 119 calls to the home model got no reply, mostly requests of 80-140 KB. Measure first: log
request size, duration and how it ended. Then shorten what goes in, or split it.
Done when the cause is shown with numbers and a repeat of the measurement is clearly better.

### R7. Work is lost when free providers run out (reported; 🔒 if `tasks/service.py` changes)
On 2027-01-01 Cerebras and Mistral answered 402, Groq 413 and 429, and only NVIDIA worked, so tasks ended
Blocked with "brain capacity exhausted". Make such a task wait and go on by itself when a provider is back,
without using up its tries. Look at `_requeue_or_block_unavailable` in `tasks/service.py`, `tasks/failed_retry.py` and `services/brain_failover.py` first; part of
this exists. Never switch to a paid provider. Done when a test with all providers down, then one back,
ends in Done without a click.

### R8. A plan the reviewer refuses still waits for the owner (reported) 🔒
Seen on 2027-01-01 under full autonomy. Work that is not spending should go back to the agent with the
reason, or be closed as Won't Do. Files: `tasks/review_autopilot.py`, `tasks/service.py`.
Keep as is: a task a person asked for goes back to that person.

### R9. A second run opens a second PR (reported) 🔒
When a task runs again after it opened a PR, it should update that PR. Done when a test runs a task twice
and finds one PR.

### R10. Recovery after a crash is off by default 🔒
`RUNS_RECOVERY_ENABLED` is off (confirmed, `packages/config/runs_settings.py`). The recovery tests pass
on a real MongoDB in CI since #2156. Propose turning it on in its own PR, with the crash demo
(`scripts/demo_durable_qa.py`) as evidence.

### Quick notes: is the judge right? (checked 2027-01-01)

Two rejected notes are open. The owner asked for a check of the judge.

- **#2375 (Reddit): wrongly rejected.** Nobody read the thread. The reader got a "blocked by network
  security" page (403), and the plan says so, yet the note was filed as rejected with the comment "read
  the linked source". It belonged under `quick-note:needs-source`, which exists for exactly this.
- **#2374 (NVIDIA glossary): the result is defensible, the reasoning is thin.** It is an overview page and
  most of its concepts exist here. But only the first 6,000 characters were given to the judge, a small
  part of the page, while it wrote that nothing in the article is missing. The page also names NVIDIA's NemoClaw and
  OpenShell (sandboxes with enforced policy), which no file here mentions.

### R11. A blocked page must not count as a source 🔒 (confirmed, do this before R4)
`meaningful()` in `.github/scripts/fetch_url.py` checks only the length, so a long enough error page passes. The
agents' own `agent/web_reach.py` uses the same function (also 🔒), so their research can rest on error pages too.
Recognise reader errors ("Target URL returned error 403"), login walls and bot checks, and go on to the
next way of reading. If none works, report "could not read" so that the existing `needs-source` path runs.
Do not reject a real article that merely mentions such words: look at the reader's own warning line and at
short pages. Done when tests cover the Reddit block page, a login wall, a bot check, and a long article
about 403 errors that still passes. Then the owner can relabel #2375.

### R12. Let the judge see enough, and say what it saw 🔒
Raise the 6,000 character limit (`fetch_url.py` and `generate_context.py`), or pick the relevant parts of a
long page. The plan must state how much of the page was read, and a claim that nothing is missing is not
allowed on a partial read. Then run #2374 again and let it compare NemoClaw/OpenShell with our sandboxes.

### R13. Better page access for agents (evaluate, then ask the owner)
- **Exa**: tried once on the Reddit thread on 2027-01-01, it answered `SOURCE_NOT_AVAILABLE`. Still worth testing for
  search and ordinary pages.
- **Browser Use / Browserbase**: for pages that need JavaScript. Browserbase support is already built in
  (`agent/browser.py`), so test that before adding Browser Use.
- **Reddit**: use its official API with the owner's own registration. Do not get around logins, blocks or
  CAPTCHAs with any tool.
Compare them on the same 20 links: pages read correctly, time, cost. Free allowances only; a paid plan or a
new key is the owner's decision. Every address must still pass `unsafe_target_reason()` (rule 14).

## Part 3: small, independent fixes

Good first tasks. All confirmed in the code unless marked.

- **S1** `services/workflow_orchestrator.py` (about line 1759) imports `router.health.check_all_providers`, which
  does not exist, so the check always falls back to "default: ok". Use the real health check.
- **S2** `services/skill_bindings.py:861` imports `HarnessType`, which does not exist; the
  `ecc-harness-patterns` skill cannot run.
- **S3** `scripts/local/start_tunnel.py` uses `os` without importing it.
- **S4** With SQLite, `orchestrator_checkpoints` is missing from `_COLLECTIONS` in `packages/storage/sqlite.py`,
  so workflow approvals are not saved. Adding it also turns on restart recovery there: test that.
- **S5** The dashboard API can approve a workflow run but not reject it. Telegram can, through
  `WorkflowOrchestrator.reject`. Add the endpoint with the same sign-in as approve, and a test.
- **S6** `docs/autonomy/AUTONOMY_CHARTER.md` says at the top that risky work pauses for Telegram approval. With
  full autonomy only spending does; `MASTER_PROMPT.md` already says so.
- **S7** (reported) `runtimes/adapters/delivery.py` refuses default branches containing `+`, `#` or `@`.
- **S8** (reported) Tests in `test_agent_delegation_edge.py` and `test_agent_free_brain.py` fail with
  `-n 4 --dist loadfile` because provider state leaks in from another file.
- **S9** (reported) The portfolio board takes about 58 seconds to load. Measure, then fix the slowest query.

## Waiting for the owner

1. Yes or no to merging #2382, and later #2381, #2368 and #2379.
2. The secrets and the switch for the worker (R1).
3. A dashboard sign-in for R2.

## Known local test problems on the Windows PC

These fail on master too, so they do not point at your change: `test_disk_guard.py`, `test_altare_mcp.py`,
`test_kept_edits.py`, `test_changelog_check_workflow.py`, `test_freestyle_sandbox.py`,
`test_a_link_is_never_followed`, `test_flaky_test_is_detected_on_a_real_rerun`. `test_v4_api.py` hangs.
Set `SQLITE_DB_PATH` to a temporary file, and `OLLAMA_BASE` and `OLLAMA_BASE_URL` to `http://127.0.0.1:9`.
If in doubt, run the same test on a clean master worktree. CI on Linux decides.

## When you stop

Update this file: strike finished tasks with their PR number, and write down what you learned.
