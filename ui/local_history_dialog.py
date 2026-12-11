"""Timeline della cronologia locale di un file (snapshot autobackup).

Gli snapshot sono quelli creati da ``_write_autobackup`` (timer
autobackup e salvataggi espliciti) nella cartella backup: la lista mostra
data/ora e dimensione, il riquadro a destra è l'anteprima del contenuto,
Restore scrive lo snapshot sul file originale (il chiamante ricarica
l'editor, se aperto).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from core.persistence import atomic_write_bytes
from i18n.i18n import tr

_PREVIEW_MAX_CHARS = 200_000


def list_snapshots(backup_dir: Path, source_id: str) -> list[Path]:
    """Snapshot di un sorgente, più recenti prima (per mtime)."""
    try:
        snaps = list(backup_dir.glob(f"*.{source_id}.*.autobackup*.bak"))
    except OSError:
        return []
    def _mtime(p: Path) -> int:
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return 0
    return sorted(snaps, key=_mtime, reverse=True)


def snapshot_label(path: Path) -> str:
    """Etichetta leggibile dallo stamp nel nome file, fallback al nome."""
    import re
    # {stem}.{source_id}.{YYYYMMDD}_{HHMMSS}_{ffffff}.{uuid}.autobackup.ext.bak
    m = re.search(r"(\d{8})_(\d{6})_\d+", path.name)
    if m:
        try:
            dt = datetime.strptime(
                f"{m.group(1)}_{m.group(2)}", "%Y%m%d_%H%M%S")
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return path.name


class LocalHistoryDialog(QDialog):
    def __init__(self, parent, source_path: Path, backup_dir: Path,
                 source_id: str):
        super().__init__(parent)
        self._source = Path(source_path)
        self._backup_dir = Path(backup_dir)
        self._source_id = source_id
        self._snapshots = list_snapshots(self._backup_dir, source_id)
        self.selected_snapshot: Path | None = None

        self.setWindowTitle(tr("local_history.title",
                               default="Local history"))
        self.resize(820, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr(
            "local_history.for_file", default="Snapshots of: {name}",
            name=self._source.name)))

        body = QHBoxLayout()
        self._list = QListWidget(self)
        self._list.currentRowChanged.connect(self._on_row_changed)
        body.addWidget(self._list, 1)
        self._preview = QPlainTextEdit(self)
        self._preview.setReadOnly(True)
        body.addWidget(self._preview, 2)
        layout.addLayout(body)

        row = QHBoxLayout()
        self._btn_restore = QPushButton(
            tr("local_history.restore", default="Restore this snapshot"))
        self._btn_restore.clicked.connect(self._restore)
        btn_close = QPushButton(tr("button.close", default="Close"))
        btn_close.clicked.connect(self.accept)
        row.addStretch()
        row.addWidget(self._btn_restore)
        row.addWidget(btn_close)
        layout.addLayout(row)

        self._refresh_list()
        self._btn_restore.setEnabled(bool(self._snapshots))

    def _refresh_list(self) -> None:
        self._list.clear()
        for path in self._snapshots:
            try:
                size_kb = max(1, path.stat().st_size // 1024)
            except OSError:
                size_kb = 0
            self._list.addItem(f"{snapshot_label(path)}  ({size_kb} KB)")
        if self._snapshots:
            self._list.setCurrentRow(0)
        else:
            self._preview.setPlainText(tr(
                "local_history.empty",
                default="No snapshots yet. Enable automatic backup "
                        "(Settings → Files) — every save stores one here."))
            self._preview.setEnabled(False)

    def _on_row_changed(self, row: int) -> None:
        if row < 0 or row >= len(self._snapshots):
            return
        path = self._snapshots[row]
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            self._preview.setPlainText(str(exc))
            return
        self._preview.setPlainText(text[:_PREVIEW_MAX_CHARS])

    def _restore(self) -> None:
        row = self._list.currentRow()
        if row < 0 or row >= len(self._snapshots):
            return
        snap = self._snapshots[row]
        reply = QMessageBox.question(
            self,
            tr("local_history.restore_title", default="Restore snapshot"),
            tr("local_history.restore_confirm",
               default="Replace {name} with the snapshot from {when}?\n"
                       "The current content will be preserved as a new snapshot.",
               name=self._source.name, when=snapshot_label(snap)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            atomic_write_bytes(self._source, snap.read_bytes())
        except OSError as exc:
            QMessageBox.critical(
                self, tr("local_history.restore_title",
                         default="Restore snapshot"), str(exc))
            return
        self.selected_snapshot = snap
        self.accept()
