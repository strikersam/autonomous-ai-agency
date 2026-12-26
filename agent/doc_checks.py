"""agent/doc_checks.py: what can be checked when a pull request changes only documents.

No test runs on prose, so rule 49 could never be met for an evaluation, a research
note or release notes: finished work was failed and done again. The independent
verifier runs these checks on the pull request it checked out in its sandbox:

* every document is plain UTF-8 text and not empty;
* every relative link to a file in the added text leads to one;
* both changelogs match, in a repository that has a script for that;
* the whole change reaches the reviewer (a cut one does not count as read).

What may be right all the same is passed to the reviewer as a note: site routes,
templates, and names of files the repository lacks. Documents that instruct agents
(CLAUDE.md, skills, prompts) do not count as documents here. The regenerated graph
report is only named to the reviewer: thousands of its lines change each time.
"""

from __future__ import annotations

import json
import re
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
from urllib.parse import unquote
def git(*a):
    r = subprocess.run(["git", "--literal-pathspecs", "-c", "core.quotepath=false", *a], capture_output=True)
    return r.returncode, r.stdout.decode("utf-8", "replace")
def prose_of(text):
    # The lines outside code fences, indented code and hidden comments, without inline code.
    kept, fence = [], ""
    for l in text.splitlines():
        m = re.match(r"\s*(`{3,}|~{3,})(.*)", l)
        if fence:
            if m and m[1][0] == fence[0] and len(m[1]) >= len(fence) and not m[2].strip():
                fence = ""
        elif m:
            fence = m[1]
        elif not re.match(r" {4}|\t", l):
            kept.append(l)
    return set(re.sub(r"<!--.*?-->", "", "\n".join(kept), flags=re.S).splitlines())
limit, base, files = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
problems, notes, texts = [], [], []
for f in files:
    if f == "graphify-out/GRAPH_REPORT.md":
        notes.append(f + " was changed too; it is written by a program and too long to show")
        continue
    # --text: a file git calls binary would reach the reviewer as "Binary files differ".
    code, diff = git("diff", "--no-color", "--text", "--no-renames", "--no-ext-diff", "--no-textconv", base, "HEAD", "--", f)
    if code != 0 or not diff.strip():
        problems.append("no diff for " + f)
    texts.append(diff)
    if not os.path.lexists(f):
        code, users = git("grep", "-l", "-F", "-e", os.path.basename(f), "HEAD")
        users = [u.split(":", 1)[-1] for u in users.splitlines()][:5]
        notes.append(f + " is deleted" + (", but still mentioned in " + ", ".join(users) if users else ""))
        continue
    if os.path.islink(f) or not os.path.isfile(f):
        problems.append(f + " is not a regular file")
        continue
    try:
        text = open(f, "rb").read().decode("utf-8")
    except UnicodeDecodeError:
        text = "\0"
    if "\0" in text:
        problems.append(f + " is not plain UTF-8 text, so it cannot be reviewed. Save it as UTF-8")
        continue
    if not text.strip():
        problems.append(f + " is empty")
    prose = prose_of(text)
    added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++ ")]
    lines = "\n".join(re.sub(r"`[^`\n]*`", "", l) for l in added if l in prose)
    here = os.path.dirname(f)
    for m in re.finditer(r"\]\(\s*(?:<([^>\n]+)>|((?:[^()\s]|\([^()\s]*\))+))", lines):
        link = m[1] or m[2]
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)|//|#", link):
            continue
        path = re.sub(r":\d+(-\d+)?$", "", re.split(r"[?#]", link)[0])
        tries = [os.path.join(here, p.lstrip("/")) for p in (path, unquote(path))]
        tries += [p.lstrip("/") or "." for p in (path, unquote(path)) if link.startswith("/")]
        if any(os.path.exists(p) for p in tries):
            continue
        # Only a plain relative path to a named file is surely wrong; a site route or a template is not.
        sure = not link.startswith("/") and not re.search(r"[{}$*]", link) and re.search(r"[^/.][^/]*\.\w{1,5}$", path)
        (problems if sure else notes).append(f + " links to " + link + ", which " + ("does not exist" if sure else "was not found"))
    for l in added:
        for name in re.findall(r"`([\w.-]+(?:/[\w.-]+)+\.\w{1,5})(?::\d+)?`", l if l in prose else ""):
            if not os.path.exists(name) and not os.path.exists(os.path.join(here, name)):
                notes.append("the text names " + name + ", which this repository does not have")
parity = "scripts/check_changelog_parity.py"
if os.path.isfile(parity) and any(os.path.basename(f).lower() == "changelog.md" for f in files):
    r = subprocess.run([sys.executable, parity], capture_output=True)
    if r.returncode != 0:
        problems.append("the changelogs do not match: " + (r.stdout + r.stderr).decode("utf-8", "replace")[-400:])
text = "\n".join(texts)
print(json.dumps({"problems": problems[:20], "notes": list(dict.fromkeys(notes))[:20],
                  "text": text[:limit], "cut": len(text) > limit}))
'''


GENERATED = "graphify-out/GRAPH_REPORT.md"  # rewritten by a program with almost every change; also in _SCRIPT

# Documents that tell an agent what to do: a change to one changes behaviour, so a reading is not enough.
_INSTRUCTIONS = re.compile(
    r"(^|/)(\.claude|\.codex|\.cursor|\.github|\.agency|\.openhands|harness|personas|prompts|skills)/|"
    r"(^|/)(claude|agents|gemini|skill|review)\.md$", re.IGNORECASE)


def instructs_agents(path: str) -> bool:
    """True for a file that tells an agent what to do."""
    return bool(_INSTRUCTIONS.search(path))


def docs_only(files: list[str]) -> bool:
    """True when *files* are all documents that instruct no agent, and there is at least one."""
    written = [str(f) for f in files if f != GENERATED]
    return bool(written) and all(f.lower().endswith(DOC_SUFFIXES) and not instructs_agents(f) for f in written)


async def check_documents(session: Any, files: list[str], base: str) -> tuple[CheckOutcome, str]:
    """Check the documents changed since commit *base*; return the outcome and their full diff.

    Raises when the sandbox gives no readable answer: that is a gap, not a verdict.
    """
    args = " ".join(shlex.quote(a) for a in [base, *files])
    # -I: a re.py or json.py in the checkout must not replace the standard library.
    raw = await session.call_tool("run_command", {
        "cmd": f"python3 -I -c {shlex.quote(_SCRIPT)} {MAX_TEXT} {args}", "timeout": timeout_s()})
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
        why = f"too long to be reviewed whole (over {MAX_TEXT} characters of changes); split it into smaller changes"
        outcome.notes.append(f"The documents are {why}")
        outcome.record(CHECK_ID, "docs", "not_run", files=files, reason=why)
    else:
        outcome.checks.append(f"{command}: passed")
        outcome.record(CHECK_ID, "docs", "passed", files=files, command=command, exit_code=0)
    if found["notes"]:
        outcome.notes.append("For the reviewer: " + "; ".join(found["notes"])[:700]
                             + ". REJECT when the text presents something as existing here that does not.")
    return outcome, found["text"]
