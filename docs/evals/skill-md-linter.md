# Evaluation: a "SKILL.md linter where every rule quotes the spec"

Status: evaluated, not adopted.

## Summary

An HN post described a "SKILL.md linter where every rule quotes the spec." No such linter could be confirmed as a concrete, publicly reachable project during this evaluation. We therefore evaluate the *idea* only and deliberately name no repository, package or URL that we could not verify. Nothing here should be installed on the strength of this document alone.

## What was verified, and what was not

- **Not verified:** the existence, name, host or license of the reported linter. No package name, PyPI/npm identifier or repository URL is asserted in this document, because none was confirmed.
- **Verified locally:** this repository already ships many `SKILL.md` files (for example `claude/skills/drill/SKILL.md`, `claude/skills/ecc-harness-patterns/SKILL.md`, `claude/skills/model-catalogue-update/SKILL.md`, `claude/skills/seo-audit-report/SKILL.md`, `claude/skills/user-research/SKILL.md`, and the `.claude/skills/` mirrors). These are hand-authored Markdown with YAML frontmatter.
- **Unverified: our "agent directive schema".** The premise of the request assumed a directive schema with the fields `role`, `priority`, `title`, `instruction`. No module, class or Pydantic/model definition implementing those four fields was located in this repository by a search for `class Directive`, `role priority title instruction` and `role: str`. If such a schema exists it lives outside the workspace. This evaluation treats the four fields as a *hypothesised* contract and does not claim they are enforced anywhere.
- **Unverified:** a sibling evaluation to match. `docs/evals/` did not exist prior to this file; there is no in-house house style to imitate yet. This file therefore proposes the shape for `docs/evals/*` going forward: status line, summary, verified/unverified split, criteria table, cost, recommendation.

## What a linter of this kind would plausibly check

Independent of any specific upstream tool, a "rules quote the spec" linter is the intersection of three ordinary checks:

| Check | Rule | Rationale |
| --- | --- | --- |
| Required keys | frontmatter must contain the declared required set | a missing key silently disables routing |
| Enum ranges | each enumerated field (e.g. a priority level) must be a member of the declared set | out-of-range values fail late, at runtime |
| Unknown keys | reject keys not in the schema | typos are otherwise silent |
| Type/shape | scalar vs list vs object per field | schema drift |
| Rule-to-spec quoting | every rule text must cite a spec source (file path + section, or URL + revision) that resolves | this is the actual HN claim and the only novel part |
| Cross-file uniqueness | no two skills claim the same trigger/routing key | collisions pick an arbitrary winner |

Only the last-but-one check is unusual. "Quotes the spec" is cheap to implement as a link/anchor resolution pass, and it is the check that would actually pay for itself here: our `SKILL.md` files currently have no machine-checkable link back to the rule or ADR that justifies them (`docs/adr/` and `docs/architecture/` are the natural targets).

## Extensibility to our schema

Assuming a schema of four fields (`role`, `priority`, `title`, `instruction`):

- **Required-keys and unknown-keys checks** are a config change: supply a key set. Near-zero cost.
- **Enum/priority ranges** needs a declared ordering. Our agent code does not expose such an enum in the workspace, so this requires us to *define* one before it can be linted. Cost is a schema definition, not a linter change.
- **Rule-to-spec quoting** requires a convention (e.g. `spec: docs/adr/NNN-*.md#section` in frontmatter) plus an anchor checker. That is the only part needing real engineering, and it needs a convention we do not currently have.

Conclusion: a generic schema-aware Markdown linter can be adapted for roughly the cost of writing a schema file. The spec-quoting feature is the expensive, valuable half and is orthogonal to the tool that prompted this evaluation.

## Risks of adopting blindly

- Adding a dependency on an unverified package. Do not install anything named in the HN thread until the repo, license and maintenance are confirmed.
- A linter that enforces a schema we have not actually defined will produce false confidence. The schema must exist in code first, and be single-sourced, or the linter will disagree with the runtime.

## Recommendation

1. **Do not adopt any external linter now.** No upstream was verified.
2. **Define the directive schema in code first** (one source of truth for the four fields), then treat linting as a derived concern. If the schema does not exist, this whole evaluation is premature.
3. **Build the one check we would not get for free:** a spec-quoting validator that asserts each `SKILL.md` cites an existing `docs/adr/` or `docs/architecture/` anchor. This is small, self-contained, testable, and matches how this repo already documents decisions.
4. Re-run this evaluation only if a concrete upstream repository can be cited.

## Sources

- Internal: `claude/skills/*/SKILL.md`, `.claude/skills/*/SKILL.md`, `docs/adr/`, `docs/architecture/`.
- External: none named. The HN-reported linter is unconfirmed.