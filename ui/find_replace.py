"""
ui/find_replace.py — Dialog Cerca e Sostituisci
NotePadPQ

Dialog unificato con tab: Cerca / Sostituisci / Cerca nei file / Tutti i doc.
Supporta: testo semplice, regex PCRE, maiuscole/minuscole, parola intera,
          wrap-around, ricerca nella selezione, backreference, mark.
"""

from __future__ import annotations

import bisect
import fnmatch
import hashlib
import itertools
import os
import re
import stat
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.Qsci import QSCINTILLA_VERSION
from PyQt6.QtCore import QEvent, QModelIndex, QObject, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QSlider,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
    QTabWidget,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.file_manager import FileManager
from core.qt_thread import SafeQThread
from core.text_search import literal_search_source
from core.worker_pool import ManagedWorker
from editor.editor_widget import (
    INDICATOR_FIND,
    INDICATOR_FIND_LINE,
    INDICATOR_MARK1,
    EditorWidget,
)
from i18n.i18n import tr

# Il motore regex C++11 (Qt) gestisce classi Unicode e alternanze; quello
# legacy/POSIX no. QScintilla lo espone da 2.13.
_HAS_CXX11_REGEX = QSCINTILLA_VERSION >= 0x020D00

if TYPE_CHECKING:
    from ui.main_window import MainWindow

# Singleton per condividere l'ultimo termine cercato tra sessioni
_last_find_text   = ""
_last_replace_text= ""
_last_flags: dict = {}
_instance: FindReplaceDialog | None = None

_MAX_REPLACE_FILES = 1_000
_MAX_REPLACE_FILE_BYTES = 50 * 1024 * 1024
_MAX_FIND_FILE_BYTES = 20 * 1024 * 1024
_MAX_SMART_FIND_BYTES = 20 * 1024 * 1024
_MAX_FIND_ENTRIES_PER_FILE = 5_000
_SKIP_SEARCH_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__",
    ".venv", "venv", ".tox", ".mypy_cache", ".ruff_cache",
})


def _source_file_for_replace(path: Path) -> tuple[str, str, bool, bytes]:
    """Read source text without normalizing its encoding or line endings."""
    raw = path.read_bytes()
    text, encoding, _line_ending = FileManager.decode_bytes(raw)
    has_bom = raw.startswith((
        b"\xef\xbb\xbf", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff",
        b"\xff\xfe", b"\xfe\xff",
    ))
    return text, encoding, has_bom, hashlib.sha256(raw).digest()


def _write_replaced_source(path: Path, text: str, encoding: str, has_bom: bool) -> None:
    """Atomically replace a source file and retain a recoverable pre-image."""
    FileManager.write(path, text, encoding, write_bom=has_bom, backup=True)

def _results_colors() -> dict:
    """Colori della lista risultati derivati dal tema attivo, così l'elenco
    resta leggibile su qualunque tema (prima era hardcoded a sfondo scuro,
    quindi testo poco leggibile sui temi chiari)."""
    try:
        from config.themes import ThemeManager
        tm      = ThemeManager.instance()
        theme   = tm.get_theme(tm._active_name) or {}
        ui      = theme.get("ui", {}) or {}
        is_dark = bool(theme.get("meta", {}).get("dark", True))
    except Exception:
        ui, is_dark = {}, True

    def _ui(name: str, default: str) -> str:
        v = ui.get(name)
        return v if isinstance(v, str) and v else default

    if is_dark:
        return {
            "bg":       _ui("editor_bg", "#1e1e1e"),
            "fg":       _ui("editor_fg", "#d4d4d4"),
            "alt_bg":   _ui("caret_line_bg", "#252526"),
            "sel_bg":   _ui("selection_bg", "#264f78"),
            "sel_fg":   "#ffffff",
            "border":   _ui("fold_bg", "#444444"),
            "hover_bg": _ui("caret_line_bg", "#2a2d2e"),
            "hdr_bg":   "#333333",
            "hdr_fg":   "#cccccc",
        }
    return {
        "bg":       _ui("editor_bg", "#ffffff"),
        "fg":       _ui("editor_fg", "#1e1e1e"),
        "alt_bg":   "#f1f3f5",
        "sel_bg":   "#cfe3ff",
        "sel_fg":   "#0a2b4a",
        "border":   "#c8cdd2",
        "hover_bg": "#e6f0fb",
        "hdr_bg":   "#e9edf1",
        "hdr_fg":   "#1e1e1e",
    }


def _results_stylesheet() -> str:
    """Foglio di stile a tema per i QTreeWidget dei risultati (lista occorrenze,
    cerca nei file, tutti i documenti). Leggibile su temi chiari e scuri, con
    riga selezionata ben evidente."""
    c = _results_colors()
    return f"""
    QTreeWidget {{
        background-color: {c['bg']}; color: {c['fg']};
        font-family: monospace; font-size: 12px;
        border: 1px solid {c['border']}; border-radius: 3px;
        outline: 0;
    }}
    QTreeWidget::item {{ padding: 2px 4px; }}
    QTreeWidget::item:alternate {{ background-color: {c['alt_bg']}; }}
    QTreeWidget::item:selected {{ background-color: {c['sel_bg']}; color: {c['sel_fg']}; }}
    QTreeWidget::item:hover {{ background-color: {c['hover_bg']}; }}
    QHeaderView::section {{
        background-color: {c['hdr_bg']}; color: {c['hdr_fg']};
        padding: 4px; border: 1px solid {c['border']}; font-weight: bold;
    }}
    """


def _nearest_result_index(result_lines: list[int], cursor_line: int) -> int | None:
    """Return the result nearest to ``cursor_line``, preferring forward ties."""
    if not result_lines:
        return None
    return min(
        range(len(result_lines)),
        key=lambda index: (
            abs(result_lines[index] - cursor_line),
            0 if result_lines[index] >= cursor_line else 1,
        ),
    )


# ─── FindInFiles Worker (thread background) ─────────────────────────────────

class _FindInFilesResult:
    __slots__ = ("rel_path", "abs_path", "line_num", "line_text", "col_start", "col_end")
    def __init__(self, rel_path: str, abs_path: str, line_num: int,
                 line_text: str, col_start: int, col_end: int):
        self.rel_path  = rel_path
        self.abs_path  = abs_path
        self.line_num  = line_num
        self.line_text = line_text
        self.col_start = col_start
        self.col_end   = col_end

# Costrutti che si comportano diversamente su una riga isolata e sulla stessa
# riga dentro il file intero: ancore di stringa (\A, \Z) e gruppi speciali
# (lookaround, flag inline). Con questi niente prefiltro, solo il percorso
# riga per riga.
_PREFILTER_UNSAFE = re.compile(r"\\[AZz]|\(\?(?!:|P[<=])")


def _whole_text_prefilter(source: str, flags: int) -> re.Pattern | None:
    """Pattern per scartare con una sola ``search`` i file senza risultati.

    Find in Files confronta il pattern riga per riga. Su un file intero, con
    ``re.MULTILINE`` (``^``/``$`` ai bordi di riga), ogni risultato di una
    riga è anche un risultato nel testo completo, quindi "nessun risultato
    nel file" implica "nessun risultato in nessuna riga". Il contrario non
    vale (``\\s+`` può attraversare un newline), per cui i file che passano
    il filtro vengono poi esaminati riga per riga come prima.
    """
    if _PREFILTER_UNSAFE.search(source):
        return None
    try:
        return re.compile(source, flags | re.MULTILINE)
    except re.error:
        return None


# Le chiamate a ``re`` non rilasciano il GIL: una sola search su un file da
# diversi MB bloccava la GUI per decine di ms. Lavoriamo a blocchi allineati
# alle righe, così tra un blocco e l'altro il thread GUI può riprendere.
_SEARCH_CHUNK_CHARS = 256 * 1024


def _line_chunks(text: str, size: int = _SEARCH_CHUNK_CHARS):
    """Intervalli ``(inizio, fine)`` che coprono ``text`` a righe intere."""
    length = len(text)
    if length == 0:
        yield 0, 0
        return
    start = 0
    while start < length:
        end = start + size
        if end < length:
            newline = text.find("\n", end)
            end = length if newline < 0 else newline + 1
        else:
            end = length
        yield start, end
        start = end


def _search_text(text: str, pattern: re.Pattern, prefilter: re.Pattern | None,
                 literal_lines: bool) -> tuple[int, list[tuple[int, str, int, int]]]:
    """Cerca ``pattern`` riga per riga in ``text``.

    Restituisce ``(numero_di_match, [(indice_riga, riga, inizio, fine), ...])``
    con al più ``_MAX_FIND_ENTRIES_PER_FILE`` righe (il primo match di
    ognuna), esattamente come il loop su ``text.split("\\n")``.

    Il loop Python su ogni riga era ~75% del tempo di Find in Files. Ora:

    * ``prefilter`` scarta con poche ``search`` in C i file senza match;
    * per le ricerche letterali (``literal_lines``: niente newline nella
      query, quindi nessun match può attraversare una riga) i match nel testo
      intero indicano direttamente le righe da esaminare, e solo quelle
      vengono riscandite con ``pattern`` per conteggi identici.

    Entrambi lavorano a blocchi di righe intere: un match di una riga sta
    sempre dentro un blocco, quindi il risultato non cambia.
    """
    if prefilter is not None and not any(
            prefilter.search(text, start, end) for start, end in _line_chunks(text)):
        return 0, []
    count = 0
    hits: list[tuple[int, str, int, int]] = []
    if literal_lines:
        line_index = 0
        scanned_to = 0
        current = -1
        for chunk_start, chunk_end in _line_chunks(text):
            for match in pattern.finditer(text, chunk_start, chunk_end):
                start = match.start()
                line_index += text.count("\n", scanned_to, start)
                scanned_to = start
                if line_index == current:
                    continue  # già contato con la riga intera
                current = line_index
                line_start = text.rfind("\n", 0, start) + 1
                line_end = text.find("\n", start)
                line = text[line_start:line_end if line_end >= 0 else len(text)]
                line_matches = list(pattern.finditer(line))
                count += len(line_matches)
                if line_matches and len(hits) < _MAX_FIND_ENTRIES_PER_FILE:
                    first = line_matches[0]
                    hits.append((line_index, line, first.start(), first.end()))
        return count, hits
    for i, line in enumerate(text.split("\n")):
        line_matches = list(pattern.finditer(line))
        if line_matches:
            count += len(line_matches)
            if len(hits) < _MAX_FIND_ENTRIES_PER_FILE:
                first = line_matches[0]
                hits.append((i, line, first.start(), first.end()))
    return count, hits


class _FindInFilesWorker(QObject):
    finished  = pyqtSignal()
    file_done = pyqtSignal(str, str, int, list)   # rel_path, abs_path, match_count, list[_FindInFilesResult]
    error     = pyqtSignal(str)

    def __init__(self, base_dir: str, filters: list[str], query: str,
                 use_re: bool, case_s: bool, recurse: bool):
        super().__init__()
        self._base_dir = base_dir
        self._filters  = filters
        self._query    = query
        self._use_re   = use_re
        self._case_s   = case_s
        self._recurse  = recurse
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        re_flags = 0 if self._case_s else re.IGNORECASE
        try:
            source = self._query if self._use_re else literal_search_source(self._query)
            from core.safe_regex import pattern_error
            unsafe = pattern_error(source)
            if unsafe:
                self.error.emit(unsafe)
                return
            pattern = re.compile(source, re_flags)
        except re.error as e:
            self.error.emit(str(e))
            return
        prefilter = _whole_text_prefilter(source, re_flags)
        literal_lines = not self._use_re and "\n" not in self._query

        walker = os.walk(self._base_dir) if self._recurse \
            else [(self._base_dir, [], os.listdir(self._base_dir))]

        for root, dirs, files in walker:
            if self._cancelled.is_set():
                return
            if self._recurse:
                dirs[:] = [d for d in dirs if d not in _SKIP_SEARCH_DIRS]
            for fname in files:
                if self._cancelled.is_set():
                    return
                if self._filters and not any(fnmatch.fnmatch(fname, f) for f in self._filters):
                    continue
                fpath = Path(root) / fname
                try:
                    # Un solo open: si sonda l'intestazione e, se è testo, si
                    # prosegue la lettura dallo stesso handle (i binari si
                    # scartano senza leggerli per intero).
                    # stat prima di aprire: open() su una FIFO bloccherebbe.
                    st = fpath.stat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_FIND_FILE_BYTES:
                        continue
                    with fpath.open("rb") as fh:
                        head = fh.read(4096)
                        if FileManager.looks_binary(head):
                            continue
                        raw = head + fh.read()
                    # Solo ricerca: niente digest SHA-256, serve solo al replace.
                    text = FileManager.decode_bytes(raw)[0]
                except (OSError, UnicodeError, ValueError, LookupError):
                    continue
                file_match_count, hits = _search_text(
                    text, pattern, prefilter, literal_lines)
                if hits:
                    try:
                        rel = str(fpath.relative_to(self._base_dir))
                    except ValueError:
                        rel = str(fpath)
                    file_line_entries = [
                        _FindInFilesResult(rel, str(fpath), i + 1, line, start, end)
                        for i, line, start, end in hits
                    ]
                    self.file_done.emit(rel, str(fpath), file_match_count, file_line_entries)

        self.finished.emit()


class _ReplaceInFilesWorker(QObject):
    finished = pyqtSignal(list, int, int)  # files_list, total_matches, total_files
    error    = pyqtSignal(str)

    def __init__(self, base_dir: str, filters: list, replace_text: str,
                 pattern: re.Pattern, recurse: bool):
        super().__init__()
        self._base_dir     = base_dir
        self._filters      = filters
        self._replace_text = replace_text
        self._pattern      = pattern
        self._recurse      = recurse
        self._cancelled    = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def scan(self) -> None:
        walker = os.walk(self._base_dir) if self._recurse \
            else [(self._base_dir, [], os.listdir(self._base_dir))]

        files_to_modify = []
        scanned_files = 0
        for root, dirs, files in walker:
            if self._cancelled.is_set():
                return
            if self._recurse:
                dirs[:] = [d for d in dirs if d not in _SKIP_SEARCH_DIRS]
            for fname in files:
                if self._cancelled.is_set():
                    return
                if self._filters and not any(fnmatch.fnmatch(fname, f) for f in self._filters):
                    continue
                fpath = Path(root) / fname
                scanned_files += 1
                if scanned_files > _MAX_REPLACE_FILES:
                    self.error.emit(
                        f"Replace in Files stopped after {_MAX_REPLACE_FILES} files; narrow the filter."
                    )
                    return
                try:
                    if not fpath.is_file() or fpath.stat().st_size > _MAX_REPLACE_FILE_BYTES:
                        continue
                    with fpath.open("rb") as probe:
                        head = probe.read(4096)
                    if FileManager.looks_binary(head):
                        continue
                    text, encoding, has_bom, source_digest = _source_file_for_replace(fpath)
                except Exception:
                    continue
                new_text, count = self._pattern.subn(self._replace_text, text)
                if count > 0:
                    # Keep the source text to refuse a stale overwrite after confirmation.
                    files_to_modify.append(
                        (str(fpath), new_text, count, encoding, has_bom, source_digest)
                    )

        total_matches = sum(item[2] for item in files_to_modify)
        total_files   = len(files_to_modify)
        self.finished.emit(files_to_modify, total_matches, total_files)


class _ReplaceWriterWorker(QObject):
    finished    = pyqtSignal(int, int, list)  # total_matches, total_files, errors
    file_written = pyqtSignal(str, str)       # fpath, new_text

    def __init__(self, files_list: list):
        super().__init__()
        self._files_list = files_list
        self._cancelled  = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def write_all(self) -> None:
        errors = []
        written_matches = 0
        written_files = 0
        for fpath, new_text, count, encoding, has_bom, source_digest in self._files_list:
            if self._cancelled.is_set():
                return
            try:
                path = Path(fpath)
                _current_text, _current_encoding, _current_bom, current_digest = _source_file_for_replace(path)
                if current_digest != source_digest:
                    errors.append(f"{fpath}: file changed since the replacement was reviewed")
                    continue
                _write_replaced_source(path, new_text, encoding, has_bom)
                self.file_written.emit(fpath, new_text)
                written_matches += count
                written_files += 1
            except Exception as exc:
                errors.append(f"{fpath}: {exc}")
        self.finished.emit(written_matches, written_files, errors)


class _OccurrenceScanWorker(SafeQThread):
    """Scansiona le occorrenze in background.

    Prima ``_populate_occurrences`` copiava e analizzava l'intero documento
    sul thread GUI: con l'auto-refresh attivo e file da diversi MB la finestra
    si bloccava a ogni pausa di digitazione.
    """

    done = pyqtSignal(int, int, bool, list)  # gen, count, truncated, rows

    def __init__(self, text: str, compiled, smart_patterns, generation: int,
                 max_items: int):
        super().__init__(None)
        self._text = text
        self._compiled = compiled
        self._smart_patterns = smart_patterns
        self._gen = generation
        self._max_items = max_items
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        count, truncated, rows = _scan_occurrences(
            self._text, self._compiled, self._smart_patterns, self._max_items,
            should_cancel=lambda: self._cancelled,
        )
        if not self._cancelled:
            self.done.emit(self._gen, count, truncated, rows)


def _scan_occurrences(text: str, compiled, smart_patterns,
                      max_items: int, should_cancel=None
                      ) -> tuple[int, bool, list]:
    """Restituisce ``(count, truncated, rows)`` senza toccare la GUI.

    ``rows`` contiene al massimo ``max_items`` tuple
    ``(line_idx, col, length, snippet_start, snippet)``: il testo della riga è
    limitato a una finestra attorno al match per non duplicare righe enormi.
    """
    rows: list[tuple[int, int, int, int, str]] = []
    count = 0
    truncated = False
    snippet_chars = 8_000
    for line_idx, line_text in enumerate(text.split("\n")):
        if should_cancel is not None and should_cancel():
            break
        if smart_patterns is not None:
            line_matches = []
            for pattern in smart_patterns:
                term_matches = list(pattern.finditer(line_text))
                if not term_matches:
                    line_matches = []
                    break
                line_matches.extend(term_matches)
            line_matches.sort(key=lambda match: (match.start(), match.end()))
            if line_matches:
                count += 1
        else:
            line_matches = list(compiled.finditer(line_text))
            count += len(line_matches)
        if not line_matches:
            continue
        if len(rows) < max_items:
            match = line_matches[0]
            snippet_start = 0
            snippet = line_text
            if len(line_text) > snippet_chars:
                snippet_start = max(0, match.start() - snippet_chars // 2)
                snippet_end = min(
                    len(line_text), match.end() + snippet_chars // 2)
                snippet = line_text[snippet_start:snippet_end]
            rows.append((
                line_idx, match.start(), match.end() - match.start(),
                snippet_start, snippet,
            ))
        else:
            truncated = True
    return count, truncated, rows


class _ElasticTreeWidget(QTreeWidget):
    """QTreeWidget con una colonna che riempie lo spazio residuo come farebbe
    ResizeMode.Stretch, ma restando comunque ridimensionabile a mano
    dall'utente (cosa che Stretch non permette)."""

    def __init__(self, elastic_column: int, parent=None):
        super().__init__(parent)
        self._elastic_column = elastic_column

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_elastic_column()

    def _fit_elastic_column(self):
        header = self.header()
        col = self._elastic_column
        if header.count() <= col:
            return
        others = sum(
            header.sectionSize(i) for i in range(header.count()) if i != col
        )
        available = self.viewport().width() - others
        if available > 40:
            header.resizeSection(col, available)


# ─── Delegate delle liste risultati ──────────────────────────────────────────
#
# Ogni riga delle liste risultati aveva come item widget una QLabel rich text
# (lo snippet con il match evidenziato) e spesso un QPushButton "Sostituisci".
# Creare due widget veri per riga costava 0,3-0,7 ms l'uno, con crescita
# superlineare: 2.000 occorrenze ~0,7 s, 5.000 risultati di Find in Files
# ~2,5 s di thread GUI bloccato. I delegate disegnano lo stesso contenuto
# senza widget: il costo diventa quello delle sole righe visibili.

_SNIPPET_HL_ROLE = Qt.ItemDataRole.UserRole + 1   # (inizio, fine) del match nel testo
_ROW_BUTTON_ROLE = Qt.ItemDataRole.UserRole + 2   # True: la riga ha il pulsante


class _SnippetDelegate(QStyledItemDelegate):
    """Testo della cella con l'intervallo in ``_SNIPPET_HL_ROLE`` evidenziato."""

    _HL_BG = QColor("#ffd54f")
    _HL_FG = QColor("#1a1a1a")

    def __init__(self, parent=None):
        super().__init__(parent)
        self._colors_sheet: str | None = None
        self._colors: dict = {}

    @staticmethod
    def _snippet_font(base: QFont) -> QFont:
        # Come la QLabel di prima: "font-family: monospace; font-size: 12px".
        font = QFont(base)
        font.setFamilies(["monospace"])
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPixelSize(12)
        return font

    def _theme_colors(self, widget) -> dict:
        # Il foglio di stile della lista cambia con il tema: è la chiave giusta
        # per non rileggere ThemeManager a ogni riga disegnata.
        sheet = widget.styleSheet() if widget is not None else ""
        if sheet != self._colors_sheet:
            self._colors = _results_colors()
            self._colors_sheet = sheet
        return self._colors

    def paint(self, painter, option, index) -> None:
        span = index.data(_SNIPPET_HL_ROLE)
        if not span:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        # Sfondo, selezione, hover e focus come una cella normale.
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        rect = style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemText, opt, widget).adjusted(2, 0, -2, 0)
        selected = bool(opt.state & QStyle.StateFlag.State_Selected)
        sheet = widget.styleSheet() if widget is not None else ""
        if "::item:selected" in sheet:
            # Liste con _results_stylesheet(): stessi colori del tema.
            colors = self._theme_colors(widget)
            plain = QColor(colors["sel_fg" if selected else "fg"])
        else:
            plain = opt.palette.color(
                QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text)
        start, end = span
        font = self._snippet_font(opt.font)
        metrics = QFontMetrics(font)
        baseline = rect.y() + (rect.height() + metrics.ascent() - metrics.descent()) // 2
        x = rect.x()
        painter.save()
        painter.setClipRect(rect)
        painter.setFont(font)
        for part, highlighted in ((text[:start], False), (text[start:end], True),
                                  (text[end:], False)):
            if not part:
                continue
            width = metrics.horizontalAdvance(part)
            if highlighted:
                painter.fillRect(x, rect.y() + 1, width, rect.height() - 2, self._HL_BG)
                painter.setPen(self._HL_FG)
            else:
                painter.setPen(plain)
            painter.drawText(x, baseline, part)
            x += width
            if x > rect.right():
                break
        painter.restore()


class _RowButtonDelegate(QStyledItemDelegate):
    """Pulsante disegnato nella cella; ``clicked`` porta l'indice della riga."""

    clicked = pyqtSignal(QModelIndex)

    _WIDTH = 80
    _HEIGHT = 22

    def __init__(self, text: str, tooltip: str = "", parent=None):
        super().__init__(parent)
        self._text = text
        self._tooltip = tooltip

    def _button_rect(self, rect: QRect) -> QRect:
        width = min(self._WIDTH, rect.width() - 2)
        height = min(self._HEIGHT, rect.height() - 2)
        return QRect(rect.x() + (rect.width() - width) // 2,
                     rect.y() + (rect.height() - height) // 2, width, height)

    def paint(self, painter, option, index) -> None:
        if not index.data(_ROW_BUTTON_ROLE):
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, widget)
        button = QStyleOptionButton()
        button.rect = self._button_rect(option.rect)
        button.text = self._text
        button.palette = option.palette
        button.state = QStyle.StateFlag.State_Enabled | QStyle.StateFlag.State_Raised
        style.drawControl(QStyle.ControlElement.CE_PushButton, button, painter, widget)

    def sizeHint(self, option, index):
        hint = super().sizeHint(option, index)
        if index.data(_ROW_BUTTON_ROLE):
            hint.setHeight(max(hint.height(), self._HEIGHT))
            hint.setWidth(max(hint.width(), self._WIDTH + 4))
        return hint

    def editorEvent(self, event, model, option, index) -> bool:
        if not index.data(_ROW_BUTTON_ROLE):
            return super().editorEvent(event, model, option, index)
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                    QEvent.Type.MouseButtonDblClick):
            inside = self._button_rect(option.rect).contains(event.position().toPoint())
            if inside and event.button() == Qt.MouseButton.LeftButton:
                # Come il QPushButton di prima: il click non seleziona né apre
                # la riga, esegue solo l'azione al rilascio.
                if kind == QEvent.Type.MouseButtonRelease:
                    self.clicked.emit(QModelIndex(index))
                return True
        return super().editorEvent(event, model, option, index)

    def helpEvent(self, event, view, option, index) -> bool:
        if (self._tooltip and index.data(_ROW_BUTTON_ROLE)
                and self._button_rect(option.rect).contains(event.pos())):
            QToolTip.showText(event.globalPos(), self._tooltip, view)
            return True
        return super().helpEvent(event, view, option, index)


def _install_result_delegates(tree: QTreeWidget, snippet_column: int,
                              button_column: int | None = None,
                              button_text: str = "", button_tooltip: str = "",
                              on_button=None) -> None:
    """Snippet evidenziato (ed eventuale pulsante) disegnati senza widget."""
    tree.setItemDelegateForColumn(snippet_column, _SnippetDelegate(tree))
    if button_column is not None:
        delegate = _RowButtonDelegate(button_text, button_tooltip, tree)
        delegate.clicked.connect(
            lambda index: on_button(tree.itemFromIndex(index)) if index.isValid() else None)
        tree.setItemDelegateForColumn(button_column, delegate)


class FindReplaceDialog(QWidget):
    """
    Pannello cerca/sostituisci. Singleton — una sola istanza per finestra.

    Il contenuto vive in un QDockWidget, quindi puo essere ancorato, spostato
    su un altro lato o sganciato come finestra flottante.
    """

    def __init__(self, main_window: MainWindow):
        super().__init__(main_window)
        self._mw = main_window
        self._fif_mw:      ManagedWorker | None = None
        self._fif_rif_mw:  ManagedWorker | None = None
        self._fif_rif_mw2: ManagedWorker | None = None
        self._fif_total_matches = 0
        self._occurrence_worker: _OccurrenceScanWorker | None = None
        self._old_occurrence_workers: list = []
        self._occurrence_gen = 0
        self._observed_editor = None
        self._find_anchor_line: int | None = None
        # Range della selezione in cui cercare ("Nella selezione") e ultimo
        # match selezionato: il range va conservato tra un "Trova" e l'altro,
        # perché dopo la ricerca la selezione diventa il match trovato.
        self._in_selection_range: tuple[int, int, int, int] | None = None
        self._in_selection_match: tuple[int, int, int, int] | None = None
        self._find_results_refresh_timer = QTimer(self)
        self._find_results_refresh_timer.setSingleShot(True)
        self._find_results_refresh_timer.setInterval(250)
        self._find_results_refresh_timer.timeout.connect(self._refresh_find_results)
        self.setWindowTitle(tr("action.find"))
        self.setMinimumSize(500, 240)

        self._build_ui()
        self._dock = QDockWidget(self.windowTitle(), main_window)
        self._dock.setObjectName("FindReplaceDock")
        self._dock.setWidget(self)
        self._dock.setMinimumWidth(500)
        self._dock.setMinimumHeight(240)
        self._dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self._dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetMovable |
            QDockWidget.DockWidgetFeature.DockWidgetClosable |
            QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )
        main_window.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self._dock)
        self._dock.hide()
        self._dock.visibilityChanged.connect(self._on_dock_visibility_changed)
        self._restore_state()
        self._mw._tab_manager.current_editor_changed.connect(self._on_editor_changed)
        self._on_editor_changed(self._current_editor())

    # ── Costruzione UI ────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_find_tab(),           tr("action.find"))
        self._tabs.addTab(self._build_replace_tab(),        tr("action.replace"))
        self._tabs.addTab(self._build_find_in_files_tab(),  tr("action.find_in_files"))
        self._tabs.addTab(self._build_all_docs_tab(),       tr("action.find_in_all_docs"))
        layout.addWidget(self._tabs)

        layout.addLayout(self._build_transparency_bar())

    def _build_transparency_bar(self) -> QHBoxLayout:
        """Barra in fondo al dialog per rendere la finestra Cerca trasparente.

        Come negli editor PRO (es. la mini-toolbar "always on top" di vari
        IDE): un check attiva la trasparenza e uno slider regola il livello,
        così il pannello non copre completamente il testo sottostante. Lo stato
        è persistito nei Settings.

        Comportamento "smart": quando il mouse entra nel dialog la finestra
        torna piena opacità (per non disturbare la digitazione), e quando esce
        riapplica il livello trasparente scelto — vedi enterEvent/leaveEvent.
        """
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 0, 4, 2)

        self._chk_transparent = QCheckBox(tr("label.transparent"))
        self._chk_transparent.setToolTip(tr("tooltip.find_transparent"))
        self._chk_transparent.toggled.connect(self._on_transparency_toggled)
        bar.addWidget(self._chk_transparent)

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self._opacity_slider.setMinimum(20)   # mai sotto il 20%: resta usabile
        self._opacity_slider.setMaximum(100)
        self._opacity_slider.setValue(70)
        self._opacity_slider.setFixedWidth(160)
        self._opacity_slider.setToolTip(tr("tooltip.find_opacity"))
        self._opacity_slider.valueChanged.connect(self._on_opacity_changed)
        bar.addWidget(self._opacity_slider)

        self._opacity_label = QLabel("70%")
        self._opacity_label.setMinimumWidth(40)
        bar.addWidget(self._opacity_label)

        bar.addStretch()
        return bar

    # ── Trasparenza finestra ───────────────────────────────────────────────────

    def _current_opacity(self) -> float:
        """Opacità (0.2–1.0) corrispondente al valore dello slider."""
        try:
            return max(20, min(100, self._opacity_slider.value())) / 100.0
        except Exception:
            return 1.0

    def _apply_transparency(self) -> None:
        """Applica l'opacità in base al check: piena opacità se disattivato,
        altrimenti il livello scelto dallo slider."""
        try:
            target = self._dock if self._dock.isWindow() else self
            if self._chk_transparent.isChecked():
                target.setWindowOpacity(self._current_opacity())
            else:
                target.setWindowOpacity(1.0)
        except Exception:
            pass

    def _on_transparency_toggled(self, checked: bool) -> None:
        try:
            self._opacity_slider.setEnabled(checked)
            self._opacity_label.setEnabled(checked)
        except Exception:
            pass
        self._apply_transparency()
        try:
            from config.settings import Settings
            Settings.instance().set("find/transparent_enabled", bool(checked))
        except Exception:
            pass

    def _on_opacity_changed(self, value: int) -> None:
        try:
            self._opacity_label.setText(f"{int(value)}%")
        except Exception:
            pass
        self._apply_transparency()
        try:
            from config.settings import Settings
            Settings.instance().set("find/opacity", int(value))
        except Exception:
            pass

    def enterEvent(self, event) -> None:
        """Mouse sopra il pannello → piena opacità, così digiti/leggi senza
        disturbo (comportamento "smart" da editor PRO)."""
        try:
            target = self._dock if self._dock.isWindow() else self
            target.setWindowOpacity(1.0)
        except Exception:
            pass
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        """Mouse fuori dal pannello → riapplica il livello trasparente scelto,
        così la finestra non copre il testo mentre lavori nell'editor."""
        self._apply_transparency()
        super().leaveEvent(event)

    def _build_find_tab(self) -> QWidget:
        """
        Layout con QSplitter verticale:
          top  → controlli fissi (cerca, opzioni, direzione, pulsanti, status)
          bottom → lista risultati ridimensionabile
        Il manuale regex appare/sparisce tra i controlli senza spostare nulla.
        """
        outer = QWidget()
        outer_lay = QVBoxLayout(outer)
        outer_lay.setContentsMargins(4, 4, 4, 4)
        outer_lay.setSpacing(4)

        # ── Pannello controlli (top) ───────────────────────────────────────
        top = QWidget()
        g = QGridLayout(top)
        g.setContentsMargins(0, 0, 0, 0)
        g.setVerticalSpacing(4)

        g.addWidget(QLabel(tr("label.find")), 0, 0)
        self._find_edit = QComboBox()
        self._find_edit.setEditable(True)
        self._find_edit.setMinimumWidth(300)
        self._find_edit.setToolTip(tr("tooltip.find_edit"))
        g.addWidget(self._find_edit, 0, 1)

        # Opzioni checkbox
        self._chk_case    = QCheckBox(tr("label.match_case"))
        self._chk_word    = QCheckBox(tr("label.whole_word"))
        self._chk_regex   = QCheckBox(tr("label.regex"))
        self._chk_wrap    = QCheckBox(tr("label.wrap_around"))
        self._chk_wrap.setChecked(True)
        self._chk_sel     = QCheckBox(tr("label.in_selection"))
        self._chk_smart   = QCheckBox(tr("label.smart_search"))
        self._chk_auto_refresh = QCheckBox(
            tr("label.auto_refresh_results", default="Auto-aggiorna risultati")
        )
        self._chk_case.setToolTip(tr("tooltip.find_case"))
        self._chk_word.setToolTip(tr("tooltip.find_word"))
        self._chk_regex.setToolTip(tr("tooltip.find_regex_help"))
        self._chk_wrap.setToolTip(tr("tooltip.find_wrap"))
        self._chk_sel.setToolTip(tr("tooltip.find_in_selection"))
        self._chk_smart.setToolTip(tr("tooltip.find_smart_search"))
        self._chk_auto_refresh.setToolTip(
            tr(
                "tooltip.find_auto_refresh",
                default="Aggiorna automaticamente l'elenco quando il documento cambia",
            )
        )
        opts = QGridLayout()
        opts.setContentsMargins(0, 0, 0, 0)
        for column, chk in enumerate(
                [self._chk_case, self._chk_word, self._chk_regex, self._chk_wrap]):
            opts.addWidget(chk, 0, column)
        for column, chk in enumerate(
                [self._chk_sel, self._chk_smart, self._chk_auto_refresh]):
            opts.addWidget(chk, 1, column)
        opts.setColumnStretch(3, 1)
        g.addLayout(opts, 1, 0, 2, 2)

        # Direzione
        self._radio_fwd = QRadioButton(tr("label.direction_forward"))
        self._radio_bwd = QRadioButton(tr("label.direction_backward"))
        self._radio_fwd.setChecked(True)
        self._radio_fwd.setToolTip(tr("tooltip.find_direction_fwd"))
        self._radio_bwd.setToolTip(tr("tooltip.find_direction_bwd"))
        dir_box = QGroupBox()
        dir_lay = QHBoxLayout(dir_box)
        dir_lay.addWidget(self._radio_fwd)
        dir_lay.addWidget(self._radio_bwd)
        g.addWidget(dir_box, 3, 0, 1, 2)

        # Pulsanti
        btn_layout = QHBoxLayout()
        self._btn_find_next = QPushButton(tr("button.find_next"))
        self._btn_find_prev = QPushButton(tr("button.find_prev"))
        self._btn_mark_all  = QPushButton(tr("button.mark_all"))
        self._btn_find_next.setToolTip(tr("tooltip.find_next"))
        self._btn_find_prev.setToolTip(tr("tooltip.find_prev"))
        self._btn_mark_all.setToolTip(tr("tooltip.find_mark_all"))
        for btn in [self._btn_find_next, self._btn_find_prev,
                    self._btn_mark_all]:
            btn_layout.addWidget(btn)
        btn_layout.addStretch()
        g.addLayout(btn_layout, 4, 0, 1, 2)

        # Manuale regex — appare SOLO quando "Espressione regolare" è attivo
        self._regex_help = QPlainTextEdit()
        self._regex_help.setReadOnly(True)
        _REGEX_MANUAL = r"""SINTASSI ESPRESSIONI REGOLARI (Python re)
──────────────────────────────────────────
  .         qualsiasi carattere (tranne newline)
  \d        cifra [0-9]
  \D        non-cifra
  \w        carattere parola [a-zA-Z0-9_]
  \W        non-carattere parola
  \s        spazio bianco (spazio, tab, newline)
  \S        non-spazio
  \b        confine di parola
  \B        non-confine di parola

QUANTIFICATORI
  *         0 o più volte  (greedy)
  +         1 o più volte  (greedy)
  ?         0 o 1 volta
  *?  +?    versione non-greedy
  {n}       esattamente n volte
  {n,m}     da n a m volte

ANCORE
  ^         inizio riga
  $         fine riga

CLASSI E GRUPPI
  [abc]     uno tra a, b, c
  [^abc]    nessuno tra a, b, c
  [a-z]     range da a a z
  (...)     gruppo catturante
  (?:...)   gruppo non catturante
  a|b       alternativa: a oppure b

RIFERIMENTI (nel campo Sostituisci)
  \1  \2    valore del gruppo 1, 2, ...

ESEMPI
  \d+           sequenza di cifre
  \bparola\b    parola intera
  (\w+)@(\w+)   cattura utente ed host email
  ^\s*$         riga vuota o solo spazi
  <[^>]+>       tag HTML generico
"""
        self._regex_help.setPlainText(_REGEX_MANUAL)
        self._apply_regex_help_theme()
        self._regex_help.setFixedHeight(180)
        self._regex_help.setVisible(False)

        # Riapplica il tema del pannello regex quando il tema cambia
        try:
            from config.themes import ThemeManager
            ThemeManager.instance().theme_changed.connect(
                lambda _=None: self._apply_regex_help_theme()
            )
        except Exception:
            pass
        g.addWidget(self._regex_help, 5, 0, 1, 2)
        self._chk_regex.toggled.connect(self._regex_help.setVisible)

        # Status
        self._lbl_status = QLabel("")
        g.addWidget(self._lbl_status, 6, 0, 1, 2)

        outer_lay.addWidget(top)

        # ── Lista occorrenze (bottom, ridimensionabile) ────────────────────
        self._find_occurrences = QTreeWidget()
        self._find_occurrences.setHeaderLabels([tr("label.col_line"), tr("label.col_text")])
        self._find_occurrences.setRootIsDecorated(False)
        self._find_occurrences.setAlternatingRowColors(True)
        self._find_occurrences.setStyleSheet(_results_stylesheet())
        self._find_occurrences.header().setStretchLastSection(True)
        # Colonna Riga: larghezza fissa, testo allineato a destra
        self._find_occurrences.header().setSectionResizeMode(
            0, self._find_occurrences.header().ResizeMode.Fixed
        )
        self._find_occurrences.setColumnWidth(0, 58)  # abbastanza per 5 cifre senza troncamento
        _install_result_delegates(self._find_occurrences, snippet_column=1)
        self._find_occurrences.itemDoubleClicked.connect(self._goto_occurrence)
        # Click singolo: naviga ed evidenzia subito (più reattivo/user-friendly).
        self._find_occurrences.itemClicked.connect(self._goto_occurrence)
        outer_lay.addWidget(self._find_occurrences, 1)  # stretch=1 → prende spazio residuo

        # ── Connessioni ───────────────────────────────────────────────────
        self._btn_find_next.clicked.connect(self._do_find_next)
        self._btn_find_prev.clicked.connect(self._do_find_prev)
        self._btn_mark_all.clicked.connect(self._do_mark_all)
        self._find_edit.lineEdit().returnPressed.connect(self._do_find_next)

        # Search-as-you-type con delay
        self._search_timer = QTimer()
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(400)
        self._search_timer.timeout.connect(self._do_incremental)
        self._find_edit.currentTextChanged.connect(
            lambda: self._search_timer.start()
        )
        for checkbox in (
                self._chk_case, self._chk_word, self._chk_regex,
                self._chk_wrap, self._chk_sel, self._chk_smart):
            checkbox.toggled.connect(lambda _checked: self._search_timer.start())
        self._chk_sel.toggled.connect(self._reset_in_selection_state)
        for checkbox in (
                self._chk_case, self._chk_word, self._chk_regex,
                self._chk_wrap, self._chk_smart):
            checkbox.toggled.connect(self._reset_in_selection_match)
        self._find_edit.currentTextChanged.connect(self._reset_in_selection_match)
        self._chk_auto_refresh.toggled.connect(self._on_auto_refresh_toggled)

        return outer

    def _build_replace_tab(self) -> QWidget:
        w = QWidget()
        g = QGridLayout(w)

        g.addWidget(QLabel(tr("label.find")),         0, 0)
        self._find_edit2 = QComboBox()
        self._find_edit2.setEditable(True)
        self._find_edit2.setToolTip(tr("tooltip.find_edit"))
        g.addWidget(self._find_edit2, 0, 1)

        g.addWidget(QLabel(tr("label.replace_with")), 1, 0)
        self._replace_edit = QComboBox()
        self._replace_edit.setEditable(True)
        self._replace_edit.setToolTip(tr("tooltip.replace_edit"))
        g.addWidget(self._replace_edit, 1, 1)

        # Stesse opzioni del tab Cerca
        self._chk_case2  = QCheckBox(tr("label.match_case"))
        self._chk_word2  = QCheckBox(tr("label.whole_word"))
        self._chk_regex2 = QCheckBox(tr("label.regex"))
        self._chk_regex2.setToolTip(tr("tooltip.find_regex_help"))
        self._chk_wrap2  = QCheckBox(tr("label.wrap_around"))
        self._chk_auto_refresh_replace = QCheckBox(
            tr("label.auto_refresh_results", default="Auto-aggiorna risultati")
        )
        self._chk_wrap2.setChecked(True)
        self._chk_case2.setToolTip(tr("tooltip.find_case"))
        self._chk_word2.setToolTip(tr("tooltip.find_word"))
        self._chk_wrap2.setToolTip(tr("tooltip.find_wrap"))
        self._chk_auto_refresh_replace.setToolTip(
            tr(
                "tooltip.find_auto_refresh",
                default="Aggiorna automaticamente l'elenco quando il documento cambia",
            )
        )
        opts2 = QHBoxLayout()
        for chk in [self._chk_case2, self._chk_word2,
                    self._chk_regex2, self._chk_wrap2,
                    self._chk_auto_refresh_replace]:
            opts2.addWidget(chk)
        opts2.addStretch()
        g.addLayout(opts2, 2, 0, 1, 2)

        btns = QHBoxLayout()
        self._btn_find_all2  = QPushButton(tr("button.find_all"))
        self._btn_find_all2.setToolTip(tr("tooltip.find_all"))
        self._btn_replace     = QPushButton(tr("button.replace"))
        self._btn_replace_all = QPushButton(tr("button.replace_all"))
        self._btn_find_next2  = QPushButton(tr("button.find_next"))
        self._btn_find_next2.setToolTip(tr("tooltip.find_next"))
        self._btn_replace.setToolTip(tr("tooltip.replace_one"))
        self._btn_replace_all.setToolTip(tr("tooltip.replace_all"))
        for b in [self._btn_find_all2, self._btn_find_next2,
                  self._btn_replace, self._btn_replace_all]:
            btns.addWidget(b)
        btns.addStretch()
        g.addLayout(btns, 3, 0, 1, 2)

        self._lbl_replace_status = QLabel("")
        g.addWidget(self._lbl_replace_status, 4, 0, 1, 2)

        # Lista risultati con colonna azione
        self._replace_occurrences = _ElasticTreeWidget(elastic_column=1)
        self._replace_occurrences.setHeaderLabels([
            tr("label.col_line"), tr("label.col_text"), ""])
        # 3 colonne: Riga (fissa) | Testo (elastica: occupa lo spazio residuo
        # ma resta ridimensionabile a mano) | pulsante azione (fissa).
        _install_result_delegates(
            self._replace_occurrences, snippet_column=1, button_column=2,
            button_text=tr("button.replace"),
            on_button=self._replace_single_occurrence)
        rep_hdr = self._replace_occurrences.header()
        rep_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        rep_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        rep_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        rep_hdr.setStretchLastSection(False)
        self._replace_occurrences.setColumnWidth(0, 58)
        self._replace_occurrences.setColumnWidth(2, 84)
        self._replace_occurrences.setRootIsDecorated(False)
        self._replace_occurrences.setAlternatingRowColors(True)
        self._replace_occurrences.itemDoubleClicked.connect(self._goto_replace_occurrence)
        g.addWidget(self._replace_occurrences, 5, 0, 1, 2)

        g.setRowStretch(5, 1)

        self._btn_find_all2.clicked.connect(self._do_find_all_replace)
        self._btn_replace.clicked.connect(self._do_replace)
        self._btn_replace_all.clicked.connect(self._do_replace_all)
        self._btn_find_next2.clicked.connect(self._do_find_next_replace)
        self._chk_auto_refresh_replace.toggled.connect(self._on_auto_refresh_toggled)

        # Ricerca mentre si digita anche nel tab Sostituisci: senza questo la
        # lista restava vuota finché non si premeva "Trova tutto", dando
        # l'impressione che il pannello non trovasse nulla.
        self._replace_search_timer = QTimer(self)
        self._replace_search_timer.setSingleShot(True)
        self._replace_search_timer.setInterval(350)
        self._replace_search_timer.timeout.connect(self._refresh_replace_occurrences)
        self._find_edit2.editTextChanged.connect(
            lambda _text: self._replace_search_timer.start())
        self._find_edit2.lineEdit().returnPressed.connect(
            self._do_find_next_replace)
        for checkbox in (self._chk_case2, self._chk_word2,
                         self._chk_regex2, self._chk_wrap2):
            checkbox.toggled.connect(
                lambda _checked: self._replace_search_timer.start())

        return w

    def _build_find_in_files_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 6, 6, 6)

        top = QGridLayout()
        top.addWidget(QLabel(tr("label.find")), 0, 0)
        self._fif_find = QLineEdit()
        self._fif_find.returnPressed.connect(self._do_find_in_files)
        self._fif_find.setToolTip(tr("tooltip.fif_find"))
        top.addWidget(self._fif_find, 0, 1)

        top.addWidget(QLabel(tr("label.replace_with")), 1, 0)
        self._fif_replace = QLineEdit()
        self._fif_replace.setToolTip(tr("tooltip.fif_replace"))
        top.addWidget(self._fif_replace, 1, 1)

        top.addWidget(QLabel(tr("label.directory")), 2, 0)
        dir_layout = QHBoxLayout()
        self._fif_dir  = QLineEdit(str(Path.home()))
        self._fif_dir.setToolTip(tr("tooltip.fif_dir"))
        btn_browse = QPushButton(tr("button.browse"))
        btn_browse.setToolTip(tr("tooltip.fif_browse"))
        btn_browse.clicked.connect(self._browse_dir)
        dir_layout.addWidget(self._fif_dir)
        dir_layout.addWidget(btn_browse)
        top.addLayout(dir_layout, 2, 1)

        top.addWidget(QLabel(tr("label.file_filter")), 3, 0)
        self._fif_filter = QLineEdit("*.py;*.txt;*.md;*.tex")
        self._fif_filter.setToolTip(tr("tooltip.fif_filter"))
        top.addWidget(self._fif_filter, 3, 1)

        self._fif_case   = QCheckBox(tr("label.match_case"))
        self._fif_regex  = QCheckBox(tr("label.regex"))
        self._fif_sub    = QCheckBox(tr("label.subdirectories"))
        self._fif_sub.setChecked(True)
        self._fif_case.setToolTip(tr("tooltip.fif_case"))
        self._fif_regex.setToolTip(tr("tooltip.fif_regex"))
        self._fif_sub.setToolTip(tr("tooltip.fif_sub"))
        opts = QHBoxLayout()
        for w2 in [self._fif_case, self._fif_regex, self._fif_sub]:
            opts.addWidget(w2)
        opts.addStretch()
        top.addLayout(opts, 4, 0, 1, 2)

        btn_row = QHBoxLayout()
        btn_find = QPushButton("🔍 " + tr("action.find"))
        btn_find.setToolTip(tr("tooltip.fif_search"))
        btn_find.clicked.connect(self._do_find_in_files)
        btn_replace_all = QPushButton("↔ " + tr("action.replace_in_files"))
        btn_replace_all.setToolTip(tr("tooltip.fif_replace_all"))
        btn_replace_all.clicked.connect(self._do_replace_in_files)
        self._fif_status = QLabel("")
        self._fif_status.setStyleSheet("color: #888; font-size: 11px;")
        btn_row.addWidget(btn_find)
        btn_row.addWidget(btn_replace_all)
        btn_row.addWidget(self._fif_status)
        btn_row.addStretch()
        top.addLayout(btn_row, 5, 0, 1, 2)

        layout.addLayout(top)

        # Risultati integrati nel dialog — 3 colonne: File/Riga | Testo | ↔
        self._fif_results = _ElasticTreeWidget(elastic_column=1)
        self._fif_results.setHeaderLabels([tr("label.col_file_line"), tr("label.col_text"), ""])
        self._fif_results.setRootIsDecorated(True)
        self._fif_results.setAlternatingRowColors(True)
        self._fif_results.setMinimumHeight(200)
        self._fif_results.setStyleSheet(_results_stylesheet())
        _install_result_delegates(
            self._fif_results, snippet_column=1, button_column=2,
            button_text=tr("button.replace"),
            button_tooltip=tr("tooltip.fif_replace_match"),
            on_button=self._replace_fif_single)
        self._fif_results.itemDoubleClicked.connect(self._open_fif_result)
        hdr = self._fif_results.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        hdr.setStretchLastSection(False)
        self._fif_results.setColumnWidth(2, 84)
        layout.addWidget(self._fif_results, 1)

        return w

    def _build_all_docs_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 6, 6, 6)

        grid = QGridLayout()
        grid.addWidget(QLabel(tr("label.find")),         0, 0)
        self._all_find = QLineEdit()
        self._all_find.returnPressed.connect(self._do_find_all_docs)
        self._all_find.setToolTip(tr("tooltip.all_find"))
        grid.addWidget(self._all_find, 0, 1)

        grid.addWidget(QLabel(tr("label.replace_with")), 1, 0)
        self._all_replace = QLineEdit()
        self._all_replace.setToolTip(tr("tooltip.all_replace"))
        grid.addWidget(self._all_replace, 1, 1)

        self._all_case  = QCheckBox(tr("label.match_case"))
        self._all_regex = QCheckBox(tr("label.regex"))
        self._all_case.setToolTip(tr("tooltip.all_case"))
        self._all_regex.setToolTip(tr("tooltip.all_regex"))
        opts = QHBoxLayout()
        opts.addWidget(self._all_case)
        opts.addWidget(self._all_regex)
        opts.addStretch()
        grid.addLayout(opts, 2, 0, 1, 2)

        btns = QHBoxLayout()
        btn_fa = QPushButton("🔍 " + tr("action.find"))
        btn_ra = QPushButton("↔ " + tr("action.replace_in_all_docs"))
        btn_fa.setToolTip(tr("tooltip.all_search"))
        btn_ra.setToolTip(tr("tooltip.all_replace_btn"))
        btn_fa.clicked.connect(self._do_find_all_docs)
        btn_ra.clicked.connect(self._do_replace_all_docs)
        self._all_status = QLabel("")
        self._all_status.setStyleSheet("color: #888; font-size: 11px;")
        btns.addWidget(btn_fa)
        btns.addWidget(btn_ra)
        btns.addWidget(self._all_status)
        btns.addStretch()
        grid.addLayout(btns, 3, 0, 1, 2)
        layout.addLayout(grid)

        # Risultati integrati
        self._all_results = QTreeWidget()
        self._all_results.setHeaderLabels([tr("label.col_doc_line"), tr("label.col_text")])
        self._all_results.setRootIsDecorated(True)
        self._all_results.setAlternatingRowColors(True)
        self._all_results.setMinimumHeight(200)
        self._all_results.setStyleSheet(_results_stylesheet())
        self._all_results.itemDoubleClicked.connect(self._open_all_result)
        layout.addWidget(self._all_results)

        return w

    # ── Logica ricerca ────────────────────────────────────────────────────────

    def _apply_regex_help_theme(self) -> None:
        """Applica i colori del tema al pannello regex help."""
        palette = self.palette()
        bg = palette.color(palette.ColorRole.Base).name()
        fg = palette.color(palette.ColorRole.Text).name()
        is_dark = palette.color(palette.ColorRole.Window).lightness() < 128
        border = "#3a4a3a" if is_dark else "#c0c8c0"
        bg = bg if bg != "#000000" else ("#1a1f1a" if is_dark else "#f0f5f0")
        fg = fg if fg not in ("#000000", "#ffffff") else ("#b5cea8" if is_dark else "#334433")
        self._regex_help.setStyleSheet(
            "QPlainTextEdit {"
            f"  background:{bg}; color:{fg};"
            "  font-family: monospace; font-size: 11px;"
            f"  border: 1px solid {border}; border-radius: 3px;"
            "  padding: 4px;"
            "}"
        )

    def _get_flags(self) -> dict:
        return {
            "case_sensitive": self._chk_case.isChecked(),
            "whole_word":     self._chk_word.isChecked(),
            "regex":          self._chk_regex.isChecked(),
            "wrap":           self._chk_wrap.isChecked(),
            "in_selection":   self._chk_sel.isChecked(),
            "smart_search":   self._chk_smart.isChecked(),
        }

    def _build_pattern(self, pattern_text: str,
                        flags: dict) -> re.Pattern | None:
        """Compila un pattern regex unificato: regex/escape + whole_word + flag.
        Restituisce None se il pattern non è valido; in tal caso il messaggio
        d'errore è disponibile in self._last_pattern_error."""
        self._last_pattern_error = None
        if not pattern_text:
            return None
        try:
            re_flags = 0 if flags.get("case_sensitive") else re.IGNORECASE
            pat = pattern_text if flags.get("regex") else literal_search_source(pattern_text)
            if flags.get("whole_word"):
                pat = rf"\b(?:{pat})\b"
            from core.safe_regex import pattern_error
            unsafe = pattern_error(pat)
            if unsafe:
                self._last_pattern_error = unsafe
                return None
            return re.compile(pat, re_flags)
        except re.error as e:
            self._last_pattern_error = str(e)
            return None

    def _smart_patterns(self, pattern_text: str,
                        flags: dict) -> list[re.Pattern] | None:
        """Build the terms used by the same-line AND search."""
        self._last_pattern_error = None
        terms = pattern_text.split()
        if len(terms) < 2:
            return None
        re_flags = 0 if flags.get("case_sensitive") else re.IGNORECASE
        patterns = []
        try:
            from core.safe_regex import pattern_error
            for term in terms:
                part = term if flags.get("regex") else literal_search_source(term)
                if flags.get("whole_word"):
                    part = rf"\b(?:{part})\b"
                unsafe = pattern_error(part)
                if unsafe:
                    self._last_pattern_error = unsafe
                    return []
                patterns.append(re.compile(part, re_flags))
        except re.error as exc:
            self._last_pattern_error = str(exc)
            return []
        return patterns

    @staticmethod
    def _smart_line_matches(line_text: str,
                            patterns: list[re.Pattern]) -> list[re.Match]:
        """Return every term match when all terms occur on ``line_text``."""
        matches = []
        for pattern in patterns:
            term_matches = list(pattern.finditer(line_text))
            if not term_matches:
                return []
            matches.extend(term_matches)
        return sorted(matches, key=lambda match: (match.start(), match.end()))

    def _highlight_smart_match(self, editor, line: int,
                               matches: list[re.Match]) -> None:
        """Highlight all terms on a matching line and select its first term."""
        line_text = editor.text(line).rstrip("\n").rstrip("\r")
        editor.clear_indicator(INDICATOR_FIND_LINE)
        editor.clear_indicator(INDICATOR_FIND)
        line_end = len(line_text)
        if line_end:
            editor.fillIndicatorRange(line, 0, line, line_end, INDICATOR_FIND_LINE)
        for match in matches:
            if match.end() > match.start():
                editor.fillIndicatorRange(
                    line, match.start(), line, match.end(), INDICATOR_FIND)
        first = matches[0]
        # setSelection usa colonne in caratteri; gli indicatori sopra in byte.
        editor.setSelection(line, first.start(), line, first.end())
        editor.ensureLineVisible(line)

    def _do_smart_find(self, editor, pattern_text: str, flags: dict,
                       forward: bool, status_label: QLabel) -> bool:
        """Find the next/previous line containing every smart-search term."""
        patterns = self._smart_patterns(pattern_text, flags)
        if not patterns:
            status_label.setText(
                tr("msg.regex_error", error=self._last_pattern_error)
                if self._last_pattern_error else tr("msg.no_results", query=pattern_text)
            )
            return False
        try:
            if editor.length() > _MAX_SMART_FIND_BYTES:
                status_label.setText(tr(
                    "msg.smart_search_too_large",
                    default="Documento troppo grande per la ricerca smart.",
                ))
                return False
        except Exception:
            pass

        lines = editor.text().split("\n")
        matching = {
            line: self._smart_line_matches(line_text, patterns)
            for line, line_text in enumerate(lines)
        }
        matching = {line: matches for line, matches in matching.items() if matches}
        if not matching:
            status_label.setText(tr("msg.no_results", query=pattern_text))
            return False

        current_line, current_col = editor.getCursorPosition()
        current_line = max(0, min(current_line, len(lines) - 1))
        cursor_char = len(
            lines[current_line].encode("utf-8")[:current_col].decode("utf-8", "ignore")
        )
        candidate = None
        if forward:
            for line in range(current_line, len(lines)):
                matches = matching.get(line)
                if matches and (line != current_line
                                or all(m.start() >= cursor_char for m in matches)):
                    candidate = (line, matches)
                    break
            if candidate is None and flags.get("wrap"):
                for line in range(0, current_line + 1):
                    matches = matching.get(line)
                    if matches and (line != current_line
                                    or any(m.start() < cursor_char for m in matches)):
                        candidate = (line, matches)
                        break
        else:
            for line in range(current_line, -1, -1):
                matches = matching.get(line)
                if matches and (line != current_line
                                or all(m.end() <= cursor_char for m in matches)):
                    candidate = (line, matches)
                    break
            if candidate is None and flags.get("wrap"):
                for line in range(len(lines) - 1, current_line - 1, -1):
                    matches = matching.get(line)
                    if matches and (line != current_line
                                    or any(m.end() > cursor_char for m in matches)):
                        candidate = (line, matches)
                        break

        if candidate is None:
            status_label.setText(tr("msg.no_results", query=pattern_text))
            return False
        line, matches = candidate
        self._highlight_smart_match(editor, line, matches)
        status_label.setText("")
        return True

    def _current_editor(self) -> EditorWidget | None:
        return self._mw._tab_manager.current_editor()

    def _do_find_next(self) -> None:
        self._do_find(self._find_edit, forward=True)

    def _do_find_prev(self) -> None:
        self._do_find(self._find_edit, forward=False)

    def _do_find(self, edit_widget, forward: bool = True,
                 highlight_all: bool = True, flags: dict | None = None,
                 status_label: QLabel | None = None) -> bool:
        editor = self._current_editor()
        if not editor:
            return False
        text = edit_widget.currentText() if hasattr(edit_widget, "currentText") else edit_widget.text()
        if not text:
            return False

        # Una ricerca fatta dal pannello Trova diventa la ricerca "corrente":
        # F3/Shift+F3 devono continuare questa, non l'ultima della barra rapida.
        quick = getattr(self._mw, "_quick_search", None)
        if quick is not None:
            quick.clear_last_query()

        flags = flags or self._get_flags()
        status_label = status_label or self._lbl_status

        if highlight_all:
            editor.clear_indicator(INDICATOR_MARK1)
            self._highlight_all(editor, text, flags, INDICATOR_MARK1)

        # "Nella selezione" ha la precedenza anche sulla ricerca smart: il
        # range va conservato tra un Find e l'altro, perché dopo la ricerca la
        # selezione diventa il match trovato.
        if flags.get("in_selection"):
            result = self._find_in_selection(
                editor, text, flags, forward, status_label)
            if result is not None:
                return result

        if flags.get("smart_search") and len(text.split()) >= 2:
            return self._do_smart_find(editor, text, flags, forward, status_label)

        # La modalità regex usa Python anche per Find Next, così si comporta
        # come Sostituisci/Conteggio e non come il motore regex legacy di
        # Scintilla (sintassi e risultati erano diversi).
        if flags["regex"]:
            return self._find_python(
                editor, text, flags, forward, status_label)

        # Query con caratteri non ASCII (accenti, virgolette tipografiche) o
        # con a capo: il motore Python gestisce correttamente case folding
        # Unicode e ricerche multi-riga, cosa che il motore di Scintilla non fa.
        if not text.isascii() or "\n" in text or "\r" in text:
            return self._find_python(
                editor, text, flags, forward, status_label)

        # Query ASCII su una riga: motore C++11 nativo (più veloce).
        search_text = text
        use_re = flags["regex"]
        cxx11 = False
        if not use_re and _HAS_CXX11_REGEX and "\n" not in text and "\r" not in text:
            search_text = literal_search_source(text)
            use_re = True
            cxx11 = True
            # In modalità regex QScintilla riparte dall'inizio della selezione
            # corrente: per "Trova successivo" bisogna spostarsi oltre il match
            # selezionato, come fa il motore letterale nativo.
            if editor.hasSelectedText():
                sel_line, sel_col, end_line, end_col = editor.getSelection()
                if forward:
                    editor.setCursorPosition(end_line, end_col)
                else:
                    editor.setCursorPosition(sel_line, sel_col)
        try:
            found = editor.findFirst(
                search_text,
                use_re,
                flags["case_sensitive"],
                flags["whole_word"],
                flags["wrap"],
                forward,
                cxx11=cxx11,
            )
        except (TypeError, ValueError):
            # QScintilla senza supporto regex C++11: fallback letterale.
            found = editor.findFirst(
                text,
                False,
                flags["case_sensitive"],
                flags["whole_word"],
                flags["wrap"],
                forward,
            )
        if found:
            status_label.setText("")
            # findFirst seleziona il match, ma QScintilla disegna la selezione
            # attenuata quando l'editor non ha il focus (dopo Ctrl+F il focus
            # resta sul dialog) e non centra la riga. Rinforziamo con
            # highlight_find_match: indicatore marcato sulla parola + riga
            # centrata, sempre visibili.
            self._emphasize_find_selection(editor)
        else:
            status_label.setText(tr("msg.no_results", query=text))
        return found

    def _reset_in_selection_state(self, *_args) -> None:
        self._in_selection_range = None
        self._in_selection_match = None

    def _reset_in_selection_match(self, *_args) -> None:
        """Nuova query/opzioni: si riparte dall'inizio del range selezionato."""
        self._in_selection_match = None

    @staticmethod
    def _line_starts(text: str) -> list[int]:
        """Offset assoluti (in caratteri) dell'inizio di ogni riga."""
        starts = [0]
        position = 0
        for line in text.split("\n"):
            position += len(line) + 1
            starts.append(position)
        return starts

    @staticmethod
    def _abs_from_line_col(starts: list[int], line: int, col: int) -> int:
        if line < 0:
            return 0
        if line >= len(starts):
            return starts[-1]
        return starts[line] + max(0, col)

    @staticmethod
    def _select_absolute_range(editor, start: int, end: int) -> None:
        to_line_col = getattr(editor, "_char_offset_to_line_col", None)
        if callable(to_line_col):
            line_s, col_s = to_line_col(start)
            line_e, col_e = to_line_col(end)
        else:
            text = editor.text()
            before = text[:start]
            line_s = before.count("\n")
            col_s = start - (before.rfind("\n") + 1)
            before_end = text[:end]
            line_e = before_end.count("\n")
            col_e = end - (before_end.rfind("\n") + 1)
        editor.setSelection(line_s, col_s, line_e, col_e)
        editor.ensureLineVisible(line_s)

    def _find_python(self, editor, text: str, flags: dict, forward: bool,
                     status_label: QLabel,
                     selection_range: tuple[int, int, int, int] | None = None,
                     first_in_range: bool = False) -> bool:
        """Ricerca con il motore Python (regex e "nella selezione").

        Usa gli stessi pattern di Sostituisci/Conteggio, quindi il comportamento
        è coerente in tutto il dialog. Gli offset interni sono in caratteri;
        setSelection/highlight_find_match usano anch'essi caratteri.
        """
        pattern = self._build_pattern(text, flags)
        if pattern is None:
            if self._last_pattern_error:
                status_label.setText(tr("msg.regex_invalid", error=self._last_pattern_error))
            else:
                status_label.setText(tr("msg.no_results", query=text))
            return False

        document = editor.text()
        starts = self._line_starts(document)
        if selection_range is None:
            range_start, range_end = 0, len(document)
        else:
            start_line, start_col, end_line, end_col = selection_range
            a = self._abs_from_line_col(starts, start_line, start_col)
            b = self._abs_from_line_col(starts, end_line, end_col)
            range_start, range_end = (a, b) if a <= b else (b, a)

        if first_in_range and selection_range is not None:
            # Prima ricerca in un range appena selezionato: si parte dal bordo
            # iniziale, non dalla fine della selezione che definisce il range.
            cursor_start = cursor_end = range_start if forward else range_end
        elif editor.hasSelectedText():
            sel_line, sel_col, sel_end_line, sel_end_col = editor.getSelection()
            a = self._abs_from_line_col(starts, sel_line, sel_col)
            b = self._abs_from_line_col(starts, sel_end_line, sel_end_col)
            cursor_start, cursor_end = min(a, b), max(a, b)
        else:
            line, col = editor.getCursorPosition()
            cursor_start = cursor_end = self._abs_from_line_col(starts, line, col)

        # Un solo passaggio, senza materializzare tutti i match: su documenti
        # enormi una regex come "." potrebbe produrne milioni.
        match = None
        first_any = None
        last_any = None
        last_before = None
        try:
            for candidate in pattern.finditer(document, range_start, range_end):
                if (candidate.start() < range_start
                        or candidate.end() > range_end):
                    continue
                if first_any is None:
                    first_any = candidate
                last_any = candidate
                if forward:
                    if candidate.start() >= cursor_end:
                        match = candidate
                        break
                elif candidate.end() <= cursor_start:
                    last_before = candidate
        except re.error as exc:
            status_label.setText(tr("msg.regex_invalid", error=str(exc)))
            return False

        if first_any is None:
            status_label.setText(tr("msg.no_results", query=text))
            return False
        if not forward:
            match = last_before
        if match is None:
            if not flags.get("wrap"):
                status_label.setText(tr("msg.no_results", query=text))
                return False
            match = first_any if forward else last_any
        if match is None:
            # Backward senza match precedenti e senza wrap.
            status_label.setText(tr("msg.no_results", query=text))
            return False

        self._select_absolute_range(editor, match.start(), match.end())
        self._emphasize_find_selection(editor)
        status_label.setText("")
        return True

    def _find_in_selection(self, editor, text: str, flags: dict, forward: bool,
                           status_label: QLabel) -> bool | None:
        """Trova nel range selezionato; None = nessuna selezione, si prosegue
        con la ricerca normale sull'intero documento."""
        if not editor.hasSelectedText():
            self._reset_in_selection_state()
            return None

        current = editor.getSelection()  # colonne in caratteri
        if (self._in_selection_range is None
                or (current != self._in_selection_match
                    and current != self._in_selection_range)):
            self._in_selection_range = current
            self._in_selection_match = None
        elif current == self._in_selection_range:
            # L'utente ha riselezionato esattamente il range di ricerca.
            self._in_selection_match = None

        first = self._in_selection_match is None
        found = self._find_python(
            editor, text, flags, forward, status_label,
            selection_range=self._in_selection_range,
            first_in_range=first,
        )
        if found:
            self._in_selection_match = editor.getSelection()
        return found

    def _emphasize_find_selection(self, editor) -> None:
        """Dopo un match nativo (findFirst), evidenzia la parola con
        l'indicatore marcato e centra la riga, anche se il focus è sul dialog.
        """
        if not hasattr(editor, "highlight_find_match"):
            return
        try:
            sel = editor.getSelection()  # (lineFrom, idxFrom, lineTo, idxTo)
            line_from, col_from, line_to, col_to = sel
            if line_from < 0:
                return
            if line_to == line_from and col_to > col_from:
                editor.highlight_find_match(line_from, col_from, col_to)
            else:
                # Match multiriga (es. regex): centra/evidenzia la prima riga.
                editor.highlight_find_match(line_from, col_from, col_from)
        except Exception:
            pass

    def _clear_find_highlights(self, editor) -> None:
        """Rimuove TUTTE le evidenziazioni della ricerca (match corrente, riga e
        occorrenze "tutte"). Chiamato prima di ogni nuova ricerca e alla chiusura
        del dialog, così non restano marcature "fantasma" di ricerche precedenti
        — comportamento dei comuni editor PRO (VS Code, Sublime, Notepad++)."""
        if not editor:
            return
        for ind in (INDICATOR_FIND, INDICATOR_FIND_LINE, INDICATOR_MARK1):
            try:
                editor.clear_indicator(ind)
            except Exception:
                pass

    def _suspend_smart_highlight(self) -> None:
        """Sospende temporaneamente l'"Evidenziazione automatica parola" (smart
        highlight della parola sotto il cursore) mentre il pannello Cerca è
        aperto. È il comportamento di VS Code / Sublime: durante una ricerca
        l'unica evidenziazione che deve restare è quella dei risultati cercati,
        senza il "rumore" della parola sotto il cursore — che usa colori simili
        e confonde l'utente.

        NB: non tocca le impostazioni persistenti (Settings); è una sospensione
        volatile, ripristinata alla chiusura del dialog.
        """
        # 1) Smart highlight INTERNO dell'editor (INDICATOR_SMART_HL): sospendi
        #    su tutti gli editor aperti e ripulisci i residui.
        try:
            editors = self._mw._tab_manager.all_editors()
        except Exception:
            editors = []
        for ed in editors:
            try:
                if getattr(ed, "_smart_highlight_enabled", False):
                    ed.set_smart_highlight_enabled(False)
            except Exception:
                pass

        # 2) Smart highlight ESTERNO (SmartHighlighter, ui/smart_highlight.py):
        #    disabilita e pulisci. Manteniamo lo stato precedente per ripristino.
        hl = getattr(self._mw, "_smart_highlighter", None)
        self._sh_was_enabled = bool(getattr(hl, "_enabled", False)) if hl else False
        if hl is not None:
            try:
                # set_enabled propaga anche agli editor (e salverebbe nei Settings):
                # evitiamo di persistere, agiamo direttamente sullo stato volatile.
                hl._enabled = False
                hl.clear()
                if hasattr(hl, "_timer"):
                    hl._timer.stop()
                hl._last_word = ""
            except Exception:
                pass

    def _resume_smart_highlight(self) -> None:
        """Ripristina l'"Evidenziazione automatica parola" allo stato che aveva
        prima dell'apertura del dialog Cerca (rispettando le impostazioni)."""
        from config.settings import Settings
        # Stato persistente "vero" dello smart highlight (impostazioni utente).
        try:
            enabled = bool(Settings.instance().get(
                "editor/smart_highlight_enabled", True))
        except Exception:
            enabled = True

        # 1) Editor interni: ripristina secondo le impostazioni.
        try:
            editors = self._mw._tab_manager.all_editors()
        except Exception:
            editors = []
        for ed in editors:
            try:
                ed.set_smart_highlight_enabled(enabled)
            except Exception:
                pass

        # 2) SmartHighlighter esterno: ripristina lo stato che aveva prima.
        hl = getattr(self._mw, "_smart_highlighter", None)
        if hl is not None:
            try:
                hl._enabled = bool(getattr(self, "_sh_was_enabled", enabled))
            except Exception:
                pass

    def showEvent(self, event) -> None:
        """All'apertura del dialog Cerca sospendi lo smart highlight, così
        durante la ricerca restano visibili solo i risultati (riga corrente +
        match corrente + tutte le occorrenze), come negli editor PRO."""
        super().showEvent(event)
        try:
            self._suspend_smart_highlight()
        except Exception:
            pass

    def _clear_search_state(self) -> None:
        """Rimuove lo stato temporaneo quando il dock viene chiuso."""
        try:
            self._clear_find_highlights(self._current_editor())
        except Exception:
            pass
        try:
            self._resume_smart_highlight()
        except Exception:
            pass
        self._cancel_find_in_files()
        self._cancel_occurrence_worker()
        self._find_results_refresh_timer.stop()
        # Senza questo, nascondere il dock entro 400 ms da una digitazione
        # eseguiva comunque un full-text scan + highlight su un pannello invisibile.
        search_timer = self.__dict__.get("_search_timer")
        if search_timer is not None:
            search_timer.stop()
        replace_timer = self.__dict__.get("_replace_search_timer")
        if replace_timer is not None:
            replace_timer.stop()
        self._find_anchor_line = None
        if self._fif_rif_mw is not None:
            self._fif_rif_mw.worker.cancel()
            self._fif_rif_mw.stop()
            self._fif_rif_mw = None
        if self._fif_rif_mw2 is not None:
            self._fif_rif_mw2.worker.cancel()
            self._fif_rif_mw2.stop()
            self._fif_rif_mw2 = None

    def _on_dock_visibility_changed(self, visible: bool) -> None:
        if not visible:
            self._clear_search_state()

    def closeEvent(self, event) -> None:
        """Compatibilità per una eventuale chiusura diretta del widget."""
        self._clear_search_state()
        super().closeEvent(event)

    def _do_incremental(self) -> None:
        """Cerca mentre si digita e aggiorna la lista occorrenze."""
        if not self.isVisible():
            return
        editor = self._current_editor()
        if not editor:
            return
        text = self._find_edit.currentText()
        if len(text) < 1:
            self._clear_find_highlights(editor)
            self._find_occurrences.clear()
            self._lbl_status.setText("")
            self._find_anchor_line = None
            return
        flags = self._get_flags()
        forward = self._radio_fwd.isChecked()
        if self._find_anchor_line is None:
            self._find_anchor_line, _ = editor.getCursorPosition()
        cursor_line = self._find_anchor_line
        editor.clear_indicator(INDICATOR_FIND_LINE)
        self._do_find(self._find_edit, forward=forward, highlight_all=True)
        if len(text) >= 2:
            self._populate_occurrences(editor, text, flags, cursor_line=cursor_line)

    def _on_auto_refresh_toggled(self, checked: bool) -> None:
        from config.settings import Settings
        Settings.instance().set("search/auto_refresh_results", bool(checked))
        for checkbox in (self._chk_auto_refresh, self._chk_auto_refresh_replace):
            checkbox.blockSignals(True)
            checkbox.setChecked(checked)
            checkbox.blockSignals(False)
        if checked:
            self._schedule_find_results_refresh()

    def _on_editor_changed(self, editor) -> None:
        if self._observed_editor is not editor:
            self._reset_in_selection_state()
            if self._observed_editor is not None:
                try:
                    self._observed_editor.textChanged.disconnect(self._on_editor_text_changed)
                except (RuntimeError, TypeError):
                    pass
            self._observed_editor = editor
            if editor is not None:
                editor.textChanged.connect(self._on_editor_text_changed)
        if self.isVisible():
            self._schedule_find_results_refresh()

    def _on_editor_text_changed(self) -> None:
        if self.isVisible():
            self._schedule_find_results_refresh()

    def _schedule_find_results_refresh(self) -> None:
        tab_index = self._tabs.currentIndex()
        checkbox = (self._chk_auto_refresh if tab_index == 0
                    else self._chk_auto_refresh_replace if tab_index == 1 else None)
        query = (self._find_edit.currentText() if tab_index == 0
                 else self._find_edit2.currentText() if tab_index == 1 else "")
        if checkbox is None or not checkbox.isChecked() or not query:
            return
        self._find_results_refresh_timer.start()

    def _refresh_find_results(self) -> None:
        tab_index = self._tabs.currentIndex()
        checkbox = (self._chk_auto_refresh if tab_index == 0
                    else self._chk_auto_refresh_replace if tab_index == 1 else None)
        if not self.isVisible() or checkbox is None or not checkbox.isChecked():
            return
        editor = self._current_editor()
        text = (self._find_edit.currentText() if tab_index == 0
                else self._find_edit2.currentText())
        if editor is None or not text:
            return
        if self._find_anchor_line is None:
            self._find_anchor_line, _ = editor.getCursorPosition()
        cursor_line = self._find_anchor_line
        if tab_index == 0:
            flags = self._get_flags()
            anchor_line = cursor_line
            cursor_line, cursor_col = editor.getCursorPosition()
            selection = editor.getSelection() if editor.hasSelectedText() else None
            try:
                self._do_find(self._find_edit, forward=self._radio_fwd.isChecked(),
                              flags=flags)
                if len(text) >= 2:
                    self._populate_occurrences(
                        editor, text, flags, publish_panel=False,
                        cursor_line=anchor_line,
                    )
                else:
                    self._find_occurrences.clear()
            finally:
                # Auto-refresh may update highlights, but must not hijack the
                # cursor while the user is editing the document.
                if selection is None:
                    clear_selection = getattr(editor, "clearSelection", None)
                    if callable(clear_selection):
                        clear_selection()
                    editor.setCursorPosition(cursor_line, cursor_col)
                else:
                    editor.setSelection(*selection)
        else:
            self._populate_replace_occurrences(
                editor, text, self._get_flags_replace())

    def _do_mark_all(self) -> None:
        editor = self._current_editor()
        if not editor:
            return
        text = self._find_edit.currentText()
        if not text:
            return
        flags = self._get_flags()
        editor.clear_indicator(INDICATOR_MARK1)
        count = self._highlight_all(editor, text, flags, INDICATOR_MARK1)
        self._lbl_status.setText(tr("msg.marked_n", count=count))
        # Aggiorna anche la lista occorrenze
        self._populate_occurrences(editor, text, flags)

    _CONTEXT_WORDS = 3
    _CONTEXT_MAX_LEN = 120
    _HL_STYLE = "background-color:#ffd54f; color:#1a1a1a;"

    def _context_snippet(self, line_text: str, match_start: int, match_end: int) -> tuple[str, int, int]:
        """Ritaglia il testo da mostrare nella colonna "Testo" delle liste
        occorrenze, insieme alla posizione locale del match (start, end)
        dentro il testo ritagliato — usata per evidenziarlo a colori.

        Righe corte vengono mostrate per intero. Su righe molto lunghe (es.
        JSON/CSV su una riga sola) un troncamento fisso ai primi 120
        caratteri poteva escludere del tutto il match se questo cadeva più
        avanti nella riga: qui invece si ritaglia una finestra di
        _CONTEXT_WORDS parole prima e dopo il match, così il testo da
        cercare/sostituire resta sempre visibile.
        """
        stripped = line_text.strip()
        if len(stripped) <= self._CONTEXT_MAX_LEN:
            lstrip_n = len(line_text) - len(line_text.lstrip())
            return stripped, match_start - lstrip_n, match_end - lstrip_n

        words = list(re.finditer(r"\S+", line_text))
        if not words:
            return stripped[:self._CONTEXT_MAX_LEN], 0, 0

        first_idx = next((i for i, w in enumerate(words) if w.end() > match_start), 0)
        last_idx = next((i for i, w in enumerate(words) if w.start() >= match_end), len(words))
        last_idx = max(last_idx, first_idx + 1)

        start_idx = max(0, first_idx - self._CONTEXT_WORDS)
        end_idx = min(len(words), last_idx + self._CONTEXT_WORDS)

        window_start = words[start_idx].start()
        window_end   = words[end_idx - 1].end()
        snippet = line_text[window_start:window_end]
        local_start = match_start - window_start
        local_end   = match_end - window_start

        prefix = "… " if start_idx > 0 else ""
        if prefix:
            local_start += len(prefix)
            local_end   += len(prefix)
        suffix = " …" if end_idx < len(words) else ""
        return prefix + snippet + suffix, local_start, local_end

    def _set_context_snippet(self, item: QTreeWidgetItem, column: int,
                             line_text: str, match_start: int, match_end: int) -> None:
        """Snippet di contesto nella colonna "Testo", con il match evidenziato
        da ``_SnippetDelegate`` (prima era una QLabel rich text per riga)."""
        snippet, local_start, local_end = self._context_snippet(line_text, match_start, match_end)
        local_start = max(0, min(local_start, len(snippet)))
        local_end   = max(local_start, min(local_end, len(snippet)))
        item.setText(column, snippet)
        item.setData(column, _SNIPPET_HL_ROLE, (local_start, local_end))

    _MAX_OCCURRENCE_ITEMS = 2_000
    # Sotto questa soglia la scansione è abbastanza rapida da restare sincrona
    # (e mantenere immediata la lista); sopra, passa al worker.
    _SYNC_OCCURRENCE_MAX_CHARS = 200_000

    def _populate_occurrences(self, editor, pattern_text: str, flags: dict,
                               publish_panel: bool = True,
                               cursor_line: int | None = None) -> None:
        """Popola la lista occorrenze, in background sui documenti grandi."""
        self._find_occurrences.clear()
        self._cancel_occurrence_worker()
        if not pattern_text:
            self._lbl_status.setText("")
            return
        smart_patterns = self._smart_patterns(pattern_text, flags) \
            if flags.get("smart_search") else None
        compiled = (None if smart_patterns is not None
                    else self._build_pattern(pattern_text, flags))
        if smart_patterns == [] or (smart_patterns is None and compiled is None):
            if self._last_pattern_error:
                self._lbl_status.setText(
                    tr("msg.regex_error", error=self._last_pattern_error))
            return

        if cursor_line is None:
            cursor_line = self._find_anchor_line
            if cursor_line is None:
                cursor_line, _ = editor.getCursorPosition()

        try:
            text = editor.text()
        except Exception:
            return
        file_path = str(editor.file_path) if editor.file_path else ""

        self._occurrence_gen += 1
        generation = self._occurrence_gen
        if len(text) <= self._SYNC_OCCURRENCE_MAX_CHARS:
            count, truncated, rows = _scan_occurrences(
                text, compiled, smart_patterns, self._MAX_OCCURRENCE_ITEMS)
            self._on_occurrences_ready(
                generation, count, truncated, rows,
                publish_panel, cursor_line, file_path, pattern_text,
            )
            return

        worker = _OccurrenceScanWorker(
            text, compiled, smart_patterns, generation,
            self._MAX_OCCURRENCE_ITEMS,
        )
        worker.done.connect(
            lambda gen, count, truncated, rows:
            self._on_occurrences_ready(
                gen, count, truncated, rows,
                publish_panel, cursor_line, file_path, pattern_text,
            )
        )
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(
            lambda w=worker: self._forget_occurrence_worker(w)
        )
        self._occurrence_worker = worker
        self._old_occurrence_workers.append(worker)
        worker.start()

    def _forget_occurrence_worker(self, worker) -> None:
        try:
            self._old_occurrence_workers.remove(worker)
        except ValueError:
            pass
        if self._occurrence_worker is worker:
            self._occurrence_worker = None

    def _on_occurrences_ready(self, generation: int, count: int,
                               truncated: bool, rows: list,
                               publish_panel: bool,
                               cursor_line: int,
                               file_path: str, pattern_text: str) -> None:
        if generation != self._occurrence_gen:
            return
        self._occurrence_worker = None
        _ROLE = Qt.ItemDataRole.UserRole
        panel_results = []
        items_to_add: list[QTreeWidgetItem] = []
        for line_idx, col, length, snippet_start, snippet in rows:
            item = QTreeWidgetItem([str(line_idx + 1), ""])
            item.setTextAlignment(
                0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            item.setData(0, _ROLE, {
                "line": line_idx + 1,
                "col":  col,
                "len":  length,
            })
            self._set_context_snippet(
                item, 1, snippet, col - snippet_start,
                col - snippet_start + length,
            )
            items_to_add.append(item)
            panel_results.append({
                "file": file_path,
                "line": line_idx,
                "text": snippet,
                "col":  col,
            })

        # Inserimento batch: una sola notifica al modello invece di una per riga.
        self._find_occurrences.addTopLevelItems(items_to_add)
        nearest_index = _nearest_result_index(
            [item.data(0, _ROLE)["line"] - 1 for item in items_to_add],
            cursor_line,
        )
        if nearest_index is not None:
            nearest_item = items_to_add[nearest_index]
            self._find_occurrences.setCurrentItem(nearest_item)
            nearest_item.setSelected(True)
            self._find_occurrences.scrollToItem(nearest_item)

        if count:
            msg = tr("msg.occurrences_n", count=count)
            if truncated:
                msg += "  " + tr(
                    "msg.truncated", max_items=self._MAX_OCCURRENCE_ITEMS)
            self._lbl_status.setText(msg)
            panel = getattr(self._mw, "_find_result_panel", None)
            if publish_panel and panel and file_path:
                panel.add_results(pattern_text, panel_results)
        else:
            self._lbl_status.setText(
                tr("msg.no_results_query", query=pattern_text))

    def _goto_occurrence(self, item: QTreeWidgetItem) -> None:
        """Vai alla riga dell'occorrenza cliccata, evidenziando in modo marcato
        sia la riga di destinazione sia la parola trovata (visibile anche sui
        temi chiari, dove il caret-line del tema è spesso troppo tenue)."""
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        editor = self._current_editor()
        if not editor:
            return

        line0 = max(0, data["line"] - 1)   # numero riga 0-based
        # `col`/`len` salvati da _populate_occurrences sono offset di CARATTERE
        # (da re.finditer sulla riga): highlight_find_match e setSelection
        # vogliono caratteri; la conversione in byte è interna agli indicatori.
        char_col = data.get("col", 0)
        char_end = char_col + data.get("len", 0)

        editor.go_to_line(data["line"])
        # Evidenzia riga intera + parola trovata con gli indicatori marcati.
        if hasattr(editor, "highlight_find_match"):
            try:
                editor.highlight_find_match(line0, char_col, char_end)
            except Exception:
                pass
        # Seleziona anche la parola, così resta evidente dopo il focus.
        try:
            if char_end > char_col:
                editor.setSelection(line0, char_col, line0, char_end)
        except Exception:
            pass
        editor.setFocus()

    # ── Replace-tab occurrence list ──────────────────────────────────────────

    def _do_find_all_replace(self) -> None:
        editor = self._current_editor()
        if not editor:
            return
        text = self._find_edit2.currentText()
        if not text:
            return
        flags = self._get_flags_replace()
        self._populate_replace_occurrences(editor, text, flags)

    def _do_find_next_replace(self) -> None:
        """Trova successivo dal tab Sostituisci (Invio o pulsante)."""
        timer = self.__dict__.get("_replace_search_timer")
        if timer is not None:
            timer.stop()
        flags = self._get_flags_replace()
        found = self._do_find(
            self._find_edit2, forward=True, flags=flags,
            status_label=self._lbl_replace_status,
        )
        if found and not self._replace_occurrences.topLevelItemCount():
            editor = self._current_editor()
            if editor is not None:
                try:
                    small = editor.length() <= self._SYNC_OCCURRENCE_MAX_CHARS
                except Exception:
                    small = True
                if small:
                    self._populate_replace_occurrences(
                        editor, self._find_edit2.currentText(), flags)

    def _refresh_replace_occurrences(self) -> None:
        """Popola la lista del tab Sostituisci mentre si digita.

        Sui documenti molto grandi la scansione sincrona sarebbe troppo lenta:
        in quel caso la lista si aggiorna solo con "Trova tutto".
        """
        if not self.isVisible():
            return
        editor = self._current_editor()
        if not editor:
            return
        text = self._find_edit2.currentText()
        if not text:
            self._replace_occurrences.clear()
            self._lbl_replace_status.setText("")
            return
        try:
            if editor.length() > self._SYNC_OCCURRENCE_MAX_CHARS:
                return
        except Exception:
            return
        self._populate_replace_occurrences(editor, text, self._get_flags_replace())

    def _get_flags_replace(self) -> dict:
        return {
            "case_sensitive": self._chk_case2.isChecked(),
            "whole_word": self._chk_word2.isChecked(),
            "regex": self._chk_regex2.isChecked(),
            "wrap": self._chk_wrap2.isChecked(),
        }

    def _populate_replace_occurrences(self, editor, pattern_text: str, flags: dict) -> None:
        self._replace_occurrences.clear()
        if not pattern_text:
            self._lbl_replace_status.setText("")
            return
        compiled = self._build_pattern(pattern_text, flags)
        if compiled is None:
            if self._last_pattern_error:
                self._lbl_replace_status.setText(
                    tr("msg.regex_error", error=self._last_pattern_error))
            return

        _ROLE = Qt.ItemDataRole.UserRole
        lines = editor.text().split("\n")
        count = 0
        _MAX_ITEMS = 2_000
        items_to_add = []
        truncated = False

        for line_idx, line_text in enumerate(lines):
            for m in compiled.finditer(line_text):
                if len(items_to_add) >= _MAX_ITEMS:
                    truncated = True
                    break
                count += 1
                item = QTreeWidgetItem([str(line_idx + 1), "", ""])
                item.setTextAlignment(0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                item.setData(0, _ROLE, {
                    "line": line_idx + 1,
                    "col":  m.start(),
                    "len":  m.end() - m.start(),
                    "match_text": m.group(0),
                })
                self._set_context_snippet(item, 1, line_text, m.start(), m.end())
                item.setData(2, _ROW_BUTTON_ROLE, True)
                items_to_add.append(item)
            if truncated:
                break
        self._replace_occurrences.addTopLevelItems(items_to_add)

        if count:
            msg = tr("msg.occurrences_n", count=count)
            if truncated:
                msg += "  " + tr("msg.truncated", max_items=_MAX_ITEMS)
            self._lbl_replace_status.setText(msg)
        else:
            self._lbl_replace_status.setText(tr("msg.no_results_query", query=pattern_text))

    def _goto_replace_occurrence(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        editor = self._current_editor()
        if not editor:
            return
        line0 = max(0, data["line"] - 1)
        char_col = data.get("col", 0)
        char_end = char_col + data.get("len", 0)
        editor.go_to_line(data["line"])
        if hasattr(editor, "highlight_find_match"):
            try:
                editor.highlight_find_match(line0, char_col, char_end)
            except Exception:
                pass
        try:
            if char_end > char_col:
                editor.setSelection(line0, char_col, line0, char_end)
        except Exception:
            pass
        editor.setFocus()

    def _replace_single_occurrence(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        editor = self._current_editor()
        if not editor:
            return
        replace_text = self._replace_edit.currentText()
        find_text    = self._find_edit2.currentText()
        flags = self._get_flags_replace()
        compiled = self._build_pattern(find_text, flags)
        if compiled is None:
            if self._last_pattern_error:
                self._lbl_replace_status.setText(
                    tr("msg.regex_error", error=self._last_pattern_error))
            return

        # Offset assoluto nel documento: il match viene ricalcolato lì, così
        # backreference, lookbehind e varianti tipografiche restano coerenti
        # con la ricerca che ha popolato la lista.
        document = editor.text()
        starts = self._line_starts(document)
        start = self._abs_from_line_col(
            starts, data["line"] - 1, data.get("col", 0))
        match = compiled.match(document, start)
        if match is None:
            self._populate_replace_occurrences(editor, find_text, flags)
            return
        try:
            replacement = (match.expand(replace_text) if flags["regex"]
                           else replace_text)
        except (IndexError, re.error) as exc:
            self._lbl_replace_status.setText(
                tr("msg.regex_invalid", error=str(exc)))
            return

        self._select_absolute_range(editor, match.start(), match.end())
        editor.replaceSelectedText(replacement)
        editor.go_to_line(data["line"])

        self._populate_replace_occurrences(editor, find_text, flags)

    def _highlight_all(self, editor: EditorWidget, pattern: str,
                       flags: dict, indicator: int) -> int:
        """Evidenzia tutte le occorrenze con un indicatore. Restituisce il count."""
        editor.clear_indicator(indicator)
        text = editor.text()
        smart_patterns = self._smart_patterns(pattern, flags) \
            if flags.get("smart_search") else None
        if smart_patterns is not None:
            if not smart_patterns:
                return 0
            count = 0
            for line, line_text in enumerate(text.split("\n")):
                matches = self._smart_line_matches(line_text, smart_patterns)
                if not matches:
                    continue
                count += 1
                for match in matches:
                    if match.end() > match.start():
                        editor.fillIndicatorRange(
                            line, match.start(), line, match.end(), indicator)
            return count

        compiled = self._build_pattern(pattern, flags)
        if compiled is None:
            return 0
        # Non materializzare migliaia/milioni di Match: la UI visualizza al
        # massimo _MAX occorrenze, quindi è sufficiente rilevare anche il solo
        # elemento successivo per mostrare lo stato "truncated".
        _MAX = 10_000
        matches = list(itertools.islice(compiled.finditer(text), _MAX + 1))
        if not matches:
            return 0

        # Tabella degli offset di inizio riga (in caratteri).  Il vecchio
        # ``for i, ch in enumerate(text)`` eseguiva un iteration Python per
        # ogni carattere del documento a ogni digitazione; ``str.find`` è uno
        # scan C e qui si ferma all'ultima occorrenza evidenziata.
        line_starts = [0]
        last_match_end = matches[-1].end()
        pos = 0
        while True:
            newline = text.find('\n', pos, last_match_end)
            if newline < 0:
                break
            line_starts.append(newline + 1)
            pos = newline + 1

        def char_to_line_col(char_off: int) -> tuple[int, int]:
            char_off = max(0, min(char_off, len(text)))
            line = bisect.bisect_right(line_starts, char_off) - 1
            return line, char_off - line_starts[line]

        truncated = len(matches) > _MAX
        for m in matches[:_MAX]:
            ls, cs = char_to_line_col(m.start())
            le, ce = char_to_line_col(m.end())
            editor.fillIndicatorRange(ls, cs, le, ce, indicator)
        if truncated:
            self._lbl_status.setText(
                self._lbl_status.text() +
                "  " + tr("msg.truncated", max_items=_MAX))
        return len(matches)

    def _count_occurrences(self, text: str, pattern: str, flags: dict) -> int:
        compiled = self._build_pattern(pattern, flags)
        if compiled is None:
            return 0
        return len(compiled.findall(text))

    def _selection_offsets(self, editor, document: str) -> tuple[int, int] | None:
        """Offset (in caratteri) della selezione corrente, se presente."""
        if not editor.hasSelectedText():
            return None
        starts = self._line_starts(document)
        line_from, col_from, line_to, col_to = editor.getSelection()
        a = self._abs_from_line_col(starts, line_from, col_from)
        b = self._abs_from_line_col(starts, line_to, col_to)
        return (a, b) if a <= b else (b, a)

    def _match_at_selection(self, editor, compiled, document: str):
        """Match che coincide esattamente con la selezione corrente.

        Il match viene ricalcolato sul documento intero (non sul solo testo
        selezionato) così anche lookbehind/ancore che dipendono dal contesto
        restano corretti.
        """
        span = self._selection_offsets(editor, document)
        if span is None:
            return None
        start, end = span
        if end <= start:
            return None
        match = compiled.match(document, start)
        if match is not None and match.start() == start and match.end() == end:
            return match
        return None

    def _do_replace(self) -> None:
        editor = self._current_editor()
        if not editor:
            return
        # Un refresh automatico in coda non deve sovrascrivere il messaggio
        # "Sostituite N occorrenze" appena mostrato.
        timer = self.__dict__.get("_replace_search_timer")
        if timer is not None:
            timer.stop()
        find_text    = self._find_edit2.currentText()
        replace_text = self._replace_edit.currentText()
        flags = self._get_flags_replace()
        compiled = self._build_pattern(find_text, flags)
        if compiled is None:
            if self._last_pattern_error:
                self._lbl_replace_status.setText(
                    tr("msg.regex_invalid", error=self._last_pattern_error))
            return

        document = editor.text()
        match = self._match_at_selection(editor, compiled, document)
        if match is None:
            # Nessun match selezionato: cerca la prossima occorrenza e la
            # sostituisce subito. Prima servivano due click perché il primo si
            # limitava a selezionare il match, senza alcun messaggio: sembrava
            # che "Sostituisci" non facesse nulla.
            if not self._do_find(
                    self._find_edit2, forward=True, flags=flags,
                    status_label=self._lbl_replace_status):
                return
            document = editor.text()
            match = self._match_at_selection(editor, compiled, document)
            if match is None:
                # Una selezione che non corrisponde al pattern non deve
                # bloccare la ricerca (prima mostrava "nessun risultato").
                self._lbl_replace_status.setText(
                    tr("msg.no_results", query=find_text))
                return

        try:
            replacement = (match.expand(replace_text) if flags["regex"]
                           else replace_text)
        except (IndexError, re.error) as exc:
            self._lbl_replace_status.setText(
                tr("msg.regex_invalid", error=str(exc)))
            return
        editor.replaceSelectedText(replacement)

        # Seleziona il match successivo e, se la lista è già visibile,
        # aggiornala. Il messaggio finale conferma che la sostituzione è
        # avvenuta (prima lo status veniva azzerato da _do_find).
        self._do_find(
            self._find_edit2, forward=True, flags=flags,
            status_label=self._lbl_replace_status)
        if self._replace_occurrences.topLevelItemCount():
            self._populate_replace_occurrences(editor, find_text, flags)
        self._lbl_replace_status.setText(tr("msg.replaced_n", count=1))

    def _do_replace_all(self) -> None:
        editor = self._current_editor()
        if not editor:
            return
        find_text    = self._find_edit2.currentText()
        replace_text = self._replace_edit.currentText()
        flags = {
            "case_sensitive": self._chk_case2.isChecked(),
            "whole_word":     self._chk_word2.isChecked(),
            "regex":          self._chk_regex2.isChecked(),
        }
        text = editor.text()
        compiled = self._build_pattern(find_text, flags)
        if compiled is None:
            if self._last_pattern_error:
                self._lbl_replace_status.setText(
                    tr("msg.regex_invalid", error=self._last_pattern_error))
            return
        try:
            new_text, count = compiled.subn(replace_text, text)
        except re.error:
            return
        if count > 0:
            reply = QMessageBox.question(
                self,
                tr("action.replace"),
                tr(
                    "msg.confirm_replace_current",
                    count=count,
                    default=f"Replace {count} matches in the current document?",
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            cursor = editor.getCursorPosition()
            editor.beginUndoAction()
            editor.selectAll()
            editor.replaceSelectedText(new_text)
            editor.endUndoAction()
            line = min(cursor[0], max(0, editor.lines() - 1))
            editor.setCursorPosition(line, cursor[1])
        status = tr("msg.replaced_n", count=count)
        if getattr(editor, "_paged_doc", None) is not None:
            # editor.text() è solo la pagina caricata su un tab paginato
            # (>200MB): il conteggio riguarda solo questa pagina, non l'intero
            # file — va detto esplicitamente per non far credere di aver
            # sostituito su tutto il documento.
            status += " " + tr(
                "find_replace.paged_scope_note",
                default="(solo nella pagina corrente)"
            )
        self._lbl_replace_status.setText(status)

    # ── Find in Files ─────────────────────────────────────────────────────────

    def _browse_dir(self) -> None:
        path = QFileDialog.getExistingDirectory(self, tr("msg.select_directory"))
        if path:
            self._fif_dir.setText(path)

    def _do_find_in_files(self) -> None:
        query    = self._fif_find.text().strip()
        base_dir = self._fif_dir.text().strip()
        filters  = [f.strip() for f in self._fif_filter.text().split(";") if f.strip()]
        use_re   = self._fif_regex.isChecked()
        case_s   = self._fif_case.isChecked()
        recurse  = self._fif_sub.isChecked()

        if not query:
            self._fif_status.setText(tr("msg.enter_search_text"))
            return
        if not base_dir or not Path(base_dir).is_dir():
            self._fif_status.setText(tr("msg.invalid_directory"))
            return

        # Annulla eventuale ricerca precedente
        self._cancel_find_in_files()

        self._fif_results.clear()
        self._fif_total_matches = 0
        self._fif_status.setText(tr("msg.searching"))

        worker = _FindInFilesWorker(base_dir, filters, query, use_re, case_s, recurse)
        self._fif_mw = ManagedWorker(worker)
        worker.file_done.connect(self._on_fif_file_result)
        worker.finished.connect(self._on_fif_finished)
        worker.error.connect(self._on_fif_error)
        self._fif_mw.thread.started.connect(worker.run)
        self._fif_mw.start()

    def _cancel_occurrence_worker(self) -> None:
        self._occurrence_gen = getattr(self, "_occurrence_gen", 0) + 1
        worker = getattr(self, "_occurrence_worker", None)
        if worker is not None:
            try:
                worker.done.disconnect()
            except (RuntimeError, TypeError):
                pass
            try:
                worker.cancel()
            except RuntimeError:
                pass
            if not hasattr(self, "_old_occurrence_workers"):
                self._old_occurrence_workers = []
            self._old_occurrence_workers.append(worker)
            self._occurrence_worker = None

    def _cancel_find_in_files(self) -> None:
        if self._fif_mw is not None:
            self._fif_mw.worker.cancel()
            self._fif_mw.stop()
            self._fif_mw = None

    def _on_fif_file_result(self, rel_path: str, abs_path: str,
                            match_count: int, entries: list) -> None:
        self._fif_total_matches += match_count
        _ROLE = Qt.ItemDataRole.UserRole
        file_item = QTreeWidgetItem(
            self._fif_results,
            [f"📄 {rel_path}  (" + tr("msg.file_matches", matches=match_count) + ")", "", ""]
        )
        file_item.setData(0, _ROLE, {"path": abs_path})
        btn_f = QPushButton(tr("button.replace"))
        btn_f.setFixedSize(80, 22)
        btn_f.setToolTip(tr("tooltip.fif_replace_in_file"))
        btn_f.clicked.connect(lambda _checked, fi=file_item: self._replace_fif_file(fi))
        self._fif_results.setItemWidget(file_item, 2, btn_f)

        children: list[QTreeWidgetItem] = []
        for entry in entries:
            child = QTreeWidgetItem(["  " + tr("msg.row_n", n=entry.line_num), "", ""])
            child.setData(0, _ROLE, {
                "path": entry.abs_path, "line": entry.line_num,
                "col_start": entry.col_start, "col_end": entry.col_end,
            })
            self._set_context_snippet(
                child, 1, entry.line_text, entry.col_start, entry.col_end)
            child.setData(2, _ROW_BUTTON_ROLE, True)
            children.append(child)
        # Un solo inserimento: addChild riga per riga notifica il modello ogni volta.
        file_item.addChildren(children)
        file_item.setExpanded(True)

    def _on_fif_finished(self) -> None:
        if self._fif_results.topLevelItemCount() == 0:
            QTreeWidgetItem(self._fif_results, [tr("msg.no_results_found"), "", ""])
            self._fif_status.setText(tr("msg.zero_results", query=self._fif_find.text().strip()))
        else:
            total_files = self._fif_results.topLevelItemCount()
            self._fif_status.setText(
                tr("msg.results_count_files", matches=self._fif_total_matches, files=total_files)
            )
            self._send_to_result_panel(self._fif_find.text().strip(), self._fif_results)
        self._fif_results.resizeColumnToContents(0)
        self._fif_mw = None

    def _on_fif_error(self, msg: str) -> None:
        self._fif_status.setText(tr("msg.regex_error", error=msg))
        self._fif_mw = None

    def _open_fif_result(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        path_str  = data.get("path")
        line_num  = data.get("line")
        col_start = data.get("col_start")
        col_end   = data.get("col_end")
        if path_str:
            self._mw.open_files([Path(path_str)])
            editor = self._mw._tab_manager.current_editor()
            if editor and line_num:
                ln = int(line_num) - 1
                if col_start is not None and col_end is not None:
                    # col_start/col_end arrivano da re.finditer: caratteri.
                    editor.setSelection(ln, col_start, ln, col_end)
                else:
                    editor.go_to_line(int(line_num))
                editor.ensureLineVisible(ln)
                editor.setFocus()

    def _do_replace_in_files(self) -> None:
        query        = self._fif_find.text().strip()
        replace_text = self._fif_replace.text()
        base_dir     = self._fif_dir.text().strip()
        filters      = [f.strip() for f in self._fif_filter.text().split(";") if f.strip()]
        use_re       = self._fif_regex.isChecked()
        case_s       = self._fif_case.isChecked()
        recurse      = self._fif_sub.isChecked()

        if not query:
            self._fif_status.setText(tr("msg.enter_search_text"))
            return
        if not base_dir or not Path(base_dir).is_dir():
            self._fif_status.setText(tr("msg.invalid_directory"))
            return

        re_flags = 0 if case_s else re.IGNORECASE
        try:
            from core.safe_regex import pattern_error
            source = query if use_re else literal_search_source(query)
            unsafe = pattern_error(source)
            if unsafe:
                self._fif_status.setText(tr("msg.regex_error", error=unsafe))
                return
            pattern = re.compile(source, re_flags)
        except re.error as e:
            self._fif_status.setText(tr("msg.regex_error", error=str(e)))
            return

        self._fif_status.setText(tr("msg.searching"))

        self._fif_replace_data = {
            "base_dir": base_dir, "filters": filters, "replace_text": replace_text,
            "pattern": pattern, "recurse": recurse,
        }

        worker = _ReplaceInFilesWorker(base_dir, filters, replace_text, pattern, recurse)
        self._fif_rif_mw = ManagedWorker(worker)
        worker.finished.connect(self._on_rif_scan_done)
        worker.error.connect(self._on_fif_error)
        self._fif_rif_mw.thread.started.connect(worker.scan)
        self._fif_rif_mw.start()

    def _on_rif_scan_done(self, files_list: list, total_matches: int, total_files: int) -> None:
        self._fif_rif_mw = None

        if not files_list:
            self._fif_status.setText(tr("msg.replace_no_matches"))
            return

        if not self._confirm_file_replacement(total_matches, total_files):
            return

        self._fif_status.setText(tr("msg.replacing"))

        worker2 = _ReplaceWriterWorker(files_list)
        self._fif_rif_mw2 = ManagedWorker(worker2)
        worker2.finished.connect(self._on_rif_write_done)
        worker2.file_written.connect(self._on_rif_file_written)
        self._fif_rif_mw2.thread.started.connect(worker2.write_all)
        self._fif_rif_mw2.start()

    def _resolved_str(self, path) -> str:
        """str(path.resolve()) con cache per stringa di origine.

        Senza cache, ogni file scritto ri-risolveva (syscall) i path di
        tutti i tab aperti: costo O(file × tab)."""
        cache = getattr(self, "_rif_resolve_cache", None)
        if cache is None:
            cache = self._rif_resolve_cache = {}
        key = str(path)
        hit = cache.get(key)
        if hit is None:
            try:
                hit = str(Path(key).resolve())
            except OSError:
                hit = key
            cache[key] = hit
        return hit

    def _on_rif_file_written(self, fpath: str, new_text: str) -> None:
        target = self._resolved_str(fpath)
        for editor in self._mw._tab_manager.all_editors():
            # Tab di sessione non ancora caricati: il file su disco è appena
            # stato riscritto, basterà caricarlo fresco alla prima attivazione.
            if getattr(editor, "_deferred_load", False):
                continue
            if editor.file_path and self._resolved_str(editor.file_path) == target:
                cursor = editor.getCursorPosition()
                editor.beginUndoAction()
                editor.selectAll()
                editor.replaceSelectedText(new_text)
                editor.endUndoAction()
                line = min(cursor[0], max(0, editor.lines() - 1))
                editor.setCursorPosition(line, 0)
                editor.mark_saved()

    def _on_rif_write_done(self, total_matches: int, total_files: int, errors: list) -> None:
        if errors:
            QMessageBox.warning(self, tr("action.replace_in_files"), "\n".join(errors))

        self._fif_status.setText(
            tr("msg.replaced_in_files", count=total_matches, files=total_files)
        )
        self._fif_rif_mw2 = None
        self._do_find_in_files()

    def _replace_fif_file(self, file_item: QTreeWidgetItem) -> None:
        """Sostituisce tutte le corrispondenze in un singolo file (pulsante ↔ del nodo file)."""
        replace_text = self._fif_replace.text()
        data = file_item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        fpath  = Path(data["path"])
        query  = self._fif_find.text().strip()
        use_re = self._fif_regex.isChecked()
        case_s = self._fif_case.isChecked()
        re_flags = 0 if case_s else re.IGNORECASE
        try:
            from core.safe_regex import pattern_error
            source = query if use_re else literal_search_source(query)
            if pattern_error(source):
                return
            pattern = re.compile(source, re_flags)
        except re.error:
            return
        try:
            content, encoding, has_bom, source_digest = _source_file_for_replace(fpath)
            new_content, count = pattern.subn(replace_text, content)
            if count == 0:
                return
            if not self._confirm_file_replacement(count, 1):
                return
            if _source_file_for_replace(fpath)[3] != source_digest:
                raise RuntimeError("file changed since the replacement was reviewed")
            _write_replaced_source(fpath, new_content, encoding, has_bom)
            self._update_open_editor(fpath, new_content)
        except Exception as exc:
            self._fif_status.setText(tr("msg.replace_file_error", path=str(fpath), error=str(exc)))
            return
        self._fif_results.invisibleRootItem().removeChild(file_item)
        self._fif_status.setText(tr("msg.replaced_in_files", count=count, files=1))

    def _replace_fif_single(self, match_item: QTreeWidgetItem) -> None:
        """Sostituisce una singola corrispondenza (pulsante ↔ del nodo riga)."""
        replace_text = self._fif_replace.text()
        data = match_item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        fpath     = Path(data["path"])
        line_num  = data["line"]     # 1-based
        col_start = data["col_start"]
        col_end   = data["col_end"]

        try:
            content, encoding, has_bom, source_digest = _source_file_for_replace(fpath)
        except Exception as exc:
            self._fif_status.setText(tr("msg.replace_file_error", path=str(fpath), error=str(exc)))
            return

        lines = content.splitlines(keepends=True)
        if line_num - 1 >= len(lines):
            return
        line_with_ending = lines[line_num - 1]
        line = line_with_ending.rstrip("\r\n")

        query = self._fif_find.text().strip()
        re_flags = 0 if self._fif_case.isChecked() else re.IGNORECASE
        try:
            from core.safe_regex import pattern_error
            source = (query if self._fif_regex.isChecked()
                      else literal_search_source(query))
            unsafe = pattern_error(source)
            if unsafe:
                self._fif_status.setText(tr("msg.regex_error", error=unsafe))
                return
            pattern = re.compile(source, re_flags)
        except re.error as exc:
            self._fif_status.setText(tr("msg.regex_error", error=str(exc)))
            return
        match = pattern.search(line, col_start)
        if match is None or match.start() != col_start or match.end() != col_end:
            self._fif_status.setText(tr("msg.replace_file_error", path=str(fpath),
                                        error="match is no longer current"))
            return
        try:
            repl = match.expand(replace_text) if self._fif_regex.isChecked() else replace_text
        except (IndexError, re.error) as exc:
            self._fif_status.setText(tr("msg.regex_error", error=str(exc)))
            return

        # Result coordinates are from the reviewed search result; do not replace
        # a different match if the source changed before this click.
        if col_start < 0 or col_end < col_start:
            self._fif_status.setText(tr("msg.replace_file_error", path=str(fpath),
                                        error="match is no longer current"))
            return
        if not self._confirm_file_replacement(1, 1):
            return
        lines[line_num - 1] = line[:col_start] + repl + line[col_end:] + line_with_ending[len(line):]
        new_content = "".join(lines)

        try:
            if _source_file_for_replace(fpath)[3] != source_digest:
                raise RuntimeError("file changed since the replacement was reviewed")
            _write_replaced_source(fpath, new_content, encoding, has_bom)
            self._update_open_editor(fpath, new_content)
        except Exception as exc:
            self._fif_status.setText(tr("msg.replace_file_error", path=str(fpath), error=str(exc)))
            return

        file_item = match_item.parent()
        if file_item is None:
            return
        file_item.removeChild(match_item)
        remaining = file_item.childCount()
        if remaining == 0:
            self._fif_results.invisibleRootItem().removeChild(file_item)
        else:
            fp = Path(file_item.data(0, Qt.ItemDataRole.UserRole)["path"])
            base_dir = Path(self._fif_dir.text())
            try:
                rel = str(fp.relative_to(base_dir))
            except ValueError:
                rel = str(fp)
            file_item.setText(
                0, f"📄 {rel}  (" + tr("msg.file_matches", matches=remaining) + ")"
            )
        self._fif_status.setText(tr("msg.replaced_in_files", count=1, files=1))

    def _update_open_editor(self, fpath: Path, new_content: str) -> None:
        """Aggiorna l'editor in memoria se il file è già aperto."""
        target = self._resolved_str(fpath)
        for editor in self._mw._tab_manager.all_editors():
            # I tab differiti verranno caricati freschi dal disco all'attivazione.
            if getattr(editor, "_deferred_load", False):
                continue
            if editor.file_path and self._resolved_str(editor.file_path) == target:
                cursor = editor.getCursorPosition()
                editor.beginUndoAction()
                editor.selectAll()
                editor.replaceSelectedText(new_content)
                editor.endUndoAction()
                line = min(cursor[0], max(0, editor.lines() - 1))
                editor.setCursorPosition(line, 0)
                editor.mark_saved()

    def _confirm_file_replacement(self, count: int, files: int) -> bool:
        """Require a deliberate confirmation before changing source files."""
        reply = QMessageBox.question(
            self,
            tr("action.replace_in_files"),
            tr("msg.confirm_replace_files", count=count, files=files),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    # ── Find in All Docs ──────────────────────────────────────────────────────

    @staticmethod
    def _search_text_for_editor(editor) -> str | None:
        """Testo su cui cercare: buffer in memoria, oppure disco se differito.

        I tab di sessione non ancora caricati hanno il buffer vuoto; se ne legge
        il file dal disco (stessa normalizzazione a LF usata da Scintilla) per
        non doverli materializzare in RAM. Restituisce None se il file non è
        leggibile.
        """
        if not getattr(editor, "_deferred_load", False):
            return editor.text()
        path = getattr(editor, "file_path", None)
        if path is None:
            return ""
        try:
            content, _encoding, _le = FileManager.read(path)
        except Exception:
            return None
        return content.replace("\r\n", "\n").replace("\r", "\n")

    def _do_find_all_docs(self) -> None:
        query = self._all_find.text().strip()
        if not query:
            self._all_status.setText(tr("msg.enter_search_text"))
            return
        flags = {
            "case_sensitive": self._all_case.isChecked(),
            "regex":          self._all_regex.isChecked(),
            "whole_word":     False,
        }
        compiled = self._build_pattern(query, flags)
        if compiled is None:
            self._all_status.setText(
                tr("msg.regex_invalid", error=self._last_pattern_error or ""))
            return

        self._all_results.clear()
        _ROLE = Qt.ItemDataRole.UserRole
        total_matches = 0
        skipped_paged = 0

        for editor in self._mw._tab_manager.all_editors():
            if getattr(editor, "_paged_doc", None) is not None:
                # editor.text() vedrebbe solo la pagina caricata: includerlo
                # darebbe risultati incompleti spacciati per una ricerca
                # sull'intero file, quindi si esclude e si segnala.
                skipped_paged += 1
                continue
            # I tab di sessione non ancora caricati (differiti) si leggono dal
            # disco, senza materializzarli in RAM: il contenuto è identico a
            # quello che l'editor caricherebbe. Alla navigazione il tab si attiva
            # e viene caricato (set_current_editor → _load_deferred).
            text = self._search_text_for_editor(editor)
            if text is None:
                continue
            name = editor.file_path.name if editor.file_path else tr("label.untitled")
            matches = []
            for i, line in enumerate(text.split("\n")):
                m = compiled.search(line)
                if m:
                    matches.append((i + 1, line, m.start()))
            if not matches:
                continue
            total_matches += len(matches)
            doc_item = QTreeWidgetItem(
                self._all_results,
                [f"📄 {name}  (" + tr("msg.file_matches", matches=len(matches)) + ")", ""]
            )
            doc_item.setData(0, _ROLE, {"editor": editor})
            for ln, lt, col in matches:
                child = QTreeWidgetItem(["  " + tr("msg.row_n", n=ln), lt.strip()[:140]])
                # Salva anche la colonna del match così il pannello risultati
                # può evidenziare la parola con precisione (non solo la riga).
                child.setData(0, _ROLE, {"editor": editor, "line": ln, "col": col})
                doc_item.addChild(child)
            doc_item.setExpanded(True)

        if total_matches == 0:
            QTreeWidgetItem(self._all_results, [tr("msg.no_results_found"), ""])
            status = tr("msg.zero_results", query=query)
        else:
            status = tr("msg.results_count", matches=total_matches)
            self._send_to_result_panel(query, self._all_results, in_docs=True)
        if skipped_paged:
            status += " " + tr(
                "find_replace.paged_docs_skipped",
                count=skipped_paged,
                default=f"({skipped_paged} file di grandi dimensioni esclusi: "
                        f"si può cercare solo nella pagina corrente)"
            )
        self._all_status.setText(status)
        self._all_results.resizeColumnToContents(0)

    def _do_replace_all_docs(self) -> None:
        find_text    = self._all_find.text()
        replace_text = self._all_replace.text()
        if not find_text:
            return
        flags = {
            "case_sensitive": self._all_case.isChecked(),
            "regex":          self._all_regex.isChecked(),
            "whole_word":     False,
        }
        compiled = self._build_pattern(find_text, flags)
        if compiled is None:
            return

        replacements = []
        skipped_paged = 0
        # Materializza i tab di sessione non ancora caricati prima di sostituire.
        self._mw._ensure_all_loaded()
        for editor in self._mw._tab_manager.all_editors():
            if getattr(editor, "_paged_doc", None) is not None:
                # editor.text() è solo la pagina caricata su un tab paginato
                # (>200MB): sostituire e salvare qui riscriverebbe silenziosamente
                # solo quella pagina spacciandola per l'intero file sostituito.
                skipped_paged += 1
                continue
            text = editor.text()
            new_text, count = compiled.subn(replace_text, text)
            if count > 0:
                replacements.append((editor, text, new_text, count))

        if replacements:
            total = sum(count for _editor, _text, _new_text, count in replacements)
            reply = QMessageBox.question(
                self,
                tr("action.replace_in_all_docs"),
                tr("msg.confirm_replace_files", count=total, files=len(replacements)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
            for editor, text, new_text, _count in replacements:
                # Do not apply a transform calculated from stale editor text.
                if editor.text() != text:
                    continue
                cursor = editor.getCursorPosition()
                editor.beginUndoAction()
                editor.selectAll()
                editor.replaceSelectedText(new_text)
                editor.endUndoAction()
                line = min(cursor[0], max(0, editor.lines() - 1))
                editor.setCursorPosition(line, cursor[1])

        if skipped_paged:
            self._all_status.setText(tr(
                "find_replace.paged_docs_skipped",
                count=skipped_paged,
                default=f"({skipped_paged} file di grandi dimensioni esclusi: "
                        f"si può sostituire solo nella pagina corrente)"
            ))

    def _open_all_result(self, item: QTreeWidgetItem) -> None:
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not isinstance(data, dict):
            return
        editor   = data.get("editor")
        line_num = data.get("line")
        col      = data.get("col")
        if editor is not None:
            self._mw._tab_manager.set_current_editor(editor)
            if line_num:
                ln = int(line_num) - 1
                if col is not None:
                    # Evidenzia la parola: seleziona dal match fino a fine parola
                    # ricalcolata, o almeno posiziona il cursore sulla colonna.
                    line_text = editor.text(ln).rstrip("\n").rstrip("\r")
                    end = col
                    while end < len(line_text) and (line_text[end].isalnum() or line_text[end] == "_"):
                        end += 1
                    editor.setSelection(ln, col, ln, max(end, col + 1))
                    editor.ensureLineVisible(ln)
                else:
                    editor.go_to_line(int(line_num))
                editor.setFocus()

    # ── Stato ─────────────────────────────────────────────────────────────────

    def _restore_state(self) -> None:
        if _last_find_text:
            self._find_edit.setCurrentText(_last_find_text)
            self._find_edit2.setCurrentText(_last_find_text)
        try:
            from config.settings import Settings
            enabled = Settings.instance().get("search/auto_refresh_results", True)
        except Exception:
            enabled = True
        self._chk_auto_refresh.setChecked(enabled)
        self._chk_auto_refresh_replace.setChecked(enabled)
        self._restore_transparency_state()

    def _restore_transparency_state(self) -> None:
        """Ripristina lo stato del controllo trasparenza dai Settings (livello
        opacità e attivazione), così la scelta dell'utente persiste tra le
        sessioni."""
        try:
            from config.settings import Settings
            s = Settings.instance()
            opacity = int(s.get("find/opacity", 70))
            enabled = bool(s.get("find/transparent_enabled", False))
        except Exception:
            opacity, enabled = 70, False

        opacity = max(20, min(100, opacity))
        # blockSignals: impostiamo i valori senza ri-salvare nei Settings.
        try:
            self._opacity_slider.blockSignals(True)
            self._opacity_slider.setValue(opacity)
            self._opacity_slider.blockSignals(False)
            self._opacity_label.setText(f"{opacity}%")
            self._chk_transparent.blockSignals(True)
            self._chk_transparent.setChecked(enabled)
            self._chk_transparent.blockSignals(False)
            self._opacity_slider.setEnabled(enabled)
            self._opacity_label.setEnabled(enabled)
        except Exception:
            pass
        self._apply_transparency()

    # ── API pubblica (chiamata da MainWindow) ─────────────────────────────────

    @classmethod
    def _get_or_create(cls, main_window: MainWindow) -> FindReplaceDialog:
        global _instance
        if _instance is None or _instance._mw is not main_window:
            _instance = cls(main_window)
        return _instance

    @classmethod
    def _get_selected_text(cls, main_window: MainWindow) -> str:
        editor = main_window._current_editor()
        if editor is None:
            return ""
        sel = editor.selectedText()
        if "\n" in sel:
            return ""
        return sel

    @classmethod
    def show_find(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._tabs.setCurrentIndex(0)
        editor = main_window._current_editor()
        dlg._find_anchor_line = (
            editor.getCursorPosition()[0] if editor is not None else None
        )
        sel = cls._get_selected_text(main_window)
        if sel:
            dlg._find_edit.setCurrentText(sel)
        dlg._dock.show()
        dlg._dock.raise_()
        dlg._find_edit.setFocus()
        dlg._find_edit.lineEdit().selectAll()

    def _send_to_result_panel(self, query: str, tree: QTreeWidget,
                              in_docs: bool = False) -> None:
        """Invia i risultati al FindResultPanel nel pannello inferiore."""
        panel = getattr(self._mw, "_find_result_panel", None)
        if panel is None:
            return
        _ROLE = Qt.ItemDataRole.UserRole
        results = []
        for fi in range(tree.topLevelItemCount()):
            file_item = tree.topLevelItem(fi)
            file_data = file_item.data(0, _ROLE)
            if not isinstance(file_data, dict):
                continue
            for ci in range(file_item.childCount()):
                child = file_item.child(ci)
                child_data = child.data(0, _ROLE)
                if not isinstance(child_data, dict):
                    continue
                line_raw = child_data.get("line", 1)
                line_0 = int(line_raw) - 1 if line_raw else 0
                if in_docs:
                    editor = child_data.get("editor")
                    fp = str(editor.file_path) if editor and editor.file_path else ""
                else:
                    fp = child_data.get("path", "")
                results.append({
                    "file": fp,
                    "line": line_0,
                    "text": child.text(1),
                    "col":  child_data.get("col", 0),
                })
        if results:
            panel.add_results(query, results)

    @classmethod
    def show_replace(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._tabs.setCurrentIndex(1)
        sel = cls._get_selected_text(main_window)
        if sel:
            dlg._find_edit2.setCurrentText(sel)
        dlg._dock.show()
        dlg._dock.raise_()
        dlg._find_edit2.setFocus()
        dlg._find_edit2.lineEdit().selectAll()

    @classmethod
    def show_find_in_files(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._tabs.setCurrentIndex(2)
        sel = cls._get_selected_text(main_window)
        if sel:
            dlg._fif_find.setText(sel)
        dlg._dock.show()
        dlg._dock.raise_()

    @classmethod
    def show_find_all_docs(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._tabs.setCurrentIndex(3)
        sel = cls._get_selected_text(main_window)
        if sel:
            dlg._all_find.setText(sel)
        dlg._dock.show()
        dlg._dock.raise_()

    @classmethod
    def show_replace_all_docs(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._tabs.setCurrentIndex(3)
        sel = cls._get_selected_text(main_window)
        if sel:
            dlg._all_find.setText(sel)
        dlg._dock.show()
        dlg._dock.raise_()

    @classmethod
    def find_next(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._do_find_next()

    @classmethod
    def find_prev(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._do_find_prev()

    @classmethod
    def mark_all(cls, main_window: MainWindow) -> None:
        dlg = cls._get_or_create(main_window)
        dlg._do_mark_all()
