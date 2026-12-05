"""BibTeX formatting, sorting and duplicate detection."""

import unittest

from core.bibtex_format import (
    find_duplicate_keys,
    format_bibtex,
    parse_bib_entries,
    sort_bibtex,
)


class ParseBibEntriesTest(unittest.TestCase):
    def test_parses_entries_and_skips_metadata_blocks(self):
        text = (
            "@string{jan = {January}}\n"
            "@comment{ignored @article{fake, title={x}}}\n"
            "@article{a, author={A}, title={T}}\n"
            "@book(b, author={B}, year={2020})\n"
        )
        entries = parse_bib_entries(text)
        self.assertEqual([entry.key for entry in entries], ["a", "b"])
        self.assertEqual(entries[1].kind, "book")

    def test_ignores_nested_at_sign_in_values(self):
        text = '@misc{a, note={contact @foo bar}, title={T}}\n'
        entries = parse_bib_entries(text)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].key, "a")


class FormatBibtexTest(unittest.TestCase):
    def test_aligns_fields_and_adds_trailing_comma(self):
        text = "@article{a,author={A},title={T},year={2020}}\n"
        self.assertEqual(
            format_bibtex(text),
            "@article{a,\n"
            "  author = {A},\n"
            "  title  = {T},\n"
            "  year   = {2020},\n"
            "}\n",
        )

    def test_format_is_idempotent(self):
        text = "@article{a,author={A},title={T}}\n"
        once = format_bibtex(text)
        self.assertEqual(format_bibtex(once), once)

    def test_preserves_comments_strings_and_nested_values(self):
        text = (
            "% keep me\n"
            "@string{jan = {January}}\n"
            "@article{a, title={A {Nested}, title}, year={2020}}\n"
        )
        formatted = format_bibtex(text)
        self.assertIn("% keep me", formatted)
        self.assertIn("@string{jan = {January}}", formatted)
        self.assertIn("title = {A {Nested}, title}", formatted)

    def test_parenthesized_entry_becomes_braced(self):
        text = "@book(key, author={A})\n"
        self.assertEqual(
            format_bibtex(text),
            "@book{key,\n  author = {A},\n}\n",
        )

    def test_entry_without_fields(self):
        self.assertEqual(format_bibtex("@misc{a}\n"), "@misc{a}\n")

    def test_no_entries_returns_text_unchanged(self):
        self.assertEqual(format_bibtex("% only a comment\n"),
                         "% only a comment\n")


class SortBibtexTest(unittest.TestCase):
    def setUp(self):
        self.text = (
            "% header\n"
            "@string{jan = {January}}\n"
            "\n"
            "@article{b, author={Beta}, year={2020}}\n"
            "\n"
            "@article{a, author={Alpha}, year={2019}}\n"
            "\n"
            "@article{c, author={Gamma}}\n"
        )

    def test_sort_by_key_keeps_preamble_at_top(self):
        ordered = sort_bibtex(self.text)
        self.assertTrue(ordered.startswith("% header\n@string{jan = {January}}"))
        positions = [ordered.index(f"@article{{{key}") for key in "abc"]
        self.assertEqual(positions, sorted(positions))

    def test_sort_by_year_descending_puts_missing_year_last(self):
        ordered = sort_bibtex(self.text, by="year-desc")
        self.assertLess(ordered.index("@article{b"), ordered.index("@article{a"))
        self.assertLess(ordered.index("@article{a"), ordered.index("@article{c"))

    def test_sort_by_author(self):
        ordered = sort_bibtex(self.text, by="author")
        self.assertLess(ordered.index("@article{a"), ordered.index("@article{b"))

    def test_single_entry_is_unchanged(self):
        text = "@misc{a, title={T}}\n"
        self.assertEqual(sort_bibtex(text), text)

    def test_duplicate_keys(self):
        text = (
            "@misc{a, title={One}}\n"
            "@misc{b, title={Two}}\n"
            "@misc{a, title={Three}}\n"
        )
        self.assertEqual(find_duplicate_keys(text), {"a": 2})
        self.assertEqual(find_duplicate_keys("@misc{a}\n@misc{b}\n"), {})


if __name__ == "__main__":
    unittest.main()
