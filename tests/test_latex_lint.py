"""Background ChkTeX lint service: conversion and worker."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from core.latex_external_tools import LatexDiagnostic
from core.latex_lint import _LintWorker, diagnostics_to_errors


class DiagnosticsToErrorsTest(unittest.TestCase):
    def test_relative_file_and_code_are_normalised(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            errors = diagnostics_to_errors(root / "main.tex", [
                LatexDiagnostic(
                    file="chapter.tex", line=3, column=7,
                    message="Command terminated with space.",
                    severity="warning", source="chktex", code="1",
                ),
            ])
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["file"], str((root / "chapter.tex").resolve()))
        self.assertEqual(errors[0]["line"], 3)
        self.assertEqual(errors[0]["column"], 7)
        self.assertEqual(errors[0]["source"], "ChkTeX")
        self.assertEqual(errors[0]["code"], "1")
        self.assertIn("ChkTeX 1:", errors[0]["message"])

    def test_missing_file_uses_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            errors = diagnostics_to_errors(root / "main.tex", [
                LatexDiagnostic(
                    file=None, line=1, column=None, message="x",
                    severity="warning", source="chktex", code=None,
                ),
            ])
        self.assertEqual(errors[0]["file"], str((root / "main.tex").resolve()))
        self.assertEqual(errors[0]["message"], "x")


class LintWorkerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_worker_emits_runner_diagnostics(self):
        diagnostic = LatexDiagnostic(
            file="main.tex", line=2, column=1, message="x",
            severity="warning", source="chktex", code="2",
        )

        class Result:
            diagnostics = (diagnostic,)
            returncode = 0
            error = None

        calls = []

        def runner(path, **kwargs):
            calls.append((path, kwargs))
            return Result()

        worker = _LintWorker(runner, "main.tex", 7)
        received = []
        worker.completed.connect(
            lambda path, generation, diags: received.append(
                (path, generation, diags)))
        worker.run()
        self.assertEqual(calls[0][0], "main.tex")
        self.assertEqual(received, [("main.tex", 7, (diagnostic,))])

    def test_worker_reports_unavailable_on_runner_error(self):
        def runner(_path, **_kwargs):
            raise RuntimeError("chktex missing")

        worker = _LintWorker(runner, "main.tex", 1)
        received = []
        worker.completed.connect(
            lambda path, generation, diags: received.append(diags))
        worker.run()
        self.assertEqual(received, [None])

    def test_worker_reports_unavailable_when_executable_is_missing(self):
        class Result:
            diagnostics = ()
            returncode = None
            error = "chktex not found"

        worker = _LintWorker(lambda _path, **_: Result(), "main.tex", 1)
        received = []
        worker.completed.connect(
            lambda path, generation, diags: received.append(diags))
        worker.run()
        self.assertEqual(received, [None])


if __name__ == "__main__":
    unittest.main()
