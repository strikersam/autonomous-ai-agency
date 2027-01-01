"""Guard docs/runbooks/credential-rotation.md wording for secret updates.

The owner-facing runbook must point at the Altare console (server \u2192 Environment)
for secret updates while still keeping the GitHub Actions secrets instruction.
"""

from pathlib import Path

RUNBOOK = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "runbooks"
    / "credential-rotation.md"
)


def _text():
    assert RUNBOOK.is_file(), f"missing runbook at {RUNBOOK}"
    return RUNBOOK.read_text(encoding="utf-8")


def _steps(text):
    """Return {'1': '...', '2': '...', ...} joined wrapped list items."""
    body = text.split("## What to rotate", 1)[1]
    body = body.split("## Guardrails already in place", 1)[0]
    steps = {}
    current = None
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            continue
        head = line.split(".", 1)[0] if "." in line.split("**")[0] else ""
        if len(head) == 1 and head.isdigit():
            current = head
            steps[current] = line
        elif current is not None:
            steps[current] += " " + line
    return steps


def test_admin_password_step_points_at_altare_console():
    step = _steps(_text())["1"]
    assert "ADMIN_PASSWORD" in step
    assert "Altare console" in step
    assert "server \u2192 Environment" in step
    assert "Render" not in step


def test_github_token_step_points_at_altare_console_and_keeps_actions_secrets():
    step = _steps(_text())["3"]
    assert "GH_TOKEN" in step and "GITHUB_TOKEN" in step
    assert "Altare console" in step
    assert "server \u2192 Environment" in step
    assert "Render" not in step
    assert "GitHub Actions secrets" in step


def test_no_render_secret_update_instructions_remain():
    text = _text()
    steps = _steps(text)
    assert "1" in steps and "3" in steps
    for num, body in steps.items():
        if "ADMIN_PASSWORD" in body or "GITHUB_TOKEN" in body:
            assert "Render" not in body, f"stale provider reference in step {num}"
    assert "Render" not in text.split("## What to rotate", 1)[1].split("## Guardrails", 1)[0]
