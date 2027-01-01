#!/usr/bin/env python3
"""Validate agent skill directories against a runtime-specific profile.

Usage:
    validate_skill.py [--profile claude-code|agentskills] [--strict] [--json] <skill-dir-or-SKILL.md> [...]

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
    "hooks", "paths", "shell", "license", "compatibility", "metadata",
}
AGENT_SKILLS_KEYS = {
    "name", "description", "license", "compatibility", "metadata", "allowed-tools",
}
TRUE_VALUES = {"true", "yes", "on", "1"}
FALSE_VALUES = {"false", "no", "off", "0"}
DESC_TARGET = 250
CLAUDE_LISTING_CAP = 1536
AGENT_SKILLS_DESC_CAP = 1024
BODY_LINE_MAX = 500
# Claude Code keeps an invoked skill's first 5,000 tokens after compaction, and
# the Agent Skills spec recommends staying under that. Roughly 4 characters each.
BODY_CHAR_MAX = 20_000
DOCUMENTED_VALUES = {
    "context": {"fork"},
    "effort": {"low", "medium", "high", "xhigh", "max"},
    "shell": {"bash", "powershell"},
}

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


def _outside_quotes(text):
    """Yield unquoted character offsets, including delimiters and comments.

    For quoted scalars and flow collections only. In a plain scalar a quote is
    an ordinary character, so use _uncomment_plain there.
    """
    quote = None
    previous = None
    i = 0
    while i < len(text):
        char = text[i]
        if quote:
            if quote == '"' and char == '\\':
                i += 2
                continue
            if char == quote:
                if quote == "'" and text[i + 1:i + 2] == "'":
                    i += 2
                    continue
                quote = None
        elif char in "'\"" and (previous is None or previous in "{[," or (previous == ":" and text[i - 1].isspace())):
            quote = char
        else:
            yield i, char
        if not char.isspace():
            previous = char
        i += 1
    if quote:
        raise ValueError("unterminated quoted scalar")


def _uncomment_plain(text):
    return re.split(r"(?:^|\s)#", text, maxsplit=1)[0].rstrip()


def _uncomment(value):
    """Strip a trailing comment from a whole value; its first character sets the style."""
    if not value.startswith(("'", '"', "[", "{")):
        return _uncomment_plain(value)
    for i, char in _outside_quotes(value):
        if char == "#" and (i == 0 or value[i - 1].isspace()):
            return value[:i].rstrip()
    return value.rstrip()


def _unquote(value):
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            return json.loads(value)
        except ValueError:  # YAML also permits escapes outside the JSON subset.
            return value[1:-1]
    return value


NESTED_ENTRY_RE = re.compile(
    r"""^(\s*)((?:-(?:\s+|$))*)((?:"[^"]*"|'[^']*'|[^\s:#'"\[{](?:[^:#]|:(?=\S))*?)\s*:(?=\s|$))?\s*(.*)$"""
)


CLOSED_QUOTE_RE = re.compile(r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*')""")


def _flow_is_open(value):
    """Is this a flow collection whose brackets have not all closed yet?"""
    if not value.startswith(("[", "{")):
        return False
    chars = [char for _, char in _outside_quotes(value)]
    return sum(c in "[{" for c in chars) > sum(c in "]}" for c in chars)


def _nested_lines(lines):
    """Uncomment the lines of a nested block map or list, one entry at a time."""
    entry_indent = 0  # lines indented deeper than this continue the entry
    style = None  # "plain", "block" or "open" while later lines can continue the entry
    split_quote = False  # did a quoted string run past the end of a line?
    prefix = value = ""
    for line in lines:
        if not line.strip():
            continue
        if style == "open":
            value = f"{value} {line.strip()}"
        elif style and len(line) - len(line.lstrip()) > entry_indent:
            yield line.strip() if style == "block" else _uncomment_plain(line.strip())
            continue
        else:
            margin, dashes, key, value = NESTED_ENTRY_RE.match(line).groups()
            prefix = " ".join(s for s in (dashes.strip(), key) if s)
            if prefix:
                entry_indent = len(margin + dashes) if key else len(margin)
        try:
            value = _uncomment(value)
        except ValueError:
            style, split_quote = "open", True  # the next line may close it
            continue
        if split_quote and value[0] in "'\"" and not CLOSED_QUOTE_RE.fullmatch(value):
            break  # text after the closing quote: an earlier quote was never closed
        if _flow_is_open(value):
            style = "open"
            continue
        if BLOCK_SCALAR_RE.fullmatch(value):
            style = "block"
        else:
            style = "plain" if value and value[0] not in "'\"[{" else None
        split_quote = False
        yield f"{prefix} {value}".strip()
    if split_quote:
        raise ValueError("unterminated quoted scalar")
    if style == "open":
        yield f"{prefix} {value}".strip()


def _flow_value(lines):
    """Join the lines of a flow collection, dropping each line's comment."""
    text = ""
    for line in lines:
        try:
            text = _uncomment(text)
        except ValueError:
            pass  # a quoted scalar is still open, so there is no comment to drop
        text = f"{text} {line.strip()}".strip()
    return _uncomment(text)


def _field_value(first, continuation):
    """Measure scalar contents without counting block indicators or comments."""
    if first.startswith(("'", '"')):
        return _unquote(_uncomment(" ".join([first] + [s.strip() for s in continuation])).strip())
    if first.startswith(("[", "{")):
        value = _flow_value([first] + continuation)
        if _flow_is_open(value):
            raise ValueError("unclosed flow collection")
        return value
    head = _uncomment(first)
    if BLOCK_SCALAR_RE.fullmatch(head):
        lines = list(continuation)
        while lines and not lines[-1].strip():
            lines.pop()
        indent = min((len(s) - len(s.lstrip()) for s in lines if s.strip()), default=0)
        lines = [s[indent:] for s in lines]
        if head.startswith("|"):
            return "\n".join(lines)
        return " ".join(s for s in lines if s)
    if not head:
        parts = _nested_lines(continuation)
    else:
        parts = [head] + [_uncomment_plain(line.strip()) for line in continuation]
    return " ".join(s for s in parts if s)


def parse_frontmatter(text):
    """Return (mapping, body, error) for the supported YAML subset."""
    text = text.removeprefix("\ufeff")
    match = FRONTMATTER.match(text)
    if not match:
        return None, text, "missing or unterminated frontmatter block"

    fields = {}
    current_key = None
    for line in match.group(1).splitlines():
        if not line.strip() or line[:1].isspace():
            if current_key:
                fields[current_key].append(line)
            elif line.strip() and not line.lstrip().startswith("#"):
                return None, match.group(2), f"orphaned nested frontmatter line: {line!r}"
            continue
        if line.startswith("#"):
            continue
        key_value = re.match(r"^([A-Za-z_-]+):(?:\s+(.*))?$", line)
        if not key_value:
            return None, match.group(2), f"unparseable frontmatter line: {line!r}"
        current_key = key_value.group(1)
        if current_key in fields:
            return None, match.group(2), f"duplicate frontmatter key: {current_key!r}"
        fields[current_key] = [(key_value.group(2) or "").strip()]

    frontmatter = {}
    for key, (first, *continuation) in fields.items():
        try:
            frontmatter[key] = _field_value(first, continuation)
        except ValueError as error:
            return None, match.group(2), f"invalid {key}: {error}"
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
    """Split a one-line flow mapping at top-level commas and key separators."""
    entries, stack = [], []
    start, colon = 0, None
    for i, char in _outside_quotes(inner + ","):
        if char in "[{":
            stack.append("]" if char == "[" else "}")
        elif char in "]}":
            if not stack or stack.pop() != char:
                raise ValueError("mismatched flow collection")
        elif not stack and char == ":" and colon is None:
            colon = i
        elif not stack and char == ",":
            if not inner[start:i].strip() and i == len(inner):
                break
            if colon is None or not inner[start:colon].strip():
                raise ValueError("expected a key and colon in flow mapping")
            entries.append((inner[start:colon].strip(), inner[colon + 1:i].strip()))
            start, colon = i + 1, None
    if stack:
        raise ValueError("unclosed flow collection")
    return entries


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

    first = lines[start].split(":", 1)[1].strip()
    block = []
    for line in lines[start + 1:]:
        if line.strip() and not re.match(r"^\s", line):
            break
        if line.strip() and not line.lstrip().startswith("#"):
            block.append(line)

    inline = _flow_value([first] + block) if first.startswith("{") else _uncomment(first)
    structural, typed, seen = [], [], set()

    def record(key, value, nested):
        if YAML_NON_STRING_SCALAR.fullmatch(key):
            typed.append(f"metadata key `{key}` is a non-string YAML scalar; quote the key")
        key = _unquote(key)
        if key in seen:
            structural.append(f"duplicate metadata key: {key!r}")
        seen.add(key)
        if value and nested and not value.startswith(("[", "{")):
            return  # a continued scalar is one string
        problem, typed_problem = _metadata_value_issue(key, value, nested)
        if problem:
            structural.append(problem)
        if typed_problem:
            typed.append(typed_problem)

    if inline and not inline.startswith("#"):
        if inline.startswith("{") and inline.endswith("}"):
            try:
                for key, value in _split_flow(inline[1:-1]):
                    record(key, value, [])
            except ValueError as error:
                structural.append(f"invalid `metadata`: {error}")
        elif inline.startswith("["):
            structural.append("`metadata` is a list; Agent Skills requires a map of string keys to string values")
        else:
            structural.append("`metadata` is a scalar; Agent Skills requires a map of string keys to string values")
        return structural, typed

    if not block:
        structural.append("`metadata` is empty; use {} for an empty map")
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
            entries.append([entry.group(1), (entry.group(2) or "").strip(), []])
        else:
            structural.append("invalid `metadata` entry; expected key: value")
    for key, value, nested in entries:
        if value.startswith(("'", '"')) and nested:
            value = " ".join([value] + [line.strip() for line in nested])
            nested = []
        record(key, _uncomment(value), nested)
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


INLINE_INJECTION_RE = re.compile(r"(?:^|(?<=\s))!`([^`]+)`", re.M)
FENCED_INJECTION_RE = re.compile(r"^[ \t]*```![^\n]*\n(.*?)^[ \t]*```", re.M | re.S)


def injected_commands(body):
    """Commands Claude Code runs before the model sees the skill.

    The inline form only runs when `!` starts a line or follows whitespace. It
    also runs inside ordinary code fences and code spans, so examples count.
    """
    return INLINE_INJECTION_RE.findall(body) + FENCED_INJECTION_RE.findall(body)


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


def link_targets(prose):
    """Single-line Markdown links and reference definitions outside code spans."""
    destination = r"""(?:<([^>]+)>|((?:\\.|[^()\s\\]|\([^()]*\))+))"""
    title = r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?"""
    inline = re.compile(r"\]\(\s*" + destination + title + r"\s*\)")
    reference = re.compile(r"^ {0,3}\[[^\]]+\]:\s*" + destination + title + r"\s*$")
    for line in prose.splitlines():
        line = re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", "", line)
        for match in (*inline.finditer(line), *reference.finditer(line)):
            yield re.sub(r"\\([() #])", r"\1", match[1] or match[2])


def validate(skill_dir, profile="claude-code"):
    errors, warnings = [], []
    directory = Path(skill_dir).resolve()
    if directory.name == "SKILL.md" and directory.is_file():
        directory = directory.parent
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
        if key == "version":
            # Common enough in published skills to name the fix.
            if profile == "claude-code":
                warnings.append("Claude Code ignores top-level `version`. Move it to "
                                "`metadata.version` as a quoted string.")
            else:
                errors.append("top-level `version` is not in the Agent Skills spec, and "
                              "skills-ref rejects it. Move it to `metadata.version` "
                              "as a quoted string.")
        elif key not in known_keys:
            message = f"unknown {profile} frontmatter key `{key}`"
            (warnings if profile == "claude-code" else errors).append(message)

    name = frontmatter.get("name", "")
    description = frontmatter.get("description", "")

    if profile == "agentskills":
        if not name:
            errors.append("Agent Skills requires `name`")
        elif not NAME_RE.fullmatch(name) or len(name) > 64:
            errors.append("`name` must be <=64 lowercase letters, digits, and single hyphens")
        elif name != directory.name:
            errors.append(f"Agent Skills requires name `{name}` to match directory `{directory.name}`")
        if not description.strip():
            errors.append("Agent Skills requires a non-empty `description`")
        elif len(description) > AGENT_SKILLS_DESC_CAP:
            errors.append(f"description is {len(description)} chars; Agent Skills cap is {AGENT_SKILLS_DESC_CAP}")
        compatibility = frontmatter.get("compatibility", "")
        if compatibility and len(compatibility) > 500:
            errors.append("`compatibility` exceeds the Agent Skills 500-character cap")
    else:
        if not description.strip():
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

    try:
        structural, typed = metadata_issues(text)
    except ValueError as error:
        structural, typed = [f"invalid `metadata`: {error}"], []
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

    if profile == "claude-code":
        for key, documented in DOCUMENTED_VALUES.items():
            value = frontmatter.get(key, "")
            if value and value not in documented:
                warnings.append(f"`{key}: {value}` is not a documented value; use {', '.join(sorted(documented))}")
        if frontmatter.get("context") != "fork":
            for key in ("agent", "background"):
                if key in frontmatter:
                    warnings.append(f"`{key}` only applies with `context: fork`")

    if "$ARGUMENTS" in body and "argument-hint" not in frontmatter:
        warnings.append("body consumes $ARGUMENTS but frontmatter has no `argument-hint`")
    if "argument-hint" in frontmatter and not body_uses_arguments(body, frontmatter):
        warnings.append("`argument-hint` is declared but the body does not consume positional or named arguments")

    tools = frontmatter.get("allowed-tools", "")
    if re.search(r"(?:^|[,\s\[])(?:-\s*)?Bash(?:\(\*\))?(?:$|[,\s\]])", tools):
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
    for link in link_targets(prose_without_fences):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:|^//", link):
            continue
        try:
            path = unquote(re.split(r"[?#]", link, maxsplit=1)[0], errors="strict")
            if "\x00" in path:
                raise ValueError("null byte")
            if path and not (directory / path).exists():
                errors.append(f"broken relative link: {link}")
        except (OSError, ValueError):
            errors.append(f"invalid relative link: {link}")

    body_lines = len(body.splitlines())
    if body_lines > BODY_LINE_MAX:
        warnings.append(f"body is {body_lines} lines (> {BODY_LINE_MAX}); move conditional detail to references")
    if len(body) > BODY_CHAR_MAX:
        warnings.append(
            f"body is {len(body)} chars, over roughly 5,000 tokens; Claude Code can drop the rest after "
            "compaction, so put key rules first and move conditional detail to references"
        )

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
