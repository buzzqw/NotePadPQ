"""Parsers for LaTeX build artifacts (.fls and .aux)."""

import os
import tempfile
import unittest
from pathlib import Path

from core.latex_artifacts import (
    collect_aux_newlabels,
    find_project_aux,
    parse_aux_newlabels,
    parse_fls,
)


class ParseFlsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, text: str) -> Path:
        path = self.root / "main.fls"
        path.write_text(text, encoding="utf-8")
        return path

    def test_reads_inputs_and_outputs_without_duplicates(self):
        fls = self._write(
            "PWD /work\n"
            "INPUT /work/main.tex\n"
            "INPUT /work/img/a b.png\n"
            "INPUT /work/main.tex\n"
            "OUTPUT /work/main.pdf\n"
            "OUTPUT /work/main.log\n"
        )
        artifacts = parse_fls(fls)
        self.assertEqual(
            [str(path) for path in artifacts.inputs],
            ["/work/main.tex", "/work/img/a b.png"],
        )
        self.assertEqual(
            [str(path) for path in artifacts.outputs],
            ["/work/main.pdf", "/work/main.log"],
        )

    def test_relative_paths_are_resolved_against_base_dir(self):
        fls = self._write("INPUT chapters/cap1.tex\n")
        artifacts = parse_fls(fls, base_dir=self.root)
        self.assertEqual(artifacts.inputs, (self.root / "chapters/cap1.tex",))

    def test_missing_file_returns_empty_artifacts(self):
        artifacts = parse_fls(self.root / "missing.fls")
        self.assertEqual(artifacts.inputs, ())
        self.assertEqual(artifacts.outputs, ())


class ParseAuxNewlabelsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_parses_number_page_and_nested_title(self):
        aux = self.root / "main.aux"
        aux.write_text(
            "\\relax\n"
            "\\newlabel{sec:intro}{{1}{3}{Introduction}{section.1}{}}\n"
            "\\newlabel{eq:euler}{{2.1}{4}}\n"
            "\\newlabel{sec:braces}{{2}{5}{A {nested} title}{section.2}{}}\n",
            encoding="utf-8",
        )
        labels = parse_aux_newlabels(aux)
        self.assertEqual(labels["sec:intro"].number, "1")
        self.assertEqual(labels["sec:intro"].page, "3")
        self.assertEqual(labels["sec:intro"].title, "Introduction")
        self.assertEqual(labels["eq:euler"].number, "2.1")
        self.assertEqual(labels["eq:euler"].page, "4")
        self.assertEqual(labels["sec:braces"].title, "A {nested} title")

    def test_cache_sees_a_changed_file(self):
        aux = self.root / "main.aux"
        aux.write_text("\\newlabel{a}{{1}{1}}\n", encoding="utf-8")
        self.assertEqual(parse_aux_newlabels(aux)["a"].number, "1")
        aux.write_text("\\newlabel{a}{{2}{2}}\n", encoding="utf-8")
        stat = aux.stat()
        os.utime(aux, (stat.st_atime + 10, stat.st_mtime + 10))
        self.assertEqual(parse_aux_newlabels(aux)["a"].number, "2")

    def test_missing_file_returns_empty_mapping(self):
        self.assertEqual(parse_aux_newlabels(self.root / "missing.aux"), {})


class CollectAuxNewlabelsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "chapters").mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_follows_at_input_and_keeps_root_priority(self):
        (self.root / "main.aux").write_text(
            "\\newlabel{root}{{1}{1}}\n"
            "\\newlabel{dup}{{root}{1}}\n"
            "\\@input{chapters/cap1.aux}\n"
            "\\@input{chapters/missing.aux}\n",
            encoding="utf-8",
        )
        (self.root / "chapters" / "cap1.aux").write_text(
            "\\newlabel{child}{{2}{7}}\n"
            "\\newlabel{dup}{{child}{2}}\n",
            encoding="utf-8",
        )
        labels = collect_aux_newlabels(self.root / "main.aux")
        self.assertEqual(labels["root"].number, "1")
        self.assertEqual(labels["child"].number, "2")
        self.assertEqual(labels["child"].page, "7")
        # La definizione della radice vince su quella del capitolo.
        self.assertEqual(labels["dup"].number, "root")


class FindProjectAuxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_finds_aux_next_to_root(self):
        root = self.root / "main.tex"
        root.write_text("", encoding="utf-8")
        aux = self.root / "main.aux"
        aux.write_text("", encoding="utf-8")
        self.assertEqual(find_project_aux(root), aux)

    def test_finds_aux_in_explicit_output_directory(self):
        root = self.root / "main.tex"
        root.write_text("", encoding="utf-8")
        build = self.root / "build"
        build.mkdir()
        aux = build / "main.aux"
        aux.write_text("", encoding="utf-8")
        self.assertEqual(
            find_project_aux(root, output_dir="build"), aux)

    def test_returns_none_without_artifact(self):
        root = self.root / "main.tex"
        root.write_text("", encoding="utf-8")
        self.assertIsNone(find_project_aux(root))


if __name__ == "__main__":
    unittest.main()
