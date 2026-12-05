"""File-path completion for LaTeX commands.

The popup used to list only the current file's directory and fell back to
``.tex/.sty/.cls`` even for ``\\bibliography``.  These tests pin the project
root-relative behaviour and the ``\\graphicspath`` support.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from core.latex_references import graphicspath_dirs
from editor import autocomplete as autocomplete_module
from editor.autocomplete import AutoCompleteManager
from editor.editor_widget import EditorWidget


class GraphicsPathDirsTest(unittest.TestCase):
    def test_nested_entries_and_comments(self) -> None:
        content = r"""
% \graphicspath{{ignored/}}
\graphicspath{{img/}{../shared/pics/}}
"""
        self.assertEqual(
            graphicspath_dirs(content), ["img/", "../shared/pics/"]
        )

    def test_missing_content(self) -> None:
        self.assertEqual(graphicspath_dirs(None), [])
        self.assertEqual(graphicspath_dirs(""), [])


class ListCompletionFilesTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "main.tex").write_text("", encoding="utf-8")
        (self.root / "chapters").mkdir()
        (self.root / "chapters" / "cap1.tex").write_text("", encoding="utf-8")
        (self.root / "chapters" / "figures").mkdir()
        (self.root / "chapters" / "figures" / "plot.png").write_bytes(b"x")
        (self.root / "a").mkdir()
        (self.root / "a" / "b").mkdir()
        (self.root / "a" / "b" / "c").mkdir()
        (self.root / "a" / "b" / "c" / "deep.tex").write_text("", encoding="utf-8")
        (self.root / ".hidden").mkdir()
        (self.root / ".hidden" / "secret.tex").write_text("", encoding="utf-8")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "noise.tex").write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _list(self, exts: set[str], dirs=None) -> list[str]:
        return AutoCompleteManager._list_completion_files(
            self.root,
            dirs or [(self.root, "")],
            exts,
        )

    def test_root_relative_and_depth_limit(self) -> None:
        items = self._list({".tex"})
        self.assertIn("main.tex", items)
        self.assertIn("chapters/cap1.tex", items)
        self.assertNotIn("a/b/c/deep.tex", items)

    def test_skips_hidden_and_build_directories(self) -> None:
        items = self._list({".tex"})
        self.assertFalse(any(item.startswith(".hidden/") for item in items))
        self.assertFalse(any(item.startswith("node_modules/") for item in items))

    def test_extension_filter(self) -> None:
        self.assertIn("chapters/figures/plot.png", self._list({".png"}))
        self.assertNotIn("main.tex", self._list({".png"}))

    def test_extra_directory_prefix(self) -> None:
        shared = self.root.parent / f"{self.root.name}-shared"
        shared.mkdir()
        self.addCleanup(shutil.rmtree, shared, ignore_errors=True)
        (shared / "extra.png").write_bytes(b"x")
        items = AutoCompleteManager._list_completion_files(
            self.root,
            [(self.root, ""), (shared, "../shared/")],
            {".png"},
        )
        self.assertIn("../shared/extra.png", items)

    def test_duplicate_entries_are_removed(self) -> None:
        items = AutoCompleteManager._list_completion_files(
            self.root,
            [(self.root, ""), (self.root, "")],
            {".tex"},
        )
        self.assertEqual(items.count("main.tex"), 1)


class CompleteFilePathsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._usage_cache = autocomplete_module._USAGE_COUNTS_CACHE
        autocomplete_module._USAGE_COUNTS_CACHE = {}
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "main.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\n\\end{document}\n",
            encoding="utf-8",
        )
        (self.root / "chapters").mkdir()
        (self.root / "chapters" / "cap1.tex").write_text("", encoding="utf-8")
        (self.root / "chapters" / "cap2.tex").write_text("", encoding="utf-8")
        (self.root / "chapters" / "figures").mkdir()
        (self.root / "chapters" / "figures" / "plot.png").write_bytes(b"x")
        (self.root / "img").mkdir()
        (self.root / "img" / "logo.png").write_bytes(b"x")
        (self.root / "refs.bib").write_text("", encoding="utf-8")

        self.editor = EditorWidget()
        self.editor.file_path = self.root / "chapters" / "cap2.tex"
        self.manager = AutoCompleteManager(self.editor)
        self.captured: list[str] = []

        def capture(key, list_id, items, prefix, fuzzy=False):
            self.captured = list(items)
            return True

        self.manager._show_filtered_context = capture

    def tearDown(self) -> None:
        self.manager.shutdown()
        self.editor.deleteLater()
        self.app.processEvents()
        self._tmp.cleanup()
        autocomplete_module._USAGE_COUNTS_CACHE = self._usage_cache

    def test_tex_paths_are_root_relative(self) -> None:
        self.assertTrue(self.manager._complete_file_paths("tex", "chap"))
        self.assertIn("chapters/cap1.tex", self.captured)
        self.assertIn("main.tex", self.captured)
        self.assertNotIn("cap1.tex", self.captured)

    def test_bib_uses_bib_extension(self) -> None:
        self.assertTrue(self.manager._complete_file_paths("bib", ""))
        self.assertIn("refs.bib", self.captured)
        self.assertNotIn("main.tex", self.captured)

    def test_graphics_includes_graphicspath(self) -> None:
        from core.latex_project import invalidate_cached_text

        shared_name = f"{self.root.name}-shared"
        shared = self.root.parent / shared_name
        shared.mkdir()
        self.addCleanup(shutil.rmtree, shared, ignore_errors=True)
        (shared / "photo.png").write_bytes(b"x")
        (self.root / "main.tex").write_text(
            "\\documentclass{article}\n"
            f"\\graphicspath{{{{img/}}{{../{shared_name}/}}}}\n"
            "\\begin{document}\n\\end{document}\n",
            encoding="utf-8",
        )
        invalidate_cached_text(self.root / "main.tex")

        self.assertTrue(
            self.manager._complete_file_paths("includegraphics", "")
        )
        self.assertIn("img/logo.png", self.captured)
        self.assertIn("chapters/figures/plot.png", self.captured)
        # Directory fuori dalla radice: va offerta col percorso dichiarato.
        self.assertIn(f"../{shared_name}/photo.png", self.captured)


if __name__ == "__main__":
    unittest.main()
