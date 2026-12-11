"""Cronologia locale: listing snapshot e restore dal dialogo."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from ui.local_history_dialog import list_snapshots, snapshot_label


class ListSnapshotsTest(unittest.TestCase):
    def test_lists_only_matching_source_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            old = d / "main.abc123.20260101_100000_000000.uuid1.autobackup.tex.bak"
            new = d / "main.abc123.20260102_100000_000000.uuid2.autobackup.tex.bak"
            other = d / "main.zzz999.20260103_100000_000000.uuid3.autobackup.tex.bak"
            for p in (old, new, other):
                p.write_text("x")
            # mtime espliciti per ordinamento deterministico
            os.utime(old, (1000, 1000))
            os.utime(new, (2000, 2000))
            os.utime(other, (3000, 3000))
            got = list_snapshots(d, "abc123")
            self.assertEqual(got, [new, old])

    def test_snapshot_label_parses_stamp(self):
        p = Path("main.abc123.20260102_103045_123456.uuid.autobackup.tex.bak")
        self.assertEqual(snapshot_label(p), "2026-01-02 10:30:45")


class LocalHistoryDialogTest(unittest.TestCase):
    def test_restore_writes_snapshot_content(self):
        from PyQt6.QtWidgets import QApplication, QMessageBox
        app = QApplication.instance() or QApplication([])
        from ui.local_history_dialog import LocalHistoryDialog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "doc.tex"
            source.write_text("CURRENT", encoding="utf-8")
            backup = root / "backups"
            backup.mkdir()
            snap = backup / "doc.abc123.20260102_103045_000000.u.autobackup.tex.bak"
            snap.write_text("SNAPSHOT-CONTENT", encoding="utf-8")

            # QMessageBox.question -> Yes senza dialogo reale
            orig = QMessageBox.question
            QMessageBox.question = staticmethod(
                lambda *a, **k: QMessageBox.StandardButton.Yes)
            try:
                dlg = LocalHistoryDialog(None, source, backup, "abc123")
                app.processEvents()
                self.assertEqual(dlg._list.count(), 1)
                dlg._restore()
            finally:
                QMessageBox.question = orig

            self.assertEqual(source.read_text(encoding="utf-8"),
                             "SNAPSHOT-CONTENT")
            self.assertEqual(dlg.selected_snapshot, snap)
            dlg.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
