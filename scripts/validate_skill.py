#!/usr/bin/env python3
"""Validate agent skill directories against a runtime-specific profile.

Usage:
    validate_skill.py [--profile claude-code|agentskills] [--strict] [--json] <skill-dir> [...]

Exit 0 = pass, 1 = errors or warnings in strict mode, 2 = bad usage.
The parser intentionally supports the frontmatter shapes used by skills without
adding a PyYAML dependency. Portable Agent Skills should also be checked with
the upstream `skills-ref validate` command when it is available.
"""

import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote


CLAUDE_KEYS = {
    "name", "description", "when_to_use", "argument-hint", "arguments",
    "disable-model-invocation", "user-invocable", "allowed-tools",
    "disallowed-tools", "model", "effort", "context", "agent", "background",
    "hooks", "paths", "shell", "license", "compatibility", "metadata", "version",
}
AGENT_SKILLS_KEYS = {
    "name", "description", "license", "compatibility", "metadata", "allowed-tools",
    "version",
}
TRUE_VALUES = {"true", "yes", "on", "1"}
FALSE_VALUES = {"false", "no", "off", "0"}
DESC_TARGET = 250
CLAUDE_LISTING_CAP = 1536
AGENT_SKILLS_DESC_CAP = 1024
BODY_LINE_MAX = 500

SIDE_EFFECT_PATTERNS = [
    (r"git\s+push\b", "git push"),
    (r"gh\s+(?:pr|issue|release)\s+(?:create|merge|close|edit)\b", "gh mutation"),
    (r"rm\s+-rf?\b", "rm -r"),
    (r"git\s+reset\s+--hard\b", "git reset --hard"),
    (r"curl\b[^\n]*\s-X\s*(?:POST|PUT|DELETE|PATCH)\b", "mutating HTTP call"),
    (r"(?:npm|cargo)\s+publish\b|twine\s+upload\b", "package publish"),
]
COMMAND_PREFIX = re.compile(
    r"^\s*(?:(?:[-*]|\d+\.)\s+)?(?:on approval:\s*)?(?:run\s+)?",
    re.I,
)
GATE_RE = re.compile(
    r"\b(confirm|confirmation|approval|approve|wait for (?:the )?user|explicit permission)\b",
    re.I,
)
NEGATION_RE = re.compile(r"\b(?:do not|don't|never|must not|without running)\b", re.I)
PLACEHOLDER_RE = re.compile(
    r"\[(?:Your|Insert|Add|Enter|Describe|Specify|Choose|TODO)[^\]]*\]|\b\d{4}-XX-XX\b"
)
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)(.*)\Z", re.M | re.S)


def parse_frontmatter(text):
    """Return (mapping, body, error) for the supported YAML subset."""
    text = text.removeprefix("\ufeff")
    match = FRONTMATTER.match(text)
    if not match:
        return None, text, "missing or unterminated frontmatter block"

    frontmatter = {}
    current_key = None
    for line in match.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if re.match(r"^\s+", line):
            if not current_key:
                return None, match.group(2), f"orphaned nested frontmatter line: {line!r}"
            frontmatter[current_key] += " " + line.strip()
            continue
        key_value = re.match(r"^([A-Za-z_-]+):\s*(.*)$", line)
        if not key_value:
            return None, match.group(2), f"unparseable frontmatter line: {line!r}"
        current_key = key_value.group(1)
        if current_key in frontmatter:
            return None, match.group(2), f"duplicate frontmatter key: {current_key!r}"
        frontmatter[current_key] = key_value.group(2).strip().strip('"').strip("'")
    return frontmatter, match.group(2), None


YAML_NON_STRING_SCALAR = re.compile(
    r"^(?:[-+]?(?:\d[\d_]*|0x[0-9a-fA-F]+|0o[0-7]+)"
    r"|[-+]?(?:\d[\d_]*)?\.\d+(?:[eE][-+]?\d+)?|[-+]?\d+(?:\.\d*)?[eE][-+]?\d+"
    r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)"
    r"|true|True|TRUE|false|False|FALSE|yes|Yes|YES|no|No|NO|on|On|ON|off|Off|OFF"
    r"|null|Null|NULL|~|\d{4}-\d{2}-\d{2})$"
)
BLOCK_SCALAR_RE = re.compile(r"^[|>][-+0-9]*$")


def _split_flow(inner):
    """Split the inside of a flow collection on top-level commas."""
    parts, depth, current = [], 0, ""
    for char in inner:
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    parts.append(current)
    return [part.strip() for part in parts if part.strip()]


def _metadata_value_issue(key, value, nested_lines):
    """Classify one `metadata` entry: (structural problem, typed-scalar problem)."""
    if not value:
        if not nested_lines:
            return None, f"`metadata.{key}` is empty, which YAML reads as null; quote it (`\"\"`) to keep a string"
        kind = "a list" if nested_lines[0].lstrip().startswith("-") else "a nested map"
        return f"`metadata.{key}` is {kind}; Agent Skills metadata values must be strings", None
    if value.startswith("["):
        return f"`metadata.{key}` is a list; Agent Skills metadata values must be strings", None
    if value.startswith("{"):
        return f"`metadata.{key}` is a nested map; Agent Skills metadata values must be strings", None
    if value[0] in "\"'" or BLOCK_SCALAR_RE.match(value):
        return None, None
    plain = re.split(r"\s+#", value, maxsplit=1)[0].strip()
    if YAML_NON_STRING_SCALAR.match(plain):
        return None, (
            f"`metadata.{key}` is the unquoted YAML scalar `{plain}`, which YAML loaders read as a "
            f"non-string; quote it (`{key}: \"{plain}\"`)"
        )
    return None, None


def metadata_issues(text):
    """Return (structural, typed) problems with the `metadata` field.

    The Agent Skills spec defines `metadata` as a map from string keys to string
    values. parse_frontmatter flattens indented lines into one string, so this
    reads the raw frontmatter block instead. Structural problems (metadata is
    not a map, or a value is a list or nested map) break the string->string
    contract outright; typed problems are unquoted scalars such as `3`, `1.0`,
    or `true` that generic YAML loaders turn into numbers or booleans.
    """
    match = FRONTMATTER.match(text.removeprefix("\ufeff"))
    if not match:
        return [], []
    lines = match.group(1).splitlines()
    start = next((i for i, line in enumerate(lines) if re.match(r"^metadata:", line)), None)
    if start is None:
        return [], []

    inline = lines[start].split(":", 1)[1].strip()
    block = []
    for line in lines[start + 1:]:
        if line.strip() and not re.match(r"^\s", line):
            break
        if line.strip() and not line.lstrip().startswith("#"):
            block.append(line)

    structural, typed = [], []

    def record(key, value, nested):
        problem, typed_problem = _metadata_value_issue(key, value, nested)
        if problem:
            structural.append(problem)
        if typed_problem:
            typed.append(typed_problem)

    if inline and not inline.startswith("#"):
        if inline.startswith("{") and inline.endswith("}"):
            for entry in _split_flow(inline[1:-1]):
                key, _, value = entry.partition(":")
                record(key.strip().strip("\"'"), value.strip(), [])
        elif inline.startswith("["):
            structural.append("`metadata` is a list; Agent Skills requires a map of string keys to string values")
        else:
            structural.append("`metadata` is a scalar; Agent Skills requires a map of string keys to string values")
        return structural, typed

    if not block:
        return structural, typed
    child_indent = len(block[0]) - len(block[0].lstrip())
    if block[0].lstrip().startswith("-"):
        structural.append("`metadata` is a list; Agent Skills requires a map of string keys to string values")
        return structural, typed

    entries = []  # [key, value, nested lines]
    for line in block:
        indent = len(line) - len(line.lstrip())
        if indent > child_indent and entries:
            entries[-1][2].append(line)
            continue
        entry = re.match(r"^\s*(\"[^\"]*\"|'[^']*'|[^:#]+?)\s*:(?:\s+(.*))?$", line)
        if entry:
            entries.append([entry.group(1).strip("\"'"), (entry.group(2) or "").strip(), []])
        elif entries:
            entries[-1][2].append(line)
    for key, value, nested in entries:
        # A plain scalar continued on deeper lines is still one string.
        if value and nested:
            continue
        record(key, value, nested)
    return structural, typed


def boolean_value(value):
    normalized = str(value).strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    return None


def named_arguments(raw):
    """Extract declared argument identifiers from scalar or simple list syntax."""
    if not raw:
        return []
    return re.findall(r"\b[a-z_][a-z0-9_-]*\b", raw, re.I)


def body_uses_arguments(body, frontmatter):
    if re.search(r"\$ARGUMENTS(?:\[\d+\])?|\$\d+\b", body):
        return True
    return any(
        re.search(rf"\${re.escape(name)}\b", body)
        for name in named_arguments(frontmatter.get("arguments", ""))
    )


LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s")


CLAUSE_BREAK_RE = re.compile(r"[:;.,]|--|—")


def _negated_before(text, position):
    """Does a negation actually apply to the command at `position`?

    Two ways to get this wrong, and the old code took the first: killing the
    whole line on any negation anywhere in it. That read
    "Never skip this: run git push origin main." as an instruction NOT to push,
    so writing the warning away took one word.

    A negation disarms a command only when it precedes it IN THE SAME CLAUSE.
    "do not run git push" negates the push. "Never skip this: run git push"
    negates the skipping -- the colon ends the clause the negation governs.
    """
    for match in NEGATION_RE.finditer(text):
        if match.end() > position:
            continue
        if CLAUSE_BREAK_RE.search(text[match.end():position]):
            continue
        return True
    return False


def side_effect_hits(body):
    """[(label, line index)] for every command-like side effect in the body.

    Returns positions, not just labels, because the caller has to ask whether
    THAT command is gated -- a body-wide answer lets one gated step vouch for an
    ungated one.

    Backticks are flattened before matching. They used to survive the prefix
    strip, so `run \x60git push origin main\x60` produced the candidate
    "\x60git push origin main\x60" and no pattern anchored at a backtick ever
    matched -- the detector missed the single most common way a skill writes a
    command.
    """
    hits = []
    for index, raw_line in enumerate(body.splitlines()):
        line = raw_line.replace("`", " ").strip()
        if not line:
            continue
        commandish = COMMAND_PREFIX.sub("", line)
        for pattern, label in SIDE_EFFECT_PATTERNS:
            match = re.search(pattern, commandish, re.I)
            if match and not _negated_before(commandish, match.start()):
                hits.append((label, index))
    return hits


def executable_side_effects(body):
    """Labels only -- the shape callers and tests already expect."""
    return sorted({label for label, _ in side_effect_hits(body)})


def gate_scopes(lines):
    """Map each line index to the text of its enclosing list item or paragraph.

    A gate has to cover the step it belongs to, not the whole document.
    `GATE_RE.search(body)` meant one "Confirm the tests pass" in step 1 silently
    vouched for an ungated `rm -rf` in step 3 -- so the warning the README
    advertises could be switched off by a single unrelated word.
    """
    scope_of = {}
    start = 0

    def close(end):
        text = "\n".join(lines[start:end])
        for index in range(start, end):
            scope_of[index] = text

    for index, line in enumerate(lines):
        if index == start:
            continue
        if not line.strip():
            close(index)
            start = index + 1
        elif LIST_ITEM_RE.match(line):
            close(index)
            start = index
    close(len(lines))
    return scope_of


def ungated_side_effects(body):
    """Labels whose own step carries no confirmation gate."""
    lines = body.splitlines()
    scope_of = gate_scopes(lines)
    return sorted({
        label for label, index in side_effect_hits(body)
        if not GATE_RE.search(scope_of.get(index, ""))
    })


def injected_commands(body):
    commands = []
    for line in body.splitlines():
        commands.extend(re.findall(r"!`([^`]+)`", line))
    return commands


def prose_lines(body):
    """Yield non-example lines, respecting the opening fence length and marker."""
    fence = None
    for line in body.splitlines():
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1]
        else:
            yield line


def validate(skill_dir, profile="claude-code"):
    errors, warnings = [], []
    directory = Path(skill_dir).resolve()
    skill_file = directory / "SKILL.md"
    if not skill_file.is_file():
        return [f"{directory}: no SKILL.md"], []

    try:
        text = skill_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        return [f"{skill_file}: could not read UTF-8 text ({error})"], []
    frontmatter, body, error = parse_frontmatter(text)
    if error:
        return [f"{skill_file}: {error}"], []

    known_keys = CLAUDE_KEYS if profile == "claude-code" else AGENT_SKILLS_KEYS
    for key in frontmatter:
        if key not in known_keys:
            message = f"unknown {profile} frontmatter key `{key}`"
            (warnings if profile == "claude-code" else errors).append(message)

    if "version" in frontmatter:
        warnings.append("top-level `version` is not portable. Move it to "
                        "`metadata.version` as a quoted string for skills-ref.")

    name = frontmatter.get("name", "")
    description = frontmatter.get("description", "")

    if profile == "agentskills":
        if not name:
            errors.append("Agent Skills requires `name`")
        elif not NAME_RE.fullmatch(name) or len(name) > 64:
            errors.append("`name` must be <=64 lowercase letters, digits, and single hyphens")
        elif name != directory.name:
            errors.append(f"Agent Skills requires name `{name}` to match directory `{directory.name}`")
        if not description:
            errors.append("Agent Skills requires a non-empty `description`")
        elif len(description) > AGENT_SKILLS_DESC_CAP:
            errors.append(f"description is {len(description)} chars; Agent Skills cap is {AGENT_SKILLS_DESC_CAP}")
        compatibility = frontmatter.get("compatibility", "")
        if compatibility and len(compatibility) > 500:
            errors.append("`compatibility` exceeds the Agent Skills 500-character cap")
    else:
        if not description:
            warnings.append("no `description`; Claude Code will use the body's first paragraph")
        else:
            when = frontmatter.get("when_to_use", "")
            combined = len(description) + len(when) + int(bool(when))
            if combined > CLAUDE_LISTING_CAP:
                errors.append(
                    f"description+when_to_use is {combined} chars; Claude Code truncates at {CLAUDE_LISTING_CAP}"
                )
            disabled = boolean_value(frontmatter.get("disable-model-invocation", "false"))
            if len(description) > DESC_TARGET and disabled is not True:
                warnings.append(
                    f"description is {len(description)} chars; recommended ambient budget is ~{DESC_TARGET}"
                )
        if name and name != directory.name:
            warnings.append(
                f"frontmatter name `{name}` differs from directory `{directory.name}`; "
                "Claude Code registers both as commands; portable Agent Skills require them to match"
            )

    structural, typed = metadata_issues(text)
    if profile == "agentskills":
        errors.extend(structural)
        warnings.extend(typed)
    else:
        # Claude Code accepts `metadata` and ignores it, so a non-string value
        # does not break the skill there; it does break portability.
        warnings.extend(f"{problem} (not portable)" for problem in structural + typed)

    for key in ("disable-model-invocation", "user-invocable", "background"):
        if key in frontmatter and boolean_value(frontmatter[key]) is None:
            errors.append(f"`{key}` must be a recognized boolean value")

    if "$ARGUMENTS" in body and "argument-hint" not in frontmatter:
        warnings.append("body consumes $ARGUMENTS but frontmatter has no `argument-hint`")
    if "argument-hint" in frontmatter and not body_uses_arguments(body, frontmatter):
        warnings.append("`argument-hint` is declared but the body does not consume positional or named arguments")

    tools = frontmatter.get("allowed-tools", "")
    if re.search(r"(?:^|[,\s\[])(?:-\s*)?Bash(?:$|[,\s\]])", tools):
        warnings.append("`allowed-tools` grants unscoped `Bash`; scope the grant to required commands")

    disabled = boolean_value(frontmatter.get("disable-model-invocation", "false"))
    side_effects = ungated_side_effects(body)
    if profile == "claude-code" and disabled is not True and side_effects:
        warnings.append(
            f"model-invocable skill contains ungated side-effect commands ({', '.join(side_effects)})"
        )

    for command in injected_commands(body):
        uses_untrusted_args = bool(re.search(r"\$ARGUMENTS|\$\d+\b", command)) or any(
            re.search(rf"\${re.escape(name)}\b", command)
            for name in named_arguments(frontmatter.get("arguments", ""))
        )
        if uses_untrusted_args:
            errors.append("dynamic command injection interpolates skill arguments; pass untrusted input safely instead")
        command_hits = [label for pattern, label in SIDE_EFFECT_PATTERNS if re.search(pattern, command, re.I)]
        if command_hits:
            errors.append(f"dynamic command injection performs a side effect ({', '.join(sorted(set(command_hits)))})")

    if frontmatter.get("context") == "fork" and not re.search(r"^\s*(?:\d+\.|- |## )", body, re.M):
        warnings.append("`context: fork` body lacks an explicit task or structured instructions")

    prose_without_fences = "\n".join(prose_lines(body))
    for link in re.findall(r"\]\(([^)\n]+)\)", prose_without_fences):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:|^//", link):
            continue
        target = re.sub(r"""\s+["'][^"']*["']$""", "", link.strip())
        path = unquote(re.split(r"[?#]", target.strip("<>"), maxsplit=1)[0])
        if path and not (directory / path).exists():
            errors.append(f"broken relative link: {link}")

    body_lines = len(body.splitlines())
    if body_lines > BODY_LINE_MAX:
        warnings.append(f"body is {body_lines} lines (> {BODY_LINE_MAX}); move conditional detail to references")

    if PLACEHOLDER_RE.search(prose_without_fences):
        warnings.append("possible unfilled scaffold placeholder outside a fenced template")

    if re.search(r"(?:AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36}|sk-[A-Za-z0-9]{40,})", text):
        errors.append("possible credential in skill text")

    return errors, warnings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("claude-code", "agentskills"), default="claude-code")
    parser.add_argument("--json", action="store_true", help="print a machine-readable report")
    parser.add_argument("--strict", action="store_true", help="fail on warnings as well as errors")
    parser.add_argument("skill_dirs", nargs="+")
    args = parser.parse_args(argv)

    results = []
    for skill_dir in args.skill_dirs:
        errors, warnings = validate(skill_dir, args.profile)
        passed = not errors and not (args.strict and warnings)
        results.append(dict(path=skill_dir, passed=passed, errors=errors, warnings=warnings))
        if not args.json:
            status = "PASS" if passed else "FAIL"
            print(f"\n{skill_dir} [{args.profile}]: {status}")
            for error in errors:
                print(f"  ERROR: {error}")
            for warning in warnings:
                print(f"  warning: {warning}")
    failed = sum(not row["passed"] for row in results)
    if args.json:
        print(json.dumps(dict(profile=args.profile, strict=args.strict, failed=failed,
                              skills=results), indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
