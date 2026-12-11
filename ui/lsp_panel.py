"""
ui/lsp_panel.py — Pannello Diagnostics LSP
NotePadPQ

Mostra errori/warning emessi dai Language Server (publishDiagnostics).
Click doppio → apre il file alla riga esatta.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from i18n.i18n import tr

if TYPE_CHECKING:
    from ui.main_window import MainWindow

# Severity LSP → (label, colore)
_SEV = {1: ("ERR",  "#f44747"), 2: ("WARN", "#ffcc00"), 3: ("INFO", "#9cdcfe"), 4: ("HINT", "#858585")}


def _uri_to_path(uri: str) -> Path | None:
    """Converte un URI LSP in un percorso locale (spazi/parentesi decodificati).

    ``Path(uri.replace('file://', ''))`` lasciava ``%20`` nel nome file: il
    pannello mostrava nomi illeggibili e il doppio clic non trovava il file.
    """
    if not uri:
        return None
    try:
        local = QUrl(uri).toLocalFile()
        if local:
            return Path(local)
    except Exception:
        pass
    try:
        raw = uri[7:] if uri.startswith("file://") else uri
        return Path(unquote(raw))
    except Exception:
        return None


class DiagnosticsPanel(QWidget):

    # texlab pubblica un messaggio publishDiagnostics per ogni file del
    # progetto: su un libro con decine di \include arrivano centinaia di
    # notifiche in raffica. Ricostruire l'albero a ogni notifica creava
    # decine di migliaia di QTreeWidgetItem al secondo e teneva il thread GUI
    # al 100% per tutta la durata della compilazione (anche con il tab
    # Diagnostics nascosto). Le ricostruzioni vengono quindi accorpate e,
    # quando il pannello non è visibile, rimandate a quando lo diventa.
    _REBUILD_INTERVAL_MS = 300
    # Un albero con decine di migliaia di righe non è leggibile né utile:
    # oltre questa soglia si mostrano le prime righe e un riepilogo.
    _MAX_ROWS = 5000

    def __init__(self, main_window: MainWindow, parent=None):
        super().__init__(parent)
        self._mw = main_window
        self._data: dict[str, list] = {}  # uri → list of diag
        # None = nessun filtro (usato dai test e dai client non-Qt); un set =
        # solo i file del documento/root corrente.
        self._context_paths: set[Path] | None = None
        self._dirty = False
        self._rebuild_timer = QTimer(self)
        self._rebuild_timer.setSingleShot(True)
        self._rebuild_timer.setInterval(self._REBUILD_INTERVAL_MS)
        self._rebuild_timer.timeout.connect(self._rebuild)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        bar = QHBoxLayout()
        bar.setContentsMargins(4, 2, 4, 2)
        self._lbl_count = QLabel(tr("lsp_panel.no_problems"))
        self._lbl_count.setStyleSheet("color: #858585; font-size: 11px;")
        btn_clear = QPushButton(tr("button.clear"))
        btn_clear.setFixedWidth(60)
        btn_clear.clicked.connect(self._clear)
        bar.addWidget(self._lbl_count)
        bar.addStretch()
        bar.addWidget(btn_clear)
        layout.addLayout(bar)

        self._tree = QTreeWidget()
        self._tree.setStyleSheet("""
            QTreeWidget {
                background-color: #1e1e1e; color: #d4d4d4;
                border: none; alternate-background-color: #252526;
                selection-background-color: #264f78;
            }
            QHeaderView::section {
                background-color: #2d2d2d; color: #cccccc;
                border: 1px solid #3c3c3c; padding: 3px;
            }
        """)
        self._tree.setAlternatingRowColors(True)
        self._tree.setHeaderLabels(["", "File", "Riga", "Messaggio"])
        self._tree.setColumnWidth(0, 42)
        self._tree.setColumnWidth(1, 220)
        self._tree.setColumnWidth(2, 50)
        self._tree.itemDoubleClicked.connect(self._on_item_clicked)
        layout.addWidget(self._tree, 1)

    def update_diagnostics(self, uri: str, diags: list) -> None:
        if diags:
            self._data[uri] = diags
        else:
            # Il server ha ritirato i diagnostici per questo file.
            self._data.pop(uri, None)
        self._schedule_rebuild()

    def set_context(self, editor) -> None:
        """Mostra solo le diagnostiche del documento attivo e del suo progetto.

        texlab invia ``publishDiagnostics`` per tutti i file della cartella di
        lavoro: senza questo filtro il pannello accumulate migliaia di problemi
        di file mai aperti (per esempio altri manuali nella stessa directory).
        """
        path = None
        if editor is not None:
            path = (getattr(editor, "file_path", None)
                    or getattr(editor, "_file_path", None))
        if path is None:
            self._set_context_paths(None)
            return
        try:
            path = Path(path).resolve()
        except (OSError, TypeError, ValueError):
            self._set_context_paths(None)
            return

        allowed = {path}
        if path.suffix.lower() in {".tex", ".ltx", ".latex"}:
            try:
                from core.latex_project import LatexProjectContext
                content = editor.get_content() if hasattr(editor, "get_content") else None
                ctx = LatexProjectContext(path, content)
                allowed.add(ctx.root.resolve())
                for included in ctx.included_files(max_depth=5):
                    allowed.add(included.resolve())
            except Exception:
                pass
        self._set_context_paths(allowed)

    def _set_context_paths(self, paths: set[Path] | None) -> None:
        if paths == self._context_paths:
            return
        self._context_paths = paths
        self._schedule_rebuild()

    def on_build_started(self) -> None:
        """Scarta le diagnostiche di file estranei al progetto appena compilato."""
        if self._context_paths is None:
            return
        for uri in list(self._data):
            path = _uri_to_path(uri)
            if path is None or path.resolve() not in self._context_paths:
                self._data.pop(uri, None)
        self._schedule_rebuild()

    def _visible_items(self) -> tuple[list, int]:
        """Restituisce (diagnostiche in contesto, numero di quelle nascoste)."""
        if self._context_paths is None:
            return list(self._data.items()), 0
        items: list = []
        hidden = 0
        for uri, diags in self._data.items():
            path = _uri_to_path(uri)
            try:
                in_scope = path is not None and path.resolve() in self._context_paths
            except OSError:
                in_scope = False
            if in_scope:
                items.append((uri, diags))
            else:
                hidden += len(diags)
        return items, hidden

    def _schedule_rebuild(self) -> None:
        # Un tab non attivo è nascosto: non ha senso costruire migliaia di
        # item che nessuno può vedere. I dati restano e l'albero viene
        # ricostruito una sola volta in showEvent().
        if not self.isVisible():
            self._dirty = True
            return
        # Throttle (non debounce): durante una raffica si ricostruisce al
        # massimo ogni _REBUILD_INTERVAL_MS, senza attendere la fine.
        if not self._rebuild_timer.isActive():
            self._rebuild_timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._dirty:
            self._dirty = False
            self._schedule_rebuild()

    def hideEvent(self, event) -> None:
        # Evita una ricostruzione inutile appena il tab viene nascosto.
        self._rebuild_timer.stop()
        self._dirty = True
        super().hideEvent(event)

    def _rebuild(self) -> None:
        if not self.isVisible():
            self._dirty = True
            return
        self._dirty = False
        self._tree.clear()
        total = 0
        errors = 0
        warns = 0
        rows = 0
        truncated = False
        items, hidden = self._visible_items()
        for uri, diags in items:
            if not diags:
                continue
            total += len(diags)
            errors += sum(1 for d in diags if d.get("severity", 1) == 1)
            warns += sum(1 for d in diags if d.get("severity", 1) == 2)
            if rows >= self._MAX_ROWS:
                truncated = True
                continue
            path = _uri_to_path(uri)
            fname = path.name if path is not None else uri
            file_item = QTreeWidgetItem(self._tree, ["", fname, "", f"{len(diags)} problema/i"])
            file_item.setForeground(1, QColor("#9cdcfe"))
            file_item.setExpanded(True)
            for d in diags:
                if rows >= self._MAX_ROWS:
                    truncated = True
                    break
                sev   = d.get("severity", 1)
                label, color = _SEV.get(sev, ("?", "#858585"))
                start = d.get("range", {}).get("start", {})
                line  = start.get("line", 0) + 1
                msg   = d.get("message", "")
                row = QTreeWidgetItem(file_item, [label, "", str(line), msg[:300]])
                row.setForeground(0, QColor(color))
                row.setForeground(2, QColor("#858585"))
                row.setData(0, Qt.ItemDataRole.UserRole, {"uri": uri, "line": line - 1})
                rows += 1
        if truncated:
            QTreeWidgetItem(self._tree, [
                "", "", "",
                tr("lsp_panel.truncated",
                   default="… altri {n} problemi non mostrati").format(
                       n=max(0, total - rows)),
            ])
        if hidden:
            QTreeWidgetItem(self._tree, [
                "", "", "",
                tr("lsp_panel.other_files",
                   default="… {n} problemi in altri file del workspace "
                           "(non mostrati)").format(n=hidden),
            ])
        if total == 0:
            self._lbl_count.setText(tr("lsp_panel.no_problems"))
        else:
            self._lbl_count.setText(f"{errors} errori  {warns} warning  ({total} totale)")

    def _on_item_clicked(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        uri  = data.get("uri", "")
        line = data.get("line", 0)
        try:
            path = _uri_to_path(uri)
            if path is not None and path.exists():
                self._mw.open_files([path])
                editor = self._mw._tab_manager.current_editor()
                if editor:
                    editor.go_to_line(line + 1)
                    editor.setFocus()
        except Exception:
            pass

    def _clear(self) -> None:
        self._rebuild_timer.stop()
        self._dirty = False
        self._data.clear()
        self._tree.clear()
        self._lbl_count.setText(tr("lsp_panel.no_problems"))
