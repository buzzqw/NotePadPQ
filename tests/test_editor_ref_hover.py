"""Rich hover for \\ref: show the number compiled in the .aux file."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from editor.editor_widget import EditorWidget


class CompiledLabelHoverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "main.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\\end{document}\n",
            encoding="utf-8",
        )
        self.editor = EditorWidget()
        self.editor.file_path = self.root / "main.tex"

    def tearDown(self):
        self.editor.deleteLater()
        self._app.processEvents()
        self._tmp.cleanup()

    def _write_aux(self, text: str) -> None:
        (self.root / "main.aux").write_text(text, encoding="utf-8")

    def test_number_and_page_from_aux(self):
        self._write_aux(
            "\\newlabel{sec:intro}{{3}{14}{Introduzione}{section.3}{}}\n")
        self.assertEqual(
            self.editor._compiled_label_detail("sec:intro"),
            "3, p. 14",
        )

    def test_missing_label_has_no_detail(self):
        self._write_aux("\\newlabel{other}{{1}{1}}\n")
        self.assertEqual(self.editor._compiled_label_detail("sec:intro"), "")

    def test_no_aux_has_no_detail(self):
        self.assertEqual(self.editor._compiled_label_detail("sec:intro"), "")

    def test_hover_text_includes_compiled_number(self):
        self._write_aux("\\newlabel{sec:intro}{{3}{14}}\n")
        html = self.editor._semantic_hover_text(
            {"kind": "reference", "key": "sec:intro"})
        self.assertIn("Compilato:", html)
        self.assertIn("3, p. 14", html)

    def test_citation_hover_stays_textual(self):
        html = self.editor._semantic_hover_text(
            {"kind": "citation", "key": "doe2020"})
        self.assertIn("Citation:", html)
        self.assertNotIn("Compilato:", html)


if __name__ == "__main__":
    unittest.main()
