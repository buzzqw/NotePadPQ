"""
plugins/svn_plugin.py — Pannello SVN (parità TeXstudio: supporto SVN).

Equivalente leggero del pannello Git: rileva la working copy dal file
aperto (cartella .svn risalendo gli antenati), mostra lo stato dei file
(parsing `svn status --xml`), e permette add/revert/commit/update/log/diff
senza uscire dall'editor. Le operazioni lunghe girano in un SafeQThread.

Le funzioni di parsing sono pure (testabili senza svn installato).
NotePadPQ
"""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QDockWidget,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from core.qt_thread import SafeQThread
from i18n.i18n import tr
from plugins.base_plugin import BasePlugin

STATUS_LABELS = {
    "modified": "M",
    "added": "A",
    "deleted": "D",
    "unversioned": "?",
    "missing": "!",
    "conflicted": "C",
    "normal": " ",
    "ignored": "I",
    "obstructed": "~",
    "replaced": "R",
}


def detect_wc_root(path: Path | None) -> Path | None:
    """Risale da `path` (file o cartella) alla working copy SVN (.svn)."""
    if path is None:
        return None
    start = path if path.is_dir() else path.parent
    for ancestor in (start, *start.parents):
        if (ancestor / ".svn").is_dir():
            return ancestor
    return None


def parse_status_xml(text: str) -> list[tuple[str, str]]:
    """`svn status --xml` -> [(codice_breve, path_relativo), ...]."""
    out: list[tuple[str, str]] = []
    try:
        root = ET.fromstring(text or "")
    except ET.ParseError:
        return out
    for entry in root.iter("entry"):
        wc = entry.find("wc-status")
        if wc is None:
            continue
        item = wc.get("item", "")
        code = STATUS_LABELS.get(item, "?")
        out.append((code, entry.get("path", "")))
    return out


def parse_info_xml(text: str) -> dict[str, str]:
    """`svn info --xml` -> {url, root, revision, ...} (campi noti)."""
    try:
        root = ET.fromstring(text or "")
    except ET.ParseError:
        return {}
    info: dict[str, str] = {}
    entry = root.find("entry")
    if entry is None:
        return {}
    info["revision"] = entry.get("revision", "")
    for tag in ("url", "relative-url", "repository/root", "repository/uuid"):
        node = entry.find(tag)
        if node is not None and node.text:
            info[tag] = node.text.strip()
    return info


def parse_log_xml(text: str, limit: int = 50) -> list[dict[str, str]]:
    """`svn log --xml` -> [{revision, author, date, msg}, ...]."""
    out: list[dict[str, str]] = []
    try:
        root = ET.fromstring(text or "")
    except ET.ParseError:
        return out
    for entry in root.iter("logentry"):
        out.append({
            "revision": entry.get("revision", ""),
            "author": entry.findtext("author") or "",
            "date": (entry.findtext("date") or "")[:10],
            "msg": (entry.findtext("msg") or "").strip(),
        })
        if len(out) >= limit:
            break
    return out


class SvnRunner:
    """Esegue comandi svn sincroni brevi (status/info/log/diff)."""

    def __init__(self, wc_dir: Path):
        self._dir = Path(wc_dir)

    def run_raw(self, *args: str, timeout: int = 30) -> tuple[int, str, str]:
        try:
            result = subprocess.run(
                ["svn", *args],
                cwd=str(self._dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
            return result.returncode, result.stdout, result.stderr
        except FileNotFoundError:
            return -1, "", "svn not found in PATH"
        except subprocess.TimeoutExpired:
            return -1, "", "Timeout"
        except Exception as exc:  # pragma: no cover - difensivo
            return -1, "", str(exc)

    def status(self) -> list[tuple[str, str]]:
        rc, out, _ = self.run_raw("status", "--xml")
        return parse_status_xml(out) if rc == 0 else []

    def info(self) -> dict[str, str]:
        rc, out, _ = self.run_raw("info", "--xml")
        return parse_info_xml(out) if rc == 0 else {}

    def log(self, limit: int = 50) -> list[dict[str, str]]:
        rc, out, _ = self.run_raw("log", "--xml", "-l", str(limit))
        return parse_log_xml(out, limit) if rc == 0 else []

    def diff(self, path: str | None = None) -> str:
        args = ["diff"]
        if path:
            args += ["--", path]
        rc, out, _ = self.run_raw(*args, timeout=60)
        return out if rc == 0 else ""


class _SvnWorker(SafeQThread):
    """Esegue un comando svn lungo (commit/update) in background."""

    done = pyqtSignal(int, int, str, str)  # generation, rc, stdout, stderr

    def __init__(self, wc_dir: Path, args: list[str], generation: int,
                 timeout: int = 180):
        super().__init__(None)
        self._dir = wc_dir
        self._args = args
        self._gen = generation
        self._timeout = timeout
        self._cancelled = False
        self._process = None

    def cancel(self) -> None:
        self._cancelled = True
        proc = self._process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def run(self) -> None:
        if self._cancelled:
            return
        try:
            self._process = subprocess.Popen(
                ["svn", *self._args],
                cwd=str(self._dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except FileNotFoundError:
            self.done.emit(self._gen, -1, "", "svn not found in PATH")
            return
        except Exception as exc:  # pragma: no cover - difensivo
            self.done.emit(self._gen, -1, "", str(exc))
            return
        try:
            out, err = self._process.communicate(timeout=self._timeout)
            rc = self._process.returncode
        except subprocess.TimeoutExpired:
            try:
                self._process.kill()
            except OSError:
                pass
            try:
                out, err = self._process.communicate(timeout=5)
            except Exception:
                out, err = "", ""
            rc = -1
        finally:
            self._process = None
        if not self._cancelled:
            self.done.emit(self._gen, rc, out or "", err or "")


_ORPHANED_SVN_WORKERS: set = set()


class _SvnPanel(QWidget):
    def __init__(self, main_window, parent=None):
        super().__init__(parent)
        self._mw = main_window
        self._wc: Path | None = None
        self._worker: _SvnWorker | None = None
        self._gen = 0
        self._closing = False
        self._build_ui()
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(8000)
        self._refresh_timer.timeout.connect(self._auto_refresh)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self._repo_lbl = QLabel(tr("plugin.svn.no_wc",
                                   default="No SVN working copy"))
        self._repo_lbl.setWordWrap(True)
        top.addWidget(self._repo_lbl, 1)
        btn_choose = QPushButton(tr("plugin.svn.choose_wc",
                                    default="Choose folder…"))
        btn_choose.clicked.connect(self._choose_wc)
        top.addWidget(btn_choose)
        lay.addLayout(top)

        self._list = QListWidget()
        self._list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        lay.addWidget(self._list, 1)

        row = QHBoxLayout()
        self._btn_refresh = QPushButton(tr("plugin.svn.refresh", default="Refresh"))
        self._btn_refresh.clicked.connect(self.refresh)
        self._btn_add = QPushButton(tr("plugin.svn.add", default="Add"))
        self._btn_add.clicked.connect(self._add_selected)
        self._btn_revert = QPushButton(tr("plugin.svn.revert", default="Revert"))
        self._btn_revert.clicked.connect(self._revert_selected)
        self._btn_diff = QPushButton(tr("plugin.svn.diff", default="Diff"))
        self._btn_diff.clicked.connect(self._diff_selected)
        for b in (self._btn_refresh, self._btn_add, self._btn_revert, self._btn_diff):
            row.addWidget(b)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        self._btn_update = QPushButton(tr("plugin.svn.update", default="Update"))
        self._btn_update.clicked.connect(lambda: self._run_long(["update"]))
        self._btn_commit = QPushButton(tr("plugin.svn.commit", default="Commit…"))
        self._btn_commit.clicked.connect(self._commit)
        self._btn_log = QPushButton(tr("plugin.svn.log", default="Log"))
        self._btn_log.clicked.connect(self._show_log)
        for b in (self._btn_update, self._btn_commit, self._btn_log):
            row2.addWidget(b)
        lay.addLayout(row2)

        self._output = QPlainTextEdit()
        self._output.setReadOnly(True)
        self._output.setMinimumHeight(110)
        lay.addWidget(self._output)

    # ── Working copy / refresh ────────────────────────────────────────────────

    def set_editor(self, editor) -> None:
        path = getattr(editor, "file_path", None) if editor is not None else None
        root = detect_wc_root(path) if path else None
        if root != self._wc:
            self._wc = root
            self._update_repo_label()
            self.refresh()

    def _update_repo_label(self) -> None:
        if self._wc is None:
            self._repo_lbl.setText(tr("plugin.svn.no_wc",
                                      default="No SVN working copy"))
            enabled = False
        else:
            self._repo_lbl.setText(str(self._wc))
            enabled = True
        for b in (self._btn_refresh, self._btn_add, self._btn_revert,
                  self._btn_diff, self._btn_update, self._btn_commit,
                  self._btn_log):
            b.setEnabled(enabled)

    def _choose_wc(self) -> None:
        from PyQt6.QtWidgets import QFileDialog
        folder = QFileDialog.getExistingDirectory(
            self, tr("plugin.svn.choose_wc", default="Choose folder…"))
        if not folder:
            return
        root = detect_wc_root(Path(folder))
        if root is None:
            QMessageBox.warning(self, "SVN", tr(
                "plugin.svn.not_a_wc",
                default="The selected folder is not inside an SVN working copy."))
            return
        self._wc = root
        self._update_repo_label()
        self.refresh()

    def _auto_refresh(self) -> None:
        if self.isVisible() and self._wc is not None:
            self.refresh()

    def refresh(self) -> None:
        self._list.clear()
        if self._wc is None:
            return
        for code, path in SvnRunner(self._wc).status():
            item = QListWidgetItem(f"{code}  {path}")
            item.setData(Qt.ItemDataRole.UserRole, path)
            self._list.addItem(item)

    def _selected_paths(self) -> list[str]:
        return [i.data(Qt.ItemDataRole.UserRole)
                for i in self._list.selectedItems()]

    # ── Operazioni ────────────────────────────────────────────────────────────

    def _add_selected(self) -> None:
        if self._wc is None:
            return
        runner = SvnRunner(self._wc)
        for path in self._selected_paths():
            runner.run_raw("add", "--force", path)
        self.refresh()

    def _revert_selected(self) -> None:
        if self._wc is None:
            return
        paths = self._selected_paths()
        if not paths:
            return
        reply = QMessageBox.question(
            self, "SVN",
            tr("plugin.svn.revert_confirm", default="Revert {n} item(s)?",
               n=len(paths)))
        if reply != QMessageBox.StandardButton.Yes:
            return
        runner = SvnRunner(self._wc)
        runner.run_raw("revert", "-R", *paths)
        self.refresh()

    def _diff_selected(self) -> None:
        if self._wc is None:
            return
        paths = self._selected_paths()
        text = SvnRunner(self._wc).diff(paths[0] if paths else None)
        self._output.setPlainText(text or tr(
            "plugin.svn.no_diff", default="(no differences)"))

    def _commit(self) -> None:
        if self._wc is None:
            return
        message, ok = QInputDialog.getText(
            self, "SVN",
            tr("plugin.svn.commit_message", default="Commit message:"))
        if not ok or not message.strip():
            return
        args = ["commit", "-m", message]
        paths = self._selected_paths()
        if paths:
            args += ["--"] + paths
        self._run_long(args)

    def _show_log(self) -> None:
        if self._wc is None:
            return
        lines = []
        for e in SvnRunner(self._wc).log(30):
            head = f"r{e['revision']}  {e['author']}  {e['date']}"
            lines.append(head + (f"\n  {e['msg']}" if e["msg"] else ""))
        self._output.setPlainText("\n".join(lines) or tr(
            "plugin.svn.no_log", default="(no log entries)"))

    def _run_long(self, args: list[str]) -> None:
        if self._wc is None or self._worker is not None:
            return
        self._gen += 1
        worker = _SvnWorker(self._wc, args, self._gen)
        worker.done.connect(self._on_worker_done)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()
        self._output.setPlainText(tr("plugin.svn.working",
                                      default="Working…"))

    def _on_worker_done(self, gen: int, rc: int, out: str, err: str) -> None:
        if gen != self._gen:
            return
        if self.sender() is self._worker:
            self._worker = None
        text = (out + err).strip()
        self._output.setPlainText(text or f"rc={rc}")
        self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_timer.start()
        self.refresh()

    def hideEvent(self, event) -> None:
        self._refresh_timer.stop()
        super().hideEvent(event)

    def shutdown(self) -> None:
        self._closing = True
        self._refresh_timer.stop()
        worker = self._worker
        self._worker = None
        if worker is not None and worker.isRunning():
            worker.cancel()
            if not worker.wait(2000):
                _ORPHANED_SVN_WORKERS.add(worker)
                worker.finished.connect(
                    lambda w=worker: _ORPHANED_SVN_WORKERS.discard(w))


class SvnPlugin(BasePlugin):
    NAME = "SVN Integration"
    VERSION = "1.0"
    DESCRIPTION = "Pannello SVN: status, add, revert, commit, update, log e diff."
    AUTHOR = "NotePadPQ Team"

    def on_load(self, main_window) -> None:
        super().on_load(main_window)
        self._panel = None
        self._last_editor = None
        self._dock = QDockWidget("SVN", main_window)
        self._dock.setObjectName("SvnDock")
        self._dock.setMinimumWidth(300)
        self._dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self._dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetFloatable)
        main_window.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._dock)
        self._dock.hide()
        self._dock.visibilityChanged.connect(self._on_dock_visibility)

    def _ensure_panel(self):
        if self._panel is None:
            self._panel = _SvnPanel(self._mw, self._dock)
            self._dock.setWidget(self._panel)
            if self._last_editor is not None:
                self._panel.set_editor(self._last_editor)
        return self._panel

    def _on_dock_visibility(self, visible: bool) -> None:
        if visible:
            panel = self._ensure_panel()
            editor = self._last_editor or self._mw._tab_manager.current_editor()
            if editor is not None:
                panel.set_editor(editor)

    def on_editor_changed(self, editor) -> None:
        self._last_editor = editor
        if self._panel is not None and self._dock.isVisible():
            self._panel.set_editor(editor)

    def on_file_opened(self, path) -> None:
        editor = self._mw._tab_manager.current_editor()
        if editor is not None:
            self._last_editor = editor
            if self._panel is not None and self._dock.isVisible():
                self._panel.set_editor(editor)

    def on_unload(self) -> None:
        if self._panel is not None:
            self._panel.shutdown()
        dock = getattr(self, "_dock", None)
        if dock is not None:
            dock.setParent(None)
            dock.deleteLater()
        super().on_unload()
