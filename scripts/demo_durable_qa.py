"""scripts/demo_durable_qa.py — kill a real worker mid run and watch the run finish anyway.

Local and controlled: one SQLite file under ``.data/demo-durable-qa/``, synthetic
storefront data, no credentials, no network beyond the local model server.

    python scripts/demo_durable_qa.py run                      # local model (Ollama)
    python scripts/demo_durable_qa.py run --mode deterministic # no model, labelled as such

What ``run`` does, with real processes:
  1. submits ``reference.qa_regression_incident`` to the run store;
  2. starts worker process w1 and waits until the root cause step's child run is
     ``running`` (in local mode: and it has started its first model request);
  3. kills w1 (``Popen.kill``: no cleanup runs, its lease is not released). The kill
     lands during the root cause step; whether a model request was in flight at that
     moment is measured (started versus completed requests) and printed, not assumed;
  4. starts worker process w2, which waits out w1's lease, reconciles side effects,
     takes the run over and resumes it, reusing every finished step;
  5. approves the publish step as an operator (``--auto-approve``, or answers a prompt);
  6. checks: run succeeded, steps finished before the kill ran once, the report was
     published exactly once, and which model answered. Exit 1 when a check fails.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import subprocess  # nosec B404 - list form only, fixed interpreter and this script
import sys
import time
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

log = logging.getLogger("qwen-proxy")
DEMO_DIR = ROOT / ".data" / "demo-durable-qa"
BEFORE_KILL = ("intake", "triage", "correlate", "evidence")


def _stores(db_path: Path) -> tuple[Any, Any]:
    from packages.runs.store import RunStore
    from packages.storage.sqlite import SQLiteStore

    db = SQLiteStore(str(db_path))
    return db, RunStore(db)


_PUBLISH_TIMEOUT_S = 10.0  # the operation timeout publish_once asks the ledger for
_MIN_TTL_S = 20.0  # renewed every ttl/3: 2/3 of the TTL (>10s) is left at any moment

async def worker_main(args: argparse.Namespace) -> None:
    """One worker process: tick until killed (or SIGTERM / Ctrl-C)."""
    # Writes, for this worker process only: the demo's privacy mode, and takeover of a
    # dead worker's run (RUNS_RECOVERY_ENABLED, off by default) is what it demonstrates.
    os.environ["PROVIDER_PRIVACY_MODE"] = args.privacy_mode
    os.environ["RUNS_RECOVERY_ENABLED"] = "true"
    from packages.runs.lease import RunLease
    from packages.runs.reference_workflows import qa_regression_incident  # noqa: F401 - registers
    from packages.runs.worker import CompositionWorker

    db, store = _stores(Path(args.db))
    worker = CompositionWorker(store, lease=RunLease(db), worker_id=args.id, ttl_s=args.ttl,
                               renew_s=max(args.ttl / 3, 1))
    log.info("worker %s pid=%s on %s", args.id, os.getpid(), args.db)
    try:
        await worker.run_forever(asyncio.Event(), poll_s=0.5)
    finally:
        await db.close()


def _spawn(db: Path, wid: str, ttl: float, mode: str, logdir: Path) -> subprocess.Popen:
    out = open(logdir / f"{wid}.log", "w", encoding="utf-8")  # noqa: SIM115 - child owns it
    cmd = [sys.executable, str(Path(__file__).resolve()), "worker", "--db", str(db),
           "--id", wid, "--ttl", str(ttl), "--privacy-mode", mode]
    return subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, cwd=str(ROOT))  # nosec B603


async def _child(store: Any, root: str, phase: str) -> Any:
    for c in await store.list(parent_run_id=root, limit=100):
        if c.phase == f"step:{phase}":
            return c
    return None


async def _wait(desc: str, check, timeout: float) -> Any:
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = await check()
        if value:
            return value
        await asyncio.sleep(0.5)
    raise TimeoutError(f"timed out after {timeout:.0f}s waiting for {desc}")


async def _in_root_cause(store: Any, root: str, mode: str) -> bool:
    child = await _child(store, root, "root_cause")
    if child is None or child.state.value != "running":
        return False
    if mode == "deterministic":
        return True
    events = await store.list_events(child.run_id)
    return any(e.kind == "model_request_started" for e in events)


async def _requests_in_flight(store: Any, root: str) -> int | None:
    """Model requests started but not completed in the root cause step (None: no child)."""
    child = await _child(store, root, "root_cause")
    if child is None:
        return None
    kinds = [e.kind for e in await store.list_events(child.run_id, limit=1000)]
    return kinds.count("model_request_started") - kinds.count("model_request_completed")


async def _executions(store: Any, root: str) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for c in await store.list(parent_run_id=root, limit=100):
        for e in await store.list_events(c.run_id, limit=1000):
            if e.kind == "step_executed":
                out.setdefault(e.data["step"], []).append(e.data.get("pid"))
    return out


async def _model_calls(store: Any, root: str) -> list[dict[str, Any]]:
    child = await _child(store, root, "root_cause")
    if child is None:
        return []
    return [e.data for e in await store.list_events(child.run_id, limit=1000)
            if e.kind == "model_request_completed"]


async def _approve(store: Any, root: str, auto: bool) -> None:
    """Decide the approval the worker opened (bound to the finished steps' outputs)."""
    from packages.runs import composition_approvals

    pending = await _wait("the approval request",
                          lambda: composition_approvals.pending(store, root), 60)
    if not auto:
        answer = input("Approve publishing the QA report? [y/N] ").strip().lower()
        if answer != "y":
            raise SystemExit("not approved; the demo stops its workers and the run stays parked "
                             "in this demo's database. Run the demo again with --auto-approve.")
    await composition_approvals.decide(store, root, pending[0].approval_id, True, "operator:demo")


async def _kill_and_take_over(store: Any, db_path: Path, root: str, args: argparse.Namespace,
                              workdir: Path, procs: list) -> tuple[int, int]:
    """Start w1, kill it inside the root cause step, start w2 and wait for its takeover."""
    w1 = _spawn(db_path, "w1", args.ttl, args.privacy_mode, workdir)
    procs.append(w1)
    await _wait("w1 to reach the root cause step",
                lambda: _in_root_cause(store, root, args.mode), args.timeout)
    w1.kill()  # a hard kill: no finally blocks, no lease release
    w1.wait(10)
    before = await store.get(root)
    in_flight = await _requests_in_flight(store, root)
    where = ("no model request in flight" if not in_flight
             else f"{in_flight} model request(s) in flight")
    if args.mode == "deterministic":
        where = "deterministic mode, no model"
    print(f"[demo] killed w1 (pid {w1.pid}) during the root_cause step ({where}); run state "
          f"{before.state.value}, lease owner {before.lease_owner}")
    w2 = _spawn(db_path, "w2", args.ttl, args.privacy_mode, workdir)
    procs.append(w2)
    await _wait("w2 to recover the run", lambda: _event(store, root, "run_recovered"),
                args.ttl * 4 + 30)
    print("[demo] w2 recovered the run after w1's lease expired")
    return w1.pid, w2.pid


async def run_main(args: argparse.Namespace) -> int:
    """The orchestration; returns the process exit code."""
    from packages.runs.lease import RunLease
    from packages.runs.operations import OperationLedger
    from packages.runs.reference_workflows import qa_regression_incident as qa
    from packages.runs.worker import CompositionWorker

    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    workdir = DEMO_DIR / stamp
    workdir.mkdir(parents=True, exist_ok=False)  # never share a database with another run
    db_path = workdir / "runs.db"
    db, store = _stores(db_path)
    procs: list[subprocess.Popen] = []
    try:
        submitter = CompositionWorker(store, lease=RunLease(db), worker_id="submitter")
        payload = {"mode": args.mode, "model": args.model,
                   "hold_s": 20 if args.mode == "deterministic" else 0}
        run = await submitter.submit(qa.WORKFLOW, payload, idempotency_key=f"demo-{stamp}")
        root = run.run_id
        print(f"[demo] run {root} submitted ({args.mode}); store {db_path}")

        pid1, pid2 = await _kill_and_take_over(store, db_path, root, args, workdir, procs)
        await _wait("the approval step", lambda: _state_is(store, root, "waiting_for_approval"),
                    args.timeout)
        print("[demo] run parked for approval (no worker holds it)")
        await _approve(store, root, args.auto_approve)
        final = await _wait("the run to finish", lambda: _finished(store, root), args.timeout)

        summary = await _summary(store, OperationLedger(store), root, final, pid1, pid2,
                                 qa.OUTBOX / f"{root}.json", args.mode)
        (workdir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(json.dumps(summary, indent=2))
        print(f"[demo] {'PASS' if summary['ok'] else 'FAIL'}; details in {workdir}")
        return 0 if summary["ok"] else 1
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(10)
        await db.close()


async def _event(store: Any, root: str, kind: str) -> bool:
    return any(e.kind == kind for e in await store.list_events(root, limit=1000))


async def _state_is(store: Any, root: str, state: str) -> bool:
    run = await store.get(root)
    return run is not None and run.state.value == state


async def _finished(store: Any, root: str) -> Any:
    run = await store.get(root)
    return run if run is not None and run.is_terminal else None


async def _summary(store: Any, ledger: Any, root: str, final: Any, pid1: int, pid2: int,
                   outbox: Path, mode: str) -> dict[str, Any]:
    execs = await _executions(store, root)
    ops = [o for o in await ledger.list(root) if o.tool == "qa_publish_report"]
    calls = await _model_calls(store, root)
    checks = {
        "run_succeeded": final.state.value == "succeeded",
        "recovered_by_another_process": final.recovery_history[-1:] != [] and
        final.recovery_history[-1].get("from_worker") == "w1",
        "steps_before_kill_ran_once": all(len(execs.get(s, [])) == 1 for s in BEFORE_KILL),
        "steps_before_kill_ran_in_w1": all(execs.get(s, [None])[0] == pid1 for s in BEFORE_KILL),
        "published_exactly_once": [o.state.value for o in ops] == ["committed"],
        "report_on_disk": outbox.is_file(),
        "model_answered" if mode == "local" else "labelled_deterministic":
            bool(calls) if mode == "local" else "deterministic (no model)" in outbox.read_text(
                encoding="utf-8") if outbox.is_file() else False,
    }
    return {"ok": all(checks.values()), "run_id": root, "mode": mode, "worker_pids":
            {"w1_killed": pid1, "w2": pid2}, "checks": checks, "step_executions":
            {k: len(v) for k, v in sorted(execs.items())}, "model_calls": calls,
            "attempt": final.attempt, "recovery_history": final.recovery_history,
            "report": str(outbox)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("worker", help="(internal) run one worker process")
    w.add_argument("--db", required=True)
    w.add_argument("--id", required=True)
    r = sub.add_parser("run", help="run the kill-and-recover demo")
    r.add_argument("--mode", choices=("local", "deterministic"), default="local")
    r.add_argument("--model", default="qwen3.6:35b-a3b", help="an installed Ollama model")
    r.add_argument("--auto-approve", action="store_true")
    r.add_argument("--timeout", type=float, default=900)
    for p in (w, r):
        p.add_argument("--ttl", type=float, default=20, help="lease TTL seconds (at least 20)")
        p.add_argument("--privacy-mode", default="local_only",
                       choices=("local_only", "local_first_free_cloud", "explicit_paid"))
    args = parser.parse_args()
    if args.ttl < _MIN_TTL_S:
        parser.error(f"--ttl must be at least {_MIN_TTL_S:.0f}s: publishing the report needs "
                     f"more than {_PUBLISH_TIMEOUT_S:.0f}s of lease left")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.cmd == "worker":
        asyncio.run(worker_main(args))
        return 0
    return asyncio.run(run_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
