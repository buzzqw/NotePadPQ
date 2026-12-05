"""Image hover resolution: current directory, project root and \\graphicspath."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from editor.editor_widget import EditorWidget


class ResolveHoverImageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "main.tex").write_text(
            "\\documentclass{article}\n"
            "\\graphicspath{{img/}}\n"
            "\\begin{document}\\input{chapters/cap}\\end{document}\n",
            encoding="utf-8",
        )
        (self.root / "chapters").mkdir()
        (self.root / "img").mkdir()
        (self.root / "img" / "logo.png").write_bytes(b"x")
        (self.root / "img" / "vector.svg").write_text("<svg/>", encoding="utf-8")
        (self.root / "chapters" / "fig.png").write_bytes(b"x")
        self.editor = EditorWidget()
        self.editor.file_path = self.root / "chapters" / "cap.tex"

    def tearDown(self):
        self.editor.deleteLater()
        self._app.processEvents()
        self._tmp.cleanup()

    def test_resolves_next_to_current_file(self):
        self.assertEqual(
            self.editor._resolve_hover_image("fig"),
            self.root / "chapters" / "fig.png",
        )

    def test_resolves_through_graphicspath(self):
        self.assertEqual(
            self.editor._resolve_hover_image("logo"),
            self.root / "img" / "logo.png",
        )

    def test_resolves_svg(self):
        self.assertEqual(
            self.editor._resolve_hover_image("vector"),
            self.root / "img" / "vector.svg",
        )

    def test_missing_reference_returns_none(self):
        self.assertIsNone(self.editor._resolve_hover_image("nope"))

    def test_markdown_does_not_use_latex_graphicspath(self):
        (self.root / "docs").mkdir()
        self.editor.file_path = self.root / "docs" / "note.md"
        self.assertIsNone(self.editor._resolve_hover_image("logo"))


if __name__ == "__main__":
    unittest.main()
