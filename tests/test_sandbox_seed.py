"""A sandbox is seeded even when the workspace is not a git repository.

Production agents saw an empty workspace (``list_files`` and ``search_code``
returned ``[]``): seeding relied on ``git ls-files``, the deployed app directory
is not a git repo, and the caller carried on with an empty sandbox.
"""
from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

from runtimes.adapters.internal_agent import InternalAgentAdapter
from runtimes.adapters.workspace_baseline import _git
from services import sandbox_seed as seed
from services.sandbox_seed import pack_seed


def _names(tar_bytes: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
        return set(tar.getnames())


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "README.md").write_text("hi\n", encoding="utf-8")
    (ws / "node_modules" / "dep").mkdir(parents=True)
    (ws / "node_modules" / "dep" / "index.js").write_text("//\n", encoding="utf-8")
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "mod.pyc").write_bytes(b"\x00")
    return ws


def test_a_non_git_workspace_is_still_seeded(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    tar_bytes, count = seed.pack_seed(str(ws))
    names = _names(tar_bytes)
    assert {"pkg/mod.py", "README.md"} <= names
    assert count == len(names)
    assert not any(n.startswith(("node_modules", "__pycache__")) for n in names)


def test_a_git_workspace_seeds_tracked_files_only(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    _git(str(ws), "init", "-q")
    _git(str(ws), "add", "README.md")
    tar_bytes, count = seed.pack_seed(str(ws))
    assert _names(tar_bytes) == {"README.md"} and count == 1


def test_an_empty_workspace_yields_no_seed(tmp_path: Path) -> None:
    ws = tmp_path / "empty"
    ws.mkdir()
    assert seed.pack_seed(str(ws)) == (b"", 0)


def test_links_are_packed_as_links_and_outside_content_is_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("OUTSIDE", encoding="utf-8")
    ws = _workspace(tmp_path)
    os.symlink(str(outside), str(ws / "leak.txt"))
    os.symlink(str(ws / "missing"), str(ws / "dangling.txt"))
    tar_bytes, _ = seed.pack_seed(str(ws))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
        leak = tar.getmember("leak.txt")
        assert leak.issym(), "a link must be stored as a link, not as its target's content"
        assert tar.getmember("dangling.txt").issym()
    assert b"OUTSIDE" not in tar_bytes


def test_oversized_files_are_skipped(tmp_path: Path, monkeypatch) -> None:
    ws = _workspace(tmp_path)
    (ws / "big.bin").write_bytes(b"0" * 2048)
    monkeypatch.setattr(seed, "_MAX_FILE_BYTES", 1024)
    assert "big.bin" not in _names(seed.pack_seed(str(ws))[0])


def test_the_walk_is_bounded(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "many"
    ws.mkdir()
    for i in range(12):
        (ws / f"f{i:02d}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(seed, "_MAX_FILES", 5)
    assert len(seed.list_seed_files(str(ws))) == 5


async def test_seed_from_worktree_packs_off_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import threading

    from services.e2b_sandbox import E2BSandboxSession

    ws = _workspace(tmp_path)
    loop_thread = threading.get_ident()
    seen: dict[str, object] = {}

    def fake_pack(path: str) -> tuple[bytes, int]:
        seen["thread"] = threading.get_ident()
        return b"", 0

    monkeypatch.setattr(seed, "pack_seed", fake_pack)
    session = E2BSandboxSession.__new__(E2BSandboxSession)
    monkeypatch.setattr(E2BSandboxSession, "is_open", property(lambda self: True))
    assert await session.seed_from_worktree(str(ws)) is False
    assert seen["thread"] != loop_thread, "packing must not run on the event loop thread"
    await asyncio.sleep(0)


_SENSITIVE = (
    ".env", ".env.production", "prod.env", "server.pem", "tls.key", "id_rsa", "credentials.json",
    ".data/agency.db", ".data/providers.json", "chat_history.db", "state.sqlite3", ".instance_id",
)


def _sensitive_workspace(tmp_path: Path) -> Path:
    ws = _workspace(tmp_path)
    for rel in _SENSITIVE:
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SECRET", encoding="utf-8")
    return ws


def test_a_walk_never_packs_secrets_or_runtime_state(tmp_path: Path) -> None:
    """A sandbox is a third-party service: these files must not leave the host."""
    ws = _sensitive_workspace(tmp_path)
    tar_bytes, _ = seed.pack_seed(str(ws))
    names = _names(tar_bytes)
    assert {"pkg/mod.py", "README.md"} <= names
    leaked = sorted(n for n in names if n in _SENSITIVE or n.startswith(".data"))
    assert leaked == [], f"sensitive files packed for the sandbox: {leaked}"
    assert b"SECRET" not in tar_bytes


def test_tracked_secrets_are_dropped_too(tmp_path: Path) -> None:
    ws = _sensitive_workspace(tmp_path)
    _git(str(ws), "init", "-q")
    _git(str(ws), "add", "-A", "-f")
    names = _names(seed.pack_seed(str(ws))[0])
    assert "README.md" in names
    assert not [n for n in names if n in _SENSITIVE or n.startswith(".data")]


def test_a_git_repo_with_nothing_tracked_seeds_nothing(tmp_path: Path) -> None:
    ws = _sensitive_workspace(tmp_path)
    _git(str(ws), "init", "-q")
    assert seed.pack_seed(str(ws)) == (b"", 0)


def test_odd_filenames_survive_git_listing(tmp_path: Path) -> None:
    ws = tmp_path / "odd"
    ws.mkdir()
    (ws / "caf\u00e9 notes.txt").write_text("x", encoding="utf-8")
    _git(str(ws), "init", "-q")
    _git(str(ws), "add", "-A")
    assert "caf\u00e9 notes.txt" in _names(seed.pack_seed(str(ws))[0])


def test_the_task_copy_and_its_baseline_leave_secrets_behind(tmp_path: Path) -> None:
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    ws = _sensitive_workspace(tmp_path)
    path, tmp = InternalAgentAdapter._create_worktree(str(ws), "task-secret")
    try:
        assert path != str(ws)
        copied = {str(p.relative_to(path)) for p in Path(path).rglob("*") if p.is_file() and ".git" not in p.parts}
        assert "README.md" in copied
        assert not [n for n in copied if n in _SENSITIVE or n.startswith(".data")], copied
        assert b"SECRET" not in seed.pack_seed(path)[0]
    finally:
        InternalAgentAdapter._remove_worktree(str(ws), path, tmp)


def test_is_excluded_matches_any_path_component() -> None:
    from runtimes.adapters.workspace_baseline import is_excluded

    assert is_excluded(".data/checkpoints/x.json")
    assert is_excluded("sub/dir/.env.local")
    assert is_excluded("a/b/app.db-wal")
    assert not is_excluded("pkg/database.py")
    assert not is_excluded("docs/environment.md")
    assert not is_excluded(".agency/harness-history.jsonl")


_MORE_SECRETS = (
    ".ssh/id_ed25519", "id_ecdsa", ".aws/credentials", ".netrc", ".npmrc", ".pypirc",
    ".git-credentials", "cert.pfx", "keystore.jks", "service-account.json", "token.json",
    "config/secrets.yaml", ".ENV", "Server.PEM", "v.db3", "w.sqlite-journal", "z.DB",
)


def test_more_secret_formats_and_any_letter_case_are_dropped(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    for rel in _MORE_SECRETS:
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("SECRET", encoding="utf-8")
    tar_bytes, _ = seed.pack_seed(str(ws))
    assert b"SECRET" not in tar_bytes
    assert not [n for n in _names(tar_bytes) if n in _MORE_SECRETS]


def test_tracked_env_templates_are_still_seeded(tmp_path: Path) -> None:
    """Dropping .env.example made an agent's new copy overwrite the real one."""
    ws = _workspace(tmp_path)
    (ws / ".env.example").write_text("VAR=\n", encoding="utf-8")
    (ws / ".env.backend-secrets.example").write_text("X=\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET", encoding="utf-8")
    _git(str(ws), "init", "-q")
    _git(str(ws), "add", "-A", "-f")
    names = _names(seed.pack_seed(str(ws))[0])
    assert {".env.example", ".env.backend-secrets.example"} <= names
    assert ".env" not in names


def test_the_task_copy_keeps_env_templates_and_tracks_them(tmp_path: Path) -> None:
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    ws = _workspace(tmp_path)
    (ws / ".env.example").write_text("VAR=\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET", encoding="utf-8")
    path, tmp = InternalAgentAdapter._create_worktree(str(ws), "task-template")
    try:
        assert (Path(path) / ".env.example").is_file()
        assert not (Path(path) / ".env").exists()
        tracked = seed._git_tracked(path) or []
        assert ".env.example" in tracked and ".env" not in tracked
    finally:
        InternalAgentAdapter._remove_worktree(str(ws), path, tmp)


def test_the_seed_has_a_total_byte_budget(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "big"
    ws.mkdir()
    for i in range(6):
        (ws / f"f{i}.bin").write_bytes(b"x" * 1000)
    monkeypatch.setattr(seed, "_MAX_SEED_BYTES", 2500)
    tar_bytes, count = seed.pack_seed(str(ws))
    assert count == 2 and len(_names(tar_bytes)) == 2


def test_a_walk_keeps_directory_links_as_links(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    os.symlink("pkg", str(ws / "src"))
    tar_bytes, _ = seed.pack_seed(str(ws))
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as tar:
        assert tar.getmember("src").issym()
        assert "src/mod.py" not in tar.getnames(), "the link is recorded, not walked into"


def test_database_sidecars_are_dropped_for_every_extension(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    sidecars = [f"state.{ext}{tail}" for ext in ("db", "db3", "sqlite", "sqlite3") for tail in ("-wal", "-shm", "-journal")]
    for name in sidecars:
        (ws / name).write_text("SECRET", encoding="utf-8")
    tar_bytes, _ = seed.pack_seed(str(ws))
    assert b"SECRET" not in tar_bytes and not [n for n in _names(tar_bytes) if n in sidecars]


def test_templates_survive_a_gitignore_that_hides_them(tmp_path: Path) -> None:
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    ws = _workspace(tmp_path)
    (ws / ".gitignore").write_text(".env*\n", encoding="utf-8")
    (ws / ".env.example").write_text("VAR=\n", encoding="utf-8")
    (ws / ".env").write_text("SECRET", encoding="utf-8")
    path, tmp = InternalAgentAdapter._create_worktree(str(ws), "task-ignored-template")
    try:
        tracked = seed._git_tracked(path) or []
        assert ".env.example" in tracked and ".env" not in tracked
        assert ".env.example" in _names(seed.pack_seed(path)[0])
    finally:
        InternalAgentAdapter._remove_worktree(str(ws), path, tmp)


def test_the_task_copy_drops_database_sidecars_too(tmp_path: Path) -> None:
    """The copy path and the seed path share one exclusion list; check the copy itself."""
    from runtimes.adapters.internal_agent import InternalAgentAdapter

    ws = _workspace(tmp_path)
    sidecars = [f"state.{ext}{tail}" for ext in ("db", "db3", "sqlite", "sqlite3") for tail in ("", "-wal", "-shm", "-journal")]
    for name in sidecars:
        (ws / name).write_text("SECRET", encoding="utf-8")
    path, tmp = InternalAgentAdapter._create_worktree(str(ws), "task-sidecars")
    try:
        assert path != str(ws)
        copied = {p.name for p in Path(path).rglob("*") if p.is_file()}
        assert "README.md" in copied
        assert not [n for n in sidecars if n in copied], sorted(copied)
    finally:
        InternalAgentAdapter._remove_worktree(str(ws), path, tmp)


def _altare_app(tmp_path: Path) -> Path:
    """The app directory as Altare deploys it: no .git, the platform's own files beside ours."""
    app = tmp_path / "app"
    (app / ".altare" / "applogs").mkdir(parents=True)
    (app / ".altare" / "env").write_text("ADMIN_PASSWORD=hunter2")
    (app / ".altare" / "applogs" / "1.log").write_text("log")
    os.mkfifo(app / ".altare" / "log.fifo")
    docs = app / ".Codex" / "skills" / "repowise-intelligence" / "intelligence" / "documentation"
    docs.mkdir(parents=True)
    (docs / "generated.md").write_text("doc")
    (app / "services").mkdir()
    (app / "services" / "a.py").write_text("x = 1")
    return app


def test_altares_env_file_never_reaches_a_sandbox(tmp_path: Path) -> None:
    """2026-12-23: every sandbox got .altare/env, the deployment's secrets."""
    data, _ = pack_seed(str(_altare_app(tmp_path)))
    assert _names(data) == {"services/a.py"}


def test_a_task_on_altare_runs_in_a_copy_without_the_platforms_files(tmp_path: Path) -> None:
    """The log pipe failed the copy, so tasks ran in the live app directory."""
    app = _altare_app(tmp_path)
    os.mkfifo(app / "services" / "other.fifo")
    path, tmp = InternalAgentAdapter._create_worktree(str(app), "t1")
    assert tmp is not None and path != str(app)
    with tmp:
        copied = {str(p.relative_to(path)) for p in Path(path).rglob("*") if ".git" not in p.parts and not p.is_dir()}
        assert copied == {"services/a.py"}
        assert _names(pack_seed(path)[0]) == {"services/a.py"}


def test_a_walk_skips_pipes(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x")
    os.mkfifo(tmp_path / "p")
    assert _names(pack_seed(str(tmp_path))[0]) == {"a.py"}


def test_a_link_to_a_secret_is_left_out_of_copies_and_seeds(tmp_path: Path) -> None:
    app = _altare_app(tmp_path)
    (app / "services" / "notes.txt").symlink_to(app / ".altare" / "env")
    (app / "services" / "b.py").symlink_to("a.py")
    wanted = {"services/a.py", "services/b.py"}
    assert _names(pack_seed(str(app))[0]) == wanted
    path, tmp = InternalAgentAdapter._create_worktree(str(app), "t2")
    assert tmp is not None
    with tmp:
        assert not os.path.lexists(os.path.join(path, "services", "notes.txt"))
        assert _names(pack_seed(path)[0]) == wanted


def test_tracked_generated_pages_are_not_seeded(tmp_path: Path) -> None:
    (tmp_path / ".Codex").mkdir()
    (tmp_path / ".Codex" / "page.md").write_text("x")
    (tmp_path / "a.py").write_text("x")
    _git(str(tmp_path), "init", "-q")
    _git(str(tmp_path), "add", "-Af")
    assert _names(pack_seed(str(tmp_path))[0]) == {"a.py"}


def test_a_link_out_of_the_workspace_into_a_secret_folder_is_left_out(tmp_path: Path) -> None:
    app = tmp_path / ".data" / "app"
    app.mkdir(parents=True)
    (tmp_path / ".data" / "env").write_text("TOKEN=x")
    (tmp_path / "shared.txt").write_text("x")
    (app / "a.py").write_text("x")
    (app / "same.py").symlink_to("a.py")
    (app / "secret.txt").symlink_to(tmp_path / ".data" / "env")
    (app / "shared.txt").symlink_to(tmp_path / "shared.txt")
    wanted = {"a.py", "same.py", "shared.txt"}
    assert _names(pack_seed(str(app))[0]) == wanted
    path, tmp = InternalAgentAdapter._create_worktree(str(app), "t3")
    assert tmp is not None
    with tmp:
        assert set(os.listdir(path)) - {".git"} == wanted
