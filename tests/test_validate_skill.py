import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

from scripts import validate_skill
from scripts.validate_skill import parse_frontmatter, validate


class ValidateSkillTests(unittest.TestCase):
    def make_skill(self, name, frontmatter, body="Follow the task instructions."):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name) / name
        directory.mkdir()
        (directory / "SKILL.md").write_text(
            f"---\n{frontmatter}\n---\n\n{body}\n", encoding="utf-8"
        )
        return directory

    def test_listing_counts_separator_only_when_needed(self):
        for length, over in [(735, False), (736, True)]:
            skill = self.make_skill("listing", "name: listing\ndescription: " +
                                    "x" * 800 + "\nwhen_to_use: " + "y" * length)
            errors, _ = validate(skill)
            self.assertEqual(any("truncates" in e for e in errors), over)

    def test_description_limits_exclude_comments_and_block_markers(self):
        for value in ('>- # note\n  ' + 'x' * 1024, '"%s" # note' % ('x' * 1024),
                      '|-\n  ' + 'y' * 511 + '\n  ' + 'x' * 512):
            skill = self.make_skill("guide", "name: guide # keep\ndescription: " + value)
            self.assertEqual(validate(skill, "agentskills"), ([], []))

    def test_empty_descriptions_are_missing(self):
        for value in ["# see body", ">-", '""', "'  '"]:
            skill = self.make_skill("guide", "name: guide\ndescription: " + value)
            errors, _ = validate(skill, "agentskills")
            self.assertTrue(any("non-empty" in e for e in errors), value)

    def test_literal_lines_and_comments(self):
        header = ("---\nname: 'guide' # note\ndescription: |-\n"
                  "  # hash\n  It's here\n  ---\nwhen_to_use: 'it''s # here' # note\n"
                  "disable-model-invocation: true # user-only\n---\nBody")
        fm, body, error = parse_frontmatter(header)
        self.assertIsNone(error)
        self.assertEqual(fm, {"name": "guide", "description": "# hash\nIt's here\n---",
                              "when_to_use": "it's # here", "disable-model-invocation": "true"})
        self.assertEqual(body, "Body")

    def test_double_quote_escapes_and_punctuation(self):
        fm, _, error = parse_frontmatter('---\nname: guide\ndescription: "a \\"#\\" b" # ignored\n---')
        self.assertIsNone(error)
        self.assertEqual(fm["description"], 'a "#" b')

    def test_reject_unterminated_and_missing_separator(self):
        for field in ['name:guide', 'description: "unfinished']:
            self.assertIsNotNone(parse_frontmatter("---\n" + field + "\n---")[2])

    def test_top_level_version(self):
        header = "name: guide\ndescription: Guide to reviews."
        skill = self.make_skill("guide", header + '\nversion: "1.0"')
        self.assertEqual(validate(skill, "agentskills"), ([
            "top-level `version` is not in the Agent Skills spec, and skills-ref rejects it. "
            "Move it to `metadata.version` as a quoted string."], []))
        self.assertEqual(validate(skill, "claude-code"), ([], [
            "Claude Code ignores top-level `version`. Move it to `metadata.version` "
            "as a quoted string."]))

        skill = self.make_skill("guide", header + '\nmetadata:\n  version: "1.0"')
        for profile in ("claude-code", "agentskills"):
            with self.subTest(profile=profile):
                self.assertEqual(validate(skill, profile), ([], []))

    def test_json_and_strict(self):
        skill = self.make_skill("guide", 'name: guide\ndescription: Guide.\nmetadata:\n  revision: 2')
        clean = self.make_skill("plain", "name: plain\ndescription: Example.")
        for strict in (True, False):
            args = ["--profile", "agentskills", "--json", str(skill), str(clean)]
            if strict:
                args.insert(0, "--strict")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = validate_skill.main(args)
            report = json.loads(output.getvalue())
            self.assertEqual((report["failed"], code), (int(strict), int(strict)))
            self.assertEqual([r["passed"] for r in report["skills"]], [not strict, True])
            self.assertTrue(report["skills"][0]["warnings"])

    def test_malformed_utf8_does_not_stop_batch(self):
        bad = self.make_skill("bad", "name: bad")
        (bad / "SKILL.md").write_bytes(b"\xff")
        good = self.make_skill("good", "name: good\ndescription: Example.")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = validate_skill.main(["--json", str(bad), str(good)])
        self.assertEqual(code, 1)
        rows = json.loads(output.getvalue())["skills"]
        self.assertIn("UTF-8", rows[0]["errors"][0])
        self.assertTrue(rows[1]["passed"])

    def test_delimiter_is_an_entire_line(self):
        self.assertTrue(parse_frontmatter("---\nname: x\n---broken\n")[2])
        self.assertIsNone(parse_frontmatter("---\nname: x\n---  ")[2])

    def test_examples_and_encoded_links(self):
        body = ("~~~~markdown\n~~~\n[example](missing.md) [TODO fill]\n"
                "```\n~~~~~\n[guide](a%20b.md#section)\n"
                '[guide](<a b.md> "Read this")\n[real](missing-real.md)')
        skill = self.make_skill("guide", "name: guide\ndescription: Guide.", body)
        (skill / "a b.md").touch()
        errors, warnings = validate(skill)
        self.assertEqual(errors, ["broken relative link: missing-real.md"])
        self.assertEqual(warnings, [])

    def test_link_titles_parentheses_and_references(self):
        body = ('`[example](fake)` [guide](<https://example.org/docs>)\n'
                '[v1](plan(v1).md "Client\'s plan")\n'
                '[v2](plan\\(v2\\).md)\n[docs]: <a file.md>\n'
                '[malformed](file%00.md)\n[missing]: deleted.md')
        skill = self.make_skill("guide", "name: guide\ndescription: Guide.", body)
        for filename in ["plan(v1).md", "plan(v2).md", "a file.md"]:
            (skill / filename).touch()
        errors, _ = validate(skill)
        self.assertEqual(errors, ["invalid relative link: file%00.md",
                                  "broken relative link: deleted.md"])

    def test_newline_does_not_make_an_extra_body_line(self):
        skill = self.make_skill("guide", "name: guide\ndescription: Guide.",
                                "x\n" * 498 + "x")  # helper adds one blank line
        self.assertEqual(validate(skill), ([], []))
        with (skill / "SKILL.md").open("a", encoding="utf-8") as stream:
            stream.write("extra\n")
        self.assertIn("501 lines", validate(skill)[1][0])

    def test_valid_portable_skill_passes(self):
        skill = self.make_skill(
            "data-review",
            "name: data-review\ndescription: Reviews data when a user requests a quality check.",
        )
        errors, warnings = validate(skill, "agentskills")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [])

    def test_portable_name_must_match_directory(self):
        skill = self.make_skill(
            "data-review",
            "name: other-name\ndescription: Reviews data when requested.",
        )
        errors, _ = validate(skill, "agentskills")
        self.assertTrue(any("match directory" in error for error in errors))

    def test_portable_requires_name_and_description(self):
        skill = self.make_skill("empty", "license: MIT")
        errors, _ = validate(skill, "agentskills")
        self.assertTrue(any("requires `name`" in error for error in errors))
        self.assertTrue(any("requires a non-empty `description`" in error for error in errors))

    def test_claude_accepts_current_background_and_boolean_aliases(self):
        skill = self.make_skill(
            "deploy",
            "name: deploy\ndescription: Deploys on explicit request.\n"
            "disable-model-invocation: yes\ncontext: fork\nbackground: no",
            "## Task\n\n1. Run git push after approval.",
        )
        errors, warnings = validate(skill)
        self.assertEqual(errors, [])
        self.assertFalse(any("side-effect" in warning for warning in warnings))

    def test_invalid_boolean_fails(self):
        skill = self.make_skill(
            "deploy",
            "name: deploy\ndescription: Deploys on explicit request.\nbackground: sometimes",
        )
        errors, _ = validate(skill)
        self.assertTrue(any("recognized boolean" in error for error in errors))

    def test_named_argument_counts_as_consumed(self):
        skill = self.make_skill(
            "fix-issue",
            "name: fix-issue\ndescription: Fixes an issue.\n"
            "argument-hint: '[issue]'\narguments: issue",
            "Fix issue $issue.",
        )
        _, warnings = validate(skill)
        self.assertFalse(any("does not consume" in warning for warning in warnings))

    def test_unused_argument_hint_warns(self):
        skill = self.make_skill(
            "fix-issue",
            "name: fix-issue\ndescription: Fixes an issue.\nargument-hint: '[issue]'",
        )
        _, warnings = validate(skill)
        self.assertTrue(any("does not consume" in warning for warning in warnings))

    def test_duplicate_frontmatter_key_fails(self):
        _, _, error = parse_frontmatter(
            "---\nname: first\nname: second\ndescription: Duplicate.\n---\nBody\n"
        )
        self.assertIn("duplicate", error)

    def test_ungated_side_effect_warns(self):
        skill = self.make_skill(
            "ship",
            "name: ship\ndescription: Ships a release.",
            "1. Run git push origin main.",
        )
        _, warnings = validate(skill)
        self.assertTrue(any("ungated side-effect" in warning for warning in warnings))

    def test_gated_or_explanatory_side_effect_does_not_warn(self):
        skill = self.make_skill(
            "ship",
            "name: ship\ndescription: Reviews a release workflow.",
            "Anything that changes external state, such as `git push`, requires confirmation.",
        )
        _, warnings = validate(skill)
        self.assertFalse(any("side-effect" in warning for warning in warnings))

    def test_dynamic_command_rejects_argument_interpolation(self):
        skill = self.make_skill(
            "lookup",
            "name: lookup\ndescription: Looks up a user-provided item.\nargument-hint: '[query]'",
            "!`tool lookup $ARGUMENTS`\n\nSummarize the result.",
        )
        errors, _ = validate(skill)
        self.assertTrue(any("interpolates skill arguments" in error for error in errors))

    def test_dynamic_command_allows_environment_variable(self):
        skill = self.make_skill(
            "environment",
            "name: environment\ndescription: Reports the current environment.",
            "!`printf $SHELL`\n\nReport the configured shell.",
        )
        errors, _ = validate(skill)
        self.assertFalse(any("interpolates skill arguments" in error for error in errors))

    def test_dynamic_command_rejects_side_effect(self):
        skill = self.make_skill(
            "ship",
            "name: ship\ndescription: Ships a release.",
            "!`git push origin main`",
        )
        errors, _ = validate(skill)
        self.assertTrue(any("dynamic command injection performs" in error for error in errors))

    def test_fenced_dynamic_commands_are_checked(self):
        header = "name: ship\ndescription: Ships a release.\nargument-hint: '[branch]'"
        for command, expected in [("git log $ARGUMENTS", "interpolates skill arguments"),
                                  ("git status\ngit push origin main", "performs a side effect")]:
            errors, _ = validate(self.make_skill("ship", header, f"```!\n{command}\n```"))
            self.assertTrue(any(expected in error for error in errors), command)
        for body in ("```!\ngit status --short\n```\n\nReview $ARGUMENTS.",
                     "```bash\ngit log $ARGUMENTS\n```"):
            self.assertEqual(validate(self.make_skill("ship", header, body))[0], [], body)

    def test_inline_injection_only_counts_where_claude_code_runs_it(self):
        header = "name: ship\ndescription: Ships a release.\nargument-hint: '[branch]'"
        # Claude Code leaves `KEY=!` alone but does run examples in fences and code spans.
        for body, runs in [("KEY=!`git log $0`", False), ("- Log: !`git log $0`", True),
                           ("```markdown\n!`git log $0`\n```", True),
                           ("Use `` !`git log $0` `` here.", True)]:
            errors, _ = validate(self.make_skill("ship", header, body))
            self.assertEqual(any("interpolates" in error for error in errors), runs, body)

    def test_builder_only_consumes_arguments_once(self):
        # Claude Code substitutes unescaped placeholders even in explanatory text.
        body = (Path(validate_skill.__file__).parents[1] / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?<!\\)\$(?:ARGUMENTS|\d)", body), ["$ARGUMENTS"])

    def test_accepts_a_path_to_the_skill_file(self):
        skill = self.make_skill("guide", "name: guide\ndescription: Guides when requested.")
        self.assertEqual(validate(skill / "SKILL.md", "agentskills"), ([], []))
        self.assertTrue(validate(skill / "OTHER.md")[0])

    def test_wildcard_bash_grant_is_unscoped(self):
        for tools, unscoped in [("Bash(*)", True), ("Read, Bash(*)", True), ("[Bash(*)]", True),
                                ("Bash(git *)", False), ("Bash(* --help)", False)]:
            skill = self.make_skill("guide", "name: guide\ndescription: Guides.\nallowed-tools: " + tools)
            self.assertEqual(any("unscoped" in w for w in validate(skill)[1]), unscoped, tools)

    def test_undocumented_or_inert_values_warn(self):
        for extra, expected in [("context: forked", 1), ("effort: huge", 1), ("shell: zsh", 1),
                                ("agent: Explore", 1), ("background: false", 1),
                                ("context: fork\nagent: Explore\nbackground: false", 0),
                                ("effort: xhigh\nshell: bash", 0)]:
            skill = self.make_skill("guide", "name: guide\ndescription: Guides.\n" + extra, "- Do it.")
            errors, warnings = validate(skill)
            self.assertEqual((errors, len(warnings)), ([], expected), extra)

    def test_body_size_is_measured_in_characters_as_well_as_lines(self):
        header = "name: guide\ndescription: Guides when requested."
        for size, over in [(19_000, False), (21_000, True)]:
            for profile in ("claude-code", "agentskills"):
                _, warnings = validate(self.make_skill("guide", header, "x" * size), profile)
                self.assertEqual(any("5,000 tokens" in w for w in warnings), over)

    def test_relative_link_has_positive_and_negative_controls(self):
        skill = self.make_skill(
            "guide",
            "name: guide\ndescription: Loads a guide when requested.",
            "Read [the guide](references/guide.md).",
        )
        reference = skill / "references"
        reference.mkdir()
        (reference / "guide.md").write_text("# Guide\n", encoding="utf-8")
        errors, _ = validate(skill)
        self.assertFalse(any("broken relative link" in error for error in errors))
        (reference / "guide.md").unlink()
        errors, _ = validate(skill)
        self.assertTrue(any("broken relative link" in error for error in errors))

    def test_credential_detector_has_positive_and_negative_controls(self):
        skill = self.make_skill(
            "secrets",
            "name: secrets\ndescription: Documents credential handling.",
            "Never include tokens such as ghp_EXAMPLE.",
        )
        errors, _ = validate(skill)
        self.assertFalse(any("credential" in error for error in errors))
        (skill / "SKILL.md").write_text(
            "---\nname: secrets\ndescription: Bad fixture.\n---\n"
            "ghp_abcdefghijklmnopqrstuvwxyzABCDEFGHIJ\n",
            encoding="utf-8",
        )
        errors, _ = validate(skill)
        self.assertTrue(any("credential" in error for error in errors))

    def test_name_directory_mismatch_warning_matches_current_claude_code(self):
        # Claude Code now registers the frontmatter `name` as the command in a
        # skill directory (the directory name still works too), so the warning
        # must not claim the directory alone sets the command name.
        skill = self.make_skill(
            "tool-using",
            "name: commit\ndescription: Commits when the user asks.",
        )
        errors, warnings = validate(skill)
        self.assertEqual(errors, [])
        mismatch = [w for w in warnings if "differs from directory" in w]
        self.assertEqual(len(mismatch), 1)
        self.assertNotIn("uses the directory as the command name", mismatch[0])
        self.assertIn("portable Agent Skills require them to match", mismatch[0])

class SideEffectDetectionTests(unittest.TestCase):
    """Regressions from a review of the v0.2 hardening. Each of these returned
    the wrong answer on the branch as submitted."""

    def test_a_backticked_command_is_detected(self):
        """The single most common way a skill writes a command. Backticks
        survived the prefix strip, so the anchored match never saw the command
        and every one of these read as clean."""
        self.assertEqual(
            validate_skill.executable_side_effects("run `git push origin main`"),
            ["git push"],
        )

    def test_a_mid_sentence_command_is_detected(self):
        """re.match anchored at line start, so prose around the command hid it."""
        self.assertEqual(
            validate_skill.executable_side_effects(
                "Then run `git push origin main` to publish the release."
            ),
            ["git push"],
        )

    def test_a_bulleted_backticked_command_is_detected(self):
        self.assertEqual(
            validate_skill.executable_side_effects("- run `rm -rf build`"),
            ["rm -r"],
        )

    def test_a_negation_still_suppresses_its_own_command(self):
        for body in ("Do not run git push origin main.", "Don't run `rm -rf build`."):
            self.assertEqual(validate_skill.executable_side_effects(body), [], body)

    def test_a_negation_about_something_else_does_not_suppress(self):
        """The old check killed the whole line on any negation in it, so
        "Never skip this: ..." disarmed the command after the colon. The
        negation governs the clause it is in."""
        self.assertEqual(
            validate_skill.executable_side_effects("Never skip this: run git push origin main."),
            ["git push"],
        )


class GateScopeTests(unittest.TestCase):
    def test_a_gate_on_an_unrelated_step_does_not_disarm_the_warning(self):
        """GATE_RE.search(body) was body-global: one "Confirm" anywhere bought a
        free pass for every ungated command in the document."""
        body = "1. Confirm the tests pass.\n2. Run git push origin main.\n3. Run rm -rf build."
        self.assertEqual(validate_skill.ungated_side_effects(body), ["git push", "rm -r"])

    def test_a_gate_in_the_same_step_does_disarm_it(self):
        body = "1. Confirm with the user, then run git push origin main."
        self.assertEqual(validate_skill.ungated_side_effects(body), [])

    def test_each_step_is_judged_on_its_own_gate(self):
        body = (
            "1. Ask for approval, then run `git push origin main`.\n"
            "2. Run `rm -rf build`.\n"
        )
        self.assertEqual(validate_skill.ungated_side_effects(body), ["rm -r"])


class PlainScalarQuoteTests(unittest.TestCase):
    """Quotes are literal inside a plain scalar. Expected values are PyYAML's."""

    make_skill = ValidateSkillTests.make_skill

    def test_quotes_in_plain_scalars_are_literal(self):
        for source, expected in (
            ('Use when asked to check "this," "that," or anything else.',
             'Use when asked to check "this," "that," or anything else.'),
            ('Use when asked:"this" or:"that', 'Use when asked:"this" or:"that'),
            ("Rock, 'n roll", "Rock, 'n roll"),
            ('Check "this," "that" # note, "x', 'Check "this," "that"'),
            ('use, "a #b" c', 'use, "a'),
            ('C#, "x', 'C#, "x'),
            ('see {"a, "b} or [x, "y', 'see {"a, "b} or [x, "y'),
            ('Check\n  "this," "that," or\n  \'twas, "x # note', 'Check "this," "that," or \'twas, "x'),
            ('\n  Check "this," "that', 'Check "this," "that'),
            ('# note\n  Check, "that', 'Check, "that'),
            ('\n    Check\n  - "this, \'that', 'Check - "this, \'that'),
        ):
            with self.subTest(source=source):
                skill = self.make_skill("demo", "name: demo\ndescription: " + source)
                self.assertEqual(validate(skill, "agentskills"), ([], []))
                fm, _, error = parse_frontmatter((skill / "SKILL.md").read_text(encoding="utf-8"))
                self.assertIsNone(error)
                self.assertEqual(fm["description"], expected)

    def test_unterminated_quoted_scalars_still_fail(self):
        for field, source in (
            ("description", '"unfinished, \'x\''),
            ("description", "'it''s unfinished"),
            ("allowed-tools", '[Read, "Bash]'),
            ("allowed-tools", '[Read,\n  "Bash]'),
            ("allowed-tools", '[Read, "Bash\n  Edit]'),
            ("metadata", "{a: 'x}"),
            ("metadata", '\n  author: "team'),
            ("metadata", '\n  a: x\n  b: [y, "z]'),
            ("hooks", '\n  a: "x\n  b: "y"'),
            ("hooks", '\n  a: [x, "y\n  b: "z"'),
            ("hooks", '\n  - "x\n  - "y"'),
            ("hooks", '\n  - name: x\n    matcher: "Bash'),
        ):
            with self.subTest(source=source):
                self.assertEqual(parse_frontmatter(f"---\n{field}: {source}\n---\n")[2],
                                 f"invalid {field}: unterminated quoted scalar")

    def test_quotes_still_protect_hashes_outside_plain_scalars(self):
        for source, expected in (
            ('"a, # b" # note', "a, # b"),
            ('[a, "b # c"] # note', '[a, "b # c"]'),
            ('["a", # it\'s\n  b: "c # d", # note\n  e]', '["a", b: "c # d", e]'),
            ('[a, "b\n  # c", # it\'s\n  \'d, "e\n  f\'] # note', '[a, "b # c", \'d, "e f\']'),
            ('\n  - "a # b" # note\n  - n: x\n    m: "c # d"', '- "a # b" - n: x m: "c # d"'),
            ('\n  a: | # note\n    "b # c"\n    # d\n  e: f # note', 'a: | "b # c" # d e: f'),
            ('\n  - >-\n    b, "c # d\n  - e # note', '- >- b, "c # d - e'),
            ('\n  - "one\n    - two # x" # note\n  - b', '- "one - two # x" - b'),
            ('\n  - m: ["one\n      two", c] # note\n    n: d', '- m: ["one two", c] n: d'),
            ('\n  - "one\n  - two # x"\n  - b', '- "one - two # x" - b'),
            ('\n  a:\n    b\n  c: "d # e"', 'a: b c: "d # e"'),
            ('\n  a: [x, # note\n    y, "b # c"\n  ]\n  d: e', 'a: [x, y, "b # c" ] d: e'),
            ('\n  a:b: "c # d"', 'a:b: "c # d"'),
            ('\n  a: say\n    "b, \'c # note\n  d: "e # f"', 'a: say "b, \'c d: "e # f"'),
        ):
            with self.subTest(source=source):
                fm, _, error = parse_frontmatter(f"---\nhooks: {source}\n---\n")
                self.assertIsNone(error)
                self.assertEqual(fm["hooks"], expected)

    def test_plain_metadata_values(self):
        for metadata in ('note: check "this," "that," ok', "note: rock, 'n roll # it's",
                         'note: say\n    "this, \'that', '"a: b": c, "d',
                         'note: |\n    it: "x\n  other: "y # z"'):
            with self.subTest(metadata=metadata):
                skill = self.make_skill("demo", "name: demo\ndescription: Demo.\nmetadata:\n  " + metadata)
                self.assertEqual(validate(skill, "agentskills"), ([], []))


class MetadataValueTests(unittest.TestCase):
    """The Agent Skills spec defines `metadata` as a map of string keys to
    string values. parse_frontmatter flattens nested lines into one string, so
    lists and nested maps under `metadata` used to pass the agentskills profile."""

    make_skill = ValidateSkillTests.make_skill

    def portable(self, metadata):
        skill = self.make_skill(
            "data-review",
            "name: data-review\ndescription: Reviews data when requested.\n" + metadata,
        )
        return validate(skill, "agentskills")

    def test_flow_quotes_delimiters_and_comments(self):
        for metadata in (
            """metadata: {author: "Family, Given", title: "plan: [one] # two"} # notes""",
            """metadata: {'group:name': 'it''s, true', "v": "1.0",}""",
            r'''metadata: {owner: "team \"A\", docs", summary: "quotes", "yes": ok}''',
            "metadata: {}",
        ):
            self.assertEqual(self.portable(metadata), ([], []), metadata)

    def test_malformed_metadata(self):
        for metadata in ("metadata:", "metadata: {a: [x, y}", "metadata: {missing}",
                         "metadata: {a: x,, b: y}", "metadata:\n  missing-colon",
                         'metadata: {title: "never ended}'):
            self.assertTrue(self.portable(metadata)[0], metadata)

    def test_duplicate_metadata(self):
        for metadata in ("metadata: {author: x, 'author': y}",
                         'metadata:\n  author: team\n  "author": people'):
            errors, _ = self.portable(metadata)
            self.assertTrue(any("duplicate metadata key" in e for e in errors))

    def test_flow_entry_after_comma_and_bracket_in_quote(self):
        errors, warnings = self.portable('metadata: {note: "one, [two", tags: [a, b], enabled: true}')
        self.assertEqual(len(errors), 1)
        self.assertIn("metadata.tags", errors[0])
        self.assertEqual(len(warnings), 1)
        self.assertIn("metadata.enabled", warnings[0])

    def test_empty_with_comment_and_non_string_key(self):
        errors, warnings = self.portable('metadata:\n  123: text\n  description: # empty')
        self.assertFalse(errors)
        self.assertEqual(len(warnings), 2)
        self.assertIn("metadata key", warnings[0])
        self.assertIn("empty", warnings[1])

    def test_flow_list_value_fails_portable_profile(self):
        errors, warnings = self.portable("metadata: {tags: [a, b]}")
        self.assertEqual(errors, ["`metadata.tags` is a list; Agent Skills metadata values must be strings"])
        self.assertEqual(warnings, [])

    def test_block_list_value_fails_portable_profile(self):
        errors, _ = self.portable("metadata:\n  author: example-org\n  tags:\n    - a\n    - b")
        self.assertEqual(errors, ["`metadata.tags` is a list; Agent Skills metadata values must be strings"])

    def test_nested_map_value_fails_portable_profile(self):
        errors, _ = self.portable("metadata:\n  owner:\n    team: infra")
        self.assertEqual(errors, ["`metadata.owner` is a nested map; Agent Skills metadata values must be strings"])

    def test_metadata_that_is_not_a_map_fails_portable_profile(self):
        errors, _ = self.portable("metadata:\n  - a\n  - b")
        self.assertEqual(errors, ["`metadata` is a list; Agent Skills requires a map of string keys to string values"])
        errors, _ = self.portable("metadata: just-a-string")
        self.assertEqual(errors, ["`metadata` is a scalar; Agent Skills requires a map of string keys to string values"])

    def test_unquoted_number_warns_but_passes(self):
        errors, warnings = self.portable("metadata:\n  revision: 3")
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [
            "`metadata.revision` is the unquoted YAML scalar `3`, which YAML loaders read as a "
            "non-string; quote it (`revision: \"3\"`)"
        ])

    def test_string_values_pass_clean(self):
        for metadata in (
            'metadata:\n  author: example-org\n  version: "1.0"',
            "metadata: {author: example-org, team: 'infra'}",
            "metadata:\n  summary: >\n    folded text\n    over lines\n  note: a plain scalar\n    continued here",
        ):
            errors, warnings = self.portable(metadata)
            self.assertEqual((errors, warnings), ([], []), metadata)

    def test_claude_code_profile_warns_instead_of_failing(self):
        skill = self.make_skill(
            "data-review",
            "name: data-review\ndescription: Reviews data when requested.\nmetadata: {tags: [a, b]}",
        )
        errors, warnings = validate(skill)
        self.assertEqual(errors, [])
        self.assertEqual(warnings, [
            "`metadata.tags` is a list; Agent Skills metadata values must be strings (not portable)"
        ])


class FlowSyntaxTests(unittest.TestCase):
    make_skill = ValidateSkillTests.make_skill

    def test_multiline_metadata(self):
        for field in ('metadata:\n  note: "first\n    second"', 'metadata: {note: "first\n  second"}'):
            with self.subTest(field=field):
                skill = self.make_skill("demo", "name: demo\ndescription: Demo.\n" + field)
                self.assertEqual(validate(skill, "agentskills"), ([], []))

    def test_tools(self):
        for tools, valid in [('[foo:"bar]', True), ('[Read, Grep', False), ('["Read]', False)]:
            with self.subTest(tools=tools):
                _, _, error = parse_frontmatter(f"---\nallowed-tools: {tools}\n---\nBody")
                self.assertEqual(error is None, valid)


if __name__ == "__main__":
    unittest.main()
