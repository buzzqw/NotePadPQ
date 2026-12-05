"""Filesystem watcher for the sources read by the last LaTeX build.

The set of files comes from ``.fls``/``.aux`` artifacts, so it includes
sources loaded through custom macros that a static scanner cannot see.  The
watch list is updated after every build; :class:`ProjectWatcher` only deals
with paths and emits change events, leaving build policy to the UI.
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QFileSystemWatcher, QObject, pyqtSignal


class ProjectWatcher(QObject):
    """Watch a bounded set of project files and emit change events."""

    file_changed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._on_file_changed)
        self._root: Path | None = None
        self._paths: tuple[Path, ...] = ()

    @property
    def root(self) -> Path | None:
        return self._root

    def files(self) -> tuple[Path, ...]:
        return self._paths

    def set_project(self, root, files) -> None:
        """Replace the watched set. ``None``/empty clears the watcher."""
        root = Path(root) if root is not None else None
        paths: list[Path] = []
        seen: set[Path] = set()
        for item in files or ():
            if item is None:
                continue
            candidate = Path(item)
            try:
                candidate = candidate.resolve()
            except OSError:
                pass
            if candidate in seen:
                continue
            seen.add(candidate)
            paths.append(candidate)
        new_paths = tuple(path for path in paths if path.is_file())
        if root == self._root and new_paths == self._paths:
            return
        current = [str(path) for path in self._paths if path.exists()]
        if current:
            self._watcher.removePaths(current)
        self._root = root
        self._paths = new_paths
        pending = [str(path) for path in self._paths]
        if pending:
            self._watcher.addPaths(pending)

    def clear(self) -> None:
        self.set_project(None, ())

    def _on_file_changed(self, path: str) -> None:
        # QFileSystemWatcher can drop a path after reporting it: re-add it so
        # subsequent external edits are still observed.
        if path not in self._watcher.files():
            try:
                if Path(path).is_file():
                    self._watcher.addPath(path)
            except OSError:
                pass
        self.file_changed.emit(path)


__all__ = ["ProjectWatcher"]
