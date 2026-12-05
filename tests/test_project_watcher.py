"""Project watcher and .fls-derived source list."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from core.latex_artifacts import find_project_fls, project_inputs_from_fls
from core.project_watcher import ProjectWatcher


class ProjectInputsFromFlsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "chapters").mkdir()
        (self.root / "img").mkdir()
        for relative in ("main.tex", "chapters/cap1.tex", "refs.bib",
                         "img/plot.png", "main.log"):
            (self.root / relative).write_bytes(b"x")

    def tearDown(self):
        self._tmp.cleanup()

    def _write_fls(self, lines) -> Path:
        fls = self.root / "main.fls"
        fls.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return fls

    def test_filters_system_and_non_source_files(self):
        fls = self._write_fls([
            f"INPUT {self.root / 'main.tex'}",
            f"INPUT {self.root / 'chapters/cap1.tex'}",
            f"INPUT {self.root / 'refs.bib'}",
            f"INPUT {self.root / 'img/plot.png'}",
            f"INPUT {self.root / 'main.log'}",
            "INPUT /usr/share/texlive/tex/latex/base/article.cls",
            f"INPUT {self.root / 'main.tex'}",
        ])
        sources = project_inputs_from_fls(self.root / "main.tex", fls)
        self.assertEqual(sources, [
            self.root / "main.tex",
            self.root / "chapters/cap1.tex",
            self.root / "refs.bib",
            self.root / "img/plot.png",
        ])

    def test_custom_suffix_filter(self):
        fls = self._write_fls([
            f"INPUT {self.root / 'main.tex'}",
            f"INPUT {self.root / 'refs.bib'}",
        ])
        sources = project_inputs_from_fls(
            self.root / "main.tex", fls, suffixes={".bib"})
        self.assertEqual(sources, [self.root / "refs.bib"])


class FindProjectFlsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "main.tex").write_text("", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_finds_fls_next_to_root(self):
        fls = self.root / "main.fls"
        fls.write_text("", encoding="utf-8")
        self.assertEqual(find_project_fls(self.root / "main.tex"), fls)

    def test_finds_fls_in_output_directory(self):
        build = self.root / "build"
        build.mkdir()
        fls = build / "main.fls"
        fls.write_text("", encoding="utf-8")
        self.assertEqual(
            find_project_fls(self.root / "main.tex", output_dir="build"),
            fls,
        )

    def test_returns_none_without_recorder(self):
        self.assertIsNone(find_project_fls(self.root / "main.tex"))


class ProjectWatcherTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.first = self.root / "main.tex"
        self.second = self.root / "chapter.tex"
        self.first.write_text("", encoding="utf-8")
        self.second.write_text("", encoding="utf-8")
        self.watcher = ProjectWatcher()

    def tearDown(self):
        self.watcher.clear()
        self.watcher.deleteLater()
        self._app.processEvents()
        self._tmp.cleanup()

    def test_set_project_deduplicates_existing_files(self):
        self.watcher.set_project(
            self.root, [self.first, self.first, self.second])
        self.assertEqual(self.watcher.root, self.root)
        self.assertEqual(set(self.watcher.files()), {self.first, self.second})

    def test_missing_paths_are_not_watched(self):
        self.watcher.set_project(
            self.root, [self.first, self.root / "missing.tex"])
        self.assertEqual(self.watcher.files(), (self.first,))

    def test_clear(self):
        self.watcher.set_project(self.root, [self.first])
        self.watcher.clear()
        self.assertIsNone(self.watcher.root)
        self.assertEqual(self.watcher.files(), ())

    def test_file_change_signal_is_forwarded(self):
        received = []
        self.watcher.file_changed.connect(received.append)
        self.watcher.set_project(self.root, [self.first])
        self.watcher._on_file_changed(str(self.first))
        self.assertEqual(received, [str(self.first)])


if __name__ == "__main__":
    unittest.main()
