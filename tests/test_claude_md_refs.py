"""A ``CLAUDE.md §N`` reference must point at a section CLAUDE.md has (ratchet)."""
from __future__ import annotations

import importlib.util
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _checker():
    spec = importlib.util.spec_from_file_location(
        "check_claude_md_refs", ROOT / "scripts" / "check_claude_md_refs.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repo_has_no_new_stale_references() -> None:
    assert _checker().main() == 0


def test_valid_sections_are_the_numbered_headings() -> None:
    mod = _checker()
    assert mod.valid_sections("## 1. A\n### x\n## 2. B\n## Intro\n") == {"1", "2"}


def test_missing_and_dotted_sections_are_stale() -> None:
    mod = _checker()
    files = {
        "a.py": "see CLAUDE.md §2 and CLAUDE.md §0 and CLAUDE.md §14.5",
        "b.md": "CLAUDE.md section 9",
        "c.md": "CLAUDE.md §1 only",
    }
    assert mod.stale_refs(files, frozenset({"1", "2"})) == {
        ("a.py", "§0"), ("a.py", "§14.5"), ("b.md", "§9"),
    }


def test_new_stale_reference_fails_and_baseline_tolerates_old(tmp_path, monkeypatch, capsys) -> None:
    mod = _checker()
    (tmp_path / "CLAUDE.md").write_text("## 1. Rules\n")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "BASELINE", tmp_path / "baseline.txt")
    monkeypatch.setattr(
        mod, "tracked_text_files", lambda: {"old.md": "CLAUDE.md §0", "new.md": "CLAUDE.md §7"}
    )
    (tmp_path / "baseline.txt").write_text("# c\nold.md\t§0\n")
    assert mod.main() == 1
    out = capsys.readouterr().out
    assert "new.md cites CLAUDE.md §7" in out
    assert "old.md cites" not in out
    (tmp_path / "baseline.txt").write_text("old.md\t§0\nnew.md\t§7\ngone.md\t§3\n")
    assert mod.main() == 0
    assert "gone.md" in capsys.readouterr().out


def test_baseline_ignores_comments_and_blank_lines(tmp_path) -> None:
    mod = _checker()
    path = tmp_path / "b.txt"
    path.write_text("# hi\n\nx.py\t§0\n")
    assert mod.read_baseline(path) == {("x.py", "§0")}
    assert mod.read_baseline(tmp_path / "missing.txt") == set()


def test_backticked_and_linked_forms_are_matched() -> None:
    mod = _checker()
    files = {"a.md": "(`CLAUDE.md` §0) and [CLAUDE.md](CLAUDE.md) §7 and CLAUDE.md §1"}
    assert mod.stale_refs(files, frozenset({"1"})) == {("a.md", "§0"), ("a.md", "§7")}
