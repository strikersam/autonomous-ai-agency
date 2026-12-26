# Plan: Cut v2.1.0 as documentation: RELEASE_NOTES.md plus a byte-identical Unreleased entry in both changelogs, with tagging and deploy left to a human.

Written by the agent on 2026-12-26; the PR is reviewed against it.

## Files that change
- `CHANGELOG.md`
- `RELEASE_NOTES.md`
- `docs/changelog.md`

## Order of work
1. Gather the evidence, changing nothing. Run `git tag --sort=-creatordate | head` and `git describe --tags --abbrev=0` (if no tags exist, fall back to `git log --oneline -40` and say so in the notes). Then run `git log $(git describe --tags --abbrev=0)..HEAD --pretty=format:"- %s (%h)"` and keep the real subject lines with real short hashes. Read the first 40 lines of CHANGELOG.md and the first 40 lines of docs/changelog.md and record, verbatim, the exact anchor text around the `## [Unreleased]` heading in each file (how many times it occurs, what follows it, whether version headings carry dates or compare links). Report the collected commit list and the verbatim anchor lines so step 2 can compose SEARCH text that matches exactly one occurrence per file. Done when: A commit list of real subjects + short hashes exists, and the exact surrounding lines of the Unreleased anchor in both files are known.
2. Write the release text once and record it identically. Create RELEASE_NOTES.md with sections Fixed, Changed, Security, Upgrade Notes, populated only from the real commits gathered in step 1 (Telegram webhook fix, log_watcher TODO, Ollama eval) — no invented hashes like abc1234/def5678 and no release date unless verified from a tag. Then insert the SAME Unreleased entry into CHANGELOG.md and docs/changelog.md: if the files are not already identical below their header comment, first normalise so the entry text is byte-for-byte the same in both (same wording, same heading level, same blank lines). Use small SEARCH/REPLACE blocks that match exactly one occurrence in each file; if the `## [Unreleased]` heading occurs more than once, reconcile the duplicates rather than appending, and do not orphan pre-existing Unreleased bullets under a new version heading. Afterwards run `python scripts/check_changelog_parity.py` and adjust until it passes. Do not tag, push, merge, or trigger any deploy. Done when: `python scripts/check_changelog_parity.py` exits 0; the Unreleased entry is byte-identical in both changelogs; RELEASE_NOTES.md contains only real commit subjects/hashes.

## Risks
- No tag may exist, so `git describe --tags` fails and the commit range must fall back to an explicit baseline.
- Repeated failures came from SEARCH anchors not matching after a prior edit; anchors must be re-read from the current files, not assumed.
- Tagging v2.1.0 and pushing, plus the Render deploy and health check, are human-gated and deliberately out of scope here.
