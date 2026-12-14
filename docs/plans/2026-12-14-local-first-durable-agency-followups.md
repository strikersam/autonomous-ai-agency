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
- Do: in the dashboard, Settings → Platform controls → `PROVIDER_PRIVACY_MODE` →
  `local_first_free_cloud` (or Providers → Brain & Routing → "Where model calls may go").
- Done when: `GET /api/providers/policy` on the deploy returns
  `"privacy_mode": "local_first_free_cloud"`.

### A2. Decide CI autofix paid use
- Why: `.github/scripts/provider_policy.py` now needs `PROVIDER_PRIVACY_MODE=explicit_paid`
  as a repository variable as well as allow-paid before CI autofix calls a paid model.
- Do: either set the repo variable `PROVIDER_PRIVACY_MODE=explicit_paid`, or leave it unset
  (CI autofix then uses free providers only).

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

### B1. Show run storage durability in the Doctor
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

### B2. Redact numeric secrets in composition dispatch payloads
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

### B3. Put Telegram sends in the operation ledger when they run inside a run
- Why: a recovered run can send the same Telegram message twice. Sends happen in
  `services/pr_approval_gate.py::_real_send_card`, `telegram_service.py` (`_notify_telegram`),
  and `telegram_bot.py` (`_send_message_with_id`, `_send_keyboard`).
- Scope for this task: only sends that happen while a composition step holds a lease, i.e.
  when `packages.runs.worker.current_lease()` is not `None`. Outside a run: no change.
- Do:
  1. New module `packages/runs/notify_once.py` with
     `async def send_once(kind: str, target: str, text: str, send: Callable[[], Awaitable[bool]]) -> bool`.
     If `current_lease()` is `None`: `return await send()`. Otherwise follow the pattern of
     `publish_once` in `packages/runs/reference_workflows/qa_regression_incident.py`:
     digest = sha256 of `f"{kind}|{target}|{text}"`; skip (return True) if a committed op with
     that digest exists for the run; else `OperationLedger.begin(...)` with the lease token,
     call `send()`, then commit on True / fail on False.
  2. Register a reconciler with `register_reconciler("notify_telegram", fn)` that returns
     "unknown" (Telegram cannot be queried), so an interrupted send parks the run for a person
     instead of resending.
  3. Do NOT change the three call sites in this task; only provide `send_once` and its tests.
     Wiring them is task B4.
- Test: `tests/test_notify_once.py`: outside a lease `send` is called every time; inside a
  held lease the second identical call does not call `send`; a different text calls it.
  Build the lease like `tests/test_qa_regression_incident.py` does.
- Done when: tests pass. Ask a human before B4 (it touches `telegram_bot.py` call paths).

### B4. Wire `send_once` into the Telegram call sites (after B3, with human OK)
- Wrap each send in B3's list with `send_once("telegram", chat_id, text, _post)`. Behaviour
  outside runs must be byte-for-byte unchanged (CLAUDE.md rule 1): run
  `python -m pytest -q tests/ -k telegram` before and after and paste both.

### B5. Bounty GitHub writes in the ledger
- Same pattern as B3 for `packages/bounty/github_client.py` methods `create_issue` and
  `comment` (only inside a held lease). The reconciler for `create_issue` can search the repo
  for an issue with the same title created after the op's `started_at` and return
  "committed" when found; `comment` returns "unknown".
- Test with `httpx.MockTransport` (pattern: `tests/test_local_inference.py`).

### B6. Bind a denial to the approval record too
- Why: `composition_approvals.decided` accepts a bare `approval_denied` event. That fails safe
  (it only stops the run) but is not bound to the action hash.
- Do: in `decided`, when durable approvals are on, treat the run as denied only if a
  `RunApprovals` record for this step is in state `denied` (or the event carries its
  `approval_id`). Keep the bare event working when `RUNS_DURABLE_APPROVALS` is off.
- Test: add to `tests/test_runs_fleet_and_approvals.py`.

### B7. Verify crash recovery on a real MongoDB
- Why: Mongo recovery is only tested against a fake; `RUNS_RECOVERY_ENABLED` stays off.
- Do: start MongoDB locally (`docker run -d -p 27017:27017 mongo:7`), then run
  `tests/test_run_lease_backends.py` and `tests/test_runs_worker.py` with
  `STORAGE_BACKEND=mongo MONGO_URL=mongodb://localhost:27017` (`MONGO_URL` is read in `packages/config/settings.py`; check `STORAGE_BACKEND`
  in `packages/config/` first; do not guess). Add `scripts/demo_durable_qa.py --backend mongo`
  only if the demo can be pointed at Mongo without new env reads.
- Done when: results are written into `docs/runbooks/worker-recovery.md`. Only then propose
  turning `RUNS_RECOVERY_ENABLED` on by default, in its own PR.

### B8. Embedding model recommendation
- `GET /api/providers/local-status` suggests `ollama pull nomic-embed-text` for the embedding
  role on the operator's PC. Nothing to code; the operator decides whether to pull it.

---

## Not planned (decided)
- A2A adapter: no caller needs it (`docs/local-first-autonomy.md`).
- Temporal / DBOS: ADR only (`docs/adr/durable-execution-engine.md`).
- Email: the repo sends no email today (no SMTP or mail API client was found), so there is
  nothing to ledger.
