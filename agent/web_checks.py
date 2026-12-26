"""agent/web_checks.py: checks for the files a web site is read by, which no unit test runs.

A change to a page, sitemap.xml, robots.txt or llms.txt could never be proven (rule 49), so
finished SEO work ended as Failed. The independent verifier runs these checks on the pull
request it checked out in its sandbox:

* a page: its structured data is valid JSON-LD, no tag, comment or quote is left open that hides
  the rest, it still shows text, no double title, canonical link or id;
* a sitemap: well-formed, absolute addresses of one site, no doubles, real dates;
* robots.txt: only rules a crawler understands, and the whole site is not blocked;
* llms.txt: it has a title and its links to files lead to one;
* the project's own tests that name one of these files pass.

Only a problem the change adds counts. A template, or a page whose script code, redirect
or embedded page changes, is
not proven by reading it: that is reported as not run. What may be right all the same (a rule
removed from robots.txt, a page hidden from search) goes to the reviewer as a note.
"""

from __future__ import annotations

import json
import re
import shlex
from typing import Any

from agent import doc_checks, empirical_verify
from agent.empirical_verify import CheckOutcome, timeout_s

CHECK_ID = "web:content"
MAX_TESTS = 10
_WEB_FILE = re.compile(r"(^|/)([^/]+\.html?|sitemap[^/]*\.xml|robots\.txt|llms(-full)?\.txt)$", re.IGNORECASE)

# Runs inside the sandbox, in the pull request's checkout; standard library only.
_SCRIPT = r'''
import json, os, posixpath, re, subprocess, sys
from collections import Counter
from datetime import datetime
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit
def git(*a):
    r = subprocess.run(["git", "--literal-pathspecs", "-c", "core.quotepath=false", *a], capture_output=True)
    return r.returncode, r.stdout
HIDES = ("template", "noscript", "iframe", "noframes", "noembed", "xmp", "plaintext")
UNSEEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?![.\d])", re.I)
class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.open, self.ld, self.code, self.ids, self.titles, self.canon, self.hidden = "", [], [], [], 0, 0, False
        self.svg, self.words, self.quote, self.depth = 0, "", False, dict.fromkeys(HIDES, 0)
    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        self.svg += tag == "svg"
        if tag in HIDES: self.depth[tag] += 1
        self.quote |= any(c in k for k in a for c in "\"'<")
        if tag in ("html", "body") and ("hidden" in a or UNSEEN.search(a.get("style", ""))): self.blank = True
        if tag in ("base", "iframe", "frame", "embed", "object") or (tag == "meta" and a.get("http-equiv", "").strip().lower() == "refresh"):
            self.code.append(tag + json.dumps(sorted(a.items())))
        self.code += [k + "=" + v for k, v in a.items() if k.startswith("on") or v.strip().lower().startswith("javascript:")]
        if a.get("id"): self.ids.append(a["id"])
        if tag == "title" and not self.svg: self.titles += 1
        if tag == "link" and "canonical" in a.get("rel", "").lower().split(): self.canon += 1
        if tag == "meta" and re.search(r"robots$|bot(-news)?$", a.get("name", "").strip().lower()) and {"noindex", "none"} & set(re.split(r"[\s,]+", a.get("content", "").lower())): self.hidden = True
        if tag in ("script", "style", "title", "textarea"):
            self.open = tag
            if tag == "script":
                self.is_ld = a.get("type", "").strip().lower() == "application/ld+json"
                (self.ld if self.is_ld else self.code).append("" if self.is_ld else json.dumps(sorted(a.items())))
    def handle_data(self, data):
        if self.open == "script":
            (self.ld if self.is_ld else self.code)[-1] += data
        elif self.open == "style":
            if any(UNSEEN.search(rule) for rule in re.findall(r"(?:^|[},\s])(?:html|body)\s*(?:,[^{}]*)?\{([^}]*)", data)): self.blank = True
        elif not self.open and not any(self.depth.values()): self.words += data.strip()
    def handle_startendtag(self, tag, attrs):
        # HTML ignores the slash in <script/> or <iframe/>: the tag stays open.
        self.handle_starttag(tag, attrs)
        if self.svg: self.handle_endtag(tag)
    def handle_endtag(self, tag):
        self.svg -= tag == "svg" and self.svg > 0
        if tag == self.open: self.open = ""
        if self.depth.get(tag) and tag != "plaintext": self.depth[tag] -= 1
def page_of(text):
    p = Page(); p.blank = False; p.feed(text)
    p.rest = p.rawdata.startswith("<") and not p.open  # a comment or tag that never ends
    p.close()
    return p
def doubles(items):
    return sorted(i for i, n in Counter(items).items() if n > 1)
def check_html(text):
    p, out = page_of(text), []
    if p.open: out.append("<" + p.open + "> is never closed, so it swallows the rest of the page")
    out += ["<" + t + "> is never closed, so it hides the rest of the page" for t, n in p.depth.items() if n]
    if p.rest: out.append("a comment or tag is never closed, so it hides the rest of the page")
    if p.quote: out.append("a tag has a quote that is never closed")
    if p.blank: out.append("its style hides the whole page")
    if p.titles > 1: out.append("it has more than one <title>")
    if p.canon > 1: out.append("it has more than one canonical link")
    out += ["the id " + i + " is used more than once" for i in doubles(p.ids)]
    for block in p.ld:
        try:
            data = json.loads(block)
        except ValueError as e:
            out.append("its structured data (JSON-LD) is not valid JSON: " + getattr(e, "msg", str(e))); continue
        for item in data if isinstance(data, list) else [data]:
            if not isinstance(item, dict) or "schema.org" not in json.dumps(item.get("@context", "")):
                out.append("a structured data block has no schema.org @context"); continue
            graph = item.get("@graph", [item])
            if not isinstance(graph, list) or not graph or not all(isinstance(g, dict) and (g.get("@type") or list(g) == ["@id"]) for g in graph):
                out.append("a structured data item has no @type")
    return out
def web_address(url):
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc) and not re.search(r"\s", url)
def real_date(text):
    """A W3C date: 2026, 2026-12, 2026-12-01 or with a time and zone."""
    if re.fullmatch(r"\d{4}(-(0[1-9]|1[0-2]))?", text): return True
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d)(?:T(\d\d:\d\d(?::\d\d)?)(?:\.\d+)?(?:Z|[+-]([01]\d|2[0-3]):[0-5]\d))?", text)
    if not m: return False
    try:
        return bool(datetime.fromisoformat(m[1] + "T" + (m[2] or "00:00")))
    except ValueError:
        return False
def check_sitemap(text):
    if "<!DOCTYPE" in text or "<!ENTITY" in text: return ["a sitemap may not declare a DOCTYPE or entities"]
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except (ET.ParseError, ValueError, LookupError) as e:
        return ["it is not well-formed XML: " + str(e)]
    ns, out = "{http://www.sitemaps.org/schemas/sitemap/0.9}", []
    child = {ns + "urlset": ns + "url", ns + "sitemapindex": ns + "sitemap"}.get(root.tag)
    if not child: return ["its root is not a sitemaps.org <urlset> or <sitemapindex>"]
    locs = [(e.findtext(ns + "loc") or "").strip() for e in root.findall(child)]
    if not locs: out.append("it lists no address")
    out += ["it lists " + (l or "an empty address") + ", which is not a full web address" for l in locs if not web_address(l)]
    out += ["it lists " + l + " more than once" for l in doubles(locs)]
    if len({urlsplit(l).netloc for l in locs if web_address(l)}) > 1: out.append("it mixes addresses of different sites")
    for d in root.iter(ns + "lastmod"):
        if not real_date((d.text or "").strip()):
            out.append("its lastmod " + str(d.text) + " is not a date")
    return out
def robots_rules(text):
    """(agent, field, path) of each rule, and what is wrong."""
    rules, out, agents, fresh = [], [], [], True
    for raw in text.lstrip("\ufeff").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line: continue
        field, colon, value = (s.strip() for s in line.partition(":"))
        field = field.lower()
        if not colon or field not in ("user-agent", "allow", "disallow", "sitemap", "crawl-delay", "host", "content-signal", "clean-param"):
            out.append("crawlers do not understand the line: " + line[:80])
        elif field == "user-agent":
            agents = [value.lower()] if fresh else agents + [value.lower()]
            fresh = False
        elif field == "sitemap":
            if not web_address(value): out.append("the sitemap " + value + " is not a full web address")
        elif field in ("allow", "disallow"):
            fresh = True
            if not agents: out.append("the rule " + line[:80] + " comes before any User-agent")
            if value and value[0] not in "/*": out.append("the path in " + line[:80] + " does not start with /")
            rules += [(a, field, value) for a in agents if value]
        else:
            fresh = True
    return rules, out
def check_robots(text):
    rules, out = robots_rules(text)
    if any(a == "*" and f == "disallow" and re.fullmatch(r"/?\**", v) for a, f, v in rules): out.append("it blocks the whole site for every crawler")
    return out
def in_commit(commit):
    """Tells whether a path exists in *commit*."""
    names = set()
    for name in git("ls-tree", "-r", "--name-only", "-z", commit)[1].decode("utf-8", "replace").split("\0"):
        while name and name not in names:
            names.add(name); name = posixpath.dirname(name)
    return lambda path: posixpath.normpath(path) in names or posixpath.normpath(path) == "."
def check_llms(text, here, exists):
    out = [] if re.match(r"\ufeff?\s*# \S", text) else ["it does not start with a title (# Name)"]
    for link in re.findall(r"\]\(\s*<?([^)\s>]+)", text):
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:|//|#|/", link): continue
        if not exists(posixpath.join(here, unquote(re.split(r"[?#]", link)[0]))): out.append("it links to " + link + ", which does not exist")
    return out
def check(name, text, exists=os.path.exists):
    if not text.strip(): return ["it is empty"]
    base = os.path.basename(name).lower()
    if base.endswith((".html", ".htm")): return check_html(text)
    if base.endswith(".xml"): return check_sitemap(text)
    return check_robots(text) if base == "robots.txt" else check_llms(text, os.path.dirname(name), exists)
limit, base, files = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
problems, notes, unread, texts = [], [], [], []
for f in files:
    code, diff = git("diff", "--no-color", "--text", "--no-renames", "--no-ext-diff", "--no-textconv", base, "HEAD", "--", f)
    if code != 0 or not diff.strip(): problems.append("no diff for " + f)
    texts.append(diff.decode("utf-8", "replace"))
    known, before = git("show", base + ":" + f)
    old = before.decode("utf-8", "replace") if known == 0 else ""
    if not os.path.lexists(f):
        unread.append(f + " is deleted"); continue
    if os.path.islink(f) or not os.path.isfile(f):
        problems.append(f + " is not a regular file"); continue
    try:
        text = open(f, "rb").read().decode("utf-8")
    except UnicodeDecodeError:
        text = "\0"
    if "\0" in text:
        problems.append(f + " is not plain UTF-8 text"); continue
    html = f.lower().endswith((".html", ".htm"))
    if html and re.search(r"\{\{|\{%|<%|<\?php", text):
        unread.append(f + " is a template"); continue
    earlier = check(f, old, in_commit(base)) if old.strip() else []
    for p in check(f, text):
        (notes if p in earlier else problems).append(f + ": " + p + (" (before this change too)" if p in earlier else ""))
    if html:
        now, then = page_of(text), page_of(old)
        if then.words and not now.words: problems.append(f + ": it no longer shows any text")
        if now.code != then.code: unread.append(f + " changes script code, a redirect or an embedded page")
        if now.hidden and not then.hidden: notes.append(f + " is now hidden from search engines (noindex)")
    elif os.path.basename(f).lower() == "robots.txt":
        now, then = robots_rules(text)[0], robots_rules(old)[0]
        notes += [f + (" now has" if r in now else " no longer has") + " the rule " + r[1] + " " + r[2] + " for " + r[0]
                  for r in dict.fromkeys(now + then) if (r in now) != (r in then)]
text = "\n".join(texts)
print(json.dumps({"problems": problems[:20], "notes": notes[:20], "unread": unread[:20],
                  "text": text[:limit], "cut": len(text) > limit}))
'''


def web_files(files: list[str]) -> list[str]:
    """The pages, sitemaps, robots.txt and llms.txt among *files*; not those that instruct an agent."""
    return [f for f in files if _WEB_FILE.search(f) and not doc_checks.instructs_agents(f)]


def web_only(files: list[str]) -> bool:
    """True when *files* are web files, with or without documents beside them, and nothing else."""
    web = web_files(files)
    rest = [f for f in files if f not in web]
    return bool(web) and (not rest or doc_checks.docs_only(rest) or rest == [doc_checks.GENERATED])


async def _content(session: Any, files: list[str], base: str) -> tuple[CheckOutcome, str]:
    args = " ".join(shlex.quote(a) for a in [base, *files])
    # -I: a json.py in the checkout must not replace the standard library.
    raw = await session.call_tool("run_command", {
        "cmd": f"python3 -I -c {shlex.quote(_SCRIPT)} {doc_checks.MAX_TEXT} {args}", "timeout": timeout_s()})
    data = json.loads(raw)
    if int(data.get("exit_code") or 0) != 0:
        raise RuntimeError(f"the web file check did not run: {str(data.get('stderr') or '')[-200:]}")
    found = json.loads(str(data.get("stdout") or "").strip().splitlines()[-1])
    outcome = CheckOutcome()
    command = f"web file checks on {len(files)} file(s) (E2B sandbox)"
    unread = found["unread"] + (["the change is too long to be reviewed whole"] if found["cut"] else [])
    if found["problems"]:
        outcome.issues += found["problems"]
        outcome.record(CHECK_ID, "web", "failed", files=files, command=command, output="\n".join(found["problems"]))
    elif unread:
        why = "; ".join(unread)[:400] + ": reading it does not show that it works"
        outcome.notes.append(why)
        outcome.record(CHECK_ID, "web", "not_run", files=files, reason=why)
    else:
        outcome.checks.append(f"{command}: passed")
        outcome.record(CHECK_ID, "web", "passed", files=files, command=command, exit_code=0)
    if found["notes"]:
        outcome.notes.append("For the reviewer: " + "; ".join(found["notes"])[:1200]
                             + ". REJECT when the task did not ask for this.")
    return outcome, found["text"]


async def _named_tests(session: Any, files: list[str]) -> list[str]:
    """The project's Python tests that name one of *files* (index.html only by its whole path)."""
    names = {f if f.rsplit("/", 1)[-1].lower().startswith("index.") else f.rsplit("/", 1)[-1] for f in files}
    wanted = " ".join(f"-e {shlex.quote(n)}" for n in sorted(names))
    raw = json.loads(await session.call_tool("run_command", {
        "cmd": f"git grep -l -F {wanted} HEAD -- 'tests/test_*.py'", "timeout": 30}))
    if int(raw.get("exit_code") or 0) > 1:  # 1: no test names it
        raise RuntimeError(f"the tests could not be searched: {str(raw.get('stderr') or '')[-200:]}")
    return sorted(line.split(":", 1)[-1].strip() for line in str(raw.get("stdout") or "").splitlines() if line.strip())


def add(total: CheckOutcome, part: CheckOutcome) -> None:
    """Add the findings of *part* to *total*."""
    for name in ("issues", "checks", "notes", "results"):
        getattr(total, name).extend(getattr(part, name))


async def check_change(session: Any, files: list[str], base: str) -> tuple[CheckOutcome, str]:
    """Check the web files (and documents) changed since *base*; return the outcome and their full diff.

    When one part could not be checked, or *files* holds anything else, no check counts as a
    pass for the whole: problems still do. Raises when the sandbox gives no readable answer.
    """
    web = web_files(files)
    total, text = await _content(session, web, base)
    docs = [f for f in files if f not in web]
    if doc_checks.docs_only(docs):
        outcome, more = await doc_checks.check_documents(session, docs, base)
        add(total, outcome)
        text = f"{text}\n{more}"
    tests = await _named_tests(session, web)
    if len(tests) > MAX_TESTS:
        total.notes.append(f"{len(tests)} tests name these files; only the first {MAX_TESTS} were run")
    if tests and not total.issues:
        add(total, await empirical_verify.verify_in_sandbox(session, tests[:MAX_TESTS]))
    if not web_only(files) or any(r["status"] != "passed" for r in total.results):
        total.checks.clear()
    return total, text
