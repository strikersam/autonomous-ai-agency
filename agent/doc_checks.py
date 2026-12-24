"""agent/doc_checks.py: what can be checked when a pull request changes only documents.

No test runs on prose, so rule 49 could never be met for an evaluation, a research
note or release notes: finished work was failed and done again. The independent
verifier runs these checks on the pull request it checked out in its sandbox:

* every document is there and has text;
* every relative link in the added text leads to a file;
* both changelogs match, in a repository that has a script for that;
* the whole added text reaches the reviewer (a cut one does not count as read).

File names the text mentions but the repository lacks are passed to the reviewer:
a document may rightly name a file that is yet to be written, or one elsewhere.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from agent.empirical_verify import CheckOutcome, timeout_s

# Prose only. Not .txt: requirements.txt, constraints.txt and CMakeLists.txt change what runs.
DOC_SUFFIXES = (".md", ".rst")
MAX_TEXT = 40_000
CHECK_ID = "docs:content"

# Runs inside the sandbox, in the pull request's checkout; standard library only.
_SCRIPT = r'''
import json, os, re, subprocess, sys
def git(*a):
    r = subprocess.run(["git", *a], capture_output=True)
    return r.returncode, r.stdout.decode("utf-8", "replace")
limit, files = int(sys.argv[1]), sys.argv[2:]
code, base = git("merge-base", "origin/HEAD", "HEAD")
base = base.strip() if code == 0 and base.strip() else "HEAD~1"
problems, unknown, texts = [], [], []
for f in files:
    if not os.path.isfile(f):
        code, _ = git("cat-file", "-e", base + ":" + f)
        texts.append("--- " + f + " (deleted)")
        if code != 0:
            problems.append(f + " is missing")
        continue
    if not open(f, encoding="utf-8", errors="replace").read().strip():
        problems.append(f + " is empty")
    code, diff = git("diff", "--no-color", base, "HEAD", "--", f)
    if code != 0:
        problems.append("no diff for " + f)
    texts.append(diff)
    added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++ ")]
    fenced, prose = False, []
    for l in added:
        if l.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            prose.append(l)
    prose = "\n".join(prose)
    here = os.path.dirname(f)
    for link in re.findall(r"\]\(<?([^)\s>#?]+)", re.sub(r"`[^`\n]*`", "", prose)):
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:|//", link):
            continue
        path = link.lstrip("/") if link.startswith("/") else os.path.join(here, link)
        if not os.path.exists(path):
            problems.append(f + " links to " + link + ", which does not exist")
    for name in re.findall(r"`([\w.-]+(?:/[\w.-]+)+\.\w{1,5})(?::\d+)?`", prose):
        if not os.path.exists(name) and not os.path.exists(os.path.join(here, name)):
            unknown.append(name)
parity = "scripts/check_changelog_parity.py"
if os.path.isfile(parity) and any(os.path.basename(f).lower() == "changelog.md" for f in files):
    r = subprocess.run([sys.executable, parity], capture_output=True)
    if r.returncode != 0:
        problems.append("the changelogs do not match: " + (r.stdout + r.stderr).decode("utf-8", "replace")[-400:])
text = "\n".join(texts)
print(json.dumps({"problems": problems[:20], "unknown": sorted(set(unknown))[:20],
                  "text": text[:limit], "cut": len(text) > limit}))
'''


def docs_only(files: list[str]) -> bool:
    """True when *files* are all documents, and there is at least one."""
    return bool(files) and all(str(f).lower().endswith(DOC_SUFFIXES) for f in files)


async def check_documents(session: Any, files: list[str]) -> tuple[CheckOutcome, str]:
    """Check the documents of the checked-out pull request; return the outcome and their full diff.

    Raises when the sandbox gives no readable answer: that is a gap, not a verdict.
    """
    args = " ".join(shlex.quote(f) for f in files)
    raw = await session.call_tool("run_command", {
        "cmd": f"python3 -c {shlex.quote(_SCRIPT)} {MAX_TEXT} {args}", "timeout": timeout_s()})
    data = json.loads(raw)
    code = int(data.get("exit_code") or 0)
    if code != 0:
        raise RuntimeError(f"the document check did not run: {str(data.get('stderr') or '')[-200:]}")
    found = json.loads(str(data.get("stdout") or "").strip().splitlines()[-1])
    outcome = CheckOutcome()
    command = f"document checks on {len(files)} file(s) (E2B sandbox)"
    if found["problems"]:
        outcome.issues += found["problems"]
        outcome.record(CHECK_ID, "docs", "failed", files=files, command=command, output="\n".join(found["problems"]))
    elif found["cut"]:
        outcome.notes.append("The documents are too long to be reviewed whole")
        outcome.record(CHECK_ID, "docs", "not_run", files=files, reason="too long to be reviewed whole")
    else:
        outcome.checks.append(f"{command}: passed")
        outcome.record(CHECK_ID, "docs", "passed", files=files, command=command, exit_code=0)
    if found["unknown"]:
        outcome.notes.append("The text names files this repository does not have: " + ", ".join(found["unknown"])
                             + ". REJECT when it presents one of them as existing here.")
    return outcome, found["text"]
