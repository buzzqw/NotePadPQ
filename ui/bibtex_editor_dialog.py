"""Editor tabellare per file .bib (parità TeXstudio).

Mostra le voci in una tabella (chiave, tipo, autore, titolo, anno, venue,
DOI, URL): le celle sono modificabili, i campi non in tabella sono
conservati. Il salvataggio riscrive solo gli span delle voci (commenti,
@string e testo fuori dalle voci restano intatti) tramite
``replace_bib_entries``.
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.bibtex_parser import (
    BibEntry,
    parse_bibtex_entries_full,
    replace_bib_entries,
)
from i18n.i18n import tr

_COLUMNS = ("key", "type", "author", "title", "year", "venue", "doi", "url")
_VENUE_FIELDS = ("journal", "booktitle", "publisher")


class BibtexEditorDialog(QDialog):
    def __init__(self, parent, bib_path: Path):
        super().__init__(parent)
        self._path = Path(bib_path)
        self._original_text = self._path.read_text(encoding="utf-8", errors="replace")
        self._entries: list[BibEntry] = parse_bibtex_entries_full(
            self._original_text)
        self._deleted_spans: list[tuple[int, int]] = []
        self._dirty = False

        self.setWindowTitle(tr("plugin.bib_editor.title",
                               default="Editor BibTeX"))
        self.resize(980, 560)
        layout = QVBoxLayout(self)

        self._table = QTableWidget(len(self._entries), len(_COLUMNS), self)
        self._table.setHorizontalHeaderLabels([
            tr("plugin.bib_editor.col_key", default="Key"),
            tr("plugin.bib_editor.col_type", default="Type"),
            tr("plugin.bib_editor.col_author", default="Author"),
            tr("plugin.bib_editor.col_title", default="Title"),
            tr("plugin.bib_editor.col_year", default="Year"),
            tr("plugin.bib_editor.col_venue", default="Journal / Booktitle"),
            tr("plugin.bib_editor.col_doi", default="DOI"),
            tr("plugin.bib_editor.col_url", default="URL"),
        ])
        self._table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Stretch)
        self._table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self._table.cellChanged.connect(self._on_cell_changed)
        layout.addWidget(self._table)

        row = QHBoxLayout()
        self._btn_add = QPushButton(
            tr("plugin.bib_editor.add", default="Add entry"))
        self._btn_add.clicked.connect(self._add_entry)
        self._btn_del = QPushButton(
            tr("plugin.bib_editor.delete", default="Delete entry"))
        self._btn_del.clicked.connect(self._delete_entry)
        self._btn_save = QPushButton(
            tr("plugin.bib_editor.save", default="Save"))
        self._btn_save.clicked.connect(self._save)
        self._btn_close = QPushButton(
            tr("plugin.bib_editor.close", default="Close"))
        self._btn_close.clicked.connect(self._close_with_confirm)
        for b in (self._btn_add, self._btn_del):
            row.addWidget(b)
        row.addStretch()
        row.addWidget(self._btn_save)
        row.addWidget(self._btn_close)
        layout.addLayout(row)

        self._refresh_table()

    # ── Tabella/model ─────────────────────────────────────────────────────────

    def _refresh_table(self) -> None:
        self._table.blockSignals(True)
        self._table.setRowCount(len(self._entries))
        for r, e in enumerate(self._entries):
            values = {
                "key": e.key,
                "type": e.entry_type,
                "author": e.fields.get("author", ""),
                "title": e.fields.get("title", ""),
                "year": e.fields.get("year", ""),
                "venue": e.venue,
                "doi": e.fields.get("doi", ""),
                "url": e.fields.get("url", ""),
            }
            for c, name in enumerate(_COLUMNS):
                self._table.setItem(r, c, QTableWidgetItem(values[name]))
        self._table.blockSignals(False)

    def _on_cell_changed(self, _row: int, _col: int) -> None:
        self._dirty = True

    def _read_table_into_entries(self) -> None:
        for r, e in enumerate(self._entries):
            def cell(row: int, col: int) -> str:
                item = self._table.item(row, col)
                return item.text().strip() if item is not None else ""
            e.key = cell(r, 0) or e.key
            e.entry_type = cell(r, 1) or e.entry_type
            for col, field in ((2, "author"), (3, "title"), (4, "year"),
                               (6, "doi"), (7, "url")):
                value = cell(r, col)
                if value:
                    e.fields[field] = value
                else:
                    e.fields.pop(field, None)
            venue_name = next(
                (n for n in _VENUE_FIELDS if e.fields.get(n)), "journal")
            venue_value = cell(r, 5)
            if venue_value:
                e.fields[venue_name] = venue_value
            else:
                e.fields.pop(venue_name, None)

    # ── Operazioni ────────────────────────────────────────────────────────────

    def _add_entry(self) -> None:
        keys = {e.key for e in self._entries}
        n = 1
        while f"newkey{n}" in keys:
            n += 1
        self._entries.append(BibEntry(
            key=f"newkey{n}", entry_type="article",
            fields={"author": "", "title": "", "year": ""}))
        self._dirty = True
        self._refresh_table()
        self._table.selectRow(len(self._entries) - 1)
        self._table.setCurrentCell(len(self._entries) - 1, 0)
        self._table.editItem(self._table.currentItem())

    def _delete_entry(self) -> None:
        rows = sorted({i.row() for i in self._table.selectedIndexes()},
                      reverse=True)
        if not rows:
            return
        for r in rows:
            entry = self._entries.pop(r)
            if entry.start >= 0:
                self._deleted_spans.append((entry.start, entry.end))
        self._dirty = True
        self._refresh_table()

    def _save(self) -> None:
        self._read_table_into_entries()
        new_text = replace_bib_entries(
            self._original_text, self._entries, self._deleted_spans)
        try:
            self._path.write_text(new_text, encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(
                self, tr("plugin.bib_editor.title", default="Editor BibTeX"),
                tr("plugin.bib_editor.save_error", default="Save failed: {error}",
                   error=str(exc)))
            return
        self._original_text = new_text
        self._entries = parse_bibtex_entries_full(new_text)
        self._deleted_spans = []
        self._dirty = False
        self._refresh_table()

    def _close_with_confirm(self) -> None:
        if self._dirty:
            reply = QMessageBox.question(
                self, tr("plugin.bib_editor.title", default="Editor BibTeX"),
                tr("plugin.bib_editor.unsaved",
                   default="Unsaved changes. Save before closing?"),
                QMessageBox.StandardButton.Save
                | QMessageBox.StandardButton.Discard
                | QMessageBox.StandardButton.Cancel)
            if reply == QMessageBox.StandardButton.Cancel:
                return
            if reply == QMessageBox.StandardButton.Save:
                self._save()
        self.accept()

    def closeEvent(self, event) -> None:
        if self._dirty:
            self._close_with_confirm()
            event.ignore()
            return
        super().closeEvent(event)
