"""Citation hover with BibTeX metadata."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from editor.editor_widget import EditorWidget


class CitationHoverTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "main.tex").write_text(
            "\\documentclass{article}\n"
            "\\begin{document}\\bibliography{refs}\\end{document}\n",
            encoding="utf-8",
        )
        (self.root / "refs.bib").write_text(
            "@article{knuth1984,\n"
            "  author = {Donald E. Knuth},\n"
            "  title  = {Literate Programming},\n"
            "  year   = {1984},\n"
            "}\n",
            encoding="utf-8",
        )
        self.editor = EditorWidget()
        self.editor.file_path = self.root / "main.tex"

    def tearDown(self):
        self.editor.deleteLater()
        self._app.processEvents()
        self._tmp.cleanup()

    def test_citation_shows_author_year_title(self):
        html = self.editor._semantic_hover_text(
            {"kind": "citation", "key": "knuth1984"})
        self.assertIn("Knuth (1984)", html)
        self.assertIn("Literate Programming", html)

    def test_unknown_citation_stays_textual(self):
        html = self.editor._semantic_hover_text(
            {"kind": "citation", "key": "missing"})
        self.assertIn("Citation:", html)
        self.assertNotIn("Knuth", html)

    def test_label_hover_does_not_use_bib_metadata(self):
        html = self.editor._semantic_hover_text(
            {"kind": "reference", "key": "sec:intro"})
        self.assertIn("Label:", html)
        self.assertNotIn("Knuth", html)


if __name__ == "__main__":
    unittest.main()
