"""Doctor skill-file lint: reports only malformed SKILL.md files."""
from __future__ import annotations

from handlers.diagnostics import _check_skill_files

GOOD = "---\nname: good\ndescription: ok\n---\n# Good\n"


def _write(root, name, text):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(text, encoding="utf-8")


def test_only_malformed_skill_reported(tmp_path):
    _write(tmp_path, "good", GOOD)
    _write(tmp_path, "nofm", "# no frontmatter\n")
    _write(tmp_path, "badyaml", "---\nname: [unclosed\ndescription: x\n---\nbody\n")
    _write(tmp_path, "nodesc", "---\nname: x\n---\nbody\n")
    res = _check_skill_files(str(tmp_path))
    assert res["skills_found"] == 4
    reasons = {Path_name(b["path"]): b["reason"] for b in res["broken"]}
    assert set(reasons) == {"nofm", "badyaml", "nodesc"}
    assert reasons["badyaml"] == "invalid frontmatter yaml"
    assert "Error" not in str(res) and "line" not in reasons["badyaml"]


def Path_name(p: str) -> str:
    return p.rstrip("/").split("/")[-2]


def test_missing_dir_is_empty(tmp_path):
    assert _check_skill_files(str(tmp_path / "nope")) == {"skills_found": 0, "broken": []}


def test_repo_skills_all_parse():
    assert _check_skill_files()["broken"] == []


def test_dashes_inside_quoted_value_not_flagged(tmp_path):
    _write(tmp_path, "dashes", '---\nname: d\ndescription: "a --- b"\n---\nbody\n')
    _write(tmp_path, "unterminated", "---\nname: u\ndescription: x\nbody\n")
    res = _check_skill_files(str(tmp_path))
    assert [Path_name(b["path"]) for b in res["broken"]] == ["unterminated"]
