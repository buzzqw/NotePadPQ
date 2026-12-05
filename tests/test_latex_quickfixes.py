"""Deterministic ChkTeX Quick Fixes and their dialog integration."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from core.latex_quickfixes import quick_fix_for


class _Diagnostic:
    def __init__(self, code: str, column: int, source: str = "chktex"):
        self.code = code
        self.column = column
        self.source = source
        self.line = 1
        self.file = None


class QuickFixMappingTest(unittest.TestCase):
    def _fix(self, code: str, line: str, column: int):
        return quick_fix_for(_Diagnostic(code, column), line)

    def test_command_terminated_with_space(self):
        line = r"\LaTeX is great"
        fix = self._fix("1", line, 7)
        self.assertIsNotNone(fix)
        self.assertEqual(fix.apply(line), r"\LaTeX{} is great")

    def test_nonbreaking_space_before_ref(self):
        line = r"see \ref{fig:x}"
        fix = self._fix("2", line, 4)
        self.assertIsNotNone(fix)
        self.assertEqual(fix.apply(line), r"see~\ref{fig:x}")

    def test_dots(self):
        line = r"a ... b"
        fix = self._fix("11", line, 3)
        self.assertIsNotNone(fix)
        self.assertEqual(fix.apply(line), r"a \dots b")

    def test_inline_math_delimiters(self):
        line = r"$x^2$"
        fix = self._fix("45", line, 2)
        self.assertIsNotNone(fix)
        self.assertEqual(fix.apply(line), r"\(x^2\)")

    def test_display_math_delimiters(self):
        line = r"$$x$$"
        fix = self._fix("46", line, 3)
        self.assertIsNotNone(fix)
        self.assertEqual(fix.apply(line), r"\[x\]")

    def test_quotes(self):
        line = 'He said "hi".'
        opening = self._fix("18", line, 9)
        self.assertIsNotNone(opening)
        self.assertEqual(opening.apply(line), "He said ``hi\".")
        closing = self._fix("33", opening.apply(line), 12)
        self.assertIsNotNone(closing)
        self.assertEqual(closing.apply(opening.apply(line)), "He said ``hi''.")

    def test_unknown_code_or_source_has_no_fix(self):
        self.assertIsNone(self._fix("99", r"\LaTeX is", 7))
        self.assertIsNone(
            quick_fix_for(_Diagnostic("1", 7, source="lacheck"), r"\LaTeX is"))

    def test_apply_multiple_edits_in_reverse_order(self):
        fix = quick_fix_for(_Diagnostic("46", 3), r"$$x$$")
        self.assertEqual(fix.apply(r"$$x$$"), r"\[x\]")


class QuickFixDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        from editor.editor_widget import EditorWidget
        from ui.latex_external_tools_dialog import LatexExternalToolsDialog

        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "main.tex"
        self.path.write_text("\\LaTeX is great\n", encoding="utf-8")
        self.editor = EditorWidget()
        self.editor.file_path = self.path
        self.editor.setText(self.path.read_text(encoding="utf-8"))
        self.dialog = LatexExternalToolsDialog(self.editor)

    def tearDown(self):
        self.dialog.deleteLater()
        self.editor.deleteLater()
        self._app.processEvents()
        self._tmp.cleanup()

    def _add(self, code: str, column: int) -> None:
        from core.latex_external_tools import LatexDiagnostic
        self.dialog._add_diagnostic(LatexDiagnostic(
            file=str(self.path), line=1, column=column,
            message="test", severity="warning", source="chktex",
            code=code,
        ))

    def test_fix_button_enabled_and_applies(self):
        self._add("1", 7)
        self.dialog._tree.setCurrentItem(self.dialog._tree.topLevelItem(0))
        self.assertTrue(self.dialog._fix_button.isEnabled())
        self.dialog._apply_fix()
        self.assertEqual(self.editor.text(), "\\LaTeX{} is great\n")
        self.assertEqual(self.dialog._tree.topLevelItemCount(), 0)

    def test_fix_button_disabled_for_other_file(self):
        from core.latex_external_tools import LatexDiagnostic
        self.dialog._add_diagnostic(LatexDiagnostic(
            file=str(self.path.parent / "other.tex"), line=1, column=7,
            message="test", severity="warning", source="chktex",
            code="1",
        ))
        self.dialog._tree.setCurrentItem(self.dialog._tree.topLevelItem(0))
        self.assertFalse(self.dialog._fix_button.isEnabled())


if __name__ == "__main__":
    unittest.main()
