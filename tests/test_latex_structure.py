"""Section promote/demote: subtree shifting expressed as line edits."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.latex_structure import section_shift_edits


def apply_edits(text: str, edits) -> str:
    lines = text.split("\n")
    for edit in edits:
        line = lines[edit.line]
        lines[edit.line] = (
            line[:edit.start_column] + edit.replacement
            + line[edit.end_column:]
        )
    return "\n".join(lines)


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


if __name__ == "__main__":
    unittest.main()
