"""
tests/test_lsp_panel_rebuild.py — DiagnosticsPanel non deve bloccare la GUI

texlab pubblica publishDiagnostics per ogni file del progetto: su un libro con
decine di \\include arrivano centinaia di notifiche. Ricostruire l'albero a ogni
notifica teneva il thread GUI al 100% per tutta la compilazione.
"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from ui.lsp_panel import DiagnosticsPanel


def _diag(line: int, severity: int = 1, message: str = "boom") -> dict:
    return {
        "severity": severity,
        "message": message,
        "range": {"start": {"line": line, "character": 0}},
    }


class DiagnosticsPanelRebuildTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _make_panel(self):
        host = QWidget()
        layout = QVBoxLayout(host)
        panel = DiagnosticsPanel(object(), host)
        layout.addWidget(panel)
        host.resize(600, 400)
        return host, panel

    def test_hidden_panel_does_not_build_tree(self):
        host, panel = self._make_panel()
        host.show()
        panel.hide()
        QTest.qWait(50)

        for i in range(100):
            panel.update_diagnostics(f"file:///project/ch{i}.tex", [_diag(i)])

        QTest.qWait(400)
        self.assertEqual(panel._tree.topLevelItemCount(), 0)
        self.assertTrue(panel._dirty)
        self.assertEqual(len(panel._data), 100)

        panel.show()
        QTest.qWait(400)
        self.assertFalse(panel._dirty)
        self.assertEqual(panel._tree.topLevelItemCount(), 100)

        host.deleteLater()

    def test_burst_is_coalesced_into_a_single_rebuild(self):
        host, panel = self._make_panel()
        host.show()
        panel.show()
        QTest.qWait(50)

        rebuilds = []
        original = panel._rebuild

        def counted():
            rebuilds.append(1)
            original()

        panel._rebuild_timer.timeout.disconnect()
        panel._rebuild_timer.timeout.connect(counted)

        for i in range(200):
            panel.update_diagnostics("file:///project/main.tex", [_diag(i)])

        # Al primo evento il timer parte; i successivi si accodano.
        self.assertLessEqual(len(rebuilds), 1)
        QTest.qWait(500)
        self.assertLessEqual(len(rebuilds), 2)
        self.assertEqual(panel._tree.topLevelItemCount(), 1)

        host.deleteLater()

    def test_row_cap_keeps_tree_small_and_reports_totals(self):
        host, panel = self._make_panel()
        host.show()
        panel.show()
        QTest.qWait(50)

        limit = DiagnosticsPanel._MAX_ROWS
        diags = [_diag(i) for i in range(limit + 500)]
        panel.update_diagnostics("file:///project/big.tex", diags)
        QTest.qWait(500)

        # 1 file + righe fino al limite + riepilogo finale
        self.assertEqual(panel._tree.topLevelItemCount(), 2)
        self.assertEqual(panel._tree.topLevelItem(0).childCount(), limit)
        self.assertIn(str(limit + 500), panel._lbl_count.text())

        host.deleteLater()


if __name__ == "__main__":
    unittest.main()
