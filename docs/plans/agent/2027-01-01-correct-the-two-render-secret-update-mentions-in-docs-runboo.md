# Plan: Correct the two Render secret-update mentions in docs/runbooks/credential-rotation.md to point at the Altare console (server → Environment) while keeping the GitHub Actions secrets instructions, and p

Written by the agent on 2027-01-01; the PR is reviewed against it.

## Files that change
- `docs/runbooks/credential-rotation.md`
- `tests/test_credential_rotation_runbook.py`

## Order of work
1. Read docs/runbooks/credential-rotation.md and edit ONLY the step 1 (ADMIN_PASSWORD) and step 3 (GH_TOKEN/GITHUB_TOKEN) lines that tell the owner to update secrets in Render so they point at the Altare console (server → Environment). Leave every other line, including the GitHub Actions secrets instructions, byte-identical. In the same step add tests/test_credential_rotation_runbook.py, which reads the runbook file relative to the repo root and asserts: the string 'Render' no longer occurs on those two secret-update lines (i.e. the runbook contains 'Altare console' and 'server' '→' 'Environment' wording), and the GitHub Actions secrets section is still present. Follow the fixture/style conventions in ENGINEERING_STANDARDS.md and CLAUDE.md rules 30-33. Done when: `pytest tests/test_credential_rotation_runbook.py` passes and `pytest -x` is green; `grep -n Render docs/runbooks/credential-rotation.md` shows no secret-update instructions pointing at Render; `git diff docs/runbooks/credential-rotation.md` shows only the two intended lines changed and the GitHub Actions section untouched.

## Risks
- Previous runs edited a private copy, so the file may still say Render — the step must read the current file first and use exact single-match SEARCH blocks.
- A docs-only change is not verified by rule 49 unless a test asserts the file content, hence the new test file.
- Over-editing: any incidental change to other lines in the runbook fails the 'change nothing else' requirement.
