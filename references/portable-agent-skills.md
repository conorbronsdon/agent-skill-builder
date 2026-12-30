# Portable Agent Skills Reference

**Snapshot:** 2026-12-30, from https://agentskills.io/specification (read from the `agentskills/agentskills` source).

Use this profile when the skill must load across Agent Skills-compatible clients rather than depend on Claude Code extensions.

## Required frontmatter

| Field | Constraint |
|-------|------------|
| `name` | 1–64 lowercase letters, digits, and single hyphens. Must match the parent directory name. |
| `description` | 1–1,024 characters. State what the skill does and when to use it. |

Optional portable fields are `license`, `compatibility` (maximum 500 characters), `metadata` (a string-to-string map), and experimental `allowed-tools` support. Client support for tool grants varies.

Claude Code fields such as `argument-hint`, `arguments`, `disable-model-invocation`, `user-invocable`, `context`, `agent`, `background`, `hooks`, `paths`, and `shell` are not portable. claude.ai uploads, the Skills API and `package_skill.py` reject any field outside the six above with `Unexpected key(s) in SKILL.md frontmatter`.

Body features are not portable either: `$ARGUMENTS`, `${CLAUDE_*}` variables and `` !`command` `` injection only work in Claude Code. There is no portable switch for user-only invocation, so state in the description and body when the skill should run.

The Claude platform also rejects XML tags in `name` or `description`, and the words `anthropic` and `claude` in `name` ([best practices](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices)). The bundled validator does not check these.

Keep the body under about 5,000 tokens and 500 lines, and keep file references one level deep from `SKILL.md`.

## Validation

Run both checks when `skills-ref` is installed:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/validate_skill.py" --profile agentskills <skill-directory>
skills-ref validate <skill-directory>
```

The bundled validator checks repository-specific quality rules. `skills-ref` is authoritative for the portable format.
