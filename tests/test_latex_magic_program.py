"""Test per la magic key ``% !TeX program = ...``.

Verifica che il commento magico venga letto e che selezioni il profilo di
compilazione LaTeX corretto (pdflatex/xelatex/lualatex), con precedenza sul
profilo configurato per l'estensione.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication


class FakeEditor:
    def __init__(self, path: Path, content: str):
        self.file_path = path
        self._content = content

    def is_modified(self):
        return False

    def get_content(self):
        return self._content

    def get_cursor_position_1based(self):
        return 1, 1


class TestDetectLatexProgram(unittest.TestCase):

    def test_parses_canonical_and_texshop_forms(self):
        from core.latex_project import detect_latex_program

        self.assertEqual(
            detect_latex_program("% !TeX program = pdflatex\n"), "pdflatex")
        self.assertEqual(
            detect_latex_program("% !TeX TS-program = xelatex\n"), "xelatex")
        self.assertEqual(
            detect_latex_program("% !TEX PROGRAM = lualatex\n"), "lualatex")
        self.assertEqual(
            detect_latex_program("  %  !TeX  program  =  pdflatex.exe \n"),
            "pdflatex")

    def test_ignores_absent_or_non_directive_comments(self):
        from core.latex_project import detect_latex_program

        self.assertIsNone(detect_latex_program(""))
        self.assertIsNone(detect_latex_program("\\documentclass{article}\n"))
        self.assertIsNone(detect_latex_program("% program = xelatex\n"))
        # Come per !TEX root, solo l'inizio del file è significativo.
        self.assertIsNone(detect_latex_program("x" * 4096 + "\n% !TeX program = xelatex\n"))


class TestProfileForProgram(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_canonical_profile(self):
        from core.build_manager import BuildManager

        bm = BuildManager()
        self.assertEqual(bm.profile_for_program("xelatex"), "LaTeX (xelatex)")
        self.assertEqual(bm.profile_for_program("lualatex"), "LaTeX (lualatex)")

    def test_custom_profile_matched_by_command(self):
        from core.build_manager import BuildManager

        bm = BuildManager()
        bm._profiles["Lua custom"] = {
            "extensions": [".tex"],
            "compile": "/usr/bin/lualatex -synctex=1 ${FILE}",
        }
        # Il profilo canonico ha sempre la precedenza su quelli personalizzati.
        self.assertEqual(bm.profile_for_program("lualatex"), "LaTeX (lualatex)")
        self.assertEqual(bm.profile_for_program("latexmk"), "LaTeX (pdflatex)")
        bm._profiles.pop("LaTeX (lualatex)")
        self.assertEqual(bm.profile_for_program("lualatex"), "Lua custom")


class TestMagicProgramInBuild(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _run(self, content: str, root_content: str | None = None):
        from core.build_manager import BuildManager

        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.tex"
            main.write_text(root_content or content, encoding="utf-8")
            child = Path(temp) / "capitolo.tex"
            child.write_text(content, encoding="utf-8")
            bm = BuildManager()
            # Altri test possono aver salvato un override .tex o riordinato i
            # profili: imposto esplicitamente pdflatex come profilo di partenza.
            bm.set_profile_override(".tex", "LaTeX (pdflatex)")
            bm._do_run = mock.Mock(return_value=True)
            messages = []
            bm.build_output.connect(lambda _id, msg: messages.append(msg))
            editor = FakeEditor(child, content)
            ok = bm.run("compile", editor, run_id="magic-test")
            return ok, bm._do_run.call_args.args[1] if bm._do_run.called else "", messages

    def test_magic_comment_switches_engine(self):
        content = "% !TeX program = xelatex\n\\documentclass{article}\n"
        ok, command, messages = self._run(content)
        self.assertTrue(ok)
        self.assertTrue(command.lstrip().startswith("xelatex"), command)
        self.assertTrue(any("xelatex" in msg for msg in messages), messages)

    def test_default_engine_without_magic_comment(self):
        ok, command, _ = self._run("\\documentclass{article}\n")
        self.assertTrue(ok)
        self.assertTrue(command.lstrip().startswith("pdflatex"), command)

    def test_setting_can_disable_magic_comment(self):
        from config.settings import Settings

        settings = Settings.instance()
        previous = settings.get("build/respect_magic_program", True)
        settings.set("build/respect_magic_program", False)
        try:
            content = "% !TeX program = lualatex\n\\documentclass{article}\n"
            ok, command, _ = self._run(content)
            self.assertTrue(ok)
            self.assertTrue(command.lstrip().startswith("pdflatex"), command)
        finally:
            settings.set("build/respect_magic_program", previous)

    def test_root_file_directive_is_used_for_children(self):
        root_content = "% !TeX program = lualatex\n\\documentclass{article}\n"
        ok, command, _ = self._run("\\input{main}\n", root_content=root_content)
        self.assertTrue(ok)
        self.assertTrue(command.lstrip().startswith("lualatex"), command)

    def test_unknown_program_falls_back_with_warning(self):
        content = "% !TeX program = luatexxxxx\n\\documentclass{article}\n"
        ok, command, messages = self._run(content)
        self.assertTrue(ok)
        self.assertTrue(command.lstrip().startswith("pdflatex"), command)
        self.assertTrue(any("luatexxxxx" in msg for msg in messages), messages)


if __name__ == "__main__":
    unittest.main()
