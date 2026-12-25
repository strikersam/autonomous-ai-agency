# Eval: SKILL.md Linter

## What is being evaluated

A linter that checks a SKILL.md file — the front-matter-plus-body document that
many agent harnesses use to describe a reusable skill — against a small, declared
rule set. This evaluation is deliberately **spec-only**: it describes the rule
model the linter should implement and what extending that rule model to *our*
directive schema would require. It makes no claim that a third-party linter exists,
names no external repository, package, owner or version, and cites no external URL.

## Why this matters here

This repository already ships many SKILL.md documents under `claude/skills/*`
(about two dozen, e.g. `claude/skills/drill/SKILL.md`,
`claude/skills/fabric-patterns/SKILL.md`,
`claude/skills/repowise-intelligence/SKILL.md`). They are hand-written, so their
shape drifts: some carry YAML front matter, some do not; some use a `name`/`description`
pair, some open with a top-level heading instead. Without a linter there is no
mechanical answer to "is this skill file well formed?", so review falls back on
reading each file by hand.

The same drift problem applies to the directive objects the agent runtime builds and
passes around. A linter for SKILL.md is a cheap rehearsal for a linter over
directives: both are small, structured documents whose field set is fixed by the
code, and both are produced by an LLM as often as by a human.

## The rule model

The linter should be a flat list of rules, each with an identifier, a severity, and
a message that quotes the spec line it enforces. Rules should be pure functions of
the parsed document: given the file text, return a list of findings, never raise, and
never write.

Proposed rule families:

1. **Front matter** — the file must open with a YAML front-matter block delimited by
   `---` on its own line, and that block must parse. Missing or unparseable
   front matter is an error, not a warning, because every downstream consumer keys
   off it.
2. **Required fields** — the front matter must declare the fields the harness needs
   to index the skill. Absence of a required field is an error; an unknown field is
   a warning (unknown fields are usually harmless and often forward-compatible).
3. **Field shape** — required string fields must be non-empty after trimming; a
   field that is present but empty is an error, because it is worse than absent (it
   looks intentional in review).
4. **Body structure** — after the front matter, the body should contain exactly one
   top-level heading, and no raw HTML fragment left over from an editing tool
   (`<text>`, a dangling closing tag, and similar) is allowed to survive into the
   committed file.
5. **External references** — any absolute URL in the file must be screened before it
   is trusted (see CLAUDE.md's rule against unscreened external URLs). A URL that is
   not on the screened list is a warning that a human must resolve, not an automatic
   failure.
6. **No invented identifiers** — the file must not contain identifiers that look like
   package names, org owners, or repository paths but appear nowhere else in the
   repository. This is the rule that catches fabricated third-party names.

## Extending the linter to our directive schema

The directive objects the agent runtime constructs are the closest existing analogue
of a skill file: a small set of fields — `role`, `priority`, `title`,
`instruction` — defined by the schema/model code under `agent/` and the agent config
loading path, rather than by any document format.

To lint directives the linter needs three things it does not need for SKILL.md:

- **A single source of truth for the field set.** SKILL.md field names can be declared
  in the linter's config. Directive field names must be read from the schema/model
  that already defines them, or the linter will drift the first time someone adds a
  field. If the schema declares a field, the linter learns it by reading the schema.
- **Type checking, not just presence.** A directive's `priority` is an ordering value,
  not free text; `role` is drawn from a known set. Presence checks are not enough —
  the rule must assert the value satisfies the declared type or enumeration, which
  means the rule set must be generated alongside the schema rather than hand-written.
- **A consumer contract.** For SKILL.md the consumer is a harness that indexes the
  file. For directives the consumer is the runtime dispatcher, so a finding should say
  what the dispatcher would have done with the bad value (dropped it, defaulted it, or
  failed) — that is what makes the severity meaningful.

The field names should not be duplicated in the linter at all: importing them from the
schema is the only way to guarantee that a lint pass agrees with a load pass.

## Verdict

The rule model above is small enough to build and cheap enough to run in CI. The
evaluation that remains open is empirical, not conceptual: run the rule set over the
SKILL.md files that already exist in `claude/skills/` and record how many findings
are real defects versus how many are the rule set being stricter than the harness it
lints for. That number, not any external tool, is the result worth reporting.
