"""Editor BibTeX: parsing roundtrip con span e dialogo tabellare."""

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.bibtex_parser import parse_bibtex_entries_full, replace_bib_entries

SAMPLE = """% commento iniziale
@string{pub = "Publisher"}

@book{knuth84,
  author = {Donald E. Knuth},
  title = {The TeXbook},
  publisher = {Addison-Wesley},
  year = {1984},
}

@misc{site,
  title = {50% coverage},
  url = {https://example.com},
}
% coda
"""


class BibParserFullTest(unittest.TestCase):
    def test_parse_skips_comments_and_string(self):
        entries = parse_bibtex_entries_full(SAMPLE)
        self.assertEqual([e.key for e in entries], ["knuth84", "site"])
        self.assertEqual(entries[1].fields["title"], "50% coverage")
        self.assertEqual(entries[0].venue, "Addison-Wesley")

    def test_roundtrip_preserves_outside_text(self):
        entries = parse_bibtex_entries_full(SAMPLE)
        entries[0].fields["year"] = "1985"
        out = replace_bib_entries(SAMPLE, entries)
        self.assertIn("% commento iniziale", out)
        self.assertIn('@string{pub = "Publisher"}', out)
        self.assertIn("% coda", out)
        self.assertIn("year = {1985}", out)
        again = parse_bibtex_entries_full(out)
        self.assertEqual(again[0].fields["year"], "1985")
        self.assertEqual(len(again), 2)

    def test_delete_span(self):
        entries = parse_bibtex_entries_full(SAMPLE)
        gone = entries.pop(0)
        out = replace_bib_entries(SAMPLE, entries, [(gone.start, gone.end)])
        self.assertNotIn("knuth84", out)
        self.assertIn("site", out)


class BibEditorDialogTest(unittest.TestCase):
    def test_dialog_edit_and_save(self):
        from PyQt6.QtWidgets import QApplication, QMainWindow
        app = QApplication.instance() or QApplication([])
        from ui.bibtex_editor_dialog import BibtexEditorDialog

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "refs.bib"
            path.write_text(SAMPLE, encoding="utf-8")
            mw = QMainWindow()
            dlg = BibtexEditorDialog(mw, path)
            self.assertEqual(dlg._table.rowCount(), 2)
            self.assertEqual(dlg._table.item(0, 0).text(), "knuth84")
            dlg._table.item(0, 4).setText("1999")  # anno
            dlg._save()
            saved = path.read_text(encoding="utf-8")
            self.assertIn("year = {1999}", saved)
            self.assertIn("% commento iniziale", saved)
            dlg.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
