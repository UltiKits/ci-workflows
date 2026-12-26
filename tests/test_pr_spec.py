import unittest

from scripts.pr_spec import check


BODY = """Closes #42

## What and why
Add a pull request check.

## Threat model
Read-only access to pull request metadata.

## Tests
Ran unit tests.

UAT: not required — CI only
Breaking: none
Docs: https://example.org/guide
"""


class PrSpecTest(unittest.TestCase):
    def validate(self, body=BODY, author="contributor", lookup=None):
        if lookup is None:
            lookup = lambda number: {"state": "open"} if number == 42 else None
        return check(body, author, lookup)

    def test_complete_body(self):
        for keyword in ("Closes", "fIXEs", "Resolves"):
            with self.subTest(keyword=keyword):
                result = self.validate(BODY.replace("Closes", keyword))
                self.assertEqual([], result.errors)
                self.assertFalse(result.exempt)

    def test_alternative_field_values(self):
        body = BODY.replace("not required — CI only", "required - Changes login")
        body = body.replace("Breaking: none", "Breaking: Drops the legacy format")
        body = body.replace("https://example.org/guide", "none")
        self.assertEqual([], self.validate(body).errors)

    def test_common_markdown_and_metadata_variants(self):
        for original, replacement in (
            ("UAT: not required — CI only", "uat: Not Required – CI only"),
            ("UAT: not required — CI only", "UAT: Required – Changes login"),
            ("Docs: https://example.org/guide", "Docs: None"),
            ("Docs: https://example.org/guide", "Docs: owner/repo#42"),
            ("## Tests", "## Tests:"),
            ("## Tests", "### Tests"),
        ):
            with self.subTest(replacement=replacement):
                self.assertIn(original, BODY)
                self.assertEqual([], self.validate(BODY.replace(original, replacement)).errors)

    def test_level_three_sections_do_not_supply_content_for_each_other(self):
        body = BODY.replace("## Threat model", "### Threat model").replace("## Tests", "### Tests")
        body = body.replace("Read-only access to pull request metadata.", "")
        self.assertEqual(["Threat model"], self.validate(body).errors)

    def test_unclosed_comment_is_stripped_only_to_end_of_line(self):
        self.assertEqual([], self.validate("<!-- stray opener\n" + BODY).errors)
        self.assertEqual(["Issue"], self.validate(BODY.replace("Closes #42", "<!-- Closes #42")).errors)

    def test_each_section_must_have_content(self):
        for text, heading in (
            ("Add a pull request check.", "What and why"),
            ("Read-only access to pull request metadata.", "Threat model"),
            ("Ran unit tests.", "Tests"),
        ):
            with self.subTest(heading=heading):
                self.assertEqual([heading], self.validate(BODY.replace(text, "")).errors)

    def test_each_metadata_line_is_required_and_well_formed(self):
        for field, invalid in (
            ("UAT", "UAT: required — <reason>"),
            ("Breaking", "Breaking:   "),
            ("Docs", "Docs:   "),
        ):
            for replacement in ("", invalid):
                with self.subTest(field=field, replacement=replacement):
                    lines = [replacement if line.startswith(field + ":") else line
                             for line in BODY.splitlines()]
                    self.assertEqual([field], self.validate("\n".join(lines)).errors)

    def test_docs_accepts_none_links_and_explanations(self):
        for value in ("README, CHANGELOG", "none.", "none", "None", "https://example.org/guide",
                      "<https://example.org/guide>", "[guide](https://example.org/guide)", "owner/repo#42"):
            with self.subTest(value=value):
                body = BODY.replace("Docs: https://example.org/guide", f"Docs: {value}")
                self.assertEqual([], self.validate(body).errors)

    def test_docs_rejects_empty_placeholder_missing_and_duplicate_lines(self):
        for line in ("Docs:", "Docs: <!-- README -->", "Docs: TODO", "Docs: <link>", "Docs: ...",
                     "", "Docs: none\nDocs: README"):
            with self.subTest(line=line):
                body = BODY.replace("Docs: https://example.org/guide", line)
                self.assertEqual(["Docs"], self.validate(body).errors)

    def test_comments_and_placeholders_do_not_count(self):
        examples = """<!--
Closes #42
## What and why
An example change.
## Threat model
Example analysis.
## Tests
An example test.
UAT: required — Example reason
Breaking: none
Docs: none
-->
## What and why
<description>
## Threat model
TODO
## Tests
- [ ]
UAT: not required — <reason>
Breaking: <description>
Docs: <link>
"""
        self.assertEqual(
            ["Issue", "What and why", "Threat model", "Tests", "UAT", "Breaking", "Docs"],
            self.validate(examples).errors,
        )
        self.assertEqual([], self.validate("<!-- hidden -->\n" + BODY).errors)

    def test_code_examples_do_not_supply_declarations(self):
        for example in ("`Closes #42`", "```md\nCloses #42\n```", "    Closes #42"):
            with self.subTest(example=example):
                self.assertEqual(["Issue"], self.validate(BODY.replace("Closes #42", example)).errors)

    def test_cross_repository_references_do_not_count(self):
        for reference in ("Closes another/project#42", "Closes https://github.com/owner/repo/issues/42"):
            with self.subTest(reference=reference):
                self.assertEqual(["Issue"], self.validate(BODY.replace("Closes #42", reference)).errors)

    def test_closed_issue_pull_request_and_missing_issue_do_not_count(self):
        for issue in ({"state": "closed"}, {"state": "open", "pull_request": {}}, None):
            with self.subTest(issue=issue):
                self.assertEqual(["Issue"], self.validate(lookup=lambda number: issue).errors)

    def test_only_one_reference_must_resolve_to_an_open_issue(self):
        self.assertEqual([], self.validate("Fixes #1\n" + BODY).errors)

    def test_only_named_bots_are_exempt(self):
        def unexpected_lookup(number):
            self.fail(f"Unexpected issue lookup: {number}")

        for author in ("dependabot[bot]", "renovate[bot]"):
            with self.subTest(author=author):
                result = self.validate("Closes #42", author, unexpected_lookup)
                self.assertTrue(result.exempt)
                self.assertEqual([], result.errors)
        self.assertFalse(self.validate("", "other[bot]").exempt)


if __name__ == "__main__":
    unittest.main()
