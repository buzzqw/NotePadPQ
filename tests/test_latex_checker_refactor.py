import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from editor.latex_checker import (
    _LIVE_CHECK_MAX_BYTES,
    _ORPHANED_WORKERS,
    LaTeXChecker,
    _CheckWorker,
    wait_for_orphaned_workers,
)
from editor.latex_support import LaTeXSupport


class LatexCheckerRefactorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_large_documents_do_not_start_live_checker_on_each_edit(self):
        checker = LaTeXChecker.__new__(LaTeXChecker)
        checker._enabled = True
        checker._editor = mock.Mock()
        checker._editor.length.return_value = _LIVE_CHECK_MAX_BYTES + 1
        checker._timer = mock.Mock()

        checker._on_text_changed()

        checker._timer.start.assert_not_called()

    def test_orphaned_workers_are_waited_before_shutdown(self):
        class Worker:
            def __init__(self):
                self.cancelled = False
                self.waited = False
                self.deleted = False

            def cancel(self):
                self.cancelled = True

            def wait(self):
                self.waited = True

            def deleteLater(self):
                self.deleted = True

        worker = Worker()
        _ORPHANED_WORKERS.add(worker)
        try:
            wait_for_orphaned_workers()
            self.assertTrue(worker.cancelled)
            self.assertTrue(worker.waited)
            self.assertTrue(worker.deleted)
            self.assertNotIn(worker, _ORPHANED_WORKERS)
        finally:
            _ORPHANED_WORKERS.discard(worker)

    def test_duplicate_and_unused_labels_ignore_comments_strings_and_similar_names(self):
        text = (
            "% \\label{ignored}\n"
            "\\label{same}\n"
            "\\label{same}\n"
            "\\label{unused}\n"
            "\\ref{same} \\ref{sameish}\n"
            "\\verb|\\label{string} \\ref{string}|\n"
            "\\texttt{\\label{text-string}}\n"
            "\\begin{verbatim}\n\\label{code}\n\\ref{code}\n\\end{verbatim}\n"
        )

        duplicates = LaTeXSupport.find_duplicate_labels(text)
        unused = LaTeXSupport.find_unused_labels(text)

        self.assertEqual([item["key"] for item in duplicates], ["same"])
        self.assertEqual([item["key"] for item in unused], ["unused"])
        self.assertEqual(LaTeXSupport.extract_labels(text), ["same", "unused"])
        self.assertEqual(LaTeXSupport.extract_ref_keys(text), ["same", "sameish"])

    def test_worker_reports_duplicate_unused_and_undefined_labels(self):
        worker = _CheckWorker(
            "\\label{same}\n\\label{same}\n\\label{unused}\n\\ref{missing}",
            None,
            1,
        )

        issues = worker._check_undefined_labels() + worker._check_label_consistency()
        messages = [issue["msg"] for issue in issues]
        self.assertIn("Undefined label: 'missing'", messages)
        self.assertIn("Duplicate label: 'same'", messages)
        self.assertIn("Unused label: 'unused'", messages)

    def test_worker_reuses_label_analysis_between_checks(self):
        worker = _CheckWorker("\\label{same}\n\\ref{missing}", None, 1)

        with mock.patch.object(
                LaTeXSupport, "analyze_label_references",
                wraps=LaTeXSupport.analyze_label_references) as analysis:
            worker._check_undefined_labels()
            worker._check_label_consistency()

        analysis.assert_called_once()

    def test_undefined_citations_see_optional_arguments_and_skip_comments(self):
        text = (
            "\\citep[see][p. 3]{missing, known}\n"
            "\\textcite*{alsomissing}\n"
            "% \\citep{nope}\n"
            "\\nocite{*}\n"
        )
        worker = _CheckWorker(text, None, 1)

        with mock.patch.object(
                LaTeXSupport, "extract_bibtex_keys", return_value={"known"}):
            issues = worker._check_undefined_citations()

        self.assertEqual(
            [(issue["line"], issue["msg"]) for issue in issues],
            [
                (0, "BibTeX key not found: 'missing'"),
                (1, "BibTeX key not found: 'alsomissing'"),
            ],
        )

    def test_undefined_citations_reuse_the_index_snapshot(self):
        from core.latex_index import get_latex_index

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.tex"
            (root / "refs.bib").write_text(
                "@article{known, title={K}}", encoding="utf-8")
            main.write_text(
                "\\addbibresource{refs}\n"
                "\\citep[see][p. 2]{missing} \\cite{known}\n",
                encoding="utf-8",
            )
            worker = _CheckWorker(
                main.read_text(encoding="utf-8"), main, 1, include_project=True)
            worker._index = get_latex_index(worker._text, main, True)

            issues = worker._check_undefined_citations()

            self.assertEqual(len(worker._index.citation_occurrences), 2)
            self.assertEqual(
                [issue["msg"] for issue in issues],
                ["BibTeX key not found: 'missing'"],
            )

    def test_rename_label_updates_reachable_files_only_and_exact_tokens(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.tex"
            child = root / "chapter.tex"
            unrelated = root / "unrelated.tex"
            main.write_text(
                "\\input{chapter}\n"
                "\\ref{sec:old} \\ref{sec:oldish}\n"
                "% \\ref{sec:old}\n"
                "\\verb|\\ref{sec:old}|\n",
                encoding="utf-8",
            )
            child.write_text("\\label{sec:old}\n", encoding="utf-8")
            unrelated.write_text("\\label{sec:old}\n\\ref{sec:old}\n", encoding="utf-8")

            changed = LaTeXSupport.rename_label_multifile(
                main, "sec:old", "sec:new",
            )

            self.assertEqual(changed, [main.resolve(), child.resolve()])
            self.assertIn(r"\label{sec:new}", child.read_text(encoding="utf-8"))
            main_text = main.read_text(encoding="utf-8")
            self.assertIn(r"\ref{sec:new}", main_text)
            self.assertIn(r"\ref{sec:oldish}", main_text)
            self.assertIn(r"% \ref{sec:old}", main_text)
            self.assertIn(r"\verb|\ref{sec:old}|", main_text)
            self.assertIn(r"\label{sec:old}", unrelated.read_text(encoding="utf-8"))

    def test_rename_refuses_label_collision_without_writing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main.tex"
            child = root / "child.tex"
            main.write_text(r"\input{child}\ref{old}", encoding="utf-8")
            child.write_text(r"\label{old}\label{new}", encoding="utf-8")

            with self.assertRaises(ValueError):
                LaTeXSupport.rename_label_across_files(main, "old", "new")
            self.assertEqual(child.read_text(encoding="utf-8"), r"\label{old}\label{new}")

    def test_tikz_commands_require_terminating_semicolon(self):
        text = r"""\begin{tikzpicture}
\draw (0,0) -- (1,1)
\node at (0,0) {ok};
\end{tikzpicture}"""

        issues = _CheckWorker._check_tikz_semicolons_single(text)

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["line"], 1)

    def test_tikz_commands_outside_environment_are_ignored(self):
        issues = _CheckWorker._check_tikz_semicolons_single(
            r"\draw (0,0) -- (1,1)",
        )
        self.assertEqual(issues, [])

    def test_foreach_control_command_does_not_require_semicolon(self):
        text = r"""\begin{tikzpicture}
\foreach \x in {1,2} {\draw (0,0) -- (\x,1);}
\end{tikzpicture}"""

        self.assertEqual(_CheckWorker._check_tikz_semicolons_single(text), [])

    def test_env_rename_survives_selection_replace_and_ignores_new_inner_env(self):
        from editor.editor_widget import EditorWidget
        from editor.lexers import set_lexer_by_extension

        app = self.app
        ed = EditorWidget()
        set_lexer_by_extension(ed, ".tex")
        ed.show()
        app.processEvents()
        try:
            ed.setText("\\begin{tabular}{ll}\na & b \\\\\n\\end{tabular}\n")
            app.processEvents()
            ed.setCursorPosition(0, 10)
            app.processEvents()
            ed.setSelection(0, 7, 0, 14)
            ed.replaceSelectedText("tabularx")
            app.processEvents()
            ed.setCursorPosition(1, 0)
            app.processEvents()
            self.assertIn("\\end{tabularx}", ed.text())

            # Typing an incomplete inner environment inside document must not
            # rename \end{document}.
            ed.setText("\\begin{document}\n\\begin{}\n\\end{document}\n")
            app.processEvents()
            ed.setCursorPosition(1, 7)
            app.processEvents()
            ed.insert("itemize")
            app.processEvents()
            ed.setCursorPosition(2, 0)
            app.processEvents()
            self.assertIn("\\end{document}", ed.text())

            # Selecting xltabular from autocomplete while renaming \begin{tabularx}
            # must sync \end{tabularx} -> \end{xltabular} and NOT insert a
            # duplicate \end{xltabular} under \begin{xltabular}.
            from editor.latex_support import LaTeXSupport
            ed.setText(
                "\\noindent\\begin{tabularx}{\\linewidth}{X ccccccccc}\n"
                "1 & 2 & 3 & 4 & 5 & 6 & 7 & 8 & 9 & 10 \\\\\n"
                "\\end{tabularx}\n"
            )
            app.processEvents()
            ed.setCursorPosition(0, len("\\noindent\\begin{tabularx"))
            app.processEvents()
            ed.setSelection(0, len("\\noindent\\begin{"), 0, len("\\noindent\\begin{tabularx"))
            ed.replaceSelectedText("xl")
            app.processEvents()
            LaTeXSupport.insert_environment(ed, "xltabular")
            app.processEvents()
            text_after = ed.text()
            self.assertIn("\\noindent\\begin{xltabular}{\\linewidth}{X ccccccccc}", text_after)
            self.assertEqual(text_after.count("\\end{xltabular}"), 1)
            self.assertNotIn("\\end{tabularx}", text_after)

            # Pressing Return at the end of the renamed line must not insert
            # another \end{xltabular} below \begin{xltabular}.
            from PyQt6.QtCore import Qt
            from PyQt6.QtTest import QTest
            ed.setCursorPosition(0, len(ed.text(0).rstrip("\r\n")))
            app.processEvents()
            QTest.keyClick(ed, Qt.Key.Key_Return)
            app.processEvents()
            self.assertEqual(ed.text().count("\\end{xltabular}"), 1)
        finally:
            ed.deleteLater()
            app.processEvents()

    def test_live_tabular_indicators_update_on_edit_and_ignore_other_files(self):
        import time

        from editor.editor_widget import INDICATOR_LATEX_COL, EditorWidget
        from editor.lexers import set_lexer_by_extension

        app = self.app
        ed = EditorWidget()
        ed.file_path = Path("/tmp/current.tex")
        set_lexer_by_extension(ed, ".tex")
        ed.show()
        app.processEvents()
        try:
            # Too many 'l's: 4 declared vs 3 used -> excess 'l' underlined quickly
            ed.setText("\\begin{tabular}{llll}\na & b & c \\\\\n\\end{tabular}\n")
            deadline = time.time() + 1.0
            pos_fourth_l = ed.positionFromLineIndex(0, 19)
            while time.time() < deadline:
                app.processEvents()
                if ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_fourth_l):
                    break
                time.sleep(0.02)
            self.assertEqual(ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_fourth_l), 1)

            # Too few 'l's: 2 declared vs 3 used -> excess '& c \\' underlined
            ed.setText("\\begin{tabular}{ll}\na & b & c \\\\\n\\end{tabular}\n")
            deadline = time.time() + 1.0
            pos_second_amp = ed.positionFromLineIndex(1, 6)
            while time.time() < deadline:
                app.processEvents()
                if ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_second_amp):
                    break
                time.sleep(0.02)
            self.assertEqual(ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_second_amp), 1)
            self.assertEqual(ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_fourth_l), 0)

            # Issues belonging to another project file must not paint indicators
            ed._latex_checker._apply_tabular_indicators([{
                "file": Path("/tmp/other.tex"),
                "line": 1,
                "highlight_start": 0,
                "highlight_end": 5,
            }])
            self.assertEqual(
                ed.indicatorValueAt(INDICATOR_LATEX_COL, ed.positionFromLineIndex(1, 0)),
                0,
            )

            # Large document (> _LIVE_CHECK_MAX_BYTES) must still update the
            # local table around the cursor live without blocking on full scan.
            filler = "% filler line for large document test\n" * 30000
            table_line = filler.count("\n")
            large_text = (
                filler
                + "\\noindent\\begin{tabularx}{\\linewidth}{X cccccccccc}\n"
                + "1 & 2 & 3 & 4 & 5 & 6 & 7 & 8 & 9 & 10 \\\\\n"
                + "\\end{tabularx}\n"
            )
            ed.setText(large_text)
            ed.setCursorPosition(table_line, len("\\noindent\\begin{tabularx}{\\linewidth}{X cccccccccc"))
            app.processEvents()
            deadline = time.time() + 1.0
            pos_excess = ed.positionFromLineIndex(table_line, len("\\noindent\\begin{tabularx}{\\linewidth}{X ccccccccc"))
            while time.time() < deadline:
                app.processEvents()
                if ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_excess):
                    break
                time.sleep(0.02)
            self.assertEqual(ed.indicatorValueAt(INDICATOR_LATEX_COL, pos_excess), 1)
        finally:
            ed._latex_checker.stop()
            ed.deleteLater()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
