"""SyncTeX bidirezionale: flag separati forward/reverse nella preview.

Il forward (cursore editor -> pagina PDF) e il reverse (click nel PDF ->
sorgente) devono essere abilitabili in modo indipendente: prima entrambi
passavano da preview/sync_cursor.
"""

import os
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from editor.synctex import SyncTeX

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


class SyncTeXParseColumnTest(unittest.TestCase):
    def test_parse_edit_includes_column_when_present(self):
        sync = SyncTeX(Path("/tmp/main.tex"), Path("/tmp/main.pdf"))
        edit = sync._parse_edit(
            "SyncTeX result begin\n"
            "Input: /tmp/main.tex\n"
            "Line: 7\n"
            "Column: 13\n"
            "SyncTeX result end\n"
        )
        self.assertEqual(edit["line"], 7)
        self.assertEqual(edit["column"], 13)

    def test_parse_edit_without_column_has_no_column_key(self):
        sync = SyncTeX(Path("/tmp/main.tex"), Path("/tmp/main.pdf"))
        edit = sync._parse_edit(
            "SyncTeX result begin\n"
            "Input: /tmp/main.tex\n"
            "Line: 7\n"
            "SyncTeX result end\n"
        )
        self.assertNotIn("column", edit)


class PreviewSyncFlagsTest(unittest.TestCase):
    def test_reverse_flag_is_independent_from_forward(self):
        _app()
        from config.settings import Settings
        from ui.preview_panel import PreviewPanel

        settings = Settings.instance()
        previous = settings.get("preview/sync_reverse", True)
        try:
            settings.set("preview/sync_reverse", True)
            panel = PreviewPanel()
            self.assertTrue(panel._sync_reverse)
            self.assertTrue(panel._pdf_btn_sync_reverse.isChecked())

            # Spegnere il FORWARD non deve spegnere il reverse (bug storico).
            panel._toggle_sync(False)
            self.assertFalse(panel._sync_cursor)
            self.assertTrue(panel._sync_reverse)

            # Il check dedicato comanda il reverse e persiste.
            panel._pdf_btn_sync_reverse.setChecked(False)
            self.assertFalse(panel._sync_reverse)
            self.assertFalse(settings.get("preview/sync_reverse", True))
            panel._pdf_btn_sync_reverse.setChecked(True)
            self.assertTrue(panel._sync_reverse)
            self.assertTrue(settings.get("preview/sync_reverse", True))
            panel.deleteLater()
        finally:
            settings.set("preview/sync_reverse", previous)


if __name__ == "__main__":
    unittest.main()
