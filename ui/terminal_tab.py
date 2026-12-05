"""
ui/terminal_tab.py — Contenitore del terminale integrato
NotePadPQ

Contenitore dell'unico TerminalPanel dell'app. Sta nello stack del BuildPanel
al posto del log di compilazione (toggle "Terminale"). Il pannello
(QWebEngineView + shell) è creato solo alla prima attivazione, per non
rallentare lo startup. Il cwd segue il file corrente.
"""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QLabel, QVBoxLayout, QWidget

from i18n.i18n import tr


class TerminalTab(QWidget):

    def __init__(self, main_window) -> None:
        super().__init__(main_window)
        self._mw = main_window
        self._panel = None
        self._panel_ready = False
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

    # ── API ──────────────────────────────────────────────────────────────────

    def activate(self, replay: str = "") -> None:
        """Chiamata quando il terminale diventa visibile: crea/riavvia la shell.

        `replay` è il testo (log di build) da scrivere nel terminale quando il
        pannello viene creato ora, così la compilazione resta leggibile sopra
        il prompt invece di sparire."""
        creating = not self._panel_ready
        self._ensure_panel()
        if self._panel is not None:
            if creating and replay:
                self._panel.feed(replay + "\n")
            self._panel.ensure_running()
            tm = getattr(self._mw, "_tab_manager", None)
            if tm is not None:
                self.follow_editor(tm.current_editor())
            self._panel.setFocus()

    def is_available(self) -> bool:
        return self._panel is not None

    def feed_raw(self, text: str) -> None:
        if self._panel is not None:
            self._panel.feed_raw(text)

    def attach_input(self, sink) -> None:
        """La tastiera del terminale va a `sink` (build in corso) invece che alla shell."""
        if self._panel is not None:
            self._panel.set_input_sink(sink)

    def detach_input(self) -> None:
        """Fine build: la tastiera torna alla shell e il prompt viene ridisegnato."""
        if self._panel is not None:
            self._panel.set_input_sink(None)
            self._panel.redraw_prompt()

    def feed(self, text: str) -> None:
        """Inoltra al terminale (se già creato) una riga di output di build."""
        if self._panel is not None:
            self._panel.feed(text + "\n")

    def follow_path(self, path) -> None:
        """Porta il cwd del terminale nella cartella di `path` (se visibile)."""
        if self._panel is not None and self.isVisible() and path:
            self._panel.set_cwd_from_file(Path(path))

    def follow_editor(self, editor) -> None:
        self.follow_path(getattr(editor, "file_path", None) if editor else None)

    # ── Interni ──────────────────────────────────────────────────────────────

    def _ensure_panel(self) -> None:
        if self._panel_ready:
            return
        self._panel_ready = True
        try:
            from ui.terminal_panel import TerminalPanel
            panel = TerminalPanel(self)
            if panel.is_available():
                self._panel = panel
                panel.close_requested.connect(self._mw.close_terminal)
                self._layout.addWidget(panel)
            else:
                panel.deleteLater()
                self._layout.addWidget(self._no_gl_label())
        except Exception as e:
            print(f"[TerminalTab] init error: {e}")
            self._layout.addWidget(self._no_gl_label())

    @staticmethod
    def _no_gl_label() -> QLabel:
        lbl = QLabel(tr("plugin.terminal.no_gl"))
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setWordWrap(True)
        return lbl
