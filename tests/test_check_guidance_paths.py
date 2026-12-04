"""Tests for scripts/check_guidance_paths.py."""
from __future__ import annotations

import importlib.util
import pathlib

_SPEC = importlib.util.spec_from_file_location(
    "check_guidance_paths",
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "check_guidance_paths.py",
)
mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mod)


def test_candidates_skip_urls_globs_placeholders_and_bare_words():
    text = (
        "`agent/loop.py` [doc](docs/a.md#x) `https://x.io/a/b.py` `tests/test_*.py` "
        "`<dir>/f.py` `pytest` `CLAUDE.md` `agent/loop.py`"
    )
    assert mod.candidate_paths(text) == ["agent/loop.py", "docs/a.md"]


def test_missing_paths_flags_only_absent_files(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "real.md").write_text("x")
    (tmp_path / "AGENTS.md").write_text("See `docs/real.md` and `docs/gone.md`.")
    assert mod.missing_paths("AGENTS.md", tmp_path) == ["docs/gone.md"]


def test_missing_file_is_not_an_error(tmp_path):
    assert mod.missing_paths("CLAUDE.md", tmp_path) == []


def test_repo_guidance_has_no_stale_paths():
    assert mod.main() == 0


def test_markdown_links_with_titles_are_candidates(tmp_path):
    text = '[a](docs/gone.md "Guide") [b](docs/real.md \'T\')'
    assert mod.candidate_paths(text) == ["docs/gone.md", "docs/real.md"]
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "real.md").write_text("x")
    (tmp_path / "AGENTS.md").write_text(text)
    assert mod.missing_paths("AGENTS.md", tmp_path) == ["docs/gone.md"]


def test_report_counts_only_inspected_files(tmp_path, capsys):
    (tmp_path / "AGENTS.md").write_text("nothing to check")
    assert mod.main(tmp_path) == 0
    out = capsys.readouterr().out
    assert "1 files checked" in out and "3 skipped (absent)" in out


def test_markdown_links_with_parenthesized_titles_are_candidates(tmp_path):
    # GFM also allows a link title in parentheses: [x](docs/a.md (Title)).
    text = "[a](docs/gone.md (Guide)) [b](docs/real.md (T))"
    assert mod.candidate_paths(text) == ["docs/gone.md", "docs/real.md"]
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "real.md").write_text("x")
    (tmp_path / "CLAUDE.md").write_text(text)
    assert mod.missing_paths("CLAUDE.md", tmp_path) == ["docs/gone.md"]
