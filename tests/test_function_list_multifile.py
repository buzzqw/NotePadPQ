"""Outline parser precedence for LaTeX projects.

``latex.json`` is a single-file regex preset. On a project with ``\\input``
the Outline must use the project-aware parser instead, unless the user
disables the new preference.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from ui.function_list import (
    _get_parser,
    _is_multifile_latex,
    _JsonParser,
    _LaTeXParser,
    _MultiFileParser,
)


class FunctionListMultifileTest(unittest.TestCase):
    def test_parser_keeps_source_file_for_included_symbols(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.tex"
            child = root / "chapter.tex"
            parser = _MultiFileParser(_LaTeXParser(), [
                (main, r"\section{Main}"),
                (child, r"\section{Chapter}"),
            ])

            symbols = parser.parse("")

            self.assertEqual([symbol.name for symbol in symbols], ["Main", "Chapter"])
            self.assertEqual(symbols[1].file_path, child)


class FakeEditor:
    def __init__(self, path: Path):
        self.file_path = path

    def lexer(self):
        return None


class _TempProjectTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.main = self.root / "main.tex"
        self.main.write_text(
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\input{chapter}\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        (self.root / "chapter.tex").write_text(
            "\\section{Chapter}\n", encoding="utf-8")
        self._isolated: list[Path] = []

    def tearDown(self):
        for directory in self._isolated:
            shutil.rmtree(directory, ignore_errors=True)
        self._tmp.cleanup()

    def isolated_dir(self) -> Path:
        directory = Path(tempfile.mkdtemp(prefix="notepadpq-solo-"))
        self._isolated.append(directory)
        return directory


class IsMultifileLatexTest(_TempProjectTest):
    def test_file_included_by_root_is_multifile(self):
        self.assertTrue(_is_multifile_latex(FakeEditor(self.root / "chapter.tex")))

    def test_root_with_include_is_multifile(self):
        self.assertTrue(_is_multifile_latex(
            FakeEditor(self.main), self.main.read_text(encoding="utf-8")))

    def test_single_file_without_includes_is_not_multifile(self):
        solo = self.isolated_dir()
        single = solo / "standalone.tex"
        single.write_text("\\section{Only}\n", encoding="utf-8")
        self.assertFalse(_is_multifile_latex(
            FakeEditor(single), single.read_text(encoding="utf-8")))

    def test_commented_include_is_ignored(self):
        solo = self.isolated_dir()
        root = solo / "main.tex"
        root.write_text("\\documentclass{article}\n", encoding="utf-8")
        self.assertFalse(_is_multifile_latex(
            FakeEditor(root), "% \\input{chapter}\n\\section{Only}\n"))


class ParserPrecedenceTest(_TempProjectTest):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        from config.settings import Settings
        self.settings = Settings.instance()
        self._previous = self.settings.get(
            "function_list/latex_prefer_project_parser", True)

    def tearDown(self):
        self.settings.set(
            "function_list/latex_prefer_project_parser", self._previous)
        super().tearDown()

    def test_project_parser_wins_for_included_file(self):
        self.settings.set("function_list/latex_prefer_project_parser", True)
        parser = _get_parser(FakeEditor(self.root / "chapter.tex"), "")
        self.assertIsInstance(parser, _LaTeXParser)

    def test_project_parser_wins_for_root_with_include(self):
        self.settings.set("function_list/latex_prefer_project_parser", True)
        parser = _get_parser(
            FakeEditor(self.main), self.main.read_text(encoding="utf-8"))
        self.assertIsInstance(parser, _LaTeXParser)

    def test_json_preset_is_kept_for_single_file(self):
        self.settings.set("function_list/latex_prefer_project_parser", True)
        single = self.isolated_dir() / "standalone.tex"
        single.write_text("\\section{Only}\n", encoding="utf-8")
        parser = _get_parser(FakeEditor(single), single.read_text(encoding="utf-8"))
        self.assertIsInstance(parser, _JsonParser)

    def test_preference_disables_project_parser(self):
        self.settings.set("function_list/latex_prefer_project_parser", False)
        parser = _get_parser(FakeEditor(self.root / "chapter.tex"), "")
        self.assertIsInstance(parser, _JsonParser)


if __name__ == "__main__":
    unittest.main()
