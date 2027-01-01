"""R12: the planner sees more of a long page and says how much it read.

fetch_url.py used to cap the text at 6,000 chars and write no coverage. The
planner could not tell a short page from the first part of a long one, and
could claim that nothing was missing. Now the cap is 24,000 chars, the output
file records the whole length and how much was read, the plan states that
count, and a completeness claim on a partial read fails the quality gate.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / ".github" / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


fu = _load("fetch_url")
sys.path.insert(0, str(SCRIPTS))
gen = _load("generate_context")
rules = _load("context_rules")


def test_fetch_limit_was_raised() -> None:
    assert fu.MAX_SOURCE_CHARS >= 24_000


def test_long_page_is_cut_and_marked_partial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "note_content.txt"
    long_text = "Long article paragraph. " * 1500  # 36,000 chars
    monkeypatch.setattr(fu, "TARGET", "https://example.com/long")
    monkeypatch.setattr(fu, "OUT_FILE", str(out))
    monkeypatch.setattr(
        fu, "fetch", lambda url, timeout=30: (f"<html><body>{long_text}</body></html>", url, 200)
    )
    fu.main()

    written = out.read_text()
    meta = gen._parse_source_meta(written)
    assert meta["total_chars"] > len(long_text) - 5  # trailing whitespace is stripped
    assert f"Source length: {meta['total_chars']} chars" in written
    assert f"Source read: {fu.MAX_SOURCE_CHARS} chars (partial - the rest was not read)" in written
    body = written.split("\n\n", 1)[1]
    assert len(body) == fu.MAX_SOURCE_CHARS
    assert meta["read_chars"] == fu.MAX_SOURCE_CHARS
    assert meta["partial"] is True


def test_short_page_is_marked_full(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "note_content.txt"
    short_text = "Short article paragraph. " * 40
    monkeypatch.setattr(fu, "TARGET", "https://example.com/short")
    monkeypatch.setattr(fu, "OUT_FILE", str(out))
    monkeypatch.setattr(
        fu, "fetch", lambda url, timeout=30: (f"<html><body>{short_text}</body></html>", url, 200)
    )
    fu.main()

    meta = gen._parse_source_meta(out.read_text())
    assert meta["partial"] is False
    assert meta["read_chars"] == meta["total_chars"]


def test_plan_states_how_much_was_read() -> None:
    block = gen._build_grounding_block({
        "url": "https://example.com/long",
        "source_fetched": True,
        "source_chars": 24_000,
        "source_total_chars": 51_234,
        "source_partial": True,
    })
    assert "read 24,000 of 51,234 chars" in block
    assert "partial" in block
    assert "the rest was not read" in block


def test_prompt_tells_the_model_coverage_and_r15() -> None:
    msg = gen._build_user_message(
        "1", "quick-note:https://example.com/long", "", [], "ctx",
        "Source URL: https://example.com/long\n\nbody", [],
        {"read_chars": 24_000, "total_chars": 51_234, "partial": True},
    )
    assert "read 24,000 of 51,234 characters of the page" in msg
    assert "the rest was NOT read" in msg
    assert "contains nothing else or that nothing is missing" in msg


def _good_result() -> dict:
    return {
        "title": "feat: use the fetch limit from one place",
        "source_summary": (
            "The linked page is a long guide about HTTP readers and how a reader "
            "reports status errors while reading a web page, with examples of good "
            "and bad reader output."
        ),
        "verdict": "reject",
        "verdict_reason": "The page describes generic HTTP behaviour; nothing maps onto this platform.",
        "prompt": "Considered and ruled out: this is generic reading advice, not an agency design.",
        "todos": [],
        "relevant_files": [],
        "risk_flags": [],
        "notes": "",
    }


def test_partial_read_clean_result_passes() -> None:
    violations = rules.validate(
        _good_result(), source_fetched=True, repo_root=REPO_ROOT, partial_read=True
    )
    assert violations == [], [str(v) for v in violations]


@pytest.mark.parametrize(
    "claim",
    [
        "Nothing is missing from the page.",
        "The article says nothing else in the page is needed.",
        "We read the whole source before planning.",
        "The guide was read in full.",
    ],
)
def test_partial_read_flags_a_completeness_claim(claim: str) -> None:
    result = _good_result() | {"notes": claim}
    violations = rules.validate(
        result, source_fetched=True, repo_root=REPO_ROOT, partial_read=True
    )
    assert "R15" in {v.rule for v in violations}


def test_a_full_read_allows_normal_wording() -> None:
    result = _good_result() | {"notes": "The guide was read in full."}
    violations = rules.validate(
        result, source_fetched=True, repo_root=REPO_ROOT, partial_read=False
    )
    assert "R15" not in {v.rule for v in violations}
