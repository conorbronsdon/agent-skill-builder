# Changelog

## Unreleased

- Grant the builder its own validator through `allowed-tools`. In the default permission mode the validation step was blocked, so skills were delivered unchecked.
- Check fenced ` ```! ` blocks for argument interpolation and side effects; only the inline form was checked. Ignore `` KEY=!`cmd` ``, which Claude Code never runs.
- Accept a path to `SKILL.md` as well as its directory. Treat `Bash(*)` as unscoped. Warn on undocumented `context`, `effort` and `shell` values, on `agent` or `background` without `context: fork`, and on bodies over 20,000 characters (roughly 5,000 tokens).
- Snapshot review (2026-12-30): the field set is unchanged, but `model` only applies when the user runs the skill. Add how injected commands fail, plugin path variables, missing-argument behavior and claude.ai upload limits.
- Escape the argument placeholders that `SKILL.md` only documents. Claude Code replaced them with the user's input, so the model read "pair `argument-hint` with `migrate …`".
- Migration now fixes legacy one-based arguments and reports the old command file instead of leaving it unmentioned.

- Treat quotation marks in an unquoted value outside `[...]` and `{...}` as ordinary text, as YAML does. `description: Use when asked to check "this," "that," or anything else.` failed with `unterminated quoted scalar`. Text after ` #` in an unquoted value is now always a comment, even between quotation marks. Quoted strings in nested entries and flow collections may now span lines, except under `metadata`. An unterminated quote that starts a value, or sits inside a flow collection, still fails.

- Preserve the weekly spec checker exit status when saving its log. Reject invalid or future snapshot dates and avoid reading unrelated tables.

- Reject top-level `version` in the `agentskills` profile, as `skills-ref` does, and warn in the `claude-code` profile that the field is ignored. Move it to a quoted `metadata.version`. Add `--strict` for CI and `--json` for machine-readable batch reports.
- Handle unreadable skill files individually, require whole-line frontmatter delimiters, correct the 500-line boundary and skip fenced link and placeholder examples.

- Split validation into `claude-code` and `agentskills` profiles, including portable required fields, name-directory matching, and profile-specific description limits.
- Fix named-argument detection and support current Claude Code boolean aliases plus the `background` field.
- Reject argument interpolation and mutating commands inside dynamic context injection.
- Replace the one-way spec check with a bidirectional field comparison; network and parser failures now return a distinct non-zero result.
- Refresh the Claude Code snapshot and add a pinned portable Agent Skills reference.
- Add 29 adversarial unit tests with paired positive and negative controls, plus a portable CLI example and CI coverage.
- Detect side-effect commands wherever they appear in a line: backtick-wrapped and mid-sentence commands were both missed, so ``run `git push origin main` `` validated clean.
- Scope the confirmation gate to the step containing the command. It was matched against the whole body, so one unrelated "Confirm" disarmed every side-effect warning in the document.
- Apply a negation only to the clause it governs; "Never skip this: run git push" is no longer read as an instruction not to push.
- Pin `MAX_AGE_DAYS` in the spec-freshness tests. `main()` runs the age check before the fetch, so two of them asserted against `date.today()` and would have started failing on 2026-11-16 regardless of the code. The age branch now has its own test.
- Refactor the builder around reference, task, and tool-backed skill shapes; generation now follows the user's requested draft-versus-write scope.
- Preserve the existing overwrite guard: never replace an installed `SKILL.md` without explicit approval.
- 90-day snapshot review (2026-11-17): the field set is unchanged, but `name` now sets the command name in skill directories (the directory name also works) and `user-invocable: false` now also stops `/name` from running the skill. Updated the snapshot rows and the validator's name/directory warning, which claimed the directory alone sets the command.
- Check that `metadata` is a map of string keys to string values. The parser folds indented lines into one string, so `metadata: {tags: [a, b]}`, block lists, and nested maps all passed `--profile agentskills`; they now fail it, and warn under `claude-code`. Unquoted numbers, booleans, and dates (`revision: 3`) warn, since generic YAML loaders read them as non-strings.

## 0.1.0 — 2026-07-13

Initial extraction from [claude-code-skills](https://github.com/conorbronsdon/claude-code-skills)' `skill-creator`, hardened per review feedback (Ed Harrod's LinkedIn critique of stale skill generators + a GPT 5.6 architecture review):

- SKILL.md with three modes (`new` / `review` / `migrate`) and invocation-control-first design flow
- `references/claude-code-frontmatter.md` — pinned, dated spec snapshot; **generation never mutates it** (warn-and-continue when stale)
- `scripts/validate_skill.py` — machine-checkable version of the quality checklist
- `scripts/check_spec_freshness.py` + weekly `spec-drift` CI that opens an issue on upstream spec changes
- `test` CI validating the repo's own SKILL.md and both examples
- Examples: minimal (dynamic context injection) and tool-using (user-only commit skill)
