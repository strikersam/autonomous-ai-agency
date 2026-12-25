# Plan: Add tests/test_setup_local_models.py whose every assertion is derived from the real behaviour of setup_local_models.py, and record the change in the changelogs.

Written by the agent on 2026-12-25; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `docs/changelog.md`
- `setup_local_models.py`
- `tests/conftest.py`
- `tests/test_setup_local_models.py`

## Order of work
1. Read setup_local_models.py end to end (find it at repo root; confirm with list_files/search_code if the path differs) and record the exact contract of each function/method: constructor signature and real default values for every field (do NOT assume repo_path defaults to Path.cwd() while a fixture overrides it), which subprocess function each code path uses (Popen vs run/call/check_output) and how many calls start_services actually makes, the exact printed message strings for the 'already running' paths, the real default model name used when config is missing, the return type of the model-scanning function (str vs pathlib.Path), and any time-based polling/timeout loop with its sleep call. Also read conftest.py and an existing test under tests/ for the established fixture, mock-patching and pytest-asyncio conventions, and confirm the module's importable name (top-level script vs package). Write down each planned assertion next to the source line that justifies it before writing any test. Done when: Every function in setup_local_models.py has a listed contract entry (signature, defaults, subprocess call type and count, exact output strings, timeout/sleep behaviour) traced to a source line; import name and fixture conventions confirmed.
2. Create tests/test_setup_local_models.py containing only tests whose assertions come from step 1's traced contracts: default-construction test asserting the module's real defaults (and testing Path.cwd() default on a fresh instance, not one with a fixture-overridden repo_path); a Popen-call test asserting the true call count for start_services; health-check/timeout tests that patch the exact name the module looks up (patch where it is used, not the stdlib guess) and drive the loop deterministically by patching the module's own sleep/clock rather than relying on real elapsed time; a scan/detect test that asserts only what the source's glob or filter really produces, dropping any case that depends on unverified directory shapes; and 'already running' tests asserting the exact strings the source prints via capsys. Keep all subprocess, network and filesystem touching paths mocked. Then add the matching byte-identical entry under `## [Unreleased]` in BOTH CHANGELOG.md and docs/changelog.md (rule 34 parity) describing the added test coverage, and confirm the file ends on a complete import/statement with no duplicated field or test definitions. Done when: `pytest tests/test_setup_local_models.py -v` collects with zero errors and all tests pass; no test reaches the network or spawns a real process; docs/changelog.md and CHANGELOG.md entries are byte-identical below the header comment.

## Risks
- Repeated failure mode: assertions that assume behaviour (defaults, single vs double Popen, printed strings, return types) instead of the module's real behaviour.
- Patch target mismatch: patching subprocess at the stdlib name may not affect a module that did `from subprocess import Popen`.
- A timeout/polling test can hang or flake if it uses real sleeps instead of patching the module's sleep/clock.
- Changelog parity violation if only docs/changelog.md is edited.
- pytest-asyncio may mis-treat module-scope fixtures if the test file defines a fixture named like a module attribute.
