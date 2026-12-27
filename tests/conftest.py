"""Pytest configuration for the backend test suite.

Mongo availability
------------------
The CI job provides a real mongo:7 service (see .github/workflows/ci.yml).
Tests that exercise the full database path simply run against it.

If you're running locally WITHOUT MongoDB, set::

    SKIP_DB_TESTS=1 pytest -x

and any test decorated with ``@pytest.mark.requires_db`` will be skipped.

The ``client`` fixture connects to the real database — it does not patch
``get_db()``.  Mocking at the ``get_db()`` level (for unit tests) is the
responsibility of individual tests, not the shared fixture.

Admin password
--------------
Set ``ADMIN_PASSWORD`` in Render environment variables (single source of truth).
For local development the conftest sets a session-stable default so tests pass
without manual env-var configuration.  Individual test files MUST NOT hardcode
a fallback — read ``os.environ["ADMIN_PASSWORD"]`` directly.
"""
from __future__ import annotations

import os
import secrets
import tempfile
from collections.abc import Iterator
from pathlib import Path

# ── Single source of truth for admin password ────────────────────────────────
# MUST run before ANY import that touches backend.server (which reads
# ADMIN_PASSWORD at module level).  Set via Render env var; conftest provides
# a session-stable random fallback for local dev.

if not os.environ.get("ADMIN_PASSWORD"):
    os.environ["ADMIN_PASSWORD"] = "test-" + secrets.token_hex(20)

# ── Single source of truth for the admin identity ────────────────────────────
# Pin ADMIN_EMAIL for the whole session, for the same reason as the password
# above: `backend/server.py` resolves it once at import, so anything that
# changes the env afterwards splits the admin identity in two. A test module
# doing `os.environ.setdefault("ADMIN_EMAIL", ...)` at import time used to do
# exactly that — seed_admin() seeded the address the server captured, while
# every module imported later re-read the env and tried to log in as a
# different one, yielding a 401 that read like a password failure. conftest
# imports first, so pinning it here makes any later setdefault a no-op.
os.environ.setdefault("ADMIN_EMAIL", "admin@llmrelay.local")

# Enable test-only endpoints (e.g. /api/admin/seed) gated behind TESTING=true
os.environ.setdefault("TESTING", "true")

# ── Keep the test process free of live background loops ───────────────────────
# The 24×7 CEO Agency loop (agent/agency.py) runs in a daemon thread that calls
# time.sleep(tick); when a test patches time.sleep (a shared module attribute),
# that thread spins under the no-op mock and pollutes timing assertions in
# unrelated tests (e.g. the exponential-backoff sleep-count check in
# test_autonomous_agency_e2e). Unit tests must be hermetic, so disable the loop
# process-wide; tests that exercise the loop itself call _start_ceo_agency directly.
# The inference privacy mode defaults to local_first_free_cloud in production code. The suite's
# existing router tests exercise cloud providers against fakes and predate the mode, so
# they run under explicit_paid, which filters nothing (the legacy behaviour; the paid
# gates they assert still apply). tests/test_inference_policy.py sets every mode itself.
os.environ.setdefault("PROVIDER_PRIVACY_MODE", "explicit_paid")
os.environ.setdefault("AGENCY_CEO_ENABLED", "false")
# Disable self-bootstrap in tests — the /api/autonomy/status endpoint calls
# ensure_self_company() which triggers onboarding + specialist provisioning,
# interfering with unit tests that mock the DB and assert exact call counts.
os.environ.setdefault("SELF_BOOTSTRAP_ENABLED", "false")

# ── Keep the web lifespan from starting the background service stack ──────────
# `TestClient(app)` runs the FastAPI lifespan, which (when RUN_BACKGROUND_IN_WEB
# is not "false") calls start_background_services() → TaskDispatcher + the 24×7
# autonomy loops (improvement / self-heal / log-monitor / trend-watcher). Those
# spawn asyncio tasks and daemon threads that outlive the per-test event loop and
# race its teardown, producing intermittent "RuntimeError: Event loop is closed"
# / "coroutine AgentScheduler.hydrate was never awaited" failures in the e2e
# tests (flaky "Test (Python 3.13)"). Tests that exercise these services start
# them directly (e.g. test_background_services / test_autonomy_bootstrap) or set
# the flag explicitly, so disabling the lifespan auto-start here is safe.
os.environ.setdefault("RUN_BACKGROUND_IN_WEB", "false")
# Dispatcher sizing reads the process-wide brain failover registry, which
# earlier tests leave populated (and cooling). Keep dispatcher tests hermetic;
# tests/test_dispatcher_provider_capacity.py exercises the sizing directly.
os.environ.setdefault("TASK_SLOTS_PER_PROVIDER", "0")
# Auto-refine is on in production; keep unrelated agent-loop tests from writing
# .agency/harness.md into the checkout. tests/test_harness_spec.py opts in itself.
os.environ.setdefault("HARNESS_SPEC_AUTO_REFINE", "false")
# Durable-state mirroring is off by default so unrelated tests write no rows; the
# persistence tests opt in explicitly (rule 32).
os.environ.setdefault("AGENCY_STATE_PERSISTENCE_ENABLED", "false")
# Per-agent memory reads/writes the storage backend on every task; off unless a
# test opts in (tests/test_agent_memory.py injects an in-memory store).
os.environ.setdefault("AGENT_MEMORY_ENABLED", "false")

# ── NOTE: STORAGE_BACKEND is deliberately NOT pinned here ────────────────────
# Pinning it to sqlite looks tempting — `db/__init__.py`'s own docstring calls
# sqlite "the default for dev / CI" — and it does fix the
# ServerSelectionTimeoutError that tests hit with no Mongo reachable. But it
# hangs the suite: routing every test through SQLiteStore leaves an unclosed
# aiosqlite connection whose `_connection_worker_thread` is non-daemon and
# blocks on its queue forever, with no atexit handler to reap it. The tests all
# finish, then the process never exits — locally that is `timeout` killing it;
# in CI it is a job with no `timeout-minutes` burning up to GitHub's 360-minute
# ceiling. Measured: master's `Run tests` step is 3m27s, the sqlite-pinned one
# was still going at 51 minutes.
#
# The real defect was never the backend default — it was that
# `agency-cycle.yml` and `continuous-improvement.yml` ran pytest with no Mongo
# service while `ci.yml` had one all along, so the autonomous loop saw failures
# the PR gate never did. Both workflows now declare the same `mongo:7` service,
# which fixes it where it broke without changing what the suite runs on.

# ── Memory kernel: a fresh directory per test session ────────────────────────
# `voice/memory_kernel.py` binds `_DATA_DIR` at *import* time:
#     _DATA_DIR = Path(os.environ.get("MEMORY_KERNEL_DIR", ".data/memory"))
# so `tmp_kernel`'s `monkeypatch.setenv` only wins when that fixture happens to
# trigger the module's first import. Under the full suite an earlier test
# imports it first, the kernel binds to the repo-local `.data/memory`, and
# stored facts survive between runs: `test_memory_reinforcement` saw
# reinforcement_count 2 on a fresh checkout and 4 on the next run. CI never hit
# it (every run is a fresh clone) but a second local `pytest` did — the exact
# red the pre-push hook blocks on. Pinning a per-session temp dir here beats the
# import race, since conftest is imported before any test module.
os.environ.setdefault(
    "MEMORY_KERNEL_DIR", tempfile.mkdtemp(prefix="memory-kernel-")
)

# ── Now safe to import backend modules that read ADMIN_PASSWORD ──────────────

import pytest
from fastapi.testclient import TestClient

from backend.server import app as backend_app


# ─── markers ──────────────────────────────────────────────────────────────────

def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "requires_db: mark test as requiring a live MongoDB connection",
    )


def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    if not os.environ.get("SKIP_DB_TESTS"):
        return  # CI always has Mongo — run everything
    skip_db = pytest.mark.skip(reason="SKIP_DB_TESTS=1 — no MongoDB available")
    for item in items:
        if "requires_db" in item.keywords:
            item.add_marker(skip_db)



# ─── Legacy workflow mode for tests (Phase 2 deprecation guard) ──────────
# By default, ALL tests run in legacy mode so AgentRunner.run(),
# Agency.run_cycle(), MultiAgentSwarm.run() etc. work without patching
# every test individually.  Tests that need orchestrator mode explicitly
# override via monkeypatch.setattr + importlib.reload.

import pytest  # noqa: E402 — re-import for fixture decorator clarity


@pytest.fixture(autouse=True)
def _set_legacy_workflow_mode(monkeypatch):
    """Default all tests to legacy workflow mode (Phase 2 compatibility).

    Only patches WORKFLOW_MODE so ``is_legacy_mode()`` returns True naturally.
    Tests that need orchestrator mode can override via
    ``monkeypatch.setattr("...WORKFLOW_MODE", "orchestrator")``.
    """
    monkeypatch.setattr(
        "services.workflow_orchestrator.WORKFLOW_MODE", "legacy"
    )


# ─── fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
def client() -> TestClient:
    """Function-scoped TestClient for backend.server — used by backend-specific tests.

    Uses the context-manager form so the ASGI lifespan (startup/shutdown) and
    the underlying anyio event loop stay alive for the entire test.  This is
    required for background asyncio tasks (e.g. agent jobs dispatched via
    asyncio.create_task) to survive beyond a single HTTP response — without it,
    the portal is torn down after each request and background tasks are
    cancelled immediately.

    **Motor event-loop binding (root cause of the flaky ``test_auth_me_regression``
    CI failure).** The MongoStore singleton (created on the first ``get_db()``
    call during lifespan startup) holds a motor ``AsyncIOMotorClient`` that
    binds to whatever event loop was current when it was instantiated. With a
    function-scoped fixture, each test gets a new TestClient → new portal →
    new event loop, but the motor client is still bound to the FIRST test's
    (now-closed) loop. The next ``get_db().users.find_one(...)`` then raises
    ``RuntimeError: Event loop is closed``.

    Fix: ``reset_store()`` is called before each TestClient enters its lifespan,
    so motor's client is recreated + bound to THIS test's event loop. The
    ``reset_store()`` helper in ``db/__init__.py`` now also clears the motor
    client + db singletons in ``db.mongo_store`` (not just the ``_store``
    wrapper), so the next ``get_db()`` call creates a fresh
    ``AsyncIOMotorClient`` on the current loop.

    The admin user and indexes are seeded by ``ensure_bootstrap`` before the
    first request.  Tests that need to simulate a DB outage must mock
    ``get_db()`` *within* the test body, not in this fixture.
    """
    # Reset the store singleton so motor binds to THIS test's event loop.
    # Without this, a motor client created during a prior test's lifespan
    # stays cached and raises RuntimeError: Event loop is closed.
    try:
        from db import reset_store
        reset_store()
    except Exception:
        pass  # SQLite backend or import order — no singleton to reset

    with TestClient(backend_app) as c:
        yield c


@pytest.fixture
def wiki_client() -> TestClient:
    """TestClient with ``raise_server_exceptions=False`` for integration tests.

    Tests using this fixture should guard against unconfigured auth
    environments by checking login status and calling ``pytest.skip()``
    if the backend is not set up.

    Note: this is a SEPARATE TestClient instance from the session-scoped
    ``client`` fixture — it does NOT share the session event loop. Tests
    that need motor/DB access should use ``client`` instead; ``wiki_client``
    is for integration tests that don't need a live DB connection.
    """
    return TestClient(backend_app, raise_server_exceptions=False)


# ── Brain-policy fixtures (shared across test_brain_config_api.py,
#    test_unit5_ui_provider_surface.py, and any future test that needs
#    an admin-authed TestClient against the brain endpoints). ────────────────


@pytest.fixture
def app_client(monkeypatch, tmp_path):
    """A TestClient with the auth dependency overridden + a clean brain store.

    Always authed as admin by default; individual tests can override.
    Patches ``get_current_user`` and ``get_optional_user`` so the brain
    PATCH endpoint's ``_user_or_service_token`` dependency sees the admin
    identity. Mocks the Mongo ``app_settings`` collection so each test
    starts fresh (no persisted brain config).
    """
    import packages.ai.brain_config as mod
    monkeypatch.setattr(mod, "_store", None)
    monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "test.db"))

    from backend.server import app, get_current_user, get_optional_user
    from unittest.mock import AsyncMock, MagicMock
    admin_dict = {
        "_id": "admin-1", "email": "admin@example.com", "role": "admin",
    }
    app.dependency_overrides[get_current_user] = lambda: admin_dict
    app.dependency_overrides[get_optional_user] = lambda: admin_dict
    # Mock Mongo collection so we don't depend on a live DB.
    db = MagicMock()
    db.app_settings = MagicMock()
    db.app_settings.find_one = AsyncMock(return_value=None)
    db.app_settings.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    db.users = MagicMock()
    db.users.find_one = AsyncMock(return_value=None)
    db.sessions = MagicMock()
    db.tasks = MagicMock()

    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture
def non_admin_client(monkeypatch, tmp_path):
    """A TestClient authenticated as a non-admin user."""
    import packages.ai.brain_config as mod
    monkeypatch.setattr(mod, "_store", None)
    monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "test.db"))

    from backend.server import app, get_current_user, get_optional_user
    user_dict = {"_id": "user-1", "email": "user@example.com", "role": "user"}
    app.dependency_overrides[get_current_user] = lambda: user_dict
    app.dependency_overrides[get_optional_user] = lambda: user_dict
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture
def unauth_client(monkeypatch, tmp_path):
    """A TestClient where get_current_user raises 401 (no auth)."""
    import packages.ai.brain_config as mod
    monkeypatch.setattr(mod, "_store", None)
    monkeypatch.setenv("SQLITE_DB_PATH", str(tmp_path / "test.db"))

    from fastapi import HTTPException
    from backend.server import app, get_current_user, get_optional_user

    async def _raise():
        raise HTTPException(status_code=401, detail="Not authenticated")
    app.dependency_overrides[get_current_user] = _raise
    app.dependency_overrides[get_optional_user] = lambda: None
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()

@pytest.fixture(autouse=True)
def _isolate_brain_data_layer(request, monkeypatch):
    """Session-wide autouse: stub out any DB reads that go through
    backend.server.get_db(). Ensures ALL tests that fire up the FastAPI
    lifespan see an empty Mongo for app_settings, preventing state leak
    that previously failed tests/test_brain_config_api.py.

    Skipped for tests that use the real ``client`` fixture: those boot the
    full lifespan against a REAL store and seed a real admin user via
    ``ensure_bootstrap``, so replacing ``get_db`` with a fake whose
    ``users.find_one`` returns ``None`` would 401 every admin login (e.g.
    tests/test_activity_logs.py). The ``app_client`` fixture that
    test_brain_config_api.py uses provides its own ``app_settings`` stub, so
    the isolation this fixture adds is still applied there.
    """
    import os
    if os.environ.get("SKIP_FAKE_DB") == "1":
        return
    if "client" in request.fixturenames:
        return
    from unittest.mock import AsyncMock, MagicMock
    db = MagicMock()
    db.app_settings = MagicMock()
    db.app_settings.find_one = AsyncMock(return_value=None)
    db.app_settings.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    db.users = MagicMock()
    db.users.find_one = AsyncMock(return_value=None)
    db.sessions = MagicMock()
    db.tasks = MagicMock()

    def _fake_get_db():
        return db
    monkeypatch.setattr("backend.server.get_db", _fake_get_db)


@pytest.fixture(autouse=True)
def _isolate_operator_provider_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Keep the suite out of the developer's real operator-state database.

    ``services/brain_failover.py`` reads two settings from ``SQLITE_PATH`` on the
    dispatch hot path — the per-provider kill switch and the paid-provider policy
    — and **writes** the kill switch there. Two things went wrong without this:

    1. The suite wrote into the real ``.data/agency.db``. That file was found
       holding ``provider_disabled:p1``, where ``p1`` is a stub provider id from
       ``tests/test_provider_enable_disable.py`` — so running the tests had been
       switching off providers in a developer's actual configuration.
    2. Redirecting the path alone is not enough, which is the subtler half. Both
       reads are cached for 5-10 s, so a test that read the real database left
       ``allow_paid=True`` in ``_PAID_CACHE`` and every test for the next ten
       seconds inherited it regardless of its own ``SQLITE_PATH``. That is what
       made ``test_paid_providers_skipped_by_default`` fail only in a full run,
       and only on a machine where the Providers UI had ever enabled paid
       providers. The caches must be dropped per test, not just the path.
    """
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "operator-state.db"))
    try:
        import services.brain_failover as bf
    except ImportError:  # pragma: no cover — module always importable in-repo
        yield
        return
    bf.reset_kv_state()
    yield
    bf.reset_kv_state()


@pytest.fixture(autouse=True)
def _clear_discovered_models() -> Iterator[None]:
    """Drop the per-provider model listings between tests.

    ``packages/ai/model_discovery`` caches in a module global for six hours, and
    the dispatcher consults it when ordering model attempts. A list left behind
    by one test silently changes which model the next one tries.
    """
    import packages.ai.model_discovery as md
    md.reset_cache()
    yield
    md.reset_cache()


@pytest.fixture(autouse=True)
def _restore_privacy_mode(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Keep the startup's fail-closed privacy override out of local runs.

    Without MongoDB (the local pre-push run, ``SKIP_DB_TESTS=1``), app startup
    cannot read the stored platform controls and applies
    ``PROVIDER_PRIVACY_MODE=local_only`` to ``os.environ``
    (``control_overrides.apply_from_db``). Tests that boot the app then saw every
    cloud provider blocked, and the value leaked into later tests
    (``test_bedrock_provider.py``, ``test_brain_availability_doctor.py``). CI's
    fresh MongoDB holds no stored controls, so app-booting tests read them as empty too,
    and the env is restored after each test either way.
    """
    import packages.config.control_overrides as co

    if os.environ.get("SKIP_DB_TESTS") and "client" in request.fixturenames:
        async def _no_stored_controls() -> dict[str, str]:
            return {}

        monkeypatch.setattr(co, "read_overrides", _no_stored_controls)

    env_before = os.environ.get("PROVIDER_PRIVACY_MODE")
    applied_before, loaded_before = dict(co._applied), co._loaded_once
    yield
    if env_before is None:
        os.environ.pop("PROVIDER_PRIVACY_MODE", None)
    else:
        os.environ["PROVIDER_PRIVACY_MODE"] = env_before
    co._applied.clear()
    co._applied.update(applied_before)
    co._loaded_once = loaded_before


@pytest.fixture(autouse=True)
def _no_live_ollama_model_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the router's installed-model lookup off a real local Ollama.

    ``packages/ai/ollama_models`` asks ``/api/tags`` which models are installed
    and rewrites Ollama candidates to match; on a machine running Ollama that
    would make router tests depend on what the developer has pulled."""
    import packages.ai.ollama_models as om
    monkeypatch.setattr(om, "lookup_enabled", False)
    om.clear_cache()

@pytest.fixture(autouse=True)
def _pin_auto_disable_reprobe_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin PROVIDER_AUTO_DISABLE_REPROBE_HOURS to its default so an ambient value
    (0 makes auto-disables permanent) cannot change what disable-store tests see."""
    from packages.config import settings

    monkeypatch.setenv("PROVIDER_AUTO_DISABLE_REPROBE_HOURS", "6")
    monkeypatch.setattr(settings, "provider_auto_disable_reprobe_hours_raw", "6")


@pytest.fixture(autouse=True)
def _clear_sandbox_quota_cooldowns() -> Iterator[None]:
    """Forget sandbox providers' quota cooldowns (services/sandbox_providers.py)."""
    from services import sandbox_providers

    sandbox_providers._cooling_until.clear()
    yield
    sandbox_providers._cooling_until.clear()


@pytest.fixture(autouse=True)
def _drop_company_store_made_by_test() -> Iterator[None]:
    """Forget a company store that a test created.

    Its MongoDB client stays bound to that test's event loop, so a later test
    reusing it (e.g. after the deep doctor scan ran under ``asyncio.run``) would
    get ``RuntimeError: Event loop is closed``."""
    import services.company_graph_store as graph_store

    before = graph_store._graph_store
    yield
    graph_store._graph_store = before


@pytest.fixture(autouse=True)
def _clear_checkpoint_mirror() -> Iterator[None]:
    """Forget mirrored agent checkpoints (packages/runs/checkpoints.py) between tests."""
    from packages.runs import checkpoints

    checkpoints.reset()
    yield
    checkpoints.reset()


@pytest.fixture(autouse=True)
def _clear_response_cache():
    """Clear the LRU+TTL response cache between tests to prevent cross-test contamination."""
    import packages.ai.response_cache as rc
    rc._cache.clear()
    rc._hits = 0
    rc._misses = 0
    yield
    rc._cache.clear()
    rc._hits = 0
    rc._misses = 0


def _stop_leaked_aiosqlite_workers() -> list:
    """Send the stop sentinel to aiosqlite connections the suite never closed.

    aiosqlite runs each connection on a non-daemon worker thread, so under
    ``STORAGE_BACKEND=sqlite`` a store dropped by ``reset_store()`` without
    ``close()`` keeps the interpreter alive after every test has passed.
    """
    try:
        import aiosqlite
    except ImportError:
        return []
    import gc

    stopped = []
    for obj in gc.get_objects():
        try:
            # gc can hand back dead weakref proxies; isinstance() on one raises
            # ReferenceError, and a cleanup hook must never fail a green run.
            if not isinstance(obj, aiosqlite.Connection) or not obj._thread.is_alive():
                continue
            obj.stop()
            stopped.append(obj._thread)
        except Exception:
            continue
    return stopped


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001 - pytest hook signature
    """Stop leaked aiosqlite workers, then report threads that will stop the
    interpreter from exiting.

    A suite can pass every test and still hang: a non-daemon thread blocked on
    a queue keeps the process alive after pytest returns. That is invisible in
    the test report — locally it looks like a slow run, and in CI the job has
    no ``timeout-minutes``, so it runs toward GitHub's 360-minute ceiling. It
    cost a full debugging cycle to find that a ``STORAGE_BACKEND=sqlite`` pin
    leaked an aiosqlite ``_connection_worker_thread`` this way.

    This prints rather than fails: the tests really did pass, and turning a
    clean run red here would be its own kind of lie. The banner is enough to
    make the next occurrence obvious instead of mysterious.
    """
    import sys
    import threading

    for worker in _stop_leaked_aiosqlite_workers():
        worker.join(timeout=2)
    lingering = [
        t for t in threading.enumerate()
        if not t.daemon and t is not threading.main_thread() and t.is_alive()
    ]
    if lingering:
        print(
            "\n[conftest] WARNING: %d non-daemon thread(s) still alive; the "
            "interpreter cannot exit until they finish: %s"
            % (len(lingering), ", ".join(sorted(t.name for t in lingering))),
            file=sys.stderr,
        )



@pytest.fixture
def hermetic_dns(monkeypatch):
    """Resolve public hostnames to a fixed public IP without touching DNS.

    Tests that exercise the SSRF guard (``unsafe_target_reason``) need a
    hostname such as ``example.com`` to resolve, but CI-only DNS made them fail
    in sandboxes with no resolver (rule 32: tests are hermetic). IP literals
    and ``localhost`` still go through the real resolver, so the
    private/loopback checks are exercised for real; ``*.invalid`` stays
    unresolvable.
    """
    import ipaddress
    import socket

    real = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        name = (host.decode() if isinstance(host, bytes) else str(host or "")).strip("[]")
        try:
            ipaddress.ip_address(name)
            return real(host, port, *args, **kwargs)
        except ValueError:
            pass
        if name in ("localhost", "") or name.endswith(".localhost"):
            return real(host, port, *args, **kwargs)
        if name.endswith(".invalid"):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return fake_getaddrinfo


@pytest.fixture(autouse=True)
def _clear_runtime_quarantine():
    """Runtime quarantine is process state; a refusal in one test must not
    disable a runtime for the next (services.e2b_sandbox now records it)."""
    from runtimes import quarantine

    quarantine.clear()
    yield
    quarantine.clear()


@pytest.fixture(autouse=True)
def _restore_brain_config_cache() -> Iterator[None]:
    """Put the process-wide BrainConfig store and its cache back after each test.

    Several tests assign ``brain_config._store`` (or prime its cache) directly.
    The agent loop's role resolver now honours a saved config at any cache age
    (packages/ai/brain_saved_roles.py), so a config leaked by one test would
    steer the models a later test resolves (rule 32: tests are hermetic).
    """
    import packages.ai.brain_config as brain_config
    from packages.ai import brain_saved_roles

    store = brain_config._store
    cache = getattr(store, "_cache", None)
    cache_at = getattr(store, "_cache_at", 0.0)
    yield
    brain_config._store = store
    if store is not None:
        store._cache, store._cache_at = cache, cache_at
    brain_saved_roles._refreshes.clear()


@pytest.fixture(autouse=True)
def _leave_the_real_temp_folders_alone(monkeypatch):
    """App startup clears old task folders; in tests it must not reach the machine's /tmp."""
    from runtimes.adapters import workspace_baseline

    monkeypatch.setattr(workspace_baseline, "_usual_temp_dirs", lambda: [])
