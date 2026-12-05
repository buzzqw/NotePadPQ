"""Magic comments for the bibliography backend and the spell checker.

``% !BIB program`` must win over the heuristic based on ``biblatex``, and
``% !TEX spellcheck`` must be normalised to the base language code used by
the spell backends (``it_IT`` → ``it``).
"""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication


class DetectBibliographyProgramTest(unittest.TestCase):
    def test_canonical_forms(self):
        from core.latex_project import detect_bibliography_program

        self.assertEqual(
            detect_bibliography_program("% !BIB program = biber\n"), "biber")
        self.assertEqual(
            detect_bibliography_program("%!BIB program=bibtex\n"), "bibtex")
        self.assertEqual(
            detect_bibliography_program("  %  !bib  PROGRAM  =  Biber \n"),
            "biber")

    def test_ignores_absent_and_unknown_values(self):
        from core.latex_project import detect_bibliography_program

        self.assertIsNone(detect_bibliography_program(None))
        self.assertIsNone(detect_bibliography_program(""))
        # Solo i backend realmente supportati sono accettati.
        self.assertIsNone(detect_bibliography_program("% !BIB program = arara\n"))
        # Come per gli altri marker, conta solo l'inizio del file.
        self.assertIsNone(detect_bibliography_program(
            "x" * 4096 + "\n% !BIB program = biber\n"))


class BibliographyBackendPrecedenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _detect(self, text: str, current_content: str = "") -> str:
        from core.build_manager import BuildManager
        from core.latex_project import invalidate_cached_text

        root = self._dir / "main.tex"
        root.write_text(text, encoding="utf-8")
        invalidate_cached_text(root)
        return BuildManager.detect_bibliography_backend(
            root, current_content)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_magic_comment_overrides_biblatex_heuristic(self):
        self.assertEqual(
            self._detect(
                "% !BIB program = bibtex\n"
                "\\documentclass{article}\n"
                "\\usepackage{biblatex}\n"
                "\\begin{document}\\end{document}\n",
            ),
            "bibtex",
        )

    def test_magic_comment_overrides_plain_bibliography(self):
        self.assertEqual(
            self._detect(
                "% !BIB program = biber\n"
                "\\documentclass{article}\n"
                "\\begin{document}\\bibliography{refs}\\end{document}\n",
            ),
            "biber",
        )

    def test_editor_content_has_priority(self):
        # Il root su disco non ha il commento, ma il buffer non salvato sì.
        self.assertEqual(
            self._detect(
                "\\documentclass{article}\n"
                "\\begin{document}\\bibliography{refs}\\end{document}\n",
                current_content="% !BIB program = biber\n",
            ),
            "biber",
        )

    def test_without_magic_comment_heuristics_still_work(self):
        self.assertEqual(
            self._detect(
                "\\documentclass{article}\n"
                "\\begin{document}\\bibliography{refs}\\end{document}\n",
            ),
            "bibtex",
        )
        self.assertEqual(
            self._detect(
                "\\documentclass{article}\n"
                "\\usepackage{biblatex}\n"
                "\\begin{document}\\end{document}\n",
            ),
            "biber",
        )


class DetectSpellcheckLanguageTest(unittest.TestCase):
    def test_normalises_region_and_case(self):
        from core.latex_project import detect_spellcheck_language

        self.assertEqual(
            detect_spellcheck_language("% !TEX spellcheck = it_IT\n"), "it")
        self.assertEqual(
            detect_spellcheck_language("%!TEX spellcheck=en-US\n"), "en")
        self.assertEqual(
            detect_spellcheck_language("% !tex SPELLCHECK = pl\n"), "pl")

    def test_ignores_absent_or_malformed(self):
        from core.latex_project import detect_spellcheck_language

        self.assertIsNone(detect_spellcheck_language(None))
        self.assertIsNone(detect_spellcheck_language(""))
        self.assertIsNone(detect_spellcheck_language(
            "\\documentclass{article}\n"))
        self.assertIsNone(detect_spellcheck_language(
            "% spellcheck = it_IT\n"))


if __name__ == "__main__":
    unittest.main()
