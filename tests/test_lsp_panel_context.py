"""Test del filtro per documento/root nel pannello Diagnostica.

texlab pubblica diagnostiche per tutti i file della cartella di lavoro: il
pannello deve mostrare solo quelle del documento attivo (e dei file inclusi),
decodificando correttamente gli URI con spazi/parentesi.
"""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from ui.lsp_panel import DiagnosticsPanel, _uri_to_path


def _diag(line: int, severity: int = 1, message: str = "boom") -> dict:
    return {
        "severity": severity,
        "message": message,
        "range": {"start": {"line": line, "character": 0}},
    }


class FakeEditor:
    def __init__(self, path: Path, content: str = ""):
        self.file_path = path
        self._content = content

    def get_content(self):
        return self._content


class TestUriDecoding(unittest.TestCase):

    def test_percent_encoded_uri(self):
        path = _uri_to_path("file:///tmp/PHB-fedele-v3%20%28copia%20%29.tex")
        self.assertEqual(path, Path("/tmp/PHB-fedele-v3 (copia ).tex"))


class TestDiagnosticsContext(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_panel(self):
        host = QWidget()
        layout = QVBoxLayout(host)
        panel = DiagnosticsPanel(object(), host)
        layout.addWidget(panel)
        host.show()
        panel.show()
        QTest.qWait(50)
        return host, panel

    def test_filters_unrelated_workspace_files(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "SADE.tex"
            main.write_text("\\documentclass{book}\\begin{document}x\\end{document}")
            other = Path(temp) / "PHB-fedele-v3 (copia ).tex"
            other.write_text("\\documentclass{book}\\begin{document}y\\end{document}")
            host, panel = self._make_panel()
            panel.update_diagnostics(main.as_uri(), [_diag(0)])
            panel.update_diagnostics(other.as_uri(), [_diag(1), _diag(2)])
            panel.set_context(FakeEditor(main, main.read_text()))
            QTest.qWait(400)

            names = [panel._tree.topLevelItem(i).text(1)
                     for i in range(panel._tree.topLevelItemCount())
                     if panel._tree.topLevelItem(i).text(1)]
            self.assertEqual(names, ["SADE.tex"])
            self.assertIn("1", panel._lbl_count.text())
            self.assertIn("2", " ".join(
                panel._tree.topLevelItem(i).text(3)
                for i in range(panel._tree.topLevelItemCount())
            ))  # riga riepilogativa "altri file"
            host.deleteLater()

    def test_included_files_stay_in_context(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.tex"
            chapter = Path(temp) / "capitolo.tex"
            chapter.write_text("Testo")
            content = ("\\documentclass{book}\\begin{document}"
                       "\\input{capitolo}\\end{document}")
            main.write_text(content)
            unrelated = Path(temp) / "altro.tex"
            unrelated.write_text("\\documentclass{book}\\begin{document}z\\end{document}")
            host, panel = self._make_panel()
            panel.update_diagnostics(main.as_uri(), [_diag(0)])
            panel.update_diagnostics(chapter.as_uri(), [_diag(1)])
            panel.update_diagnostics(unrelated.as_uri(), [_diag(2)])
            panel.set_context(FakeEditor(main, content))
            QTest.qWait(400)

            names = [panel._tree.topLevelItem(i).text(1)
                     for i in range(panel._tree.topLevelItemCount())
                     if panel._tree.topLevelItem(i).text(1)]
            self.assertCountEqual(names, ["main.tex", "capitolo.tex"])
            host.deleteLater()

    def test_build_start_prunes_stale_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            main = Path(temp) / "main.tex"
            main.write_text("\\documentclass{book}\\begin{document}x\\end{document}")
            other = Path(temp) / "vecchio.tex"
            other.write_text("\\documentclass{book}\\begin{document}y\\end{document}")
            host, panel = self._make_panel()
            panel.set_context(FakeEditor(main, main.read_text()))
            panel.update_diagnostics(main.as_uri(), [_diag(0)])
            panel.update_diagnostics(other.as_uri(), [_diag(1)])
            panel.on_build_started()
            QTest.qWait(400)

            self.assertEqual(set(panel._data), {main.as_uri()})
            self.assertEqual(panel._tree.topLevelItemCount(), 1)
            host.deleteLater()


if __name__ == "__main__":
    unittest.main()
