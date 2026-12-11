"""Background ChkTeX linting for LaTeX documents.

The runner is intentionally small: it debounces requests, runs one ChkTeX
process at a time in a worker thread, and emits the parsed diagnostics.  The
UI decides when to schedule it and how to present the results.
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from core.latex_external_tools import run_chktex
from core.qt_thread import SafeQThread

# Worker parcheggiati allo stop(): restano vivi finché non terminano.
_ORPHANED_LINT_WORKERS: set = set()


def diagnostics_to_errors(file_path, diagnostics) -> list[dict]:
    """Convert ``LatexDiagnostic`` objects to the Build panel error shape."""
    base = Path(file_path).parent
    errors: list[dict] = []
    for diagnostic in diagnostics:
        reference = diagnostic.file or str(file_path)
        path = Path(reference)
        if not path.is_absolute():
            path = base / path
        try:
            path = path.resolve()
        except OSError:
            pass
        message = diagnostic.message or ""
        code = diagnostic.code
        if code:
            message = f"ChkTeX {code}: {message}"
        errors.append({
            "file": str(path),
            "line": int(diagnostic.line or 0),
            "column": diagnostic.column,
            "message": message,
            "source": "ChkTeX",
            "severity": diagnostic.severity or "warning",
            "code": code,
        })
    return errors


class _LintWorker(SafeQThread):
    completed = pyqtSignal(str, int, object)

    def __init__(self, runner, path: str, generation: int):
        super().__init__(None)
        self._runner = runner
        self._path = path
        self._generation = generation

    def run(self) -> None:
        # ``None`` means "the checker could not run" (missing executable,
        # timeout, cancelled): the caller must not treat it as "no warnings".
        diagnostics: object = None
        try:
            result = self._runner(self._path, cwd=Path(self._path).parent)
            if (getattr(result, "error", None)
                    or getattr(result, "returncode", None) is None):
                diagnostics = None
            else:
                diagnostics = tuple(getattr(result, "diagnostics", ()) or ())
        except Exception:
            diagnostics = None
        self.completed.emit(self._path, self._generation, diagnostics)


class ChkTexLintService(QObject):
    """Debounced, single-process ChkTeX runner."""

    diagnostics_ready = pyqtSignal(str, object)

    def __init__(self, parent=None, runner=None, debounce_ms: int = 900):
        super().__init__(parent)
        self._runner = runner or run_chktex
        self._debounce_ms = max(0, int(debounce_ms))
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._start)
        self._pending_path = ""
        self._worker: _LintWorker | None = None
        self._generation = 0

    def schedule(self, path) -> None:
        """Lint ``path`` after the debounce interval."""
        self._pending_path = str(Path(path))
        self._timer.start(self._debounce_ms)

    def run_now(self, path) -> None:
        """Lint ``path`` immediately (still in a worker thread)."""
        self._timer.stop()
        self._pending_path = str(Path(path))
        self._start()

    def _start(self) -> None:
        if not self._pending_path:
            return
        if self._worker is not None and self._worker.isRunning():
            # Niente polling a 250ms: _pending_path resta impostato e
            # _on_completed riavvia il lint quando il worker finisce.
            return
        path = self._pending_path
        self._pending_path = ""
        self._generation += 1
        worker = _LintWorker(self._runner, path, self._generation)
        worker.completed.connect(self._on_completed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_completed(self, path: str, generation: int,
                       diagnostics: object) -> None:
        if self.sender() is self._worker:
            self._worker = None
        if generation != self._generation:
            if self._pending_path:
                self._start()
            return
        self.diagnostics_ready.emit(path, diagnostics)
        if self._pending_path:
            self._start()

    def stop(self) -> None:
        self._timer.stop()
        self._pending_path = ""
        self._generation += 1  # invalida i risultati in volo
        worker = self._worker
        self._worker = None
        if worker is not None and worker.isRunning():
            try:
                worker.completed.disconnect(self._on_completed)
            except (TypeError, RuntimeError):
                pass
            if not worker.wait(500):
                _ORPHANED_LINT_WORKERS.add(worker)
                worker.finished.connect(
                    lambda w=worker: _ORPHANED_LINT_WORKERS.discard(w))


__all__ = ["ChkTexLintService", "diagnostics_to_errors"]
