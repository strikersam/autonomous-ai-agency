# Plan: Research GitHub issue #2301's five research items against the current repository state and produce a per-item implementation-status report.

Written by the agent on 2026-12-28; the PR is reviewed against it.

## Files that change
- `chat_handlers.py`
- `handlers/anthropic_compat.py`
- `issue-2301-research-report.md`
- `packages/gateway/context.py`

## Order of work
1. Fetch GitHub issue #2301 body via REST API to get all five research item texts. Done when: Full issue body retrieved with all five research items enumerated.
2. Read the repository files cited by the issue items (handlers/anthropic_compat.py, chat_handlers.py, packages/gateway/context.py, tests/) to verify current implementation state per item. Done when: Source files read and current behavior documented per item.
3. Write a Markdown research report enumerating all five items with per-item implementation status, evidence, and a conclusion. Done when: Report file exists covering all five items with statuses, evidence, and summary table.

## Risks
- Issue body may be truncated by fetch tool output limits; may need to paginate comments or fetch issue events.
- Repository file paths may differ from those cited in prior attempts; must verify actual paths before writing the report.
