"""Small workspace backlink browser for Markdown documents."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QListWidget, QVBoxLayout

from core.markdown_features import find_backlinks
from core.qt_thread import SafeQThread
from i18n.i18n import tr

if TYPE_CHECKING:
    from ui.main_window import MainWindow


class _BacklinksWorker(SafeQThread):
    """Scansione workspace + ricerca backlink fuori dal thread GUI.

    Prima il dialogo li calcolava nel costruttore: su workspace grandi
    l'apertura si congelava per l'intera scansione."""

    done = pyqtSignal(int, list)

    def __init__(self, root: Path, document: Path, generation: int):
        super().__init__(None)
        self._root = root
        self._document = document
        self._gen = generation
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            files = [
                path
                for path in self._root.rglob("*")
                if path.is_file()
                and path.suffix.casefold() in {".md", ".markdown"}
                and ".git" not in path.parts
                and "node_modules" not in path.parts
            ]
        except OSError:
            files = []
        result = [] if self._cancelled else find_backlinks(
            files, self._document, self._root)
        if not self._cancelled:
            self.done.emit(self._gen, result)


class MarkdownBacklinksDialog(QDialog):
    def __init__(
        self,
        main_window: MainWindow,
        document: Path,
        workspace_root: Path | None = None,
    ):
        super().__init__(main_window)
        self._mw = main_window
        self._document = document
        self._workspace_root = workspace_root or document.parent
        self._worker: _BacklinksWorker | None = None
        self._gen = 0
        self.setWindowTitle(
            tr("dialog.markdown_backlinks", default="Backlink Markdown")
        )
        self.resize(620, 380)

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                tr(
                    "label.markdown_backlinks_for",
                    default="Documenti che collegano a: {name}",
                    name=document.name,
                )
            )
        )
        self._list = QListWidget(self)
        self._list.itemDoubleClicked.connect(self._open_item)
        layout.addWidget(self._list)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, parent=self)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._populate_async()

    def _populate_async(self) -> None:
        self._list.addItem(tr("msg.searching", default="Searching…"))
        self._list.item(0).setFlags(Qt.ItemFlag.NoItemFlags)
        self._gen += 1
        worker = _BacklinksWorker(
            self._workspace_root, self._document, self._gen)
        worker.done.connect(self._on_backlinks_done)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_backlinks_done(self, gen: int, backlinks: list) -> None:
        if gen != self._gen:
            return
        self._worker = None
        self._list.clear()
        root = self._workspace_root
        if not backlinks:
            self._list.addItem(
                tr("label.no_markdown_backlinks", default="Nessun backlink trovato")
            )
            self._list.item(self._list.count() - 1).setFlags(Qt.ItemFlag.NoItemFlags)
            return
        for path in backlinks:
            try:
                label = str(path.relative_to(root))
            except ValueError:
                label = str(path)
            self._list.addItem(label)
            self._list.item(self._list.count() - 1).setData(Qt.ItemDataRole.UserRole, path)

    def closeEvent(self, event) -> None:
        worker = self._worker
        self._worker = None
        self._gen += 1  # invalida un eventuale done già in coda
        if worker is not None:
            worker.cancel()
            try:
                worker.done.disconnect(self._on_backlinks_done)
            except (TypeError, RuntimeError):
                pass
            if not worker.wait(2000):
                # Lascia terminare il thread: SafeQThread mantiene il
                # riferimento fino a finished.
                worker.finished.connect(worker.deleteLater)
        super().closeEvent(event)

    def _open_item(self, item) -> None:
        path = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(path, Path):
            self._mw.open_files([path])
            self.accept()
