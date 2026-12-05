"""Section promote/demote: subtree shifting expressed as line edits."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.latex_structure import (
    section_shift_edits,
    toggle_math_delimiters,
    wrap_with_environment,
)


def apply_edits(text: str, edits) -> str:
    lines = text.split("\n")
    for edit in edits:
        line = lines[edit.line]
        lines[edit.line] = (
            line[:edit.start_column] + edit.replacement
            + line[edit.end_column:]
        )
    return "\n".join(lines)


def _offset(text: str, line: int, column: int) -> int:
    lines = text.split("\n")
    return sum(len(item) + 1 for item in lines[:line]) + column


def apply_selection_edit(text: str, edit) -> str:
    start = _offset(text, edit.start_line, edit.start_column)
    end = _offset(text, edit.end_line, edit.end_column)
    return text[:start] + edit.replacement + text[end:]


class SectionShiftTest(unittest.TestCase):
    def test_demote_shifts_the_whole_subtree(self):
        text = (
            "\\section{A}\n"
            "\\subsection{A1}\n"
            "text\n"
            "\\section{B}\n"
        )
        edits = section_shift_edits(text, 0, 1)
        self.assertEqual(
            [edit.replacement for edit in edits],
            ["\\subsubsection", "\\subsection"],
        )
        self.assertEqual(
            apply_edits(text, edits),
            "\\subsection{A}\n"
            "\\subsubsection{A1}\n"
            "text\n"
            "\\section{B}\n",
        )

    def test_promote_only_the_current_subtree(self):
        text = (
            "\\chapter{C}\n"
            "\\section{S}\n"
            "\\subsection{SS}\n"
        )
        edits = section_shift_edits(text, 2, -1)
        self.assertEqual(
            [edit.line for edit in edits], [2])
        self.assertEqual(
            apply_edits(text, edits),
            "\\chapter{C}\n\\section{S}\n\\section{SS}\n",
        )

    def test_starred_commands_keep_the_star(self):
        text = "\\section*{A}\n"
        edits = section_shift_edits(text, 0, 1)
        self.assertEqual(edits[0].replacement, "\\subsection*")

    def test_out_of_range_is_a_noop(self):
        self.assertEqual(section_shift_edits("\\part{P}\n", 0, -1), [])
        self.assertEqual(
            section_shift_edits("\\subparagraph{P}\n", 0, 1), [])

    def test_preamble_before_the_first_section_is_a_noop(self):
        text = "\\documentclass{article}\n\\section{A}\n"
        self.assertEqual(section_shift_edits(text, 0, 1), [])

    def test_commented_or_escaped_sections_are_ignored(self):
        text = (
            "% \\section{Commented}\n"
            "\\\\section{Escaped}\n"
            "\\sectioning{Not a section}\n"
        )
        self.assertEqual(section_shift_edits(text, 0, 1), [])

    def test_cursor_in_body_shifts_the_containing_section(self):
        text = "\\section{A}\ntext\nmore text\n"
        edits = section_shift_edits(text, 2, 1)
        self.assertEqual(edits[0].replacement, "\\subsection")

    def test_edits_have_line_and_column_information(self):
        text = "  \\section{A}\n"
        edits = section_shift_edits(text, 0, 1)
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0].line, 0)
        self.assertEqual(edits[0].start_column, 2)
        self.assertEqual(edits[0].end_column, 10)


class WrapSelectionTest(unittest.TestCase):
    def test_wraps_text_in_environment(self):
        self.assertEqual(
            wrap_with_environment("a\nb", "itemize"),
            "\\begin{itemize}\na\nb\n\\end{itemize}",
        )

    def test_options_are_kept(self):
        self.assertEqual(
            wrap_with_environment("x", "minipage", "0.5\\linewidth"),
            "\\begin{minipage}[0.5\\linewidth]\nx\n\\end{minipage}",
        )

    def test_trailing_newlines_are_trimmed(self):
        self.assertEqual(
            wrap_with_environment("x\n\n", "center"),
            "\\begin{center}\nx\n\\end{center}",
        )


class ToggleMathDelimitersTest(unittest.TestCase):
    def _toggle(self, text: str, line: int = 0, column: int = 1):
        return toggle_math_delimiters(text, line, column)

    def test_inline_dollar_to_parenthesis(self):
        edit = self._toggle("$x^2$")
        self.assertEqual(apply_selection_edit("$x^2$", edit), "\\(x^2\\)")

    def test_parenthesis_to_dollar(self):
        text = "\\(x^2\\)"
        edit = self._toggle(text)
        self.assertEqual(apply_selection_edit(text, edit), "$x^2$")

    def test_double_dollar_to_brackets(self):
        text = "$$x$$"
        edit = self._toggle(text)
        self.assertEqual(apply_selection_edit(text, edit), "\\[x\\]")

    def test_brackets_to_equation_star(self):
        text = "\\[x\\]"
        edit = self._toggle(text)
        self.assertEqual(
            apply_selection_edit(text, edit),
            "\\begin{equation*}x\\end{equation*}",
        )

    def test_equation_star_to_align_star(self):
        text = "\\begin{equation*}x\\end{equation*}"
        edit = self._toggle(text)
        self.assertEqual(
            apply_selection_edit(text, edit),
            "\\begin{align*}x\\end{align*}",
        )

    def test_align_star_with_tabs_is_refused(self):
        text = "\\begin{align*}a &= b\\end{align*}"
        self.assertIsNone(self._toggle(text))

    def test_align_star_without_tabs_returns_to_brackets(self):
        text = "\\begin{align*}x\\end{align*}"
        edit = self._toggle(text)
        self.assertEqual(apply_selection_edit(text, edit), "\\[x\\]")

    def test_multiline_block(self):
        text = "\\[\na + b\n\\]"
        edit = toggle_math_delimiters(text, 1, 2)
        self.assertEqual(
            apply_selection_edit(text, edit),
            "\\begin{equation*}\na + b\n\\end{equation*}",
        )

    def test_commented_math_is_ignored(self):
        self.assertIsNone(toggle_math_delimiters("% $x$", 0, 3))

    def test_numbered_environment_is_left_alone(self):
        text = "\\begin{equation}x\\end{equation}"
        self.assertIsNone(self._toggle(text))

    def test_cursor_outside_math(self):
        self.assertIsNone(toggle_math_delimiters("plain text", 0, 3))


if __name__ == "__main__":
    unittest.main()
