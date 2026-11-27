"""Two YAML parses the stall watchdog caught on the event loop (2026-11-16).

* ``packages/config/code_mode_connectors.py`` re-parsed its connectors file on
  every agent run's prompt build; it is now cached by modification time.
* ``packages/llm/config.py`` parsed the LLM catalogue on the first routing call
  after each boot; the server now warms it in a thread during startup.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from packages.config import code_mode_connectors as cmc


def _write(path: Path, names: list[str]) -> None:
    body = "connectors:\n" + "".join(f"  - name: {n}\n    enabled: false\n" for n in names)
    path.write_text(body)


def test_the_connectors_file_is_parsed_once_until_it_changes(tmp_path, monkeypatch) -> None:
    cmc._YAML_CACHE.clear()
    path = tmp_path / "c.yaml"
    _write(path, ["a"])
    calls: list[Path] = []
    real = cmc._parse_yaml_file
    monkeypatch.setattr(cmc, "_parse_yaml_file", lambda p: calls.append(p) or real(p))

    assert [e["name"] for e in cmc._load_yaml(path)] == ["a"]
    assert [e["name"] for e in cmc._load_yaml(path)] == ["a"]
    assert len(calls) == 1, "an unchanged file must not be parsed again"

    _write(path, ["a", "b"])
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert [e["name"] for e in cmc._load_yaml(path)] == ["a", "b"]
    assert len(calls) == 2, "a changed file is read again"


def test_a_caller_cannot_corrupt_the_cached_entries(tmp_path) -> None:
    cmc._YAML_CACHE.clear()
    path = tmp_path / "c.yaml"
    _write(path, ["a"])
    first = cmc._load_yaml(path)
    first[0]["name"] = "mutated"
    first.append({"name": "extra"})
    assert [e["name"] for e in cmc._load_yaml(path)] == ["a"]


def test_a_missing_file_still_reads_as_no_connectors(tmp_path) -> None:
    cmc._YAML_CACHE.clear()
    assert cmc._load_yaml(tmp_path / "absent.yaml") == []


def test_the_server_warms_the_llm_config_off_the_loop() -> None:
    src = Path(__file__).resolve().parent.parent.joinpath("backend", "server.py").read_text(encoding="utf-8")
    lifespan = src[src.index("async def lifespan("):]
    lifespan = lifespan[: lifespan.index("start_background_services(")]
    assert re.search(r"asyncio\.to_thread\(_llm_get_config\)", lifespan), (
        "the LLM config must be parsed in a thread during startup, not on the first routing call"
    )
