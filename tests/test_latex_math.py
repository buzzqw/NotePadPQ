"""Multi-line math extraction and user macro expansion for the hover preview."""

import tempfile
import unittest
from pathlib import Path

from core.latex_math import (
    collect_math_macros,
    collect_project_math_macros,
    extract_math_block,
    normalize_math_for_mathtext,
)


class ExtractMathBlockTest(unittest.TestCase):
    def test_inline_formula_on_the_cursor_line(self):
        block = extract_math_block(["text $x^2$ end"], 0, 7)
        self.assertIsNotNone(block)
        self.assertEqual(block.formula, "x^2")
        self.assertEqual((block.start_line, block.end_line), (0, 0))

    def test_display_brackets_across_lines(self):
        lines = ["Intro", "\\[", "a + b", "\\]", "End"]
        block = extract_math_block(lines, 2, 2)
        self.assertIsNotNone(block)
        self.assertEqual(block.formula, "a + b")
        # Il blocco include i delimitatori \[ e \] sulle righe adiacenti.
        self.assertEqual((block.start_line, block.end_line), (1, 3))

    def test_equation_environment_across_lines(self):
        lines = ["\\begin{equation}", "E = mc^2", "\\end{equation}"]
        block = extract_math_block(lines, 1, 3)
        self.assertIsNotNone(block)
        self.assertEqual(block.formula, "E = mc^2")

    def test_align_keeps_all_rows_for_normalisation(self):
        lines = ["\\begin{align}", "a &= b \\\\", "c &= d", "\\end{align}"]
        block = extract_math_block(lines, 1, 2)
        self.assertIsNotNone(block)
        self.assertIn("\\\\", block.formula)
        self.assertEqual(
            normalize_math_for_mathtext(block.formula), "a = b")

    def test_parenthesis_across_lines(self):
        block = extract_math_block(["\\(", "x + 1", "\\)"], 1, 1)
        self.assertIsNotNone(block)
        self.assertEqual(block.formula, "x + 1")

    def test_cursor_outside_formula(self):
        self.assertIsNone(extract_math_block(["text $x$ end"], 0, 0))

    def test_commented_environment_is_ignored(self):
        lines = [
            "% \\begin{equation}",
            "% E = mc^2",
            "% \\end{equation}",
        ]
        self.assertIsNone(extract_math_block(lines, 1, 4))

    def test_block_longer_than_limit_is_ignored(self):
        lines = ["\\[", "a", "b", "c", "d", "\\]"]
        self.assertIsNone(extract_math_block(lines, 2, 0, max_lines=2))


class NormalizeMathTest(unittest.TestCase):
    def test_alignment_rows_and_labels(self):
        formula = r"a &= b \label{eq:x}\\ c &= d"
        self.assertEqual(normalize_math_for_mathtext(formula), "a = b")

    def test_simple_macro_expansion(self):
        self.assertEqual(
            normalize_math_for_mathtext(r"\R^n", {"\\R": r"\mathbb{R}"}),
            r"\mathbb{R}^n",
        )

    def test_nested_macro_expansion(self):
        self.assertEqual(
            normalize_math_for_mathtext(r"\A", {"\\A": r"\B", "\\B": "x"}),
            "x",
        )


class CollectMathMacrosTest(unittest.TestCase):
    def test_newcommand_variants(self):
        macros = collect_math_macros(
            "\\newcommand{\\R}{\\mathbb{R}}\n"
            "\\newcommand*{\\N}{\\mathbb{N}}\n"
            "\\renewcommand{\\eps}{\\varepsilon}\n"
            "\\providecommand{\\foo}{bar}\n"
        )
        self.assertEqual(macros["\\R"], "\\mathbb{R}")
        self.assertEqual(macros["\\N"], "\\mathbb{N}")
        self.assertEqual(macros["\\eps"], "\\varepsilon")
        self.assertEqual(macros["\\foo"], "bar")

    def test_arguments_and_comments_are_skipped(self):
        macros = collect_math_macros(
            "\\newcommand{\\abs}[1]{\\left|#1\\right|}\n"
            "% \\newcommand{\\hidden}{x}\n"
        )
        self.assertNotIn("\\abs", macros)
        self.assertNotIn("\\hidden", macros)

    def test_declare_math_operator(self):
        macros = collect_math_macros(
            "\\DeclareMathOperator{\\argmax}{arg\\,max}\n")
        self.assertEqual(macros["\\argmax"], "\\mathrm{arg\\,max}")

    def test_project_macros_and_live_buffer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.tex"
            chapter = root / "chapter.tex"
            main.write_text(
                "\\documentclass{article}\n"
                "\\newcommand{\\R}{\\mathbb{R}}\n"
                "\\begin{document}\\input{chapter}\\end{document}\n",
                encoding="utf-8",
            )
            chapter.write_text(
                "\\newcommand{\\N}{\\mathbb{N}}\n", encoding="utf-8")
            macros = collect_project_math_macros(main)
            self.assertEqual(macros["\\R"], "\\mathbb{R}")
            self.assertEqual(macros["\\N"], "\\mathbb{N}")
            # Il buffer non salvato ha la precedenza sul file su disco.
            macros = collect_project_math_macros(
                main, "\\newcommand{\\R}{\\mathbf{R}}\n")
            self.assertEqual(macros["\\R"], "\\mathbf{R}")


if __name__ == "__main__":
    unittest.main()
