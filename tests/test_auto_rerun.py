"""Rerun automatico LaTeX: hint nel log, esclusioni, tetto tentativi."""

import os
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.build_manager import BuildManager, _needs_rerun

_APP = None


def _app():
    # Riferimento GLOBALE: senza, il wrapper QApplication viene GCato tra
    # un test e l'altro e gli oggetti Qt (QSettings singleton inclusa)
    # risultano "deleted".
    global _APP
    from PyQt6.QtWidgets import QApplication
    if QApplication.instance() is None:
        _APP = QApplication([])
    return QApplication.instance()


def _worker(command="pdflatex -synctex=1 main.tex", attempt=0,
            output=("Rerun to get cross-references right.",), suffix=".tex"):
    meta = {
        "kind": "direct",
        "attempt": 0,
        "rerun_attempt": attempt,
        "command": command,
        "cwd": "/tmp",
        "env": {},
        "profile": {},
        "file_path": Path("/tmp/main" + suffix),
        "editor": None,
        "interactive": False,
        "post_hook": "",
        "output_dir": None,
    }
    return mock.Mock(_outcome=("ok", 1.0), _latex_retry_meta=meta,
                     _output_tail=deque(output))


class NeedsRerunTest(unittest.TestCase):
    def test_classic_hints(self):
        self.assertTrue(_needs_rerun("Rerun to get cross-references right."))
        self.assertTrue(_needs_rerun("LaTeX Warning: Label(s) may have changed."))
        self.assertTrue(_needs_rerun("Please (re)run LaTeX."))
        self.assertFalse(_needs_rerun("Output written on main.pdf (1 page)."))
        self.assertFalse(_needs_rerun(""))


class MaybeRerunTest(unittest.TestCase):
    def setUp(self):
        _app()
        self.manager = BuildManager.instance()

    def test_reruns_single_pass_engine_with_hint(self):
        worker = _worker()
        with mock.patch.object(self.manager, "_do_run") as do_run:
            self.assertTrue(self.manager._maybe_rerun_latex("r1", worker))
        self.assertEqual(do_run.call_count, 1)
        self.assertEqual(do_run.call_args.kwargs["rerun_attempt"], 1)

    def test_latexmk_is_excluded(self):
        worker = _worker(command="latexmk -pdf main.tex")
        with mock.patch.object(self.manager, "_do_run") as do_run:
            self.assertFalse(self.manager._maybe_rerun_latex("r1", worker))
        do_run.assert_not_called()

    def test_attempt_cap(self):
        worker = _worker(attempt=3)
        with mock.patch.object(self.manager, "_do_run") as do_run:
            self.assertFalse(self.manager._maybe_rerun_latex("r1", worker))
        do_run.assert_not_called()

    def test_no_hint_no_rerun(self):
        worker = _worker(output=("Output written on main.pdf.",))
        # Nessun .log in /tmp con hint: il secondo controllo deve fallire.
        with mock.patch.object(self.manager, "_do_run") as do_run:
            self.assertFalse(self.manager._maybe_rerun_latex("r1", worker))
        do_run.assert_not_called()

    def test_pipeline_is_excluded(self):
        worker = _worker()
        worker._latex_retry_meta["kind"] = "pipeline"
        with mock.patch.object(self.manager, "_do_run") as do_run:
            self.assertFalse(self.manager._maybe_rerun_latex("r1", worker))
        do_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
