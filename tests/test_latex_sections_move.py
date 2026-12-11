"""Spostamento blocchi sezione (core): scope sorelle, no-op, clamp."""

import unittest

from core.latex_sections import move_section_text, sibling_scope

TEXT = "\\section{A}\na1\n\\subsection{A1}\na2\n\\section{B}\nb1\n\\section{C}\nc1\n"
SECS = [("section", "A", 0), ("subsection", "A1", 2),
        ("section", "B", 4), ("section", "C", 6)]


class MoveSectionTest(unittest.TestCase):
    def test_move_with_subsections_before_sibling(self):
        out, start = move_section_text(TEXT, SECS, 0, 3)
        self.assertLess(out.index("\\section{B}"), out.index("\\section{A}"))
        self.assertLess(out.index("\\section{A}"), out.index("\\section{C}"))
        self.assertLess(out.index("\\section{A}"), out.index("\\subsection{A1}"))
        self.assertLess(out.index("\\subsection{A1}"), out.index("\\section{C}"))
        self.assertEqual(start, 2)

    def test_move_to_head(self):
        out, start = move_section_text(TEXT, SECS, 2, 0)
        self.assertTrue(out.startswith("\\section{B}"))
        self.assertEqual(start, 0)

    def test_noop_positions(self):
        for dst in (0, 1):
            out, _ = move_section_text(TEXT, SECS, 0, dst)
            self.assertEqual(out, TEXT)

    def test_clamp_beyond_end(self):
        out, _ = move_section_text(TEXT, SECS, 3, 99)
        self.assertLess(out.index("\\section{B}"), out.index("\\section{C}"))

    def test_nested_scope_stays_inside_parent(self):
        # A1 è l'unica subsection di A: ogni destinazione è no-op o clamp interno.
        out, _ = move_section_text(TEXT, SECS, 1, 0)
        self.assertEqual(out, TEXT)
        out, _ = move_section_text(TEXT, SECS, 1, 3)
        self.assertEqual(out, TEXT)

    def test_scope_of_section(self):
        scope = sibling_scope(SECS, 0, 8)
        self.assertIsNotNone(scope)
        start_line, end_line, siblings = scope
        self.assertEqual((start_line, end_line), (0, 8))
        self.assertEqual(siblings, [0, 2, 3])

    def test_invalid_index_noop(self):
        out, start = move_section_text(TEXT, SECS, 99, 0)
        self.assertEqual(out, TEXT)
        self.assertEqual(start, 0)


if __name__ == "__main__":
    unittest.main()
