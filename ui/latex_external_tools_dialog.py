"""UI per ChkTeX/lacheck e latexindent, senza modificare il checker interno."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from core.latex_external_tools import (
    LatexDiagnostic,
    format_latex,
    format_latex_texfmt,
    run_chktex,
    run_lacheck,
)
from core.qt_thread import SafeQThread
from i18n.i18n import tr

# Worker parcheggiati a dialog chiuso: tenere vivi i QThread ancora in
# esecuzione (evita "QThread destroyed while running") finché non finiscono.
_ORPHANED_TOOL_WORKERS: set = set()


class _ExternalToolWorker(SafeQThread):
    completed = pyqtSignal(str, object)

    def __init__(self, operation: str, path: Path, text: str) -> None:
        super().__init__()
        self._operation = operation
        self._path = path
        self._text = text

    def run(self) -> None:
        if self._operation == "chktex":
            self.completed.emit(
                self._operation,
                run_chktex(self._path, cwd=self._path.parent),
            )
        elif self._operation == "lacheck":
            self.completed.emit(
                self._operation,
                run_lacheck(self._path, cwd=self._path.parent),
            )
        elif self._operation == "texfmt":
            self.completed.emit(
                self._operation,
                format_latex_texfmt(
                    self._text, file_path=self._path, cwd=self._path.parent),
            )
        else:
            self.completed.emit(
                self._operation,
                format_latex(self._text, file_path=self._path, cwd=self._path.parent),
            )


class LatexExternalToolsDialog(QDialog):
    """Esegue strumenti esterni solo su richiesta esplicita dell'utente."""

    navigate_requested = pyqtSignal(object, int, int)

    def __init__(self, editor, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("latex_external_tools.title"))
        self.setMinimumSize(760, 480)
        self._editor = editor
        self._worker: _ExternalToolWorker | None = None
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self._status = QLabel(tr("latex_external_tools.subtitle"))
        self._status.setStyleSheet("color: #9cdcfe;")
        layout.addWidget(self._status)
        buttons = QHBoxLayout()
        for label, operation in [
            (tr("latex_external_tools.run_chktex"), "chktex"),
            (tr("latex_external_tools.run_lacheck"), "lacheck"),
            (tr("latex_external_tools.fmt_latexindent"), "latexindent"),
            (tr("latex_external_tools.fmt_texfmt"), "texfmt"),
        ]:
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, op=operation: self._start(op))
            buttons.addWidget(button)
        buttons.addStretch()
        self._fix_button = QPushButton("Applica correzione")
        self._fix_button.setEnabled(False)
        self._fix_button.clicked.connect(self._apply_fix)
        buttons.addWidget(self._fix_button)
        layout.addLayout(buttons)

        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Severità", "File", "Riga", "Colonna", "Messaggio"])
        self._tree.setAlternatingRowColors(True)
        self._tree.itemDoubleClicked.connect(self._navigate)
        self._tree.itemSelectionChanged.connect(self._update_fix_button)
        self._tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._show_context_menu)
        layout.addWidget(self._tree, 1)

        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout.addWidget(close)

    def _start(self, operation: str) -> None:
        path = getattr(self._editor, "file_path", None)
        if path is None:
            self._status.setText(tr("latex_external_tools.save_first"))
            return
        if self._worker is not None and self._worker.isRunning():
            return
        self._status.setText(tr("latex_external_tools.running", operation=operation))
        self._tree.clear()
        self._worker = _ExternalToolWorker(operation, Path(path), self._editor.get_content())
        self._worker.completed.connect(self._completed)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _completed(self, operation: str, result) -> None:
        if operation in ("latexindent", "texfmt"):
            label = "tex-fmt" if operation == "texfmt" else "latexindent"
            original = self._editor.get_content()
            if isinstance(result, str) and result != original:
                self._editor.beginUndoAction()
                try:
                    self._editor.setText(result)
                    self._editor.setModified(True)
                    self._editor.refresh_language_support(force_check=True)
                finally:
                    self._editor.endUndoAction()
                self._status.setText(f"Documento formattato con {label}.")
            else:
                self._status.setText(
                    f"{label} non disponibile o nessuna modifica prodotta.")
            return

        diagnostics = list(getattr(result, "diagnostics", ()))
        for diagnostic in diagnostics:
            self._add_diagnostic(diagnostic)
        error = getattr(result, "error", None)
        if error:
            self._status.setText(f"Errore: {error}")
        else:
            self._status.setText(f"{operation}: {len(diagnostics)} diagnostica/e")

    def _add_diagnostic(self, diagnostic: LatexDiagnostic) -> None:
        file_path = diagnostic.file or str(getattr(self._editor, "file_path", ""))
        item = QTreeWidgetItem([
            diagnostic.severity.upper(),
            Path(file_path).name,
            str(diagnostic.line or ""),
            str(diagnostic.column or ""),
            diagnostic.message,
        ])
        item.setData(0, Qt.ItemDataRole.UserRole, diagnostic)
        item.setForeground(0, QColor("#f44747" if diagnostic.severity == "error" else "#ffcc00"))
        self._tree.addTopLevelItem(item)

    def _navigate(self, item: QTreeWidgetItem, _column: int) -> None:
        diagnostic = item.data(0, Qt.ItemDataRole.UserRole)
        if diagnostic is None or diagnostic.line is None:
            return
        path = Path(diagnostic.file or self._editor.file_path)
        if not path.is_absolute() and self._editor.file_path:
            path = self._editor.file_path.parent / path
        self.navigate_requested.emit(path, diagnostic.line, max(0, (diagnostic.column or 1) - 1))

    def _selected_diagnostic(self):
        items = self._tree.selectedItems()
        if not items:
            return None
        return items[0].data(0, Qt.ItemDataRole.UserRole)

    def _fix_for_selected(self):
        """Quick Fix per il diagnostico selezionato, se è nel file aperto."""
        diagnostic = self._selected_diagnostic()
        if diagnostic is None or diagnostic.line is None:
            return None
        path = getattr(self._editor, "file_path", None)
        if path is None:
            return None
        source = Path(diagnostic.file) if diagnostic.file else Path(path)
        if not source.is_absolute():
            source = Path(path).parent / source
        try:
            if source.resolve() != Path(path).resolve():
                return None
        except OSError:
            return None
        line_no = int(diagnostic.line) - 1
        if line_no < 0 or line_no >= self._editor.lines():
            return None
        from core.latex_quickfixes import quick_fix_for
        return quick_fix_for(diagnostic, self._editor.text(line_no))

    def _update_fix_button(self) -> None:
        fix = self._fix_for_selected()
        self._fix_button.setEnabled(fix is not None)
        self._fix_button.setToolTip(
            fix.title if fix is not None
            else "Nessuna correzione automatica per questo avviso")

    def _apply_fix(self) -> None:
        items = self._tree.selectedItems()
        if not items:
            return
        item = items[0]
        diagnostic = item.data(0, Qt.ItemDataRole.UserRole)
        fix = self._fix_for_selected()
        if diagnostic is None or fix is None:
            self._status.setText(tr("latex_external_tools.no_autofix"))
            return
        line_no = int(diagnostic.line) - 1
        line = self._editor.text(line_no)
        new_line = fix.apply(line)
        self._editor.beginUndoAction()
        try:
            self._editor.setSelection(line_no, 0, line_no, len(line))
            self._editor.replaceSelectedText(new_line)
            self._editor.setModified(True)
            self._editor.refresh_language_support(force_check=True)
        finally:
            self._editor.endUndoAction()
        index = self._tree.indexOfTopLevelItem(item)
        if index >= 0:
            self._tree.takeTopLevelItem(index)
        self._status.setText(f"Correzione applicata: {fix.title}")
        self._update_fix_button()

    def _show_context_menu(self, position) -> None:
        item = self._tree.itemAt(position)
        if item is None:
            return
        self._tree.setCurrentItem(item)
        menu = QMenu(self._tree)
        action = menu.addAction("Applica correzione")
        action.setEnabled(self._fix_for_selected() is not None)
        action.triggered.connect(self._apply_fix)
        menu.exec(self._tree.viewport().mapToGlobal(position))

    def closeEvent(self, event) -> None:
        worker = self._worker
        self._worker = None
        if worker is not None and worker.isRunning():
            # Mai wait() illimitato sul GUI thread: se lo strumento è
            # bloccato, scollega e parcheggia il worker (set globale,
            # rimosso su finished) lasciandolo terminare da solo.
            try:
                worker.completed.disconnect(self._completed)
            except (TypeError, RuntimeError):
                pass
            if not worker.wait(2000):
                _ORPHANED_TOOL_WORKERS.add(worker)
                worker.finished.connect(
                    lambda w=worker: _ORPHANED_TOOL_WORKERS.discard(w))
        super().closeEvent(event)


__all__ = ["LatexExternalToolsDialog"]
