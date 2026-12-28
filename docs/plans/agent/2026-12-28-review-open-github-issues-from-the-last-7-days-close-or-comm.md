# Plan: Review open GitHub issues from the last 7 days, close or comment on stale/duplicate/resolved ones, and produce a summary report.

Written by the agent on 2026-12-28; the PR is reviewed against it.

## Files that change
- `AGENTS.md`
- `CLAUDE.md`
- `agent/github_tools.py`

## Order of work
1. Read CLAUDE.md §1 rules, AGENTS.md codebase map, and agent/github_tools.py to understand the GitHub tooling and autonomy gate before acting. Done when: Know the correct GitHub issue tool names, parameters, and autonomy-gate constraints.
2. Fetch open issues via GET /repos/{owner}/{repo}/issues?state=open using fetch_url, filter to issues created or updated in the last 7 days, and identify stale/duplicate/resolved ones. Done when: List of open issues from the last 7 days with classification (stale / duplicate / resolved / active).
3. Close stale/resolved issues and comment on duplicates using the supported GitHub issue tools (PATCH issue state, POST issue comment). Done when: Each stale/resolved issue closed with a comment; each duplicate issue commented with a link to the canonical issue.
4. Write a summary report of findings: counts reviewed, closed, commented, and reasons for each action. Done when: Summary report exists with counts and per-issue reasons.

## Risks
- GitHub API rate limits (403) may block fetching or mutating issues; the autonomy gate requires a human to merge any PR, so direct issue closure/comment may be limited to what the GitHubTools agent supports.
- The agent may be read-only for file writes; if so, the summary report can only be produced as text output, not a file.
