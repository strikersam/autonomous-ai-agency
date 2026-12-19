# Follow-ups: local-first durable agency (branch `feat/local-first-durable-agency`)

Written 2026-12-14 for the next agent, including smaller models. Each task says exactly
which files to touch, what to write, how to test it and when it is done. Do them in order
within a group; groups are independent. Read `CLAUDE.md` §1-§2 first. Context:
`docs/research/local-first-durable-agency-audit.md`, `docs/architecture/long-running-agents.md`.

Rules that apply to every task:
- Every code change gets a test that fails without the change (run it once without the change
  and paste the failure).
- Run `python -m pytest -q -p no:cacheprovider <your test files>` and paste the result line.
- Add a changelog entry to BOTH `CHANGELOG.md` and `docs/changelog.md` under
  `## [Unreleased]`, then `python scripts/check_changelog_parity.py` must print `PARITY OK`.
- No `os.environ` reads outside `packages/config/`, `app_settings.py`, `packages/ai/brain*.py`.
- Functions at most 50 lines, files at most 800 lines.
- On Windows set `PYTHONUTF8=1 PYTHONIOENCODING=utf-8` before `git commit`.
- Never use `git stash` with untracked files in this repo: old stashes exist and
  `git stash pop` applies the wrong one.

---

## Group A — operator actions before merge (a person must do these)

### A1. Choose the privacy mode on the cloud deploy
- Why: `PROVIDER_PRIVACY_MODE` defaults to `local_only`. The Render backend has no local
  model, so every model call there would be refused after this merges.
- Do (before merging, because the dashboard control and the `privacy_mode` field arrive
  with this PR): set the environment variable `PROVIDER_PRIVACY_MODE=local_first_free_cloud`
  on the Render backend service (`srv-d7cb43beo5us73e1leug`), then deploy the merge.
- Done when, after the deploy: `GET /api/providers/policy` returns
  `"privacy_mode": "local_first_free_cloud"`. From then on the value can also be changed in
  Settings → Platform controls or Providers → "Where model calls may go".

### A2. Decide CI autofix paid use
- Why: `.github/workflows/ci-failure-autofix.yml` calls a paid model (Claude) only when
  the repository variables `PROVIDER_POLICY_ALLOW_PAID=true` AND
  `PROVIDER_PRIVACY_MODE=explicit_paid` are both set; this PR binds both into the step.
- Do: set both repository variables (Settings → Secrets and variables → Actions →
  Variables) to enable paid autofix, or leave either unset. Unset means the autofix job is
  skipped; it does not fall back to a free provider.

### A3. Review default changes
- `ORCHESTRATOR_QUEUE_DURABLE` now defaults to `true`.
- New `run_workers` collection (SQLite table created automatically; no migration).
- Composition approvals now need a bound approval record (`packages/runs/composition_approvals.py`).

### A4. Git credentials on the operator's PC
- `git remote get-url origin` contains an embedded, expired token. Replace it with the plain
  URL: `git remote set-url origin https://github.com/strikersam/autonomous-ai-agency.git`.
- `gh` needs the `workflow` scope to push workflow files: `gh auth refresh -h github.com -s workflow`.

---

## Group B — code tasks (any agent)

### B1. Show run storage durability in the Doctor — DONE in PR #2146
- Why: the brief asks health reports to say whether runs survive a restart. The data exists
  (`GET /api/runs/capabilities`, function `capabilities` in `packages/runs/api.py`) but the
  Doctor page does not show it.
- Files: `backend/server.py` (the `@app.get("/api/doctor", ...)` handler, which builds a list
  `checks` of `_DoctorCheck(id, category, label, status, detail)`).
- Do:
  1. In `packages/runs/api.py`, move the body of `capabilities()` into a new public
     `async def run_capabilities() -> RunCapabilities` (no `caller` argument) and make
     `capabilities()` return `await run_capabilities()`.
  2. In the doctor handler, after the preflight block, add one check inside `try/except`:
     `id="run_durability"`, `category="Durable runs"`, label "Runs survive a restart".
     - `status="pass"` when `recovery != "none"` and `checkpoint_durable` is true;
     - `status="warn"` otherwise, with detail naming the backend, e.g.
       `"backend=memory: runs are lost on restart; set STORAGE_BACKEND=sqlite or mongo"`;
     - add to the detail `"; automatic recovery is off (RUNS_RECOVERY_ENABLED)"` when
       `recovery_enabled` is false.
     - On exception: `log.exception(...)` and a `warn` check with a generic detail (rule 27).
- Test: new `tests/test_doctor_run_durability.py`; use the `client` fixture, call
  `GET /api/doctor`, find the check with `id == "run_durability"`; under tests the run
  store is memory, so expect `status == "warn"` and `"memory"` in `detail`. Second test:
  monkeypatch `packages.runs.api.run_capabilities` to return a `RunCapabilities` with
  `recovery="same_host", checkpoint_durable=True, recovery_enabled=True` and expect `pass`.
- Done when: both tests pass and `tests/test_runs_api.py` still passes.

### B2. Redact numeric secrets in composition dispatch payloads — DONE in PR #2146
- Why: `packages/runs/redaction.py::_secret_shaped` skips numbers and booleans under
  sensitive keys (to keep `lease_token`, `max_tokens`), so `{"password": 12345}` is stored.
- Files: `packages/runs/redaction.py` only.
- Do: keep numbers for keys that are counters (`max_tokens`, `*_tokens`, `token_count`,
  `lease_token`, `fence_token`, `fencing_token`, `token`), but redact `int`/`float` values
  under keys matching `password|passwd|secret|pin|api_key|apikey|private_key`. Implement it
  as a second small regex `_ALWAYS_SECRET_KEY_RE` checked before `_secret_shaped`. Fix the
  docstring that says "replaced whatever its type" so it states the exception.
- Test: add to `tests/test_runs_redaction.py` (other users:
  `grep -rln "redact_value" tests/`): `{"password": 12345}` → `"***"`;
  `{"max_tokens": 900, "lease_token": 7}` unchanged.
- Done when: those pass and `tests/test_runs_*.py` all pass.

### B3. Put Telegram sends in the operation ledger when they run inside a run — DONE in PR #2146
- Done: `packages/runs/notify_once.py` (`send_once`, step scope set by the composer for each step execution). Tests: `tests/test_notify_once.py`.
- Original task:
- Why: a recovered run can send the same Telegram message twice. Sends happen in
  `services/pr_approval_gate.py::_real_send_card`, `telegram_service.py` (`_notify_telegram`),
  and `telegram_bot.py` (`_send_message_with_id`, `_send_keyboard`).
- Scope for this task: only sends that happen while a composition step holds a lease, i.e.
  when `packages.runs.worker.current_lease()` is not `None`. Outside a run: no change.
- Do:
  1. New module `packages/runs/notify_once.py` with
     `SendOutcome = Literal["sent", "not_sent", "unknown"]` and
     `async def send_once(kind: str, target: str, text: str, send: Callable[[], Awaitable[SendOutcome]], *, occurrence: str | None = None) -> SendOutcome`.
     If `current_lease()` is `None`: `return await send()`. Otherwise follow the pattern of
     `publish_once` in `packages/runs/reference_workflows/qa_regression_incident.py`:
     digest = sha256 of `f"{kind}|{target}|{occurrence}|{text}"`. The occurrence tells two
     intended identical messages apart while a replay of the same step reproduces it: default
     it to `f"{step_key}#{n}"`, where `n` counts `send_once` calls made by this step execution
     (keep the counter on the `HeldLease`, reset when the step starts; the same step replayed
     makes the same calls in the same order). Skip if a committed op with
     that digest exists for the run (return `"sent"`); else `OperationLedger.begin(...)` with the lease token,
     call `send()`, then commit on `"sent"`, fail on `"not_sent"`, and leave the operation
     `executing` on `"unknown"`. `failed` is only for a confirmed non-delivery
     (Telegram answered with an error before accepting). A timeout or dropped connection
     after the request was sent may have been delivered: leave the operation `executing`
     so the reconciler sees it (and parks the run) instead of marking it `failed`, which
     would let a later attempt send it again. `_real_send_card` returns `False` for both
     cases today, so `send` must return three outcomes (sent / not sent / unknown).
  2. Register a reconciler with `register_reconciler("notify_telegram", fn)` that returns
     "unknown" (Telegram cannot be queried), so an interrupted send parks the run for a person
     instead of resending.
  3. Do NOT change the three call sites in this task; only provide `send_once` and its tests.
     Wiring them is task B4.
- Test: `tests/test_notify_once.py`: outside a lease `send` is called every time; inside a
  held lease a replayed call (same occurrence) does not call `send`; a different text calls it;
  two identical messages sent on purpose in one step (occurrences `#0` and `#1`) are both sent.
  Build the lease like `tests/test_qa_regression_incident.py` does.
- Done when: tests pass. Ask a human before B4 (it touches `telegram_bot.py` call paths).

### B4. Wire `send_once` into the Telegram call sites (after B3, with human OK) — DONE in PR #2146 (approved by the owner 2026-12-18)
- Done through `packages/runs/notify_telegram.py`; each site branches only inside a run. `pytest tests/ -k telegram --ignore=tests/test_langfuse_otel_export.py` (the ignored file needs `opentelemetry`, not installed locally): 172 passed before and 172 after.
- Original task:
- Wrap each send in B3's list with `send_once("telegram", chat_id, text, _post)`. Behaviour
  outside runs must be byte-for-byte unchanged (CLAUDE.md rule 1): run
  `python -m pytest -q tests/ -k telegram` before and after and paste both.

### B5. Bounty GitHub writes in the ledger — DONE in PR #2146
- Done: `packages/runs/write_once.py`, `GitHubClient.create_issue` / `comment` branch inside a run; reconcilers registered on import. Tests: `tests/test_bounty_github_write_once.py`. Note: the hunter runs from `.github/scripts/bounty_hunt.py`, outside any run, so this path is not used yet.
- Original task:
- Same pattern as B3 for `packages/bounty/github_client.py` methods `create_issue` and
  `comment` (only inside a held lease). The reconciler for `create_issue` can search the repo
  for an issue with the same title created after the op's `started_at` and return
  "committed" when found; `comment` returns "unknown".
- Test with `httpx.MockTransport` (pattern: `tests/test_local_inference.py`).

### B6. Bind a denial to the approval record too — DONE in PR #2146
- `composition_approvals.decided` and the worker's composer gate now read the approval
  record (`bound_decision`): a denial counts only from a `denied` record for this action.

### B7. Verify crash recovery on a real MongoDB — DONE (PR #2156)
- Result: all 17 `[mongo_live]` cases passed against CI's `mongo:7` service (run 50444391066), recorded in `docs/runbooks/worker-recovery.md`. The live harness accepts only a local `MONGO_URL`. Next, in its own PR: propose turning `RUNS_RECOVERY_ENABLED` on by default.
- Done (2026-12-19): `open_pair("mongo_live")` in `tests/_runs_backends.py` (two real Motor clients on a fresh database at `settings.mongo_url`, skipped when no MongoDB answers), and the `pair` fixture in `tests/test_runs_worker.py` now runs every two-worker test on SQLite and on `mongo_live` (marked `live`). Without MongoDB: 17 passed, 17 skipped.
- Original task:
- Why: Mongo recovery is only tested against a fake; `RUNS_RECOVERY_ENABLED` stays off.
- Note: setting env vars does not help. `tests/test_run_lease_backends.py` uses
  `FakeMotorDb` and `tests/test_runs_worker.py` uses SQLite (`tests/_runs_backends.py`
  `open_pair`), whatever `STORAGE_BACKEND` says. Passing them proves nothing about Mongo.
- Do: start MongoDB locally (`docker run -d -p 27017:27017 mongo:7`). Add a `"mongo"` case
  to `open_pair` in `tests/_runs_backends.py` that opens two real Motor clients on a fresh
  database (skip the test when MongoDB is not reachable, marked `@pytest.mark.live`), and
  parametrize the two-worker recovery tests in `tests/test_runs_worker.py` over it. Read
  the connection string the way the app does (`MONGO_URL`, read in
  `packages/config/settings.py`); do not add a new env read.
- Done when: results are written into `docs/runbooks/worker-recovery.md`. Only then propose
  turning `RUNS_RECOVERY_ENABLED` on by default, in its own PR.

### B9. A resolution path for runs parked with `uncertain_side_effect` (review of PR #2146) — DONE in PR #2146
- Done as `POST /api/runs/{run_id}/operations/{op_id}/resolve` and `packages/runs/operation_resolution.py`. Deviation: no `RunApprovals` record is opened for the park. An approval record expires and the generic approve route would read it as a step approval; the operation ledger is the record instead (`resolver`, `remote_not_done_at`, event `operation_resolved`). The "terminated" report is a reconciler's raw `not_done` answer from one not declared `repeat_safe`. Tests: `tests/test_runs_worker.py`, `tests/test_runs_control_api.py`.
- Original task:
- Why: recovery parks a root whose operation may or may not have happened
  (`waiting_reason=uncertain_side_effect`). Nothing can resume it: `waiting_step()` only
  accepts `approval:` reasons and composition roots have no task for `/retry`. Today the
  operator can only cancel it (runbook `docs/runbooks/worker-recovery.md`).
- Do: when `CompositionWorker._recover` parks, open a `RunApprovals` record with target
  `{"kind": "uncertain_operation", "op_id": ...}`. Add `POST /api/runs/{run_id}/operations/{op_id}/resolve`
  (admin, Pydantic body `{"happened": bool, "note": str}`) that commits the operation
  (`happened=true`) or fails it (`happened=false`, so the step may run again).
  Refuse `happened=false` (409) unless a reconciler that reads the remote side has reported
  the operation as terminated (did not and will not happen). Neither signal alone is proof:
  a newer lease token shows the old holder lost the lease, not that its call stopped, and a
  passed `op_deadline` is only the local timeout, while the remote service can still
  complete the request after it. Without a reconciler for the operation's kind the only
  choices are `happened=true` or cancelling the run. `happened=true` may be accepted at any
  time. It records the
  decision, and lets `runnable()` return `"approval_decided"` for this reason. Never resume
  on cancel or deadline.
- Test: park via the existing `test_an_uncertain_side_effect_parks_the_root_for_a_person`,
  resolve both ways, assert the step runs again only for `happened=false`, and that
  `happened=false` without a reconciler's terminated report is refused with 409: before
  `op_deadline`, after it, and when a newer lease token exists while the old call is still
  in flight (hold the old call open in the test).

### B10. Re-check an uncertain operation at its deadline (review of PR #2146) — DONE in PR #2146
- Done: `ReconcileResult.recheck_at`, `CompositionWorker._defer_recovery` (event `recovery_deferred`). The test uses a registered reconciler rather than the QA publish reconciler. The task-bound `RecoveryService` still parks on `too_early`, as before.
- Original task:
- Why: a worker can die after the side effect but before `ledger.commit`. If the takeover
  happens before the operation deadline, `_reconcile_executing` returns `unknown` ("the old
  holder may still be inside the call") and the run is parked for a person, although the
  reconciler could decide once the deadline passes.
- Do: in `CompositionWorker._recover`, when every non-final outcome is "too early" (not a
  real `unknown` from a reconciler), do not park: set `not_before = op_deadline` on the root
  and leave it `recovering` so the next scan reconciles again. Only a reconciler answer of
  `unknown` parks. Dispatch rules this needs (today neither holds): (a) `runnable()` returns
  `"abandoned"` for a `recovering` root only when `not_before` is unset or has passed; (b)
  the claim of a `recovering` root goes through `_recover` (reconciliation) before
  `_execute`. Do not use `retrying` for this: the `retry_due` path calls `_execute` without
  `_recover`, so the operation would never be reconciled. Test with the QA publish reconciler: file present with the
  right digest after the deadline → committed, not republished.

### B11. Make the demo's kill land inside a model request (review of PR #2146) — DONE in PR #2146 (option b)
- Done: the demo waits for the root cause child to be running, then prints whether a model request was in flight at the kill (measured), instead of claiming it.
- Original task:
- Why: `scripts/demo_durable_qa.py` kills the worker after it sees a
  `model_request_started` event. That event is written just before the call and stays
  after it, so the kill can land before the request was sent or between requests, while the
  demo prints that it killed the worker inside a model call.
- Do: either (a) add a test-only hook in `_ask_model` that, when a demo env flag read in
  `packages/config/` is set, writes `model_request_in_flight` and blocks until the parent
  kills the process, or (b) narrow the printed claim to "killed during the root_cause step"
  and synchronize on the step's child run being `running`. Prefer (b) unless (a) is cheap.

### B12. Bind plain approvals to the workflow too: DONE in PR #2146
- Decision events carry `workflow_identity`; `composition_approvals.plain_decision` (used by
  `Composer._recorded_decision` and `decided()`) accepts only the current identity, and a
  stale one opens a new `approval_requested` once. The passed-gate marker and delivered
  decisions are bound too (`gate_identity`, `action_hash`). Tests:
  `tests/test_runs_review_round5.py`. Not covered: a root started directly with
  `Composer.start()` has no registered workflow, so its identity is `None` and a decision
  without one still matches. There is no workflow behind it to change; such callers bind
  their own approvals.

### B13. Make a finished child's usage charge recoverable (review of PR #2146) — DONE in PR #2146
- Done: usage stored with the child's result; every counter increment carries its own once-only marker (`increment(..., set_=)`). Test: `tests/test_runs_child_charge_recovery.py`.
- Original task:
- Why: `Composer._run_child` charges a child's usage to the root (`_charge`) only after the
  child reached `SUCCEEDED`. A worker that stops between the two loses that usage for good:
  recovery finds the child terminal, returns `_recorded_result`, and never charges it. A
  root can then finish with `spent_tokens` below what its children used, and a
  `max_tokens` cap can be passed without failing the run.
- Do: store the child's usage on its record together with `step_result` (one fenced
  write), and give the charge an idempotency key (the child's `run_id`): record
  `charged_children` on the root with a conditional update, or add usage through
  `store.runs.increment` with `expect` on a "not yet charged" marker. Then, in
  `_exec_task` when `child.is_terminal` and the root has not charged it, apply the stored
  usage before returning the recorded result. Never charge before the dedupe key is
  written, or a retry double charges.
- Test: a child returns 10 tokens under `max_tokens=5`; stop the worker after the child's
  terminal write and before the charge (monkeypatch `_charge` to raise once); recover;
  assert the root's `spent_tokens == 10` and the run fails on the cap, and that a second
  recovery pass does not charge again.

### B8. Embedding model recommendation
- `GET /api/providers/local-status` suggests `ollama pull nomic-embed-text` for the embedding
  role on the operator's PC. Nothing to code; the operator decides whether to pull it.

---

## Not planned (decided)
- A2A adapter: no caller needs it (`docs/local-first-autonomy.md`).
- Temporal / DBOS: ADR only (`docs/adr/durable-execution-engine.md`).
- Email: the repo sends no email today (no SMTP or mail API client was found), so there is
  nothing to ledger.
