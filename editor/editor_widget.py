"""
editor/editor_widget.py — Wrapper QScintilla core
NotePadPQ

Widget editor principale basato su QScintilla. Gestisce:
- Configurazione base Scintilla (margini, font, colori, comportamento)
- Segnali verso il resto dell'applicazione
- Stato del documento (modificato, encoding, line ending, lexer attivo)
- Operazioni di testo di basso livello

NON gestisce: I/O file (→ core/file_manager.py),
              syntax highlighting avanzato (→ editor/lexers.py),
              folding (→ editor/folding.py),
              autocompletamento (→ editor/autocomplete.py)

Uso:
    from editor.editor_widget import EditorWidget
    editor = EditorWidget()
    editor.load_content("testo", encoding="utf-8", line_ending="LF")
"""

import os
import re
import sys
import threading
from contextlib import contextmanager
from enum import Enum
from html import escape as _html_escape
from pathlib import Path

from PyQt6.Qsci import (
    QsciLexerPython,  # usato solo nel test standalone
    QsciScintilla,
)
from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QKeyEvent,
    QKeySequence,
    QShortcut,
)
from PyQt6.QtWidgets import QApplication, QListWidget, QMenu, QWidget

from core.diagnostics import operation, profile_operation
from core.latex_citations import (
    extract_latex_citation_occurrences as _extract_latex_citation_occurrences,
)
from core.latex_parser import (
    is_latex_escaped,
    read_latex_group,
)
from core.platform import get_data_dir, get_preferred_monospace_font
from core.qt_thread import SafeQThread
from core.text_search import literal_search_pattern
from editor.text_access import text_before_cursor
from i18n.i18n import tr

_latex_escaped = is_latex_escaped
_latex_balanced_group = read_latex_group

# Dipendenze opzionali per hover preview — caricate in lazy loading al primo utilizzo
_MATH_HOVER_CACHE: dict[tuple[str, str], object] = {}
_MATH_HOVER_CACHE_MAX = 64
_MATH_RENDER_LOCK = threading.Lock()

# Formati che QImageReader è in grado di aprire (SVG incluso quando il plugin
# QtSvg è disponibile). EPS non è supportato nativamente: evitare un popup
# vuoto è meglio che mostrare un'anteprima assente.
_HOVER_IMAGE_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".pdf", ".svg",
    ".webp", ".bmp", ".gif", ".tif", ".tiff",
)

_MATH_PATTERNS: tuple[tuple[re.Pattern, int], ...] = (
    # Display formulas.  The environment patterns are single-line friendly;
    # multi-line content is reduced to its first row below.
    (re.compile(r"\\begin\{(equation|displaymath|math)\*?\}(.*?)"
                r"\\end\{\1\*?\}", re.DOTALL), 2),
    (re.compile(r"\\begin\{(align|gather|multline|alignat|flalign)\*?\}"
                r"(.*?)\\end\{\1\*?\}", re.DOTALL), 2),
    (re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$", re.DOTALL), 1),
    (re.compile(r"\\\[(.*?)\\\]", re.DOTALL), 1),
    (re.compile(r"\\\((.*?)\\\)", re.DOTALL), 1),
    (re.compile(r"(?<!\$)(?<!\\)\$([^$\n]+?)(?<!\\)\$(?!\$)"), 1),
)


def _extract_math_formula(text: str, position: int) -> str | None:
    """Return the formula containing ``position`` on a source line."""
    for pattern, group in _MATH_PATTERNS:
        for match in pattern.finditer(text):
            if match.start(group) <= position <= match.end(group):
                formula = match.group(group).strip()
                if not formula:
                    continue
                # matplotlib mathtext does not support alignment tabs or row
                # separators; keep the first row as a useful preview.
                formula = formula.split(r"\\", 1)[0].replace("&", "")
                formula = re.sub(r"\\(?:label|tag)\{[^{}]*\}", "", formula)
                return formula.strip() or None
    return None

_SPELL_CONTEXT_LINES = 40


def _personal_dict_path(lang: str) -> Path:
    d = get_data_dir() / "spellcheck"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{lang or 'default'}.txt"


def _load_persisted_personal_words(lang: str) -> set[str]:
    """Dizionario personale permanente ("Aggiungi al dizionario"), un file
    di testo per lingua, una parola per riga. Distinto da _spell_personal,
    che resta anche il posto dove vivono le parole ignorate solo per la
    sessione corrente (mai scritte su disco)."""
    try:
        path = _personal_dict_path(lang)
        if not path.exists():
            return set()
        return {
            line.strip().lower()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    except OSError:
        return set()


def _persist_personal_word(lang: str, word: str) -> None:
    try:
        path = _personal_dict_path(lang)
        if word in _load_persisted_personal_words(lang):
            return
        with path.open("a", encoding="utf-8") as f:
            f.write(word + "\n")
    except OSError:
        pass


# Un solo motore per lingua, condiviso da tutti gli editor. Ogni backend
# carica l'intero dizionario: istanziarne uno per tab moltiplicava la RAM
# (con pyspellchecker 5 tab ≈ +73 MB). Il dizionario base è usato in sola
# lettura durante il controllo; le parole personali/ignorate restano per-editor
# in `_spell_personal` e vengono filtrate da `_SpellWorker`, quindi non serve
# scriverle nel dizionario condiviso.
_SHARED_SPELL_CHECKERS: dict[str, object] = {}


def _shared_spell_checker(lang: str):
    checker = _SHARED_SPELL_CHECKERS.get(lang)
    if checker is None:
        from editor.spellcheck import get_spell_checker
        checker = get_spell_checker(lang)
        _SHARED_SPELL_CHECKERS[lang] = checker
    return checker
_SPELL_MAX_SNAPSHOT_BYTES = 256 * 1024


def extract_latex_citation_occurrences(text: str) -> list[dict]:
    """Compatibility export for the shared citation parser."""
    return _extract_latex_citation_occurrences(text)


class _SpellWorker(SafeQThread):
    """Calcola le posizioni delle parole sconosciute in un thread separato."""

    done = pyqtSignal(int, list)   # (generation, list[tuple[int,int,int,int]])

    def __init__(self, text: str, spell_checker, personal: frozenset,
                 generation: int, base_line: int = 0):
        super().__init__(None)
        self._text       = text
        self._checker    = spell_checker
        self._personal   = personal
        self._generation = generation
        self._base_line  = base_line
        self._cancelled  = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        import bisect
        text = self._text

        from editor.spellcheck import iter_spell_words

        positions: list[tuple[int, int, str]] = []
        words_found: list[str] = []
        seen_words: set[str] = set()
        for start, end, word in iter_spell_words(text):
            if self._cancelled:
                return
            if not word.isupper() and not word.isdigit():
                positions.append((start, end, word))
                if word not in seen_words:
                    seen_words.add(word)
                    words_found.append(word)

        if not words_found or self._cancelled:
            self.done.emit(self._generation, [])
            return

        check_list = [w for w in words_found if w.lower() not in self._personal]
        unknown = self._checker.unknown(check_list)
        if not unknown or self._cancelled:
            self.done.emit(self._generation, [])
            return

        newlines: list[int] = []
        pos = 0
        lines_list = text.split('\n')
        last_idx = len(lines_list) - 1
        for i, line in enumerate(lines_list):
            pos += len(line)
            if i < last_idx:
                newlines.append(pos)
            pos += 1

        result: list[tuple[int, int, int, int]] = []
        for start, end, word in positions:
            if self._cancelled:
                return
            if word not in unknown:
                continue
            line_s = bisect.bisect_right(newlines, start)
            col_s  = start - (newlines[line_s - 1] + 1 if line_s > 0 else 0)
            # `end` è esclusivo: una parola che finisce subito prima di un
            # a capo appartiene ancora alla riga precedente.
            line_e = bisect.bisect_right(newlines, end - 1)
            col_e  = end - (newlines[line_e - 1] + 1 if line_e > 0 else 0)
            result.append((line_s + self._base_line, col_s,
                           line_e + self._base_line, col_e))

        if not self._cancelled:
            self.done.emit(self._generation, result)


# ─── Risoluzione asincrona riferimenti/citazioni LaTeX ───────────────────────

# I worker possono sopravvivere alla chiusura del tab: tenerli referenziati
# finché non terminano evita di distruggere un QThread ancora in esecuzione.
_ACTIVE_SEMANTIC_WORKERS: set = set()
_ACTIVE_HOVER_WORKERS: set = set()


class _LatexSemanticWorker(SafeQThread):
    """Risolve label/ref/citazione in background.

    ``analyze_label_references`` e la ricerca BibTeX leggono l'intero progetto
    (anche file inclusi): eseguirle sul thread GUI a ogni hover, Ctrl+clic o
    tasto destro bloccava l'editor sui progetti grandi.
    """

    done = pyqtSignal(int, object)  # generation, (path, line, column, kind, key) | None

    def __init__(self, generation: int, kind: str, key: str, text: str, path):
        super().__init__(None)
        self._gen = generation
        self._kind = kind
        self._key = key
        self._text = text
        self._path = path
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        info = None
        try:
            from editor.latex_support import LaTeXSupport
            if self._kind in {"label", "reference"}:
                analysis = LaTeXSupport.analyze_label_references(
                    self._text, self._path)
                target = next(
                    (item for item in analysis["definitions"]
                     if item["key"] == self._key),
                    None,
                )
                if target is not None:
                    info = (
                        target.get("file"), target["line"], target["column"],
                        self._kind, self._key,
                    )
                else:
                    info = (None, None, None, self._kind, self._key)
            elif self._kind == "citation":
                target = LaTeXSupport.find_bibtex_entry(
                    self._key, self._path, self._text)
                if target is not None:
                    info = (target[0], target[1], target[2],
                            self._kind, self._key)
                else:
                    info = (None, None, None, self._kind, self._key)
        except Exception:
            info = None
        if not self._cancelled:
            self.done.emit(self._gen, info)


def _resolve_hover_image_path(reference, file_path, current_text=""):
    r"""Versione libera di ``_resolve_hover_image`` (usabile da un worker).

    Cerca accanto a ``file_path``, nella radice del progetto e nelle
    directory ``\graphicspath``; senza estensione prova i formati noti.
    ``current_text`` è lo snapshot del buffer, usato solo quando il file
    corrente è anche la radice (per le \graphicspath non salvate)."""
    if not file_path:
        return None
    file_path = Path(file_path)
    base_dirs = [file_path.parent]
    if file_path.suffix.lower() in {".tex", ".ltx", ".latex"}:
        try:
            from core.latex_project import LatexProjectContext, read_cached_text
            from core.latex_references import graphicspath_dirs
            root = LatexProjectContext(file_path).root
            if root.parent not in base_dirs:
                base_dirs.append(root.parent)
            content = current_text if root == file_path else read_cached_text(root)
            for item in graphicspath_dirs(content or ""):
                directory = (root.parent / item).expanduser()
                try:
                    directory = directory.resolve()
                except OSError:
                    continue
                if directory.is_dir() and directory not in base_dirs:
                    base_dirs.append(directory)
        except Exception:
            pass
    reference = str(reference or "").strip()
    if not reference:
        return None
    for base in base_dirs:
        candidate = (base / reference).expanduser()
        options = [candidate]
        if candidate.suffix.lower() not in _HOVER_IMAGE_EXTENSIONS:
            options.extend(Path(f"{candidate}{ext}") for ext in _HOVER_IMAGE_EXTENSIONS)
        for option in options:
            try:
                if option.is_file():
                    return option
            except OSError:
                continue
    return None


# ─── Rendering asincrono dell'hover (immagini/PDF/formule) ────────────────────

class _HoverImageReady(Exception):
    """Flusso interno al worker: immagine già pronta (cache) o annullato."""


class _HoverRenderWorker(SafeQThread):
    """Prepara QImage per il tooltip senza bloccare il thread GUI."""

    done = pyqtSignal(int, object)  # generation, QImage | None

    def __init__(self, generation: int, kind: str, payload):
        super().__init__(None)
        self._gen = generation
        self._kind = kind
        self._payload = payload
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        image = None
        try:
            from PyQt6.QtCore import Qt
            from PyQt6.QtGui import QImage, QImageReader

            if self._kind == "image_resolve":
                # Risoluzione path (graphicspath/progetto) fuori dal GUI thread.
                ref, fp, snapshot = self._payload
                resolved = _resolve_hover_image_path(ref, fp, snapshot or "")
                if resolved is None:
                    if not self._cancelled:
                        self.done.emit(self._gen, None)
                    return
                self._kind = "pdf" if resolved.suffix.lower() == ".pdf" else "image"
                self._payload = str(resolved)
            elif self._kind == "math_resolve":
                # Macro di progetto + normalizzazione fuori dal GUI thread,
                # poi stesso rendering del kind "math" (con cache nel worker).
                raw, fp, snapshot, color = self._payload
                from core.latex_math import (
                    collect_project_math_macros,
                    normalize_math_for_mathtext,
                )
                macros = collect_project_math_macros(fp, snapshot or "")
                formula = normalize_math_for_mathtext(raw, macros) or None
                if not formula:
                    if not self._cancelled:
                        self.done.emit(self._gen, None)
                    return
                self._kind = "math"
                self._payload = (formula, color)

            if self._kind == "image":
                reader = QImageReader(str(self._payload))
                size = reader.size()
                if size.isValid() and (
                        size.width() > 350 or size.height() > 250):
                    reader.setScaledSize(size.scaled(
                        350, 250,
                        Qt.AspectRatioMode.KeepAspectRatio,
                    ))
                image = reader.read()
            elif self._kind == "pdf":
                import fitz
                doc = fitz.open(str(self._payload))
                try:
                    page = doc.load_page(0)
                    pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5))
                    image = QImage(
                        bytes(pix.samples), pix.width, pix.height,
                        pix.stride, QImage.Format.Format_RGB888,
                    ).copy()
                finally:
                    doc.close()
                if (image is not None and not image.isNull()
                        and (image.width() > 350 or image.height() > 250)):
                    image = image.scaled(
                        350, 250,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
            elif self._kind == "math":
                formula, color = self._payload
                _cached = _MATH_HOVER_CACHE.get((formula, color))
                if _cached is not None and not _cached.isNull():
                    image = _cached
                    raise _HoverImageReady
                import io

                with _MATH_RENDER_LOCK:
                    if self._cancelled:
                        raise _HoverImageReady
                    from matplotlib.backends.backend_agg import FigureCanvasAgg
                    from matplotlib.figure import Figure

                    figure = Figure(figsize=(0.01, 0.01))
                    FigureCanvasAgg(figure)
                    figure.text(
                        0, 0, f"${formula}$", fontsize=16,
                        color=color, ha="center", va="center",
                    )
                    buffer = io.BytesIO()
                    figure.savefig(
                        buffer, format="png", dpi=150,
                        bbox_inches="tight", pad_inches=0.1,
                        transparent=True,
                    )
                    data = buffer.getvalue()
                image = QImage.fromData(data, "PNG")
                if image is not None and not image.isNull():
                    if len(_MATH_HOVER_CACHE) >= _MATH_HOVER_CACHE_MAX:
                        _MATH_HOVER_CACHE.pop(next(iter(_MATH_HOVER_CACHE)))
                    _MATH_HOVER_CACHE[(formula, color)] = image
        except _HoverImageReady:
            pass
        except Exception:
            image = None
        if not self._cancelled:
            self.done.emit(self._gen, image)


# ─── Utilità conversione testo → tabella ──────────────────────────────────────

def _detect_table_delimiter(lines: list[str]) -> str | None:
    """Ritorna il delimitatore più probabile tra colonne, o None se il testo non è tabulare.

    TAB: bastano 2 righe con ≥2 colonne non-vuote dopo lo split (numero variabile di tab
    per riga è normale nell'allineamento visivo).

    Pipe/semicolon/comma: almeno 1/3 delle righe con conteggio coerente.

    Spazi multipli: almeno 1/3 delle righe con ≥1 gruppo di spazi coerente.
    """
    # TAB — soglia assoluta bassa: bastano 2 righe "tabulari"
    tab_lines = [l for l in lines if "\t" in l]
    if len(tab_lines) >= 2:
        cols_counts = [len([p for p in l.split("\t") if p.strip()]) for l in tab_lines]
        if all(c >= 2 for c in cols_counts):
            return "\t"

    min_lines = max(2, len(lines) // 3)

    for delim in ("|", ";", ","):
        counts = [line.count(delim) for line in lines]
        nonzero = [c for c in counts if c > 0]
        if len(nonzero) >= min_lines and min(nonzero) == max(nonzero):
            return delim

    counts = [len(re.findall(r"  +", line.rstrip())) for line in lines]
    nonzero = [c for c in counts if c > 0]
    if len(nonzero) >= min_lines and max(nonzero) - min(nonzero) <= 1:
        return "  "

    return None


def _parse_tabular_text(text: str):
    """
    Prova a interpretare il testo come tabella.
    Restituisce list[list[str]] (tutte le righe, già paddate a n_cols) o None.
    - Include TUTTE le righe non vuote (quelle senza delimitatore primario vengono
      trattate come riga a colonna singola + celle vuote, o tentano il fallback spazi).
    - Il chiamante decide quale riga usare come intestazione.
    """
    raw_lines = [l for l in text.splitlines() if l.strip()]
    if len(raw_lines) < 2:
        return None
    delim = _detect_table_delimiter(raw_lines)
    if delim is None:
        return None

    def split_line(line: str) -> list[str]:
        if delim == "\t":
            parts = [p.strip() for p in line.split("\t") if p.strip()]
            if len(parts) >= 2:
                return parts
            # fallback spazi per righe miste (es. allineate con spazi invece di tab)
            space_parts = [p.strip() for p in re.split(r"  +", line.strip()) if p.strip()]
            return space_parts if len(space_parts) >= 2 else [line.strip()]
        if delim == "  ":
            parts = [p.strip() for p in re.split(r"  +", line.strip()) if p.strip()]
            return parts if parts else [line.strip()]
        parts = [p.strip() for p in line.split(delim)]
        return [c for c in parts if c] if delim == "|" else parts

    rows = [split_line(l) for l in raw_lines]
    # Scarta righe separatore tipo |---|---|  o  ====  ---
    rows = [r for r in rows if not all(re.fullmatch(r"[-:=\s|]+", c) for c in r)]
    if not rows:
        return None
    n_cols = max(len(r) for r in rows)
    if n_cols < 2:
        return None
    # Padda righe con meno colonne (righe senza marcatore → cella vuota)
    rows = [r + [""] * (n_cols - len(r)) for r in rows]
    return rows


def _build_md_table(headers: list[str], data: list[list[str]]) -> str:
    def esc(s: str) -> str:
        return str(s).replace("|", "\\|").replace("\n", " ")

    widths = [max(3, len(esc(h))) for h in headers]
    for row in data:
        for i in range(len(headers)):
            widths[i] = max(widths[i], len(esc(row[i] if i < len(row) else "")))

    def pad(s: str, w: int) -> str:
        return esc(s).ljust(w)

    header_line = "| " + " | ".join(pad(h, widths[i]) for i, h in enumerate(headers)) + " |"
    sep_line    = "|" + "|".join("-" * (w + 2) for w in widths) + "|"
    rows = ["| " + " | ".join(pad(row[i] if i < len(row) else "", widths[i])
                               for i in range(len(headers))) + " |"
            for row in data]
    return "\n".join([header_line, sep_line] + rows)


def _build_tabularx_table(headers: list[str], data: list[list[str]]) -> str:
    _TEX = str.maketrans({"&": "\\&", "%": "\\%", "$": "\\$", "#": "\\#",
                           "_": "\\_", "{": "\\{", "}": "\\}", "~": "\\textasciitilde{}",
                           "^": "\\textasciicircum{}", "\\": "\\textbackslash{}"})

    def esc(s: str) -> str:
        return str(s).translate(_TEX)

    n = len(headers)
    col_spec   = "X" * n if n else "X"
    header_row = " & ".join(f"\\textbf{{{esc(h)}}}" for h in headers) + " \\\\"
    rows_lines = [" & ".join(esc(row[i] if i < len(row) else "") for i in range(n)) + " \\\\"
                  for row in data]
    return "\n".join([
        "% Richiede: \\usepackage{tabularx,booktabs}",
        "\\begin{table}[htbp]",
        "\\centering",
        f"\\begin{{tabularx}}{{\\textwidth}}{{{col_spec}}}",
        "\\toprule",
        header_row,
        "\\midrule",
        *rows_lines,
        "\\bottomrule",
        "\\end{tabularx}",
        "\\caption{}",
        "\\label{tab:}",
        "\\end{table}",
    ])


def _split_rows_for_table(all_rows: list[list[str]], first_row_is_header: bool):
    """Restituisce (headers, data) a partire da tutte le righe parsed."""
    if first_row_is_header:
        return all_rows[0], all_rows[1:]
    n = max(len(r) for r in all_rows)
    headers = [str(i + 1) for i in range(n)]
    return headers, all_rows


# ─── Costanti ─────────────────────────────────────────────────────────────────

# Sopra questa dimensione QScintilla diventa percepibilmente lento per tasto.
_FAST_TYPING_MIN_BYTES = 512 * 1024
# Tutti i bit presenti nelle notifiche di inserimento/cancellazione: la maschera
# passa una notifica se anche uno solo coincide. Restano attive le altre (fold,
# marker, indicatori), mentre savepoint e charadded non dipendono dalla maschera.
_TEXT_EDIT_EVENT_BITS = 0x3DF3
# Rete di sicurezza contro il popup di completamento che resta sullo schermo:
# si rinnova a ogni aggiornamento della lista e chiude la lista dopo una pausa.
_USER_LIST_POPUP_TIMEOUT_MS = 8000


class LineEnding(Enum):
    LF   = "\n"       # Unix / Linux / FreeBSD
    CRLF = "\r\n"     # Windows
    CR   = "\r"       # vecchio Mac (raro)

    @classmethod
    def detect(cls, text: str) -> "LineEnding":
        """Sceglie il line ending predominante.

        La vecchia implementazione restituiva CRLF se ne esisteva anche uno
        solo: un file quasi tutto LF con una riga incollata da Windows veniva
        riscritto interamente in CRLF al salvataggio.
        """
        crlf = text.count("\r\n")
        cr = text.count("\r") - crlf
        lf = text.count("\n") - crlf
        if crlf == 0 and cr == 0 and lf == 0:
            return cls.LF
        if crlf >= cr and crlf >= lf:
            return cls.CRLF
        if cr > lf:
            return cls.CR
        return cls.LF

    def label(self) -> str:
        return {
            LineEnding.LF:   "LF",
            LineEnding.CRLF: "CRLF",
            LineEnding.CR:   "CR",
        }[self]

    def to_qsci(self) -> QsciScintilla.EolMode:
        return {
            LineEnding.LF:   QsciScintilla.EolMode.EolUnix,
            LineEnding.CRLF: QsciScintilla.EolMode.EolWindows,
            LineEnding.CR:   QsciScintilla.EolMode.EolMac,
        }[self]


# Margini Scintilla
MARGIN_LINE_NUMBERS = 0
MARGIN_FOLD         = 1
MARGIN_SYMBOLS      = 2
MARGIN_GIT          = 3   # Git gutter (righe aggiunte/modificate/rimosse)

# Marker Scintilla
MARKER_BOOKMARK = 0   # cerchio blu per bookmark
MARKER_GIT_ADD  = 1   # rettangolo verde  — riga aggiunta vs HEAD
MARKER_GIT_MOD  = 2   # rettangolo arancione — riga modificata vs HEAD
MARKER_GIT_DEL  = 3   # rettangolo rosso  — riga rimossa vs HEAD

# Indicatori di evidenziazione (Find/Replace usa 0-7)
INDICATOR_FIND      = 0
INDICATOR_MARK1     = 1
INDICATOR_MARK2     = 2
INDICATOR_MARK3     = 3
INDICATOR_MARK4     = 4
INDICATOR_SMART_HL  = 5   # Smart Highlight: parola sotto cursore
INDICATOR_SPELL     = 6   # Sottolineatura a zig-zag rossa per errori ortografici
INDICATOR_FIND_LINE = 7   # Evidenziazione riga intera durante la navigazione risultati
INDICATOR_LATEX_COL = 8   # Warning colonne tabella LaTeX (squiggly rosso)
INDICATOR_LANGUAGETOOL = 9 # Errori grammaticali LanguageTool (squiggly ambra)

# ─── EditorWidget ─────────────────────────────────────────────────────────────

class EditorWidget(QsciScintilla):
    """
    Widget editor principale. Emette segnali per aggiornare
    statusbar, tab title, e altri moduli.
    """

    # ── Segnali ──────────────────────────────────────────────────────────────
    modified_changed   = pyqtSignal(bool)        # documento modificato/salvato
    save_finished      = pyqtSignal(bool, str)   # ok, error message
    document_revision_changed = pyqtSignal(int)
    cursor_changed     = pyqtSignal(int, int)    # riga, colonna (1-based)
    encoding_changed   = pyqtSignal(str)         # es. "UTF-8"
    line_ending_changed = pyqtSignal(str)        # "LF" / "CRLF" / "CR"
    selection_changed_info = pyqtSignal(int, int, int) # chars, righe, byte
    zoom_changed       = pyqtSignal(int)         # livello zoom corrente
    overwrite_changed  = pyqtSignal(bool)        # modalità inserimento/sovrascrittura
    language_changed   = pyqtSignal(str)         # es. "Python", "LaTeX"
    lsp_hover_requested  = pyqtSignal(int, int)  # line, col (0-based) — per hover LSP
    context_menu_requested = pyqtSignal(object)  # QMenu — plugin possono aggiungere voci
    # QScintilla's showUserList() can dereference a null QScreen on Qt/X11.
    # Completion clients use this Qt-only signal instead of the native signal.
    user_list_activated = pyqtSignal(int, str)
    # L'utente ha chiuso esplicitamente il completamento (Esc, frecce, click):
    # le risposte asincrone ancora in volo non devono riaprirlo.
    user_list_dismissed = pyqtSignal()
    # La lista è stata chiusa per qualunque motivo (anche timeout/focus/scroll):
    # annulla sempre le richieste in volo, senza spegnere i suggerimenti.
    user_list_closed = pyqtSignal()
    paste_clipboard_image_requested = pyqtSignal()  # incolla immagine clipboard come LaTeX
    latex_image_drop_requested = pyqtSignal(object)  # file immagine trascinato su LaTeX
    markdown_image_drop_requested = pyqtSignal(object)  # file immagine trascinato su Markdown
    vim_mode_changed = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)

        # Stato documento
        from config.settings import Settings
        settings = Settings.instance()
        default_encoding = settings.get("file/default_encoding", "UTF-8")
        # FileManager uses the display form below for a UTF-8 BOM encoding.
        self._encoding: str = (
            "UTF-8 BOM" if default_encoding == "UTF-8-BOM" else default_encoding
        )
        self._write_bom: bool = default_encoding == "UTF-8-BOM"
        self._line_ending: LineEnding = LineEnding.LF
        self._file_path: Path | None = None
        self._document_revision: int = 0
        self._disk_signature: tuple[int, int, int] | None = None
        self._save_in_progress: bool = False
        self._read_only_forced: bool = False
        self._zoom_level: int  = 0
        self._overwrite: bool  = False
        self._show_line_numbers: bool = True
        self._paged_line_offset: int | None = None
        self._smart_highlight_enabled: bool = Settings.instance().get(
            "editor/smart_highlight_enabled", True
        )
        self._autoclose_enabled: bool = Settings.instance().get(
            "editor/autoclose", True
        )
        self._plain_text_mode: bool = False
        self._saved_language: str = ""
        self._auto_indent_paste: bool = False
        self._typewriter_mode: bool = False
        self._in_paste: bool = False         # True durante incolla: sopprime SCN_CHARADDED
        self._tabstops: list = []            # [(n, abs_pos, default_len)] navigazione snippet
        self._tabstop_index: int = 0
        self._smart_hl_word: str = ""           # cache: evita regex se parola invariata
        self._smart_hl_text_len: int = 0         # lunghezza testo all'ultimo highlight
        self._smart_hl_range: tuple[int, int] | None = None
        # Caricamento differito (ripristino sessione): il tab esiste con il suo
        # file_path ma il contenuto non è ancora stato letto dal disco. Viene
        # caricato alla prima attivazione del tab (o on-demand dalle operazioni
        # bulk come Trova in tutti i file). Vedi MainWindow._load_deferred.
        self._deferred_load: bool = False
        self._pending_cursor: tuple[int, int] | None = None
        self._silent_edit: dict | None = None
        self._fast_typing = self._fast_typing_setting()
        # Wrap da riapplicare alla prima visualizzazione (editor nascosto).
        self._pending_wrap_restore = None
        self._smart_hl_timer: QTimer = QTimer(self)
        self._smart_hl_timer.setSingleShot(True)
        self._smart_hl_timer.setInterval(600)    # 600ms: bilancia reattività e costo CPU
        self._smart_hl_timer.timeout.connect(self._do_smart_highlight)

        # Durante il trascinamento della selezione selectedText() copia tutto
        # il testo scelto. Rimandiamo il conteggio per non farlo a ogni pixel.
        self._selection_info_timer = QTimer(self)
        self._selection_info_timer.setSingleShot(True)
        self._selection_info_timer.setInterval(100)
        self._selection_info_timer.timeout.connect(self._emit_selection_info)

        # Accessibilità - screen reader (NVDA/JAWS/Narrator)
        self.setAccessibleName("Editor — Nessun file")
        self.setAccessibleDescription("Editor di testo con syntax highlighting")

        # --- SPELL CHECKER ---
        self._spell_checker = None
        self._spell_lang: str = ""
        self._spell_personal: set[str] = set()  # parole accettate per questa sessione ("ignora tutto" + dizionario permanente ricaricato all'attivazione)
        self._spell_timer = QTimer(self)
        self._spell_timer.setSingleShot(True)
        self._spell_timer.setInterval(1000)
        self._spell_timer.timeout.connect(self._do_spell_check)
        self._spell_text_hash: int = 0
        self._spell_worker: _SpellWorker | None = None
        self._spell_gen: int = 0
        self._spell_check_range: tuple[int, int] | None = None
        self._spell_marked_range: tuple[int, int] | None = None
        self._old_spell_workers: set = set()
        self._semantic_worker: _LatexSemanticWorker | None = None
        self._old_semantic_workers: list = []
        self._semantic_gen: int = 0
        self._hover_render_worker: _HoverRenderWorker | None = None
        self._old_hover_render_workers: list = []
        self._hover_render_gen: int = 0
        self.textChanged.connect(self._on_spell_text_changed)
        self.textChanged.connect(self._on_document_changed)
        self.verticalScrollBar().valueChanged.connect(
            lambda _value: self._spell_timer.start() if self._spell_checker else None
        )
        # --- FINE SPELL CHECKER ---

        # --- HOVER POPUP: rete di sicurezza anti-persistenza ---
        # SCN_DWELLEND di Scintilla non scatta sempre (es. il mouse esce dal
        # widget senza un move interno, o la finestra perde il focus), quindi
        # il popup andrebbe chiuso comunque dopo un tempo massimo.
        # Preview formula inline al cursore (debounce dopo la pausa di digitazione)
        self._inline_math_timer = QTimer(self)
        self._inline_math_timer.setSingleShot(True)
        self._inline_math_timer.setInterval(700)
        self._inline_math_timer.timeout.connect(self._show_inline_math_preview)
        self._hover_popup_timer = QTimer(self)
        self._hover_popup_timer.setSingleShot(True)
        self._hover_popup_timer.setInterval(8000)
        self._hover_popup_timer.timeout.connect(self._hide_hover_popup)

        # Do not use QScintilla's native user-list popup.  It is created lazily
        # by the methods below and is deliberately kept separate from the
        # editor's hover popup state.
        self._user_list_popup: QListWidget | None = None
        self._user_list_id: int = 0
        # Il completamento non deve restare aperto all'infinito: la lista si
        # chiude da sola dopo una pausa, quando il cursore cambia riga, al
        # click nell'editor, con Esc/frecce o quando la finestra perde focus.
        self._user_list_timer = QTimer(self)
        self._user_list_timer.setSingleShot(True)
        self._user_list_timer.setInterval(_USER_LIST_POPUP_TIMEOUT_MS)
        self._user_list_timer.timeout.connect(self._on_user_list_timeout)
        self._user_list_anchor_line: int = -1
        self._user_list_text_key: str = ""
        self._user_list_showing: bool = False
        # Undo/redo, paste, replace-all e altre modifiche programmatiche non
        # emettono SCN_CHARADDED: la lista di completamento va chiusa anche qui.
        self.textChanged.connect(self._on_text_changed_completion)
        app = QApplication.instance()
        if app is not None:
            app.focusChanged.connect(self._on_app_focus_changed)
        # Ctrl+Spazio: completamento manuale anche con prefisso vuoto.
        self._completion_shortcut = QShortcut(
            QKeySequence("Ctrl+Space"), self
        )
        self._completion_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self._completion_shortcut.activated.connect(
            self._trigger_manual_completion
        )

        # Multi-cursore (Ctrl+D, Ctrl+Shift+D, Ctrl+Alt+↑/↓, …)
        from editor.multicursor import MultiCursorManager
        self._multicursor = MultiCursorManager(self)
        from editor.vim_mode import VimMode
        self._vim_mode = VimMode(self, settings.get("editor/vim_mode_enabled", False))
        self._vim_mode.mode_changed.connect(self.vim_mode_changed)

        # Sincronizzazione nome \begin{X}/\end{X}: quando il cursore lascia
        # l'argomento di uno dei due dopo averlo modificato, l'altro capo
        # della coppia viene rinominato di conseguenza. Vedi _on_cursor_env_rename.
        self._env_rename_watch: dict | None = None
        self._env_rename_committing: bool = False

        self._setup_base()
        self._setup_margins()
        self._setup_indicators()
        self._setup_caret()
        self._setup_selection()
        self._setup_connections()

        self.apply_indentation_preferences(
            settings.get("editor/tab_width", 4),
            settings.get("editor/use_tabs", False),
            settings.get("editor/auto_indent", True),
        )
        try:
            self.set_line_ending(LineEnding[settings.get("file/default_line_ending", "LF")])
        except KeyError:
            self.set_line_ending(LineEnding.LF)

        # Font default da piattaforma
        self.set_font_family(get_preferred_monospace_font(), 11)

    # ── Setup ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _fast_typing_setting() -> bool:
        if os.environ.get("QT_LINUX_ACCESSIBILITY_ALWAYS_ON") == "1":
            return False  # tecnologia assistiva richiesta esplicitamente
        try:
            from config.settings import Settings
            return bool(Settings.instance().get("editor/fast_typing", True))
        except Exception:
            return True

    def _setup_base(self) -> None:
        """Configurazione base comportamento editor."""
        # Indentazione
        self.setIndentationsUseTabs(False)
        self.setTabWidth(4)
        self.setAutoIndent(True)
        self.setBackspaceUnindents(True)
        self.setTabIndents(True)
        self.setIndentationGuides(True)

        # Wrap
        self.setWrapMode(QsciScintilla.WrapMode.WrapNone)
        self.setWrapVisualFlags(
            QsciScintilla.WrapVisualFlag.WrapFlagByText,
            QsciScintilla.WrapVisualFlag.WrapFlagNone
        )

        # EOL
        self.setEolMode(LineEnding.LF.to_qsci())
        self.setEolVisibility(False)

        # Whitespace
        self.setWhitespaceVisibility(
            QsciScintilla.WhitespaceVisibility.WsInvisible
        )
        self.setWhitespaceSize(2)

        # Encoding interno Scintilla — sempre UTF-8, la conversione
        # a/da encoding del file è gestita da file_manager.py
        self.setUtf8(True)

        # Selezione rettangolare con Alt+Drag e Alt+Shift+frecce
        self.SendScintilla(
            QsciScintilla.SCI_SETMOUSESELECTIONRECTANGULARSWITCH, True
        )
        # SCVS_RECTANGULARSELECTION = 1 — abilita la selezione rettangolare
        # anche da tastiera (Alt+Shift+frecce), come in Notepad++ e TeXstudio
        self.SendScintilla(QsciScintilla.SCI_SETVIRTUALSPACEOPTIONS, 1)

        # Brace matching
        self.setBraceMatching(QsciScintilla.BraceMatch.SloppyBraceMatch)

        # Scroll beyond last line
        self.SendScintilla(QsciScintilla.SCI_SETENDATLASTLINE, False)

        # Autocompletamento (configurato da autocomplete.py).
        # Il popup automatico di QScintilla può dereferenziare uno schermo
        # nullo durante la digitazione (Qt 6/QScintilla su alcune sessioni
        # X11), causando un SIGSEGV nativo in QScreen::availableGeometry().
        # Lasciamo disponibile il completamento esplicito (Ctrl+Spazio), ma
        # disabilitiamo l'apertura automatica del popup nativo: il manager usa
        # una lista Qt scorrevole più sicura.
        self.setAutoCompletionThreshold(0)
        self.setAutoCompletionCaseSensitivity(False)
        self.setAutoCompletionReplaceWord(False)
        self.setAutoCompletionUseSingle(
            QsciScintilla.AutoCompletionUseSingle.AcusNever
        )

    def _setup_margins(self) -> None:
        """Configura i margini: numeri di riga, fold, simboli."""
        # Margine numeri di riga
        self.setMarginType(MARGIN_LINE_NUMBERS,
                           QsciScintilla.MarginType.NumberMargin)
        self.setMarginWidth(MARGIN_LINE_NUMBERS, "00000")
        self.setMarginsForegroundColor(QColor("#858585"))
        self.setMarginsBackgroundColor(QColor("#1e1e1e"))

        # Margine fold (configurato da folding.py)
        self.setMarginType(MARGIN_FOLD,
                           QsciScintilla.MarginType.SymbolMarginDefaultForegroundColor)
        self.setMarginWidth(MARGIN_FOLD, 14)
        self.setMarginSensitivity(MARGIN_FOLD, True)
        self.setFolding(QsciScintilla.FoldStyle.PlainFoldStyle, MARGIN_FOLD)

        # Margine simboli (bookmark, errori build)
        self.setMarginType(MARGIN_SYMBOLS,
                           QsciScintilla.MarginType.SymbolMargin)
        self.setMarginWidth(MARGIN_SYMBOLS, 14)
        self.setMarginSensitivity(MARGIN_SYMBOLS, True)
        # Senza una marker mask esplicita questo margine non mostra NESSUN
        # marker (mask di default = 0): Scintilla, non potendo disegnare
        # l'icona in alcun margine, ripiega colorando l'INTERA riga di testo
        # con lo sfondo del marker (es. i warning colonne tabella LaTeX
        # coloravano tutta la riga invece di un piccolo triangolo nel gutter).
        # Riserva a questo margine tutti i marker tranne quelli di fold
        # (bit 25-31, riservati da Scintilla) e quelli del Git Gutter.
        _fold_mask = 0xFE000000  # bit 25-31, usati da setFolding
        _git_mask  = (1 << MARKER_GIT_ADD) | (1 << MARKER_GIT_MOD) | (1 << MARKER_GIT_DEL)
        self.setMarginMarkerMask(MARGIN_SYMBOLS, ~(_fold_mask | _git_mask) & 0xFFFFFFFF)

        # Marker bookmark: cerchio pieno
        self.markerDefine(QsciScintilla.MarkerSymbol.Circle, MARKER_BOOKMARK)
        self.setMarkerBackgroundColor(QColor("#4ec9b0"), MARKER_BOOKMARK)
        self.setMarkerForegroundColor(QColor("#1e1e1e"), MARKER_BOOKMARK)
        self.marginClicked.connect(self._on_margin_clicked)

        # Margine Git Gutter (larghezza 4px, nascosto finché non ci sono diff)
        self.setMarginType(MARGIN_GIT, QsciScintilla.MarginType.SymbolMarginDefaultForegroundColor)
        self.setMarginWidth(MARGIN_GIT, 0)
        self.setMarginSensitivity(MARGIN_GIT, False)
        self.setMarginMarkerMask(MARGIN_GIT, _git_mask)

        # Marker Git Gutter: rettangoli colorati a tutta altezza
        self.markerDefine(QsciScintilla.MarkerSymbol.FullRectangle, MARKER_GIT_ADD)
        self.setMarkerBackgroundColor(QColor("#2ea043"), MARKER_GIT_ADD)
        self.markerDefine(QsciScintilla.MarkerSymbol.FullRectangle, MARKER_GIT_MOD)
        self.setMarkerBackgroundColor(QColor("#d29922"), MARKER_GIT_MOD)
        self.markerDefine(QsciScintilla.MarkerSymbol.FullRectangle, MARKER_GIT_DEL)
        self.setMarkerBackgroundColor(QColor("#f85149"), MARKER_GIT_DEL)

    def _setup_indicators(self) -> None:
        """Configura gli indicatori per Find/Replace e Mark."""
        # REGOLA: DrawUnder=True su TUTTI gli indicatori — il testo rimane sempre leggibile.
        # DrawUnder=False (default) disegna sopra il testo coprendolo.

        # Indicatore find (arancione pieno e marcato sotto il testo).
        # FullBox + alpha alto: la parola trovata risalta molto più di un
        # RoundBox tratteggiato semitrasparente.
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.FullBoxIndicator, INDICATOR_FIND
        )
        self.setIndicatorForegroundColor(QColor(255, 150, 0, 230), INDICATOR_FIND)
        try:
            # Bordo del box ancora più definito (outline opaco).
            self.setIndicatorOutlineColor(QColor(255, 110, 0, 255), INDICATOR_FIND)
        except Exception:
            pass
        self.setIndicatorDrawUnder(True, INDICATOR_FIND)

        # INDICATOR_MARK1 è usato dal Trova per evidenziare TUTTE le occorrenze
        # (highlight "secondario"), come fanno gli editor PRO (VS Code, Sublime,
        # Notepad++): tutte le occorrenze sono marcate, ma il match corrente
        # (INDICATOR_FIND, arancione pieno marcato) deve restare ben distinto.
        # Per questo MARK1 è un giallo più tenue con bordo definito: leggibile su
        # temi chiari e scuri, ma chiaramente "secondario" rispetto al corrente.
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.StraightBoxIndicator, INDICATOR_MARK1
        )
        self.setIndicatorForegroundColor(QColor(255, 215, 70, 140), INDICATOR_MARK1)
        try:
            self.setIndicatorOutlineColor(QColor(210, 160, 0, 200), INDICATOR_MARK1)
        except Exception:
            pass
        self.setIndicatorDrawUnder(True, INDICATOR_MARK1)

        # Indicatori Mark 2-4: StraightBox colorato SOTTO il testo
        mark_colors = [
            QColor(0, 200, 100, 180),   # verde
            QColor(100, 150, 255, 180), # blu
            QColor(255, 100, 100, 180), # rosso
        ]
        for i, color in enumerate(mark_colors):
            idx = INDICATOR_MARK2 + i
            self.indicatorDefine(
                QsciScintilla.IndicatorStyle.StraightBoxIndicator, idx
            )
            self.setIndicatorForegroundColor(color, idx)
            self.setIndicatorDrawUnder(True, idx)

        # Indicatore Smart Highlight: box arrotondato tenue (azzurro) sotto il
        # testo. Colore volutamente diverso dal giallo/arancione del Trova così
        # da NON confondere l'evidenziazione della parola sotto il cursore con i
        # risultati di ricerca.
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.RoundBoxIndicator, INDICATOR_SMART_HL
        )
        self.setIndicatorForegroundColor(QColor(100, 180, 255, 100), INDICATOR_SMART_HL)
        self.setIndicatorDrawUnder(True, INDICATOR_SMART_HL)

        # --- INIZIO SPELL CHECKER ---
        # Indicatore errori ortografici (ondina rossa SOTTO il testo)
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.SquiggleIndicator, INDICATOR_SPELL
        )
        self.setIndicatorForegroundColor(QColor(255, 0, 0), INDICATOR_SPELL)
        self.setIndicatorDrawUnder(True, INDICATOR_SPELL)
        # --- FINE SPELL CHECKER ---

        # Indicatore "riga del risultato" — usato quando si naviga un risultato
        # dal pannello Trova. Evidenzia l'INTERA riga così la riga di destinazione
        # salta all'occhio anche quando il caret-line del tema è troppo leggero.
        # Il colore è neutro (bianco/nero traslucido, non ambra) e dipende dal
        # tema: una tinta ambra fissa, sommata al caret-line scuro, produceva un
        # marrone/oliva che abbassava il contrasto coi token sintattici gialli/
        # arancioni dei temi scuri. set_find_line_indicator_theme() viene
        # richiamato anche da ThemeManager.apply_to_editor() ad ogni cambio tema.
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.StraightBoxIndicator, INDICATOR_FIND_LINE
        )
        self.setIndicatorDrawUnder(True, INDICATOR_FIND_LINE)
        self.set_find_line_indicator_theme(True)

        # Indicatore colonne tabella LaTeX: squiggly rosso sotto il testo
        # (evidenzia le colonne in eccesso nelle righe o nella specifica).
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.SquiggleIndicator, INDICATOR_LATEX_COL
        )
        self.setIndicatorForegroundColor(QColor(235, 50, 50), INDICATOR_LATEX_COL)
        self.setIndicatorDrawUnder(True, INDICATOR_LATEX_COL)

        # Indicatori LanguageTool: colore distinto sia dallo spell checker sia
        # dai warning LaTeX, mantenendo il testo sempre leggibile.
        self.indicatorDefine(
            QsciScintilla.IndicatorStyle.SquiggleIndicator, INDICATOR_LANGUAGETOOL
        )
        self.setIndicatorForegroundColor(QColor(220, 160, 40), INDICATOR_LANGUAGETOOL)
        self.setIndicatorDrawUnder(True, INDICATOR_LANGUAGETOOL)

    def _setup_caret(self) -> None:
        """Configura il cursore (caret)."""
        self.setCaretLineVisible(True)
        self.setCaretLineBackgroundColor(QColor("#2a2d2e"))
        self.setCaretForegroundColor(QColor("#aeafad"))
        self.setCaretWidth(2)
        # Mantiene l'evidenziazione della riga corrente anche quando l'editor
        # NON ha il focus: così, navigando da un pannello risultati (Trova /
        # Search PQ), la riga di destinazione resta visibile mentre il focus è
        # ancora sull'albero dei risultati.
        try:
            self.SendScintilla(QsciScintilla.SCI_SETCARETLINEVISIBLEALWAYS, 1)
        except Exception:
            pass

    def _setup_selection(self) -> None:
        """Configura colori di selezione."""
        self.setSelectionBackgroundColor(QColor("#264f78"))
        self.setSelectionForegroundColor(QColor("#ffffff"))

    def _setup_connections(self) -> None:
        """Connette i segnali Scintilla ai segnali pubblici del widget."""
        # Prima degli altri slot: chi reagisce a SCN_CHARADDED (autocompletamento,
        # supporto LaTeX) deve trovare textChanged già emesso e la maschera
        # ripristinata, come se la modifica fosse stata notificata normalmente.
        self.SCN_CHARADDED.connect(self._end_silent_edit)
        self.modificationChanged.connect(self._on_modification_changed)
        self.cursorPositionChanged.connect(self._on_cursor_position_changed)
        self.selectionChanged.connect(self._on_selection_changed)
        self.SCN_ZOOM.connect(self._on_zoom_changed)

        # Aggiorna larghezza margine numeri di riga al cambio testo
        self.linesChanged.connect(self._update_line_number_margin)

        # Smart Highlight: avvia il timer ad ogni scorrimento verticale
        self.verticalScrollBar().valueChanged.connect(
            lambda *_: self._smart_hl_timer.start() if self._smart_hl_word else None
        )

        self.userListActivated.connect(self._on_user_list_selection)
        self.user_list_activated.connect(self._on_user_list_selection)

        # --- INIZIO HOVER IMMAGINI ---
        try:
            # Imposta quanto tempo il mouse deve stare fermo prima di attivarsi (400 ms)
            self.SendScintilla(self.SCI_SETMOUSEDWELLTIME, 400)
            self.SCN_DWELLSTART.connect(self._on_dwell_start)
            self.SCN_DWELLEND.connect(self._on_dwell_end)
        except Exception as e:
            print(f"[Editor] Hover immagini non attivato: {e}")
        # --- FINE HOVER IMMAGINI ---

    # ── Slot interni ──────────────────────────────────────────────────────────

    # ── Modifiche senza notifiche per carattere ──────────────────────────────
    #
    # A ogni notifica di inserimento QScintilla esegue
    # QsciAccessibleScintillaBase::positionAsOffset(), che conta i caratteri dal
    # primo byte al cursore anche senza screen reader: costo O(posizione) per
    # tasto (~20 ms in fondo a 3 MB), o quadratico sulle modifiche multiple.
    # L'unico modo per evitarlo è non generare la notifica, ed emettere qui gli
    # stessi segnali a modifica conclusa.

    def _begin_silent_edit(self, from_position: int | None = None) -> bool:
        if self._silent_edit is not None:
            return False
        if from_position is None:
            from_position = self.SendScintilla(self.SCI_GETSELECTIONSTART)
        self._silent_edit = {
            "mask": self.SendScintilla(self.SCI_GETMODEVENTMASK),
            "length": self.SendScintilla(self.SCI_GETLENGTH),
            "lines": self.lines(),
            "position": from_position,
            "replaces": self.hasSelectedText() or self.overwriteMode(),
        }
        self._invalidate_lexer_from(from_position)
        self.SendScintilla(
            self.SCI_SETMODEVENTMASK,
            self._silent_edit["mask"] & ~_TEXT_EDIT_EVENT_BITS,
        )
        return True

    def _end_silent_edit(self, *_args) -> None:
        state = self._silent_edit
        if state is None:
            return
        self._silent_edit = None
        self.SendScintilla(self.SCI_SETMODEVENTMASK, state["mask"])
        length = self.SendScintilla(self.SCI_GETLENGTH)
        if not state["replaces"] and length == state["length"]:
            return  # nessuna modifica (es. Backspace a inizio documento)
        self._invalidate_lexer_from(state["position"])
        self.textChanged.emit()
        if self.lines() != state["lines"]:
            self.linesChanged.emit()

    def _invalidate_lexer_from(self, position: int) -> None:
        """Lo stile può essere richiesto prima di textChanged: niente cache vecchie."""
        lexer = self.lexer()
        if hasattr(lexer, "_invalidate_state_from"):
            lexer._bytes_cache = None
            lexer._invalidate_state_from(position)

    @contextmanager
    def bulk_edit(self):
        """Raggruppa molte modifiche: niente costo per notifica, un solo textChanged."""
        started = self._begin_silent_edit(0)
        if started:
            self._silent_edit["replaces"] = True
        try:
            yield
        finally:
            if started:
                self._end_silent_edit()

    def _fast_typing_applies(self, event) -> bool:
        if not self._fast_typing or self._silent_edit is not None:
            return False
        if self.SendScintilla(self.SCI_GETLENGTH) < _FAST_TYPING_MIN_BYTES:
            return False
        if (self.isReadOnly() or self.isListActive()
                or self.SendScintilla(self.SCI_GETSELECTIONS) > 1):
            return False
        modifiers = event.modifiers()
        if modifiers & (Qt.KeyboardModifier.ControlModifier
                        | Qt.KeyboardModifier.MetaModifier):
            return False
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Backspace,
                           Qt.Key.Key_Delete, Qt.Key.Key_Tab):
            return True
        text = event.text()
        return bool(text) and text.isprintable()

    def _on_modification_changed(self, modified: bool) -> None:
        self.modified_changed.emit(modified)

    def _on_document_changed(self) -> None:
        """Incrementa una revisione economica, senza ricopiare il documento."""
        self._document_revision += 1
        self.document_revision_changed.emit(self._document_revision)

    @property
    def document_revision(self) -> int:
        return self._document_revision

    def _on_cursor_position_changed(self, line: int, col: int) -> None:
        """Slot unico per tutti gli handler legati al movimento del cursore.

        Prima erano quattro connessioni separate allo stesso segnale; un solo
        dispatch Qt riduce l'overhead per ogni spostamento (frecce tenute
        premute, click ripetuti) e mantiene l'ordine di esecuzione invariato.
        """
        # Se il cursore lascia la riga su cui è nata la lista di completamento
        # (go-to-line, ricerca, click su un'altra riga, Invio…) la lista non è
        # più pertinente e va chiusa subito.
        if (self._user_list_popup is not None
                and self._user_list_anchor_line >= 0
                and line != self._user_list_anchor_line):
            self._hide_user_list_popup()
        self._on_cursor_changed(line, col)
        self._apply_typewriter_scroll(line, col)
        self._arm_inline_math_preview()
        self._on_cursor_env_rename(line, col)
        self._smart_hl_timer.start()

    def _on_cursor_changed(self, line: int, col: int) -> None:
        # Scintilla usa 0-based, emettiamo 1-based
        self.cursor_changed.emit(line + 1, col + 1)

    def _on_cursor_env_rename(self, line: int, col: int) -> None:
        """
        Se il cursore lascia l'argomento {nome} di un \\begin{...}/\\end{...}
        LaTeX che si stava modificando, sincronizza il nome sull'altro capo
        strutturale della coppia (es. modifichi \\begin{tabular} in
        \\begin{xltabular} e ci sposti via: \\end{tabular} diventa
        \\end{xltabular}). Attivo solo su file LaTeX e mentre non è già in
        corso un commit (altrimenti il riposizionamento del cursore dopo la
        sostituzione ritriggerebbe questa stessa logica)."""
        if self._env_rename_committing:
            return
        if getattr(self, "_current_language", "").lower() != "latex":
            self._env_rename_watch = None
            return

        try:
            from editor.latex_support import LaTeXSupport
            line_text = self.text(line)
            token = LaTeXSupport.env_token_at(line_text, col)
        except Exception:
            self._env_rename_watch = None
            return

        watch = self._env_rename_watch
        if (watch is not None and watch["line"] == line
                and token is not None and token["token_start"] == watch["token_start"]):
            return  # ancora dentro lo stesso argomento: niente da fare

        if watch is not None:
            self._commit_env_rename(watch)
            self._env_rename_watch = None

        if token is not None and token["name"].strip():
            self._env_rename_watch = {"line": line, **token}

    def _commit_env_rename(self, watch: dict) -> None:
        """Applica all'altro capo della coppia il nome corrente dell'argomento
        tracciato da `watch`, se è cambiato rispetto a quando il tracking è
        iniziato. Vedi _on_cursor_env_rename."""
        from editor.latex_support import LaTeXSupport
        line = watch["line"]
        try:
            current = LaTeXSupport.env_token_at(self.text(line), watch["name_start"])
        except Exception:
            return
        if current is None or current["token_start"] != watch["token_start"]:
            return  # la riga è cambiata: il token non è più quello tracciato

        new_name = current["name"]
        old_name = watch["name"]
        if not old_name.strip() or not new_name.strip() or new_name == old_name:
            return

        try:
            match = LaTeXSupport.find_structural_match(self.text(), line, watch["token_start"])
        except Exception:
            return
        if match is None:
            return
        m_line, m_start, m_end = match
        if self.text(m_line)[m_start:m_end] != old_name:
            return

        cur_line, cur_col = self.getCursorPosition()
        self._env_rename_committing = True
        try:
            self.beginUndoAction()
            self.setSelection(m_line, m_start, m_line, m_end)
            self.replaceSelectedText(new_name)
            self.endUndoAction()
        finally:
            # setSelection/replaceSelectedText spostano cursore e selezione
            # sull'altro capo della coppia: li ripristiniamo dove l'utente
            # li aveva lasciati (correggendo la colonna se la sostituzione
            # è avvenuta sulla stessa riga, prima della posizione corrente).
            if m_line == cur_line and m_start <= cur_col:
                cur_col = max(0, cur_col + len(new_name) - (m_end - m_start))
            self.setCursorPosition(cur_line, cur_col)
            self._env_rename_committing = False

    def _on_selection_changed(self) -> None:
        # selectedText() + encode() sono costosi per selezioni grandi: durante
        # il drag rimandiamo il calcolo finché la selezione non si stabilizza.
        if not self.hasSelectedText():
            self._selection_info_timer.stop()
            self.selection_changed_info.emit(0, 0, 0)
            return
        self._selection_info_timer.start()

    def _emit_selection_info(self) -> None:
        if not self.hasSelectedText():
            self.selection_changed_info.emit(0, 0, 0)
            return
        # Per selezioni grandi selectedText() duplica l'intero buffer scelto
        # solo per aggiornare la barra di stato. Le coordinate Scintilla sono
        # byte UTF-8 e permettono conteggi immediati; chars=-1 indica che il
        # numero esatto di caratteri non e' stato materializzato.
        start = self.SendScintilla(self.SCI_GETSELECTIONSTART)
        end = self.SendScintilla(self.SCI_GETSELECTIONEND)
        byte_count = abs(end - start)
        if byte_count > 1_000_000:
            line_from, _idx_from, line_to, _idx_to = self.getSelection()
            self.selection_changed_info.emit(-1, abs(line_to - line_from) + 1, byte_count)
            return
        text = self.selectedText()
        lines = text.count("\n") + 1
        self.selection_changed_info.emit(len(text), lines, byte_count)

    def _on_zoom_changed(self) -> None:
        level = self.SendScintilla(QsciScintilla.SCI_GETZOOM)
        self._zoom_level = level
        self.zoom_changed.emit(level)

    def _update_line_number_margin(self) -> None:
        """Adatta la larghezza del margine al numero di righe."""
        if not self._show_line_numbers:
            return
        if self._paged_line_offset is not None:
            self._render_paged_line_numbers()
            return
        lines = self.lines()
        digits = len(str(lines)) + 1
        # Ricalcola solo se il numero di cifre è effettivamente cambiato.
        needed_str = "0" * (digits + 1)
        if hasattr(self, '_margin_digits') and self._margin_digits == digits:
            return
        self._margin_digits = digits
        self.setMarginWidth(MARGIN_LINE_NUMBERS, needed_str)

    def set_paged_line_offset(self, offset: int | None) -> None:
        """Mostra numeri globali per la pagina corrente di un file paginato."""
        self._paged_line_offset = max(0, offset) if offset is not None else None
        if self._paged_line_offset is None:
            self.clearMarginText()
            self.setMarginType(
                MARGIN_LINE_NUMBERS, QsciScintilla.MarginType.NumberMargin
            )
            self._margin_digits = None
            self._update_line_number_margin()
            return
        self._render_paged_line_numbers()

    def _render_paged_line_numbers(self) -> None:
        """Renderizza il margine globale senza indicizzare l'intero file."""
        if not self._show_line_numbers:
            return
        line_count = self.lines()
        # Un file con una newline per byte renderebbe il margine piu costoso
        # della pagina stessa: in quel caso il pager mostra comunque la riga
        # globale iniziale e Scintilla mantiene la numerazione locale.
        if line_count > 200_000:
            self.clearMarginText()
            self.setMarginType(
                MARGIN_LINE_NUMBERS, QsciScintilla.MarginType.NumberMargin
            )
            self.setMarginWidth(MARGIN_LINE_NUMBERS, "000000")
            return

        self.setMarginType(
            MARGIN_LINE_NUMBERS, QsciScintilla.MarginType.TextMargin
        )
        self.clearMarginText()
        last_number = self._paged_line_offset + max(1, line_count)
        digits = len(str(last_number)) + 1
        self.setMarginWidth(MARGIN_LINE_NUMBERS, "0" * digits)
        for line in range(line_count):
            self.setMarginText(
                line, str(self._paged_line_offset + line + 1), 0
            )

    def _do_smart_highlight(self) -> None:
        """Evidenzia tutte le occorrenze della parola sotto il cursore.

        Ottimizzazioni:
        - Skip su file > 200 KB (testo lungo rende la regex costosa)
        - La cache _smart_hl_word viene invalidata confrontando anche la lunghezza
          del testo, così modifiche al testo forzano il ricalcolo anche se la
          parola corrente è rimasta la stessa (es. si aggiunge un'altra occorrenza)
        """
        if not self._smart_highlight_enabled:
            return
        if self.hasSelectedText():
            if self._smart_hl_word:
                self._clear_smart_highlight()
                self._smart_hl_word = ""
                self._smart_hl_text_len = 0
            return
        line, col = self.getCursorPosition()
        word = self.wordAtLineIndex(line, col)
        if not word or len(word) < 2:
            if self._smart_hl_word:
                self._clear_smart_highlight()
                self._smart_hl_word = ""
                self._smart_hl_text_len = 0
            return

        # Non evidenziare se il cursore è sul bordo destro o sinistro della parola.
        line_text = self.text(line)
        char_right = line_text[col] if col < len(line_text) else ""
        char_left  = line_text[col - 1] if col > 0 else ""
        right_is_word = char_right.isalnum() or char_right == "_"
        left_is_word  = char_left.isalnum()  or char_left  == "_"
        if (left_is_word and not right_is_word) or (right_is_word and not left_is_word):
            if self._smart_hl_word:
                self._clear_smart_highlight()
                self._smart_hl_word = ""
                self._smart_hl_text_len = 0
            return

        # Controlla lunghezza PRIMA di copiare il testo (SCI_GETLENGTH è O(1), self.text() è O(n))
        doc_len = self.SendScintilla(self.SCI_GETLENGTH)
        if doc_len > 200_000:
            if self._smart_hl_word:
                self._clear_smart_highlight()
                self._smart_hl_word = ""
                self._smart_hl_text_len = 0
            return

        first_visible = self.SendScintilla(self.SCI_GETFIRSTVISIBLELINE)
        start_line = max(0, self.SendScintilla(self.SCI_DOCLINEFROMVISIBLE, first_visible) - 60)
        visible = max(1, self.SendScintilla(self.SCI_LINESONSCREEN))
        end_line = min(self.lines() - 1, start_line + visible + 120)
        text_len = doc_len

        # Salta il ricalcolo se parola E lunghezza del testo sono invariate
        if (word == self._smart_hl_word and text_len == self._smart_hl_text_len
                and self._smart_hl_range == (start_line, end_line)):
            return
        self._smart_hl_word = word
        self._smart_hl_text_len = text_len
        pattern = literal_search_pattern(word, whole_word=True)
        self._clear_smart_highlight()
        self._smart_hl_range = (start_line, end_line)

        # Legge il blocco visibile in un'unica chiamata Scintilla (un solo
        # decode) invece di ~200 SCI_GETLINE/`text(line)` uno per riga.
        start_pos = self.SendScintilla(self.SCI_POSITIONFROMLINE, start_line)
        end_pos = self.SendScintilla(self.SCI_POSITIONFROMLINE, end_line)
        end_pos += self.SendScintilla(self.SCI_LINELENGTH, end_line)
        if end_pos <= start_pos:
            return
        buf = bytearray(end_pos - start_pos + 1)
        self.SendScintilla(self.SCI_GETTEXTRANGE, start_pos, end_pos, buf)
        block = bytes(buf[:end_pos - start_pos]).decode("utf-8", "replace")

        count = 0
        for line_no, raw_line in enumerate(block.split("\n"), start_line):
            if line_no > end_line:
                break
            line = raw_line.rstrip("\r")
            for match in re.finditer(pattern, line):
                # match.start/end sono colonne in caratteri, come richiesto
                # da fillIndicatorRange.
                self.fillIndicatorRange(
                    line_no, match.start(), line_no, match.end(),
                    INDICATOR_SMART_HL,
                )
                count += 1
                if count >= 500:
                    return

    def _clear_smart_highlight(self) -> None:
        if self._smart_hl_range is not None:
            start_line, end_line = self._smart_hl_range
            self.clearIndicatorRange(start_line, 0, end_line + 1, 0, INDICATOR_SMART_HL)
            self._smart_hl_range = None

    def set_smart_highlight_enabled(self, enabled: bool) -> None:
        """Abilita/disabilita lo smart highlight."""
        self._smart_highlight_enabled = enabled
        if not enabled:
            self._clear_smart_highlight()

    def set_plain_text_mode(self, enabled: bool) -> None:
        """
        Modalità testo semplice: disabilita syntax highlight, brace matching,
        smart highlight e autocompletamento per questo tab.
        """
        if enabled == self._plain_text_mode:
            return
        self._plain_text_mode = enabled

        if enabled:
            # Salva il linguaggio corrente per poterlo ripristinare
            from editor.lexers import get_language_name
            self._saved_language = get_language_name(self)
            # Rimuovi lexer e supporti del linguaggio precedente.
            from editor.lexers import _clear_lexer
            _clear_lexer(self)
            # Riapplica i colori del tema: setLexer(None) resetta STYLE_DEFAULT
            from config.themes import ThemeManager
            ThemeManager.instance().apply_to_editor(self)
            # Niente brace matching
            self.setBraceMatching(QsciScintilla.BraceMatch.NoBraceMatch)
            # Niente smart highlight
            self.set_smart_highlight_enabled(False)
            # Niente autocompletamento
            self.setAutoCompletionSource(
                QsciScintilla.AutoCompletionSource.AcsNone
            )
        else:
            # Ripristina il lexer salvato
            lang = self._saved_language or "testo normale"
            from editor.lexers import set_lexer_by_name
            set_lexer_by_name(self, lang)
            # Ripristina brace matching
            self.setBraceMatching(QsciScintilla.BraceMatch.SloppyBraceMatch)
            # Ripristina smart highlight
            self.set_smart_highlight_enabled(True)
            # Ripristina autocompletamento (delega all'AutoCompleteManager)
            ac = getattr(self, "_autocomplete", None)
            if ac:
                ac._apply_levels()

    def _invalidate_hl_cache(self) -> None:
        """Invalida la cache smart-hl (chiamato esplicitamente, non su ogni textChanged)."""
        self._smart_hl_word = ""
        self._smart_hl_text_len = 0

    # ── Proprietà documento ───────────────────────────────────────────────────

    @property
    def file_path(self) -> Path | None:
        return self._file_path

    @file_path.setter
    def file_path(self, path: Path | None) -> None:
        self._file_path = path
        if path:
            self.setAccessibleName(f"Editor — {path.name}")
            self.setAccessibleDescription(
                f"File {path.name} in {str(path.parent)}")
        else:
            self.setAccessibleName("Editor — Nuovo file")
            self.setAccessibleDescription("Editor di testo senza file associato")

    @property
    def encoding(self) -> str:
        return self._encoding

    @property
    def line_ending(self) -> LineEnding:
        return self._line_ending

    @property
    def zoom_level(self) -> int:
        return self._zoom_level

    def is_modified(self) -> bool:
        return self.isModified()

    def is_read_only(self) -> bool:
        return self.isReadOnly()

    def set_read_only(self, value: bool) -> None:
        self._read_only_forced = value
        self.setReadOnly(value)

    # ── Contenuto ─────────────────────────────────────────────────────────────

    @profile_operation("editor.load_content")
    def load_content(self, text: str, encoding: str = "UTF-8",
                     line_ending: LineEnding | None = None) -> None:
        """
        Carica il testo nell'editor. Rileva il line ending se non fornito.
        Resetta lo stato di modifica.
        """
        if self._paged_line_offset is not None:
            self.set_paged_line_offset(None)
        if line_ending is None:
            line_ending = LineEnding.detect(text)

        # Normalizza a LF internamente (Scintilla lavora con LF)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")

        self._encoding = encoding
        self._write_bom = "BOM" in encoding.upper()
        self._line_ending = line_ending
        self._document_revision += 1

        self.setEolMode(line_ending.to_qsci())

        # Con il word wrap attivo Scintilla riflowa l'intero documento dentro
        # setText(): un file da 1 MB passa da ~7 ms a ~480 ms (~60x). Si carica
        # sempre senza wrap e lo si ripristina subito dopo: riattivarlo è quasi
        # gratis perché Scintilla riflowa in modo lazy al paint.
        saved_wrap = self.wrapMode()
        restore_wrap = saved_wrap != QsciScintilla.WrapMode.WrapNone
        if restore_wrap:
            self.setWrapMode(QsciScintilla.WrapMode.WrapNone)

        # Blocca i segnali durante il caricamento per evitare falsi "modified"
        with operation("editor.set_text", chars=len(normalized)):
            self.blockSignals(True)
            # Il contenuto appena aperto non deve entrare nella cronologia
            # Undo: su documenti LaTeX multi-MB Scintilla può duplicarlo in
            # memoria e rallentare sensibilmente setText().
            self.SendScintilla(self.SCI_SETUNDOCOLLECTION, 0)
            try:
                self.setText(normalized)
                self.setModified(False)
                self.SendScintilla(self.SCI_EMPTYUNDOBUFFER)
            finally:
                self.SendScintilla(self.SCI_SETUNDOCOLLECTION, 1)
                self.blockSignals(False)

        if restore_wrap:
            self._restore_word_wrap(saved_wrap)

        # Posiziona il cursore all'inizio
        self.setCursorPosition(0, 0)

        self.encoding_changed.emit(encoding)
        self.line_ending_changed.emit(line_ending.label())
        self.document_revision_changed.emit(self._document_revision)
        self._update_line_number_margin()

        # setText() ha i segnali bloccati: il lexer custom non ha ricevuto
        # textChanged e la cache byte può quindi contenere il documento prima
        # del caricamento.
        with operation("editor.recolor"):
            lexer = self.lexer()
            if hasattr(lexer, "recolor"):
                lexer.recolor()
            elif hasattr(lexer, "invalidate_cache"):
                lexer.invalidate_cache()
                self.SendScintilla(self.SCI_COLOURISE, 0, -1)

        with operation("editor.refresh_language_support"):
            self.refresh_language_support(force_check=True)
        self.record_disk_signature()

    def refresh_language_support(self, force_check: bool = False) -> None:
        """Aggiorna supporto linguaggio, API e checker dopo un load/append."""
        from editor.lexers import refresh_language_support
        refresh_language_support(self, force_check=force_check)

    def get_content(self) -> str:
        """
        Restituisce il testo corrente con il line ending del documento.
        """
        text = self.text()
        # Scintilla restituisce sempre LF — convertiamo al line ending originale
        if self._line_ending == LineEnding.CRLF:
            text = text.replace("\n", "\r\n")
        elif self._line_ending == LineEnding.CR:
            text = text.replace("\n", "\r")
        return text

    def text_prefix(self, max_bytes: int = 262_144) -> str:
        """Restituisce al più `max_bytes` byte iniziali del documento.

        `self.text()` copia l'intero buffer; operazioni che devono solo
        guardare l'intestazione (root detection LaTeX, sniff del linguaggio)
        non hanno bisogno del resto. Lettura diretta UTF-8 via SCI_GETTEXT
        senza duplicare l'intero documento.
        """
        total = self.SendScintilla(self.SCI_GETLENGTH)
        n = min(total, max_bytes)
        if n <= 0:
            return ""
        buf = bytearray(n + 1)
        self.SendScintilla(self.SCI_GETTEXT, n + 1, buf)
        return bytes(buf[:n]).decode("utf-8", "replace")

    def mark_saved(self) -> None:
        """Segna il documento come non modificato dopo il salvataggio."""
        self.setModified(False)

    def record_disk_signature(self) -> None:
        """Memorizza mtime/size/inode per rilevare modifiche esterne."""
        if self._file_path is None:
            self._disk_signature = None
            return
        try:
            stat_result = self._file_path.stat()
            self._disk_signature = (
                stat_result.st_mtime_ns,
                stat_result.st_size,
                getattr(stat_result, "st_ino", 0),
            )
        except OSError:
            self._disk_signature = None

    def disk_changed_externally(self) -> bool:
        """True se il file su disco è cambiato dall'ultima lettura/salvataggio."""
        if self._file_path is None or self._disk_signature is None:
            return False
        try:
            stat_result = self._file_path.stat()
        except OSError:
            return True
        current = (
            stat_result.st_mtime_ns,
            stat_result.st_size,
            getattr(stat_result, "st_ino", 0),
        )
        return current != self._disk_signature

    def apply_save_formatting(self, trim_trailing: bool,
                              add_final_newline: bool) -> None:
        """Apply configured whitespace rules before persisting the document."""
        text = self.text()
        formatted = text
        if trim_trailing:
            formatted = "\n".join(line.rstrip(" \t") for line in formatted.split("\n"))
        if add_final_newline and formatted and not formatted.endswith("\n"):
            formatted += "\n"
        if formatted == text:
            return

        line, column = self.getCursorPosition()
        scroll_value = self.verticalScrollBar().value()
        self.setText(formatted)
        line = min(line, self.lines() - 1)
        self.setCursorPosition(line, min(column, len(self.text(line))))
        self.verticalScrollBar().setValue(scroll_value)

    # ── Font ──────────────────────────────────────────────────────────────────

    def set_font_family(self, family: str, size: int = 11) -> None:
        """
        Imposta il font per tutto l'editor (testo e margini).
        Il lexer attivo sovrascriverà questa impostazione per i token;
        questo font è il default per il testo non colorato.
        """
        font = QFont(family, size)
        font.setFixedPitch(True)
        self.setFont(font)
        self.setMarginsFont(font)

        # Aggiorna anche il lexer corrente se presente
        lexer = self.lexer()
        if lexer:
            lexer.setFont(font)
            lexer.setDefaultFont(font)

        self._update_line_number_margin()

    def get_font(self) -> QFont:
        return self.font()

    # ── Zoom ──────────────────────────────────────────────────────────────────

    def zoom_in(self) -> None:
        self.zoomIn()

    def zoom_out(self) -> None:
        self.zoomOut()

    def zoom_reset(self) -> None:
        self.zoomTo(0)

    # ── Visualizzazione ───────────────────────────────────────────────────────

    def set_show_whitespace(self, visible: bool) -> None:
        mode = (QsciScintilla.WhitespaceVisibility.WsVisible
                if visible else
                QsciScintilla.WhitespaceVisibility.WsInvisible)
        self.setWhitespaceVisibility(mode)

    def set_show_eol(self, visible: bool) -> None:
        self.setEolVisibility(visible)

    def set_typewriter_mode(self, enabled: bool) -> None:
        self._typewriter_mode = enabled

    def _apply_typewriter_scroll(self, line: int, _col: int) -> None:
        if not self._typewriter_mode:
            return
        visible = self.SendScintilla(self.SCI_LINESONSCREEN)
        if visible <= 0:
            return
        from config.settings import Settings
        dead_zone = max(0, Settings.instance().get("editor/typewriter_deadzone", 3))
        visual_line = self.SendScintilla(self.SCI_VISIBLEFROMDOCLINE, line)
        first_visual = self.SendScintilla(self.SCI_GETFIRSTVISIBLELINE)
        center_visual = first_visual + visible // 2
        if abs(visual_line - center_visual) > dead_zone:
            target = max(0, visual_line - visible // 2)
            self.SendScintilla(self.SCI_SETFIRSTVISIBLELINE, target)

    def set_word_wrap(self, enabled: bool) -> None:
        mode = (QsciScintilla.WrapMode.WrapWord
                if enabled else
                QsciScintilla.WrapMode.WrapNone)
        self.setWrapMode(mode)

    def _restore_word_wrap(self, mode) -> None:
        """Riattiva il wrap dopo un caricamento, differendolo se non visibile.

        Con il wrap attivo Scintilla riflowa l'intero documento: riattivarlo su
        un editor nascosto (tab non attivo) riflowa subito un documento che
        nessuno guarda — su 1 MB passano da ~10 ms a ~500 ms per tab. In quel
        caso lo si applica alla prima visualizzazione (vedi showEvent).
        """
        if mode == QsciScintilla.WrapMode.WrapNone:
            return
        if self.isVisible():
            self.setWrapMode(mode)
        else:
            self._pending_wrap_restore = mode

    def showEvent(self, event) -> None:
        super().showEvent(event)
        pending = self._pending_wrap_restore
        if pending is not None:
            self._pending_wrap_restore = None
            self.setWrapMode(pending)

    def set_show_indentation_guides(self, visible: bool) -> None:
        self.setIndentationGuides(visible)

    def set_edge_column(self, col: int) -> None:
        """Mostra/nasconde la riga guida verticale alla colonna indicata (0 = disabilitata)."""
        if col > 0:
            self.setEdgeMode(QsciScintilla.EdgeMode.EdgeLine)
            self.setEdgeColumn(col)
            self.setEdgeColor(QColor("#3a3a3a"))
        else:
            self.setEdgeMode(QsciScintilla.EdgeMode.EdgeNone)

    def update_git_gutter(self, added: set, modified: set, deleted: set) -> None:
        """Aggiorna i marker del git gutter. Tutti i set contengono indici riga 0-based."""
        self.markerDeleteAll(MARKER_GIT_ADD)
        self.markerDeleteAll(MARKER_GIT_MOD)
        self.markerDeleteAll(MARKER_GIT_DEL)
        for line in added:
            self.markerAdd(line, MARKER_GIT_ADD)
        for line in modified:
            self.markerAdd(line, MARKER_GIT_MOD)
        for line in deleted:
            self.markerAdd(line, MARKER_GIT_DEL)
        self.setMarginWidth(MARGIN_GIT, 4 if (added or modified or deleted) else 0)

    def set_show_line_numbers(self, visible: bool) -> None:
        self._show_line_numbers = visible
        if visible:
            self._update_line_number_margin()
        else:
            self.setMarginWidth(MARGIN_LINE_NUMBERS, 0)

    def set_tab_width(self, width: int) -> None:
        self.setTabWidth(width)

    def set_use_tabs(self, use_tabs: bool) -> None:
        self.setIndentationsUseTabs(use_tabs)

    def apply_indentation_preferences(self, tab_width: int, use_tabs: bool,
                                      auto_indent: bool) -> None:
        """Apply indentation settings shared by newly created and open editors."""
        self.set_tab_width(tab_width)
        self.set_use_tabs(use_tabs)
        self.setAutoIndent(auto_indent)

    # ── Line ending ───────────────────────────────────────────────────────────

    def set_line_ending(self, le: LineEnding) -> None:
        """Cambia il line ending del documento (non converte il testo esistente)."""
        self._line_ending = le
        self.setEolMode(le.to_qsci())
        self.line_ending_changed.emit(le.label())

    def convert_line_endings(self, le: LineEnding) -> None:
        """Converte tutti i line ending nel documento al nuovo stile."""
        self._line_ending = le
        self.setEolMode(le.to_qsci())
        self.convertEols(le.to_qsci())
        self.line_ending_changed.emit(le.label())

    # ── Encoding ──────────────────────────────────────────────────────────────

    def set_encoding(self, encoding: str) -> None:
        """Aggiorna l'encoding registrato (la conversione è in file_manager.py)."""
        self._encoding = encoding
        self._write_bom = "BOM" in encoding.upper()
        self.encoding_changed.emit(encoding)

    # ── Selezione e cursore ───────────────────────────────────────────────────

    def get_cursor_position_1based(self) -> tuple[int, int]:
        """Restituisce (riga, colonna) con indici 1-based."""
        line, col = self.getCursorPosition()
        return line + 1, col + 1

    def go_to_line(self, line_1based: int, center: bool = True) -> None:
        """Sposta il cursore alla riga indicata (1-based)."""
        line_0 = max(0, min(line_1based - 1, self.lines() - 1))
        self.setCursorPosition(line_0, 0)
        if center:
            self.ensureLineVisible(line_0)
            self.SendScintilla(QsciScintilla.SCI_SCROLLCARET)

    def go_to_matching(self, line: int | None = None, col: int | None = None) -> bool:
        """
        Salta all'estremo corrispondente della coppia su cui si trova
        (line, col) — il cursore corrente se non specificati.

        Per LaTeX prova prima l'ambiente \\begin{...}/\\end{...} (annidamento
        gestito correttamente), che il matching nativo di Scintilla non
        capisce essendo un costrutto multi-carattere; altrimenti ricade
        sulla parentesi/graffa standard via SCI_BRACEMATCH.

        Restituisce True se un match è stato trovato e il cursore spostato.
        """
        if line is None or col is None:
            line, col = self.getCursorPosition()

        if getattr(self, "_current_language", "").lower() == "latex":
            from editor.latex_support import LaTeXSupport
            match = LaTeXSupport.find_environment_match(self.text(), line, col)
            if match:
                m_line, m_col = match
                self.setCursorPosition(m_line, m_col)
                self.ensureLineVisible(m_line)
                self.SendScintilla(QsciScintilla.SCI_SCROLLCARET)
                return True

        pos = self.positionFromLineIndex(line, col)
        match_pos = self.SendScintilla(QsciScintilla.SCI_BRACEMATCH, pos, 0)
        if match_pos == -1 and pos > 0:
            match_pos = self.SendScintilla(QsciScintilla.SCI_BRACEMATCH, pos - 1, 0)
        if match_pos == -1:
            return False
        self.SendScintilla(QsciScintilla.SCI_SETCURRENTPOS, match_pos)
        self.SendScintilla(QsciScintilla.SCI_SETSEL, match_pos, match_pos)
        m_line = self.SendScintilla(QsciScintilla.SCI_LINEFROMPOSITION, match_pos)
        self.ensureLineVisible(m_line)
        return True

    def get_selected_text_info(self) -> dict:
        """Restituisce informazioni sulla selezione corrente."""
        text = self.selectedText()
        if not text:
            return {"text": "", "chars": 0, "lines": 0, "words": 0}
        words = len(text.split())
        lines = text.count("\n") + 1
        return {"text": text, "chars": len(text), "lines": lines, "words": words}

    # ── Operazioni testo ─────────────────────────────────────────────────────

    def duplicate_line(self) -> None:
        """Duplica la riga corrente o la selezione."""
        self.SendScintilla(QsciScintilla.SCI_LINEDUPLICATE)

    def delete_line(self) -> None:
        """Elimina la riga corrente."""
        self.SendScintilla(QsciScintilla.SCI_LINEDELETE)

    def move_line_up(self) -> None:
        """Sposta la riga corrente verso l'alto."""
        self.SendScintilla(QsciScintilla.SCI_MOVESELECTEDLINESUP)

    def move_line_down(self) -> None:
        """Sposta la riga corrente verso il basso."""
        self.SendScintilla(QsciScintilla.SCI_MOVESELECTEDLINESDOWN)

    def toggle_overwrite(self) -> None:
        """Alterna modalità inserimento / sovrascrittura."""
        self._overwrite = not self._overwrite
        self.SendScintilla(
            QsciScintilla.SCI_SETOVERTYPE, int(self._overwrite)
        )
        self.overwrite_changed.emit(self._overwrite)

    # ── Indicatori (Find/Replace) ─────────────────────────────────────────────

    def clear_indicator(self, indicator: int) -> None:
        """Rimuove tutti i marcatori di un indicatore."""
        last_line = self.lines() - 1
        self.clearIndicatorRange(
            0, 0, last_line, len(self.text(last_line)), indicator
        )

    def indicatorValueAt(self, indicator: int, pos: int) -> int:
        """
        Restituisce il valore dell'indicatore alla posizione assoluta pos.
        Wrappa SCI_INDICATORVALUEAT che QScintilla PyQt6 non espone direttamente.
        Restituisce 0 (assente) o 1 (presente).
        """
        return self.SendScintilla(
            QsciScintilla.SCI_INDICATORVALUEAT, indicator, pos
        )

    def set_autoclose_enabled(self, enabled: bool) -> None:
        """Abilita/disabilita la chiusura automatica di '}' e '$' letta da
        LaTeXSupport._handle_open_brace/_handle_dollar."""
        self._autoclose_enabled = enabled

    def set_indicator_range(self, indicator: int,
                            start: int, length: int) -> None:
        """Applica un indicatore su un intervallo di **caratteri** (offset
        assoluto sulla stringa Python, come restituito da `re`/`str`).

        IMPORTANTE: QScintilla lavora internamente con offset/colonne in **byte**
        UTF-8, non in caratteri. Su testo con accenti o caratteri non-ASCII
        (es. italiano: `città`, `può`, `perché`) un carattere occupa più byte e
        i due offset divergono. Passare l'offset di carattere direttamente a
        Scintilla sposta l'indicatore su una parola sbagliata. Per questo
        convertiamo qui gli offset di carattere in (riga, colonna-byte) corrette.
        """
        # fillIndicatorRange accetta colonne in caratteri, quindi usiamo
        # direttamente la riga e la colonna-calcolata in caratteri.
        line_s, col_s = self._char_offset_to_line_col(start)
        line_e, col_e = self._char_offset_to_line_col(start + length)
        self.fillIndicatorRange(line_s, col_s, line_e, col_e, indicator)

    def _char_offset_to_line_col(self, char_offset: int) -> tuple[int, int]:
        """Converte un offset di carattere assoluto in (riga, colonna-carattere)."""
        text = self.text()
        char_offset = max(0, min(char_offset, len(text)))
        line = text.count("\n", 0, char_offset)
        line_start = text.rfind("\n", 0, char_offset) + 1
        return line, char_offset - line_start

    def char_col_to_byte_col(self, line: int, char_col: int) -> int:
        """Converte una colonna espressa in **caratteri** (es. l'offset
        `re.match.start()` calcolato sulla stringa Python della riga) nella
        corrispondente colonna in **byte** UTF-8.

        Serve per le API che ricevono posizioni assolute in byte (`SCI_*`,
        `indicatorValueAt`, `_spell_replace`), non per `fillIndicatorRange`,
        `clearIndicatorRange` o `setSelection`: quelle accettano caratteri.
        Su righe con accenti (italiano: `città`, `perché`…) le due unità
        divergono.
        """
        try:
            line_text = self.text(line)
        except Exception:
            return char_col
        if char_col <= 0:
            return 0
        char_col = min(char_col, len(line_text))
        return len(line_text[:char_col].encode("utf-8"))

    def _offset_to_line_col(self, offset: int) -> tuple[int, int]:
        """Converte un offset **byte** assoluto Scintilla in (riga, colonna-byte)
        0-based. Usa le API native, che ragionano in byte."""
        line = self.SendScintilla(QsciScintilla.SCI_LINEFROMPOSITION, offset)
        col  = offset - self.SendScintilla(
            QsciScintilla.SCI_POSITIONFROMLINE, line
        )
        return line, col

    def set_find_line_indicator_theme(self, is_dark: bool) -> None:
        """Aggiorna il colore della fascia INDICATOR_FIND_LINE in base al tema.

        Usa un overlay neutro (bianco su temi scuri, nero su temi chiari) invece
        di una tinta colorata: schiarisce/scurisce lo sfondo della riga senza
        introdurre una tonalità che possa confliggere con i colori dei token
        sintattici del tema attivo (es. stringhe/numeri ambra/gialli nei temi
        scuri, che con una fascia ambra diventavano illeggibili).
        """
        if is_dark:
            fill, outline = QColor(255, 255, 255, 35), QColor(255, 255, 255, 80)
        else:
            fill, outline = QColor(0, 0, 0, 25), QColor(0, 0, 0, 70)
        self.setIndicatorForegroundColor(fill, INDICATOR_FIND_LINE)
        try:
            self.setIndicatorOutlineColor(outline, INDICATOR_FIND_LINE)
        except Exception:
            pass

    def highlight_find_match(self, line: int, start_col: int,
                             end_col: int) -> None:
        """Evidenzia in modo **visibile** un match di ricerca alla riga `line`
        (0-based), tra le colonne **in caratteri** `start_col` e `end_col`.

        Usato dai pannelli risultati (Trova / Search PQ) quando l'utente clicca
        un risultato. Oltre a impostare la selezione (che però QScintilla disegna
        attenuata quando l'editor non ha il focus, perché il focus resta
        sull'albero dei risultati), applica l'indicatore persistente
        `INDICATOR_FIND` sulla parola: questo viene disegnato SOTTO il testo ed è
        sempre visibile indipendentemente dal focus. Centra inoltre la riga.
        """
        line = max(0, min(line, max(0, self.lines() - 1)))
        try:
            line_text = self.text(line).rstrip("\n").rstrip("\r")
        except Exception:
            line_text = ""
        line_len = len(line_text)
        start_col = max(0, min(start_col, line_len))
        end_col   = max(start_col, min(end_col, line_len))

        # Le colonne in ingresso e quelle accettate da fillIndicatorRange/
        # setSelection sono offset di CARATTERE. Solo le API Scintilla che
        # ricevono posizioni assolute (es. indicatorValueAt, SCI_*) usano i byte.
        # 1) Evidenziazione dell'INTERA riga (fascia ambra): rende la riga di
        #    destinazione immediatamente individuabile anche sui temi chiari, dove
        #    il caret-line del tema è spesso troppo tenue per essere notato.
        self.clear_indicator(INDICATOR_FIND_LINE)
        if line_len > 0:
            self.fillIndicatorRange(line, 0, line, line_len, INDICATOR_FIND_LINE)

        # 2) Indicatore persistente sulla PAROLA (visibile anche senza focus):
        #    box arancione pieno e marcato, ben distinto dalla fascia di riga.
        self.clear_indicator(INDICATOR_FIND)
        if end_col > start_col:
            self.fillIndicatorRange(line, start_col, line, end_col,
                                    INDICATOR_FIND)

        # Selezione (sposta anche il caret sulla riga del match).
        self.setSelection(line, start_col, line, end_col)

        # Centra la riga nello schermo invece di limitarsi a renderla visibile:
        # calcola la prima riga visibile in modo che il match finisca a metà
        # dell'area di testo. Usa le righe DOCUMENTO (SCI_LINESONSCREEN conta le
        # righe visibili tenendo conto di eventuale wrapping).
        try:
            self.ensureLineVisible(line)
            visible = self.SendScintilla(QsciScintilla.SCI_LINESONSCREEN)
            if visible > 0:
                # SCI_VISIBLEFROMDOCLINE gestisce code-folding/righe nascoste.
                doc_visible = self.SendScintilla(
                    QsciScintilla.SCI_VISIBLEFROMDOCLINE, line
                )
                first = max(0, doc_visible - visible // 2)
                self.SendScintilla(QsciScintilla.SCI_SETFIRSTVISIBLELINE, first)
            else:
                self.SendScintilla(QsciScintilla.SCI_SCROLLCARET)
        except Exception:
            try:
                self.SendScintilla(QsciScintilla.SCI_SCROLLCARET)
            except Exception:
                pass

    # ── Tema / Colori base ────────────────────────────────────────────────────

    def apply_theme_colors(self, bg: str, fg: str,
                           caret_line: str, margin_bg: str,
                           margin_fg: str) -> None:
        """
        Applica i colori base del tema all'editor.
        I colori dei token sono gestiti da editor/lexers.py.
        """
        self.setPaper(QColor(bg))
        self.setColor(QColor(fg))
        self.setCaretLineBackgroundColor(QColor(caret_line))
        self.setMarginsBackgroundColor(QColor(margin_bg))
        self.setMarginsForegroundColor(QColor(margin_fg))

        # Aggiorna anche il lexer se presente
        lexer = self.lexer()
        if lexer:
            lexer.setPaper(QColor(bg))
            lexer.setColor(QColor(fg))

    # ── Navigazione tab-stop snippet ─────────────────────────────────────────

    def _jump_to_next_tabstop(self) -> None:
        """Avanza al prossimo tab-stop dello snippet attivo."""
        if self._tabstop_index >= len(self._tabstops):
            self._tabstops = []
            self._tabstop_index = 0
            return
        _n, abs_pos, default_len = self._tabstops[self._tabstop_index]
        self._tabstop_index += 1
        try:
            if default_len > 0:
                sl, sc = self.lineIndexFromPosition(abs_pos)
                el, ec = self.lineIndexFromPosition(abs_pos + default_len)
                self.setSelection(sl, sc, el, ec)
            else:
                tl, tc = self.lineIndexFromPosition(abs_pos)
                self.setCursorPosition(tl, tc)
        except Exception:
            self._tabstops = []
            self._tabstop_index = 0

    # ── Override eventi ───────────────────────────────────────────────────────

    @staticmethod
    def _is_latex_image_drop(path: Path) -> bool:
        return path.suffix.lower() in {
            ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff",
            ".webp", ".svg", ".pdf", ".eps",
        }

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        """Accetta immagini nel LaTeX editor per aprire l'assistente figura."""
        if event.mimeData().hasUrls():
            is_latex = (
                (self.file_path and self.file_path.suffix.lower() in {".tex", ".ltx", ".latex"})
                or getattr(self, "_current_language", "").lower() == "latex"
            )
            if is_latex and any(
                    url.isLocalFile() and self._is_latex_image_drop(Path(url.toLocalFile()))
                    for url in event.mimeData().urls()
            ):
                event.acceptProposedAction()
                return
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        """Gestisce drop di immagini e file, anche dal File Browser interno."""
        mime = event.mimeData()
        local_paths = [
            Path(url.toLocalFile())
            for url in mime.urls()
            if url.isLocalFile()
        ]
        from ui.file_browser import FILEBROWSER_MIME
        internal_drag = mime.hasFormat(FILEBROWSER_MIME)
        is_latex = (
            (self.file_path and self.file_path.suffix.lower() in {".tex", ".ltx", ".latex"})
            or getattr(self, "_current_language", "").lower() == "latex"
        )
        image_paths = [
            path for path in local_paths if self._is_latex_image_drop(path)
        ]
        if is_latex and image_paths:
            for path in image_paths:
                self.latex_image_drop_requested.emit(path)
            event.acceptProposedAction()
            return
        is_markdown = (
            (self.file_path and self.file_path.suffix.lower() in {".md", ".markdown", ".mdown", ".mkdn", ".mdwn", ".rmd"})
            or "markdown" in getattr(self, "_current_language", "").lower()
        )
        if is_markdown and image_paths:
            for path in image_paths:
                self.markdown_image_drop_requested.emit(path)
            event.acceptProposedAction()
            return

        # Drag interno dal File Browser: un .tex rilasciato su un documento
        # LaTeX inserisce un riferimento, invece di aprire un nuovo tab.
        if is_latex and internal_drag:
            inserted = False
            for path in local_paths:
                if path.suffix.lower() in {".tex", ".ltx", ".latex"}:
                    self._insert_latex_include(path)
                    inserted = True
            if inserted:
                event.acceptProposedAction()
                return

        if local_paths:
            window = self.window()
            if hasattr(window, "open_files"):
                window.open_files(local_paths)
            event.acceptProposedAction()
            return
        super().dropEvent(event)

    def _insert_latex_include(self, target: Path) -> None:
        """Inserisce ``\\include{relpath}`` (o ``\\input`` per i sottofile)."""
        base = self.file_path.parent if self.file_path else Path.cwd()
        try:
            arg = target.resolve().relative_to(base.resolve()).as_posix()
        except ValueError:
            arg = target.as_posix()
        for extension in (".tex", ".ltx", ".latex"):
            if arg.lower().endswith(extension):
                arg = arg[:-len(extension)]
                break

        # In un sottofile \include non è consentito: usa \input.
        head = "\n".join(
            self.text(line) for line in range(min(self.lines(), 80))
        )
        command = "include" if "\\documentclass" in head else "input"
        snippet = f"\\{command}{{{arg}}}\n"
        self.beginUndoAction()
        try:
            if self.hasSelectedText():
                self.replaceSelectedText(snippet)
            else:
                self.insert(snippet)
        finally:
            self.endUndoAction()
        self.setFocus()

    def keyPressEvent(self, event) -> None:
        """Intercetta Insert per toggle overwrite e registra macro."""
        self._hide_hover_popup()
        # Normalmente il popup di completamento ha il focus e gestisce da sé
        # questi tasti. Se invece il focus è rimasto all'editor (alcuni
        # window manager/Wayland non danno il focus a una finestra popup),
        # replicare qui navigazione, conferma e chiusura evita che la lista
        # resti visibile finché non si clicca altrove.
        if self._user_list_popup is not None:
            key = event.key()
            if key == Qt.Key.Key_Escape:
                # Non ritornare: in modalità Vim lo stesso Esc deve anche
                # riportare da INSERT a NORMAL (e annullare eventuali tabstop).
                self._dismiss_user_list_popup()
            if key in (
                Qt.Key.Key_Return,
                Qt.Key.Key_Enter,
                Qt.Key.Key_Tab,
                Qt.Key.Key_Backtab,
            ):
                self._accept_user_list_current()
                event.accept()
                return
            if key in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
                Qt.Key.Key_PageUp,
                Qt.Key.Key_PageDown,
            ):
                step = -1 if key in (Qt.Key.Key_Up, Qt.Key.Key_PageUp) else 1
                if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                    step *= 5
                self._navigate_user_list(step)
                event.accept()
                return
            if key in (
                Qt.Key.Key_Left,
                Qt.Key.Key_Right,
                Qt.Key.Key_Home,
                Qt.Key.Key_End,
            ):
                self._dismiss_user_list_popup()
        if self._vim_mode.handle_key(event):
            return

        # Navigazione tab-stop snippet: Tab avanza, Escape annulla
        if self._tabstops:
            if (event.key() == Qt.Key.Key_Tab
                    and not event.modifiers()
                    and not self.isListActive()):
                self._jump_to_next_tabstop()
                return
            if event.key() == Qt.Key.Key_Escape:
                self._tabstops = []
                self._tabstop_index = 0
                # non blocca Escape: lo gestisce anche super() (chiude popup)
        elif (event.key() == Qt.Key.Key_Tab
                and not event.modifiers()
                and not self.isListActive()
                and not self.hasSelectedText()):
            # Trigger + Tab espande lo snippet (editor/snippets.py). Se il
            # testo prima del cursore non è un trigger noto, expand() non
            # tocca nulla e il Tab prosegue come indentazione normale.
            language = getattr(self, "_current_language", "")
            if language:
                from editor.snippets import SnippetManager
                if SnippetManager.instance().expand(self, language):
                    return

        if event.key() == Qt.Key.Key_Insert and not event.modifiers():
            self.toggle_overwrite()
            return
        # Ctrl+V in file LaTeX con immagine nella clipboard → procedura guidata
        if (event.key() == Qt.Key.Key_V
                and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
            _is_latex = (
                (self.file_path and self.file_path.suffix.lower() == ".tex") or
                getattr(self, "_current_language", "").lower() == "latex"
            )
            if _is_latex and not QApplication.clipboard().image().isNull():
                self.paste_clipboard_image_requested.emit()
                return

            _is_markdown = (
                (self.file_path and self.file_path.suffix.lower() in {".md", ".markdown", ".mdown", ".mkdn", ".mdwn", ".rmd"})
                or "markdown" in getattr(self, "_current_language", "").lower()
            )
            if _is_markdown:
                from core.markdown_features import smart_paste_markdown
                replacement = smart_paste_markdown(
                    QApplication.clipboard().text(),
                    self.selectedText() if self.hasSelectedText() else "",
                )
                if replacement is not None:
                    self._in_paste = True
                    try:
                        self.beginUndoAction()
                        if self.hasSelectedText():
                            self.replaceSelectedText(replacement)
                        else:
                            self.insert(replacement)
                        self.endUndoAction()
                    finally:
                        self._in_paste = False
                    return

        # Auto-indent su incolla (Ctrl+V)
        if (self._auto_indent_paste
                and event.key() == Qt.Key.Key_V
                and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
            cb_text = QApplication.clipboard().text()
            if cb_text and "\n" in cb_text:
                # Applica il re-indent solo se il cursore è all'inizio di una
                # riga o su una riga vuota; se è nel mezzo di una riga con
                # testo prima del cursore il re-indent produce righe errate.
                if self.hasSelectedText():
                    cur_line, cur_col, _, _ = self.getSelection()
                else:
                    cur_line, cur_col = self.getCursorPosition()
                text_before_cursor = self.text(cur_line)[:cur_col]
                if text_before_cursor.strip() == "":
                    # Cursore su riga vuota o a inizio riga: re-indent sicuro
                    self._paste_with_indent(cb_text)
                    return
                # Altrimenti: paste nativo (sopprime SCN_CHARADDED via flag)
                self._in_paste = True
                try:
                    super().keyPressEvent(event)
                finally:
                    self._in_paste = False
                return
        # Registrazione macro: cattura tasti con testo stampabile
        try:
            from core.macro import MacroManager
            mm = MacroManager.instance()
            if mm.is_recording() and mm._current_editor is self:
                text = event.text()
                key  = event.key()
                if text and text.isprintable():
                    mm._actions.append({"type": "insert", "text": text})
                elif key == Qt.Key.Key_Return or key == Qt.Key.Key_Enter:
                    mm._actions.append({"type": "insert", "text": "\n"})
                elif key == Qt.Key.Key_Tab:
                    mm._actions.append({"type": "insert", "text": "\t"})
                elif key == Qt.Key.Key_Backspace:
                    mm._actions.append({"type": "backspace"})
                elif key == Qt.Key.Key_Delete:
                    mm._actions.append({"type": "delete"})
        except Exception:
            pass

        # Wrap selezione con virgolette/parentesi/backtick
        # Seleziona "testo" e premi " → "testo" (come VS Code, Sublime)
        text = event.text()
        if text and self.hasSelectedText() and self.SendScintilla(
                QsciScintilla.SCI_GETSELECTIONS) <= 1:
            pair: str | None = None
            if text == '"':
                pair = '"'
            elif text == "'":
                pair = "'"
            elif text == '`':
                pair = '`'
            elif text == '(':
                pair = ')'
            elif text == '{':
                pair = '}'
            elif text == '[':
                pair = ']'
            elif text == '<':
                pair = '>'
            if pair is not None:
                sel = self.selectedText()
                self._in_paste = True
                try:
                    self.replaceSelectedText(f"{text}{sel}{pair}")
                finally:
                    self._in_paste = False
                return

        if self._fast_typing_applies(event):
            self._begin_silent_edit()
            try:
                super().keyPressEvent(event)
            finally:
                self._end_silent_edit()
            return
        super().keyPressEvent(event)

    def showUserList(self, list_id: int, strings) -> None:  # noqa: N802 - QScintilla API
        """Show completion entries without QScintilla's native popup.

        QScintilla 2.14.1 calls ``QScreen::availableGeometry()`` without
        checking the result of its screen lookup.  On X11 this can terminate
        the whole Python process while typing, and Python cannot catch it.
        A scrollable ``QListWidget`` popup provides the same selection flow
        without entering that QScintilla code path and without the multi-column
        layout a ``QMenu`` produces for long lists.
        """
        self._hide_user_list_popup()
        labels = [str(value) for value in strings if str(value)]
        if not labels:
            return

        popup = QListWidget(self)
        popup.setWindowFlags(Qt.WindowType.Popup)
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        popup.setUniformItemSizes(True)
        popup.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        popup.setTextElideMode(Qt.TextElideMode.ElideRight)
        popup.setWordWrap(False)
        popup.addItems(labels)
        popup.setCurrentRow(0)
        popup.itemActivated.connect(
            lambda item, ident=int(list_id): self._activate_user_list_item(
                ident, item.text()
            )
        )
        popup.itemClicked.connect(
            lambda item, ident=int(list_id): self._activate_user_list_item(
                ident, item.text()
            )
        )
        self._user_list_popup = popup
        self._user_list_id = int(list_id)
        popup.installEventFilter(self)

        # Compact popup: one column with a scrollbar instead of a QMenu that
        # splits 50+ entries into several screen-filling columns.
        metrics = popup.fontMetrics()
        width = min(
            640,
            max(220, max(metrics.horizontalAdvance(label) for label in labels) + 36),
        )
        row_height = popup.sizeHintForRow(0)
        if row_height <= 0:
            row_height = metrics.height() + 8
        height = min(max(len(labels) * row_height + 8, row_height + 8), 280)
        popup.resize(width, height)

        # Position below the current Scintilla caret.  Avoid showing a top-level
        # popup when the editor has no screen yet (e.g. during lazy startup).
        try:
            position = self.SendScintilla(QsciScintilla.SCI_GETCURRENTPOS)
            x = self.SendScintilla(
                QsciScintilla.SCI_POINTXFROMPOSITION, 0, position
            )
            y = self.SendScintilla(
                QsciScintilla.SCI_POINTYFROMPOSITION, 0, position
            )
            global_pos = self.mapToGlobal(QPoint(int(x), int(y) + 20))
            screen = QApplication.screenAt(global_pos) or self.screen()
            if screen is not None:
                available = screen.availableGeometry()
                if global_pos.y() + height > available.bottom():
                    global_pos.setY(
                        max(available.top(),
                            global_pos.y() - height - row_height)
                    )
                if global_pos.x() + width > available.right():
                    global_pos.setX(
                        max(available.left(), available.right() - width)
                    )
            if self.screen() is None and QApplication.screenAt(global_pos) is None:
                popup.deleteLater()
                self._user_list_popup = None
                return
            self._user_list_showing = True
            try:
                popup.move(global_pos)
                popup.show()
                popup.setFocus(Qt.FocusReason.PopupFocusReason)
                line, col = self.getCursorPosition()
                self._user_list_anchor_line = line
                self._user_list_text_key = text_before_cursor(
                    self, line, col
                )
                self._user_list_timer.start()
            finally:
                self._user_list_showing = False
        except (RuntimeError, TypeError, ValueError):
            popup.deleteLater()
            self._user_list_popup = None
            self._user_list_timer.stop()
            self._user_list_text_key = ""
            self._user_list_showing = False

    def _activate_user_list_item(self, list_id: int, text: str) -> None:
        if self._user_list_popup is None:
            return
        self._hide_user_list_popup()
        self.user_list_activated.emit(list_id, text)

    def _accept_user_list_current(self) -> None:
        popup = self._user_list_popup
        if popup is None:
            return
        item = popup.currentItem()
        if item is None:
            return
        self._activate_user_list_item(self._user_list_id, item.text())

    def _navigate_user_list(self, step: int) -> None:
        """Sposta la selezione quando il popup è visibile ma senza focus."""
        popup = self._user_list_popup
        if popup is None or popup.count() == 0:
            return
        row = popup.currentRow()
        if row < 0:
            row = 0
        popup.setCurrentRow(max(0, min(popup.count() - 1, row + step)))
        self._user_list_timer.start()

    def _clear_user_list_popup(self, popup: QWidget) -> None:
        if self._user_list_popup is popup:
            self._user_list_popup = None
            self._user_list_timer.stop()
            self._user_list_anchor_line = -1
            self._user_list_text_key = ""

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt API
        """Keep normal editor keys working while the completion list is open.

        The ``Qt.Popup`` list receives keyboard events before the editor even
        when the editor still owns the focus.  Let Up/Down/PageUp/PageDown
        navigate the list, accept with Enter/Tab and close with Escape; send
        every other editing key back to the editor so typing and deletion
        continue to work while suggestions are visible.
        """
        popup = self._user_list_popup
        if popup is not None and watched is popup:
            if event.type() in (QEvent.Type.Hide, QEvent.Type.Close):
                # Chiusura non richiesta da noi (click fuori, cambio finestra):
                # annulla le risposte in volo ma non spegne i suggerimenti,
                # così Alt-Tab e ritorno non disattivano la parola corrente.
                if (not self._user_list_showing
                        and self._user_list_popup is popup):
                    self._clear_user_list_popup(popup)
                    self.user_list_closed.emit()
                return False
            if event.type() == QEvent.Type.Wheel:
                self._user_list_timer.start()
            if event.type() == QEvent.Type.KeyPress:
                if event.key() in (
                    Qt.Key.Key_Return,
                    Qt.Key.Key_Enter,
                    Qt.Key.Key_Tab,
                    Qt.Key.Key_Backtab,
                ):
                    self._accept_user_list_current()
                    return True
                if event.key() == Qt.Key.Key_Escape:
                    self._dismiss_user_list_popup()
                    return True
                navigation_keys = {
                    Qt.Key.Key_Up,
                    Qt.Key.Key_Down,
                    Qt.Key.Key_PageUp,
                    Qt.Key.Key_PageDown,
                }
                if event.key() not in navigation_keys:
                    self._hide_user_list_popup()
                    self.setFocus(Qt.FocusReason.OtherFocusReason)
                    forwarded = QKeyEvent(
                        QEvent.Type.KeyPress,
                        event.key(),
                        event.modifiers(),
                        event.text(),
                        event.isAutoRepeat(),
                        event.count(),
                    )
                    QApplication.sendEvent(self, forwarded)
                    return True
                # L'utente sta scorrendo la lista: rinnova il timeout.
                self._user_list_timer.start()

        return super().eventFilter(watched, event)

    def _dismiss_user_list_popup(self, suppress: bool = True) -> None:
        """Chiude la lista su azione dell'utente (o timeout).

        Emette un segnale distinto da ``_hide_user_list_popup`` perché il
        gestore deve anche invalidare le risposte LSP ancora in volo: senza
        questo il popup ricompariva poco dopo aver premuto Esc.
        ``suppress=False`` per chiusure "neutre" (timeout, scroll, cambio di
        focus): non sono un rifiuto del token, quindi non spengono i
        suggerimenti finché si continua a scrivere la stessa parola.
        """
        was_open = self._user_list_popup is not None
        self._hide_user_list_popup()
        if was_open:
            # Annulla sempre le richieste in volo (timer LSP, risposte).
            self.user_list_closed.emit()
            if suppress:
                self.user_list_dismissed.emit()

    def _on_user_list_timeout(self) -> None:
        self._dismiss_user_list_popup(suppress=False)

    def _trigger_manual_completion(self) -> None:
        autocomplete = getattr(self, "_autocomplete", None)
        trigger = getattr(autocomplete, "trigger_manual", None)
        if callable(trigger):
            trigger()

    def _on_text_changed_completion(self) -> None:
        """Chiude la lista quando il testo cambia fuori dalla digitazione.

        Confronta il testo prima del cursore con quello registrato quando la
        lista è stata mostrata: durante la digitazione coincidono (il gestore
        la ricrea a ogni SCN_CHARADDED), mentre undo/redo, paste e replace non
        emettono SCN_CHARADDED e lasciano la lista con un prefisso obsoleto.
        """
        popup = self._user_list_popup
        if popup is None:
            return
        try:
            line, col = self.getCursorPosition()
            current = text_before_cursor(self, line, col)
        except (RuntimeError, AttributeError):
            current = ""
        if current != self._user_list_text_key:
            self._dismiss_user_list_popup(suppress=False)

    def _hide_user_list_popup(self) -> None:
        try:
            self._user_list_timer.stop()
        except RuntimeError:
            pass
        self._user_list_anchor_line = -1
        self._user_list_text_key = ""
        popup = self._user_list_popup
        if popup is not None:
            self._user_list_popup = None
            self._user_list_id = 0
            try:
                popup.close()
                popup.deleteLater()
            except RuntimeError:
                pass

    def mousePressEvent(self, event) -> None:
        """Un click nell'editor chiude sempre i popup di hover e completamento."""
        self._hide_hover_popup()
        self._dismiss_user_list_popup()
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            position = self.SendScintilla(
                QsciScintilla.SCI_POSITIONFROMPOINTCLOSE,
                int(event.position().x()), int(event.position().y()),
            )
            if position != -1 and "markdown" in getattr(self, "_current_language", "").lower():
                from core.markdown_features import wikilink_at
                click_line, click_col = self.lineIndexFromPosition(position)
                prefix = "\n".join(self.text(i) for i in range(click_line))
                char_position = len(prefix) + (1 if click_line else 0) + click_col
                wiki = wikilink_at(self.text(), char_position)
                if wiki is not None:
                    handler = getattr(self.window(), "open_markdown_wikilink", None)
                    if handler is not None:
                        handler(wiki.target)
                        event.accept()
                        return
            token = self._latex_semantic_at_position(position)
            if token is not None and self._navigate_latex_semantic(token):
                event.accept()
                return
        super().mousePressEvent(event)

    def focusOutEvent(self, event) -> None:
        """Perdita del focus: chiude il popup di hover.

        Il popup di completamento è gestito da _on_app_focus_changed, che sa
        distinguere il focus che passa alla lista stessa (da non chiudere).
        """
        self._hide_hover_popup()
        super().focusOutEvent(event)

    def _on_app_focus_changed(self, _old, now) -> None:
        """Chiude il completamento quando il focus va fuori da editor e lista."""
        if self._user_list_showing:
            # Durante show()/setFocus() alcuni WM emettono focusChanged(None)
            # o lo consegnano prima che il popup abbia il focus: non chiudere.
            return
        popup = self._user_list_popup
        if popup is None:
            return
        if now is popup or now is self:
            return
        try:
            if now is not None and (
                popup.isAncestorOf(now) or self.isAncestorOf(now)
            ):
                return
        except (RuntimeError, TypeError):
            pass
        self._dismiss_user_list_popup(suppress=False)

    def wheelEvent(self, event) -> None:
        """Ctrl+Scroll → zoom."""
        self._hide_hover_popup()
        self._dismiss_user_list_popup(suppress=False)
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta > 0:
                self.zoom_in()
            else:
                self.zoom_out()
            event.accept()
            return
        super().wheelEvent(event)

    # ── Auto-indent paste ─────────────────────────────────────────────────────

    def set_auto_indent_paste(self, enabled: bool) -> None:
        self._auto_indent_paste = enabled

    def _smart_paste(self) -> None:
        """Incolla: in file .tex con immagine nella clipboard apre la procedura guidata."""
        _is_latex = (
            (self.file_path and self.file_path.suffix.lower() == ".tex") or
            getattr(self, "_current_language", "").lower() == "latex"
        )
        if _is_latex and not QApplication.clipboard().image().isNull():
            self.paste_clipboard_image_requested.emit()
            return
        self.paste()

    def paste(self) -> None:
        """Override paste nativo: sopprime SCN_CHARADDED durante l'operazione."""
        self._in_paste = True
        try:
            super().paste()
        finally:
            self._in_paste = False

    def _paste_with_indent(self, text: str) -> None:
        """Incolla testo riallineando l'indentazione al contesto corrente."""
        # Determina il punto di inserimento PRIMA di rimuovere la selezione
        if self.hasSelectedText():
            line, col, _, _ = self.getSelection()
        else:
            line, col = self.getCursorPosition()

        cur_line_text = self.text(line).rstrip("\r\n")   # rimuove il \n che QScintilla include
        cur_indent = len(cur_line_text) - len(cur_line_text.lstrip())
        cur_indent_text = cur_line_text[:cur_indent]

        lines = text.splitlines()
        if not lines:
            return

        def _leading(s):
            return len(s) - len(s.lstrip())

        non_empty = [ln for ln in lines if ln.strip()]
        min_indent = min((_leading(ln) for ln in non_empty), default=0)

        result_lines = []
        for i, ln in enumerate(lines):
            if i == 0:
                result_lines.append(ln.lstrip() if non_empty else ln)
            else:
                stripped = ln[min_indent:] if len(ln) >= min_indent else ln.lstrip()
                result_lines.append(cur_indent_text + stripped)

        self._in_paste = True
        self.beginUndoAction()
        if self.hasSelectedText():
            self.removeSelectedText()
        self.insert("\n".join(result_lines))
        new_line = line + len(result_lines) - 1
        new_col = (col + len(result_lines[0])) if len(result_lines) == 1 else len(result_lines[-1])
        self.setCursorPosition(new_line, new_col)
        self.endUndoAction()
        self._in_paste = False

    # ── Bookmark ──────────────────────────────────────────────────────────────

    def _on_margin_clicked(self, margin: int, line: int, modifiers) -> None:
        """Toggle bookmark al click sul margine simboli."""
        if margin == MARGIN_SYMBOLS:
            self.toggle_bookmark(line)

    def toggle_bookmark(self, line: int = -1) -> None:
        """Toggle bookmark sulla riga indicata (0-based). -1 = riga corrente."""
        if line < 0:
            line, _ = self.getCursorPosition()
        mask = self.markersAtLine(line)
        if mask & (1 << MARKER_BOOKMARK):
            self.markerDelete(line, MARKER_BOOKMARK)
        else:
            self.markerAdd(line, MARKER_BOOKMARK)

    def next_bookmark(self) -> None:
        """Sposta il cursore al prossimo bookmark."""
        line, _ = self.getCursorPosition()
        next_line = self.markerFindNext(line + 1, 1 << MARKER_BOOKMARK)
        if next_line < 0:
            # Wrap-around dall'inizio
            next_line = self.markerFindNext(0, 1 << MARKER_BOOKMARK)
        if next_line >= 0:
            self.setCursorPosition(next_line, 0)
            self.ensureLineVisible(next_line)

    def prev_bookmark(self) -> None:
        """Sposta il cursore al bookmark precedente."""
        line, _ = self.getCursorPosition()
        prev_line = self.markerFindPrevious(line - 1, 1 << MARKER_BOOKMARK)
        if prev_line < 0:
            # Wrap-around dalla fine
            prev_line = self.markerFindPrevious(self.lines() - 1, 1 << MARKER_BOOKMARK)
        if prev_line >= 0:
            self.setCursorPosition(prev_line, 0)
            self.ensureLineVisible(prev_line)

    def clear_bookmarks(self) -> None:
        """Rimuove tutti i bookmark dal documento."""
        self.markerDeleteAll(MARKER_BOOKMARK)

    def get_bookmarks(self) -> list[int]:
        """Restituisce la lista delle righe (0-based) con bookmark."""
        bookmarks = []
        line = self.markerFindNext(0, 1 << MARKER_BOOKMARK)
        while line >= 0:
            bookmarks.append(line)
            line = self.markerFindNext(line + 1, 1 << MARKER_BOOKMARK)
        return bookmarks

    # ── Controllo Ortografico ──────────────────────────────────────────────────

    def set_spellcheck_enabled(self, enabled: bool, lang: str = "it") -> None:
        """Attiva o disattiva il controllo ortografico per questo editor."""
        if enabled:
            try:
                self._spell_lang = lang
                self._spell_checker = _shared_spell_checker(lang)
                self._spell_personal |= _load_persisted_personal_words(lang)
                self._spell_text_hash = 0
                self._do_spell_check()
            except ImportError:
                self._spell_checker = None
                print("[SpellCheck] Installa pyspellchecker (pip install pyspellchecker) "
                      "oppure Hunspell con il dizionario della lingua")
        else:
            self._spell_checker = None
            self._spell_timer.stop()
            self._spell_gen += 1
            if self._spell_worker is not None:
                try:
                    self._spell_worker.cancel()
                except RuntimeError:
                    pass
            self._spell_check_range = None
            self._spell_marked_range = None
            self.clearIndicatorRange(0, 0, self.lines(), 0, INDICATOR_SPELL)

    def set_spell_language(self, lang: str) -> None:
        """Cambia la lingua del dizionario senza disabilitare lo spell check."""
        if self._spell_checker is None:
            return
        try:
            self._spell_lang = lang
            self._spell_checker = _shared_spell_checker(lang)
            self._spell_personal |= _load_persisted_personal_words(lang)
            self._spell_text_hash = 0
            self._do_spell_check()
        except Exception:
            pass

    def _do_spell_check(self) -> None:
        """Controlla in background solo il viewport e un piccolo contesto."""
        if not self._spell_checker:
            return

        first_visual = self.SendScintilla(self.SCI_GETFIRSTVISIBLELINE)
        visible_count = max(1, self.SendScintilla(self.SCI_LINESONSCREEN))
        first_line = self.SendScintilla(self.SCI_DOCLINEFROMVISIBLE, first_visual)
        last_line = self.SendScintilla(
            self.SCI_DOCLINEFROMVISIBLE, first_visual + visible_count
        )
        if last_line < first_line:
            last_line = self.lines() - 1
        start_line = max(0, first_line - _SPELL_CONTEXT_LINES)
        end_line = min(self.lines(), last_line + _SPELL_CONTEXT_LINES + 1)

        # Evita anche la copia di una singola riga patologicamente grande. Le
        # righe saltate restano rappresentate da una riga vuota, quindi gli
        # indici assoluti prodotti dal worker rimangono corretti.
        parts: list[str] = []
        used_bytes = 0
        actual_end = start_line
        for line in range(start_line, end_line):
            line_bytes = self.SendScintilla(self.SCI_LINELENGTH, line)
            if line_bytes > _SPELL_MAX_SNAPSHOT_BYTES:
                parts.append("")
            elif used_bytes + line_bytes > _SPELL_MAX_SNAPSHOT_BYTES:
                break
            else:
                part = self.text(line).rstrip("\r\n")
                parts.append(part)
                used_bytes += line_bytes
            actual_end = line + 1
        text = "\n".join(parts)
        if not text:
            self._spell_text_hash = 0
            if self._spell_marked_range:
                start, end = self._spell_marked_range
                self.clearIndicatorRange(start, 0, end, 0, INDICATOR_SPELL)
                self._spell_marked_range = None
            return

        h = hash((start_line, actual_end, text))
        if h == self._spell_text_hash:
            return
        self._spell_text_hash = h

        if self._spell_worker is not None:
            old = self._spell_worker
            try:
                old.cancel()
                self._old_spell_workers.add(old)
                old.finished.connect(lambda w=old: self._old_spell_workers.discard(w))
            except RuntimeError:
                # Il worker precedente è già stato eliminato (deleteLater) ma il
                # riferimento non era ancora stato azzerato: nulla da cancellare.
                pass
            self._spell_worker = None

        self._spell_gen += 1
        worker = _SpellWorker(
            text,
            self._spell_checker,
            frozenset(self._spell_personal),
            self._spell_gen,
            start_line,
        )
        worker.done.connect(self._on_spell_check_done)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(lambda w=worker: self._clear_spell_worker(w))
        self._spell_worker = worker
        self._spell_check_range = (start_line, actual_end)
        worker.start()

    def _on_spell_text_changed(self) -> None:
        """Invalida subito risultati relativi a coordinate ormai superate."""
        self._spell_gen += 1
        if self._spell_worker is not None:
            try:
                self._spell_worker.cancel()
            except RuntimeError:
                pass
        self._spell_timer.start()

    def _clear_spell_worker(self, worker) -> None:
        if self._spell_worker is worker:
            self._spell_worker = None

    def _on_spell_check_done(self, gen: int, positions: list) -> None:
        if gen != self._spell_gen:
            return
        if self._spell_marked_range:
            start, end = self._spell_marked_range
            self.clearIndicatorRange(start, 0, end, 0, INDICATOR_SPELL)
        if self._spell_check_range:
            start, end = self._spell_check_range
            self.clearIndicatorRange(start, 0, end, 0, INDICATOR_SPELL)
            self._spell_marked_range = self._spell_check_range
        if positions:
            self.SendScintilla(QsciScintilla.SCI_SETINDICATORCURRENT, INDICATOR_SPELL)
        for line_s, col_s, line_e, col_e in positions:
            start = self.positionFromLineIndex(line_s, col_s)
            end = self.positionFromLineIndex(line_e, col_e)
            self.SendScintilla(QsciScintilla.SCI_INDICATORFILLRANGE, start, end - start)

    def contextMenuEvent(self, event) -> None:
        """Menu contestuale: suggerimenti ortografici in cima, poi azioni standard."""
        menu = QMenu(self)

        if self._spell_checker is not None:
            result = self._spell_word_at_point(event.pos().x(), event.pos().y())
            if result is not None:
                word, ls, cs, le, ce = result
                if (len(word) > 2 and not word.isupper()
                        and word.lower() not in self._spell_personal
                        and self._spell_checker.unknown([word])):
                    candidates = self._spell_checker.candidates(word) or set()
                    suggestions = sorted(candidates - {word.lower()})[:8]
                    if suggestions:
                        for s in suggestions:
                            act = menu.addAction(s)
                            act.triggered.connect(
                                lambda _checked, s=s, ls=ls, cs=cs, le=le, ce=ce:
                                self._spell_replace(ls, cs, le, ce, s)
                            )
                    else:
                        na = menu.addAction(tr("label.spell_no_suggestions"))
                        na.setEnabled(False)
                    menu.addSeparator()
                    add_act = menu.addAction(tr("label.spell_add_dict"))
                    add_act.triggered.connect(lambda _checked, w=word: self._spell_add_to_dictionary(w))
                    ign_act = menu.addAction(tr("label.spell_ignore_all"))
                    ign_act.triggered.connect(lambda _checked, w=word: self._spell_add_to_personal(w))
                    menu.addSeparator()

        # Converti in tabella (visibile solo se la selezione è tabulare)
        if self.hasSelectedText():
            parsed = _parse_tabular_text(self.selectedText())
            if parsed is not None:
                conv_menu = menu.addMenu(tr("action.convert_table"))

                md_menu  = conv_menu.addMenu(tr("action.convert_table_md"))
                a = md_menu.addAction(tr("action.table_header_row"))
                a.triggered.connect(lambda _: self._convert_selection_to_table("markdown", True))
                a = md_menu.addAction(tr("action.table_data_rows"))
                a.triggered.connect(lambda _: self._convert_selection_to_table("markdown", False))

                tex_menu = conv_menu.addMenu(tr("action.convert_table_tex"))
                a = tex_menu.addAction(tr("action.table_header_row"))
                a.triggered.connect(lambda _: self._convert_selection_to_table("tabularx", True))
                a = tex_menu.addAction(tr("action.table_data_rows"))
                a.triggered.connect(lambda _: self._convert_selection_to_table("tabularx", False))

                menu.addSeparator()

        # Submenu cambio lingua dizionario (mostrato solo se spell check attivo)
        if self._spell_checker is not None:
            menu.addSeparator()
            lang_menu = menu.addMenu(tr("action.spell_lang"))
            _current_lang = self._spell_lang or "it"
            from PyQt6.QtGui import QActionGroup as _LangAG
            _lang_ag = _LangAG(menu)
            _lang_ag.setExclusive(True)
            for _lcode, _llabel in [
                ("it", "Italiano"), ("en", "English"), ("de", "Deutsch"),
                ("fr", "Français"), ("es", "Español"), ("pl", "Polski"),
            ]:
                _la = lang_menu.addAction(_llabel)
                _la.setCheckable(True)
                _la.setChecked(_lcode == _current_lang)
                _la.triggered.connect(
                    lambda _checked, c=_lcode: self._change_spell_lang_from_context(c)
                )
                _lang_ag.addAction(_la)
            menu.addSeparator()

        cut   = menu.addAction(tr("action.cut"))
        cut.triggered.connect(self.cut)
        cut.setEnabled(self.hasSelectedText())
        copy  = menu.addAction(tr("action.copy"))
        copy.triggered.connect(self.copy)
        copy.setEnabled(self.hasSelectedText())
        paste = menu.addAction(tr("action.paste"))
        paste.triggered.connect(self._smart_paste)
        menu.addSeparator()

        # "Vai alla corrispondenza": stessa logica di Ctrl+] ma dal punto
        # cliccato invece che dal cursore — utile per saltare da un
        # \begin{ambiente}/graffa aperta direttamente al suo \end{}/graffa
        # di chiusura senza dover prima spostare il cursore lì.
        # SCI_POSITIONFROMPOINTCLOSE (a differenza di SCI_POSITIONFROMPOINT)
        # restituisce -1 se il punto non è vicino a un carattere, invece di
        # agganciarsi comunque alla posizione più vicina.
        click_pos = self.SendScintilla(QsciScintilla.SCI_POSITIONFROMPOINTCLOSE,
                                        event.pos().x(), event.pos().y())
        if click_pos != -1:
            click_line, click_col = self.lineIndexFromPosition(click_pos)
            goto_match = menu.addAction(tr("action.go_to_matching"))
            goto_match.triggered.connect(
                lambda _checked, l=click_line, c=click_col: self._context_go_to_matching(l, c)
            )
            menu.addSeparator()

            if "markdown" in getattr(self, "_current_language", "").lower():
                from core.markdown_features import wikilink_at
                line_prefix = "\n".join(self.text(i) for i in range(click_line))
                char_pos = len(line_prefix) + (1 if click_line else 0) + click_col
                wiki = wikilink_at(self.text(), char_pos)
                if wiki is not None:
                    open_wiki = menu.addAction(f"Apri wikilink: [[{wiki.target}]]")
                    open_wiki.triggered.connect(
                        lambda _checked, target=wiki.target: getattr(
                            self.window(), "open_markdown_wikilink", lambda _target: None
                        )(target)
                    )
                    menu.addSeparator()

            semantic = self._latex_semantic_at_position(click_pos)
            if semantic is not None:
                action_label = {
                    "label": "Vai alla definizione dell'etichetta",
                    "reference": "Vai alla definizione del riferimento",
                    "citation": "Apri la voce BibTeX",
                }.get(semantic["kind"], "Vai alla destinazione")
                semantic_action = menu.addAction(
                    f"{action_label}: {semantic['key']}"
                )
                semantic_action.triggered.connect(
                    lambda _checked, token=semantic:
                    self._navigate_latex_semantic(token)
                )
                menu.addSeparator()

            documentation = self._latex_documentation_target(click_pos)
            if documentation is not None:
                target, package = documentation
                texdoc_action = menu.addAction(f"Apri texdoc: {target}")
                texdoc_action.triggered.connect(
                    lambda _checked, value=target: self._open_latex_texdoc(value)
                )
                ctan_action = menu.addAction(
                    f"Apri documentazione CTAN: {package or target}"
                )
                ctan_action.triggered.connect(
                    lambda _checked, value=package or target:
                    self._open_latex_ctan(value)
                )
                menu.addSeparator()

        sel   = menu.addAction(tr("action.select_all"))
        sel.triggered.connect(self.selectAll)

        # Permette ai plugin di aggiungere voci al menu contestuale
        self.context_menu_requested.emit(menu)

        menu.exec(event.globalPos())

    def _latex_semantic_at_position(self, position: int) -> dict | None:
        """Return the local semantic token under a Scintilla position.

        Scansiona solo una piccola finestra di righe attorno al click: la
        versione precedente copiava e analizzava l'intero documento a ogni
        Ctrl+clic o tasto destro.
        """
        if position < 0:
            return None
        path = self.file_path
        language = getattr(self, "_current_language", "").lower()
        if not ((path and path.suffix.lower() in {".tex", ".ltx", ".latex"})
                or language in {"latex", "tex", "plain tex", "plaintex"}):
            return None
        try:
            line, byte_col = self.lineIndexFromPosition(position)
        except Exception:
            return None
        total = self.lines()
        if line < 0 or line >= total:
            return None
        line_start = max(0, line - 4)
        line_end = min(total, line + 5)
        window_lines = [self.text(i) for i in range(line_start, line_end)]
        window = "\n".join(window_lines)
        line_text = self.text(line)
        # lineIndexFromPosition restituisce la colonna in caratteri (Qt
        # converte internamente dalla posizione byte di Scintilla).
        char_col = max(0, min(byte_col, len(line_text)))
        local_pos = (
            sum(len(self.text(i)) + 1 for i in range(line_start, line))
            + char_col
        )

        from core.latex_citations import extract_latex_citation_occurrences
        from core.latex_parser import extract_label_reference_occurrences

        occurrences = extract_label_reference_occurrences(window)
        occurrences.extend(extract_latex_citation_occurrences(window))
        for item in occurrences:
            if item["command_start"] <= local_pos < item["end"]:
                return dict(item)
        return None

    @staticmethod
    def _same_path(left: Path | None, right: Path | None) -> bool:
        if left is None or right is None:
            return left is right
        try:
            return left.resolve() == right.resolve()
        except OSError:
            return left == right

    def _semantic_hover_text(self, token: dict) -> str:
        """Tooltip semantico, con il numero compilato quando ``.aux`` esiste."""
        key = _html_escape(token["key"])
        if token["kind"] == "citation":
            detail = self._citation_hover_detail(token["key"])
            if detail:
                return (
                    f"<b>Citation:</b> {key}<br>"
                    f"{detail}<br>"
                    "Ctrl+clic per aprire la definizione"
                )
            return (
                f"<b>Citation:</b> {key}<br>"
                "Ctrl+clic per aprire la definizione"
            )
        detail = self._compiled_label_detail(token["key"])
        if not detail:
            return (
                f"<b>Label:</b> {key}<br>"
                "Ctrl+clic per aprire la definizione"
            )
        return (
            f"<b>Label:</b> {key}<br>"
            f"Compilato: <b>{detail}</b><br>"
            "Ctrl+clic per aprire la definizione"
        )

    def _citation_hover_detail(self, key: str) -> str:
        """Autore, anno e titolo dell'entry BibTeX citata, se disponibili."""
        if not self.file_path:
            return ""
        try:
            from core.latex_bib_metadata import bibtex_metadata_for
            metadata = bibtex_metadata_for(self.file_path).get(key)
        except Exception:
            return ""
        if not metadata:
            return ""
        author = metadata.get("author", "")
        year = metadata.get("year", "")
        title = metadata.get("title", "")
        parts: list[str] = []
        if author and year:
            parts.append(
                f"{_html_escape(author)} ({_html_escape(year)})")
        elif author:
            parts.append(_html_escape(author))
        elif year:
            parts.append(f"({_html_escape(year)})")
        if title:
            parts.append(f"<i>{_html_escape(title)}</i>")
        return " — ".join(parts)

    def _compiled_label_detail(self, key: str) -> str:
        """Numero e pagina reali dal ``.aux`` dell'ultima compilazione."""
        if not self.file_path:
            return ""
        try:
            from core.latex_artifacts import (
                collect_aux_newlabels,
                find_project_aux,
            )
            from core.latex_project import LatexProjectContext
            root = LatexProjectContext(self.file_path).root
            aux_path = find_project_aux(root)
            if aux_path is None:
                return ""
            label = collect_aux_newlabels(aux_path).get(key)
        except Exception:
            return ""
        if label is None:
            return ""
        parts = []
        if label.number:
            parts.append(_html_escape(label.number))
        if label.page:
            parts.append(f"p. {_html_escape(label.page)}")
        return ", ".join(parts)

    def _cancel_semantic_worker(self) -> None:
        self._semantic_gen += 1
        worker = self._semantic_worker
        if worker is None:
            return
        try:
            worker.done.disconnect()
        except (RuntimeError, TypeError):
            pass
        try:
            worker.cancel()
        except RuntimeError:
            pass
        self._old_semantic_workers.append(worker)
        self._semantic_worker = None

    def _navigate_latex_semantic(self, token: dict) -> bool:
        """Risolve il riferimento in background e naviga quando è pronto."""
        if token.get("kind") not in {"label", "reference", "citation"}:
            return False
        self._cancel_semantic_worker()
        generation = self._semantic_gen
        worker = _LatexSemanticWorker(
            generation, token["kind"], token["key"],
            self.text(), self.file_path,
        )
        worker.done.connect(self._on_semantic_resolved)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(
            lambda w=worker: self._forget_semantic_worker(w)
        )
        self._semantic_worker = worker
        self._old_semantic_workers.append(worker)
        _ACTIVE_SEMANTIC_WORKERS.add(worker)
        worker.finished.connect(
            lambda w=worker: _ACTIVE_SEMANTIC_WORKERS.discard(w)
        )
        worker.start()
        return True

    def _forget_semantic_worker(self, worker) -> None:
        try:
            self._old_semantic_workers.remove(worker)
        except ValueError:
            pass
        if self._semantic_worker is worker:
            self._semantic_worker = None

    def _on_semantic_resolved(self, generation: int, info) -> None:
        if generation != self._semantic_gen:
            return
        self._semantic_worker = None
        if not info:
            return
        target_path, line, column, _kind, _key = info
        if line is None or column is None:
            return
        self._navigate_to_semantic_target(target_path, line, column)

    def _navigate_to_semantic_target(self, target_path, line: int,
                                     column: int) -> None:
        if target_path is None or self._same_path(target_path, self.file_path):
            self.setCursorPosition(line, column)
            self.ensureLineVisible(line)
            self.SendScintilla(QsciScintilla.SCI_SCROLLCARET)
            return

        window = self.window()
        tab_manager = getattr(window, "_tab_manager", None)
        if tab_manager is None:
            return

        def find_editor():
            for editor in (tab_manager.all_editors()
                           if hasattr(tab_manager, "all_editors") else []):
                if self._same_path(getattr(editor, "file_path", None), target_path):
                    return editor
            return None

        def focus_target() -> None:
            editor = find_editor()
            if editor is None:
                return
            tab_manager.set_current_editor(editor)
            editor.setCursorPosition(line, column)
            editor.ensureLineVisible(line)
            editor.SendScintilla(QsciScintilla.SCI_SCROLLCARET)

        existing = find_editor()
        if existing is not None:
            tab_manager.set_current_editor(existing)
            loader = getattr(window, "_lazy_loaders", {}).get(existing)
            if loader is not None and hasattr(loader, "load_finished"):
                loader.load_finished.connect(focus_target)
            else:
                focus_target()
            return

        opener = getattr(window, "open_files", None)
        if not callable(opener):
            return
        try:
            opener([target_path])
        except (OSError, RuntimeError, ValueError):
            return

        def prepare_target() -> None:
            editor = find_editor()
            if editor is None:
                return
            loader = getattr(window, "_lazy_loaders", {}).get(editor)
            if loader is not None and hasattr(loader, "load_finished"):
                loader.load_finished.connect(focus_target)
            else:
                focus_target()

        QTimer.singleShot(0, prepare_target)

    def _latex_documentation_target(self, position: int) -> tuple[str, str | None] | None:
        """Restituisce comando/pacchetto sotto il cursore per la documentazione."""
        language = getattr(self, "_current_language", "").lower()
        if "latex" not in language and "tex" not in language:
            return None
        line, column = self.lineIndexFromPosition(position)
        text = self.text(line)
        for match in re.finditer(
                r"\\(?:usepackage|RequirePackage|documentclass)(?:\[[^]]*\])?\{([^}]+)\}",
                text):
            if match.start(1) <= column <= match.end(1):
                # \usepackage{foo,bar}: apre la documentazione del pacchetto
                # effettivamente sotto il cursore, non sempre il primo.
                names = match.group(1)
                base = match.start(1)
                for package_match in re.finditer(r"[^,\s]+", names):
                    if base + package_match.start() <= column <= base + package_match.end():
                        package = package_match.group(0)
                        return package, package
                package = names.split(",", 1)[0].strip()
                return package, package
        for match in re.finditer(r"\\([A-Za-z@]+)", text):
            if match.start() <= column <= match.end():
                return match.group(1), None
        return None

    @staticmethod
    def _open_latex_texdoc(target: str) -> None:
        from PyQt6.QtCore import QProcess
        if not QProcess.startDetached("texdoc", [target]):
            from core.external_open import open_url
            open_url(f"https://ctan.org/search?phrase={target}")

    @staticmethod
    def _open_latex_ctan(target: str) -> None:
        from core.external_open import open_url
        safe = re.sub(r"[^A-Za-z0-9_.+-]", "", target)
        open_url(f"https://ctan.org/pkg/{safe}" if safe else "https://ctan.org/")

    def _context_go_to_matching(self, line: int, col: int) -> None:
        """Handler della voce 'Vai alla corrispondenza' nel menu contestuale."""
        if not self.go_to_matching(line, col):
            mw = self.window()
            if hasattr(mw, "statusBar"):
                mw.statusBar().showMessage(tr("msg.no_matching_bracket"), 3000)

    def _spell_word_at_point(self, x: int, y: int):
        """Restituisce (word, line_s, col_s, line_e, col_e) per la parola sotto (x,y)."""
        from PyQt6.QtCore import QPoint
        line = self.lineAt(QPoint(x, y))
        if line < 0:
            return None
        line_text = self.text(line)
        if not line_text:
            return None
        # Posizione Scintilla → indice nella riga
        scin_pos = self.SendScintilla(2023, x, y)  # SCI_POSITIONFROMPOINT = 2023
        _, col = self.lineIndexFromPosition(scin_pos)
        from editor.spellcheck import iter_spell_words
        for start, end_col, word in iter_spell_words(line_text):
            if start <= col <= end_col:
                return (
                    word, line,
                    self.char_col_to_byte_col(line, start), line,
                    self.char_col_to_byte_col(line, end_col),
                )
        return None

    def _spell_replace(self, ls: int, cs: int, le: int, ce: int, replacement: str) -> None:
        """Replace a spell-check range using QScintilla byte columns."""
        start = self.SendScintilla(QsciScintilla.SCI_POSITIONFROMLINE, ls) + cs
        end = self.SendScintilla(QsciScintilla.SCI_POSITIONFROMLINE, le) + ce
        self.SendScintilla(QsciScintilla.SCI_SETSEL, start, end)
        self.replaceSelectedText(replacement)

    def _spell_add_to_personal(self, word: str) -> None:
        """Ignora la parola per la sessione corrente (solo in memoria, non
        persistito): usato da "Ignora tutto" nel menu contestuale."""
        w = word.lower()
        self._spell_personal.add(w)
        # Parola filtrata da _spell_personal (nel worker) e dal menu contestuale:
        # non si scrive nel dizionario condiviso, per non "sporcare" gli altri tab.
        self._spell_text_hash = 0
        self._do_spell_check()

    def _spell_add_to_dictionary(self, word: str) -> None:
        """Aggiunge la parola al dizionario personale permanente: persistito
        su disco per lingua e riletto da ogni editor/sessione futura, a
        differenza di _spell_add_to_personal (solo sessione corrente)."""
        self._spell_add_to_personal(word)
        _persist_personal_word(self._spell_lang, word.lower())

    def _change_spell_lang_from_context(self, lang: str) -> None:
        """Cambia la lingua del dizionario dal context menu e aggiorna Settings."""
        self.set_spell_language(lang)
        try:
            from config.settings import Settings
            Settings.instance().set("spellcheck/language", lang)
        except Exception:
            pass

    # ── Conversione selezione → tabella ──────────────────────────────────────

    def _convert_selection_to_table(self, fmt: str, first_row_is_header: bool) -> None:
        all_rows = _parse_tabular_text(self.selectedText())
        if all_rows is None:
            return
        headers, data = _split_rows_for_table(all_rows, first_row_is_header)
        if fmt == "markdown":
            table_text = _build_md_table(headers, data)
        else:
            table_text = _build_tabularx_table(headers, data)
        self.beginUndoAction()
        self.replaceSelectedText(table_text)
        self.endUndoAction()

    def _on_user_list_selection(self, list_id: int, text: str) -> None:
        """Inserisce la voce selezionata nel testo."""
        if list_id in (2, 4, 9):
            # Chiavi BibTeX (\citep/\citet/…), file paths, temi beamer
            # — rimpiazza il prefisso parziale digitato dopo {
            if list_id == 2:
                text = text.split("  [", 1)[0]
            self._insert_replacing_partial_and_close_brace(text)
        elif list_id == 3:
            # Ambienti LaTeX da \begin{ o \end{ (o da \begin/\end senza
            # ancora la { se il popup è partito subito dopo la parola)
            ac = getattr(self, "_autocomplete", None)
            if ac is not None and getattr(ac, "_env_popup_needs_brace", False):
                # Il popup e' partito da \be, \en, \beg... (parola ancora
                # incompleta): espande la parola parziale a "begin"/"end"
                # prima di aggiungere la { — altrimenti resterebbe \be{...}
                line, col = self.getCursorPosition()
                line_text = self.text(line)[:col]
                m = re.search(r'\\([a-zA-Z]*)$', line_text)
                if m:
                    word = m.group(1)
                    full = "begin" if "begin".startswith(word) else "end"
                    if word != full:
                        self.setSelection(line, col - len(word), line, col)
                        self.removeSelectedText()
                        self.insert(full)
                        col = col - len(word) + len(full)
                        self.setCursorPosition(line, col)
                self.insert("{")
                self.setCursorPosition(line, col + 1)
            line, col = self.getCursorPosition()
            text_before = self.text(line)[:col]
            brace_pos = text_before.rfind('{')
            cmd_before = text_before[:brace_pos] if brace_pos >= 0 else text_before
            if cmd_before.rstrip().endswith("\\end"):
                # \end{...}: nessuna coppia \begin/\end né argomenti obbligatori,
                # basta chiudere il nome dell'ambiente già digitato
                self._insert_replacing_partial_and_close_brace(text)
            else:
                from editor.latex_support import LaTeXSupport
                LaTeXSupport.insert_environment(self, text)
        elif list_id == 5:
            key = text.split("  [")[0] if "  [" in text else text
            self._insert_and_close_brace(key)
        elif list_id == 6:
            self._insert_and_close_brace(text)
        elif list_id == 13:
            # Linguaggi Pygments per \begin{minted}{...} e \mint{...}
            self._insert_replacing_partial_and_close_brace(
                text.split("  [", 1)[0]
            )
        elif list_id == 15:
            # Valore language= dentro \lstset{...}
            self._insert_brace_option_value(text.split("  [", 1)[0])
        elif list_id in (10, 11, 12, 14):
            # Opzioni comando/ambiente/pacchetto da [...] — inserisci senza
            # chiudere e senza cancellare le opzioni precedenti dopo una virgola.
            self._insert_option_value(text)

    def _insert_replacing_partial(self, text: str, delimiter: str) -> None:
        """Sostituisce il prefisso parziale dopo delimiter con text."""
        line, col = self.getCursorPosition()
        line_text = self.text(line)
        text_before = line_text[:col]
        delim_pos = text_before.rfind(delimiter)
        partial = text_before[delim_pos + 1:] if delim_pos >= 0 else ""
        if partial:
            self.setSelection(line, col - len(partial), line, col)
            self.removeSelectedText()
            line, col = self.getCursorPosition()
        self.insert(text)
        self.setCursorPosition(line, col + len(text))

    def _insert_brace_option_value(self, text: str) -> None:
        """Sostituisce il valore dopo ``chiave=`` dentro l'ultima ``{``."""
        line, col = self.getCursorPosition()
        before = self.text(line)[:col]
        brace = before.rfind("{")
        equals = before.rfind("=", brace + 1)
        if brace < 0 or equals < 0:
            self._insert_and_close_brace(text)
            return
        self.setSelection(line, equals + 1, line, col)
        self.removeSelectedText()
        line, col = self.getCursorPosition()
        self.insert(text)
        new_col = col + len(text)
        line_text = self.text(line)
        if new_col < len(line_text) and line_text[new_col] == "}":
            self.setCursorPosition(line, new_col + 1)
        else:
            self.setCursorPosition(line, new_col)
            self.insert("}")
            self.setCursorPosition(line, new_col + 1)

    def _insert_option_value(self, text: str) -> None:
        """Sostituisce solo la chiave/valore corrente dentro ``[...]``.

        A differenza di ``_insert_replacing_partial`` non cancella le opzioni
        precedenti separate da virgola e conserva ``chiave=`` quando si
        completa un valore.
        """
        line, col = self.getCursorPosition()
        line_text = self.text(line)
        before = line_text[:col]
        start = before.rfind("[")
        if start < 0:
            self._insert_replacing_partial(text, delimiter="[")
            return
        token_start = before.rfind(",", start + 1) + 1
        if token_start <= start:
            token_start = start + 1
        while token_start < col and before[token_start].isspace():
            token_start += 1
        current = before[token_start:]
        if "=" in current and "=" not in text:
            equals = before.find("=", token_start)
            if equals >= 0:
                token_start = equals + 1
        if token_start < col:
            self.setSelection(line, token_start, line, col)
            self.removeSelectedText()
            line, col = self.getCursorPosition()
        self.insert(text)
        self.setCursorPosition(line, col + len(text))

    def _insert_replacing_partial_and_close_brace(self, key: str) -> None:
        """Sostituisce l'ultimo token fra graffe e chiude con ``}``.

        Per le citazioni multiple ``\\cite{alpha, be`` sostituisce solo ``be``
        e conserva ``alpha, ``.
        """
        line, col = self.getCursorPosition()
        line_text = self.text(line)
        text_before = line_text[:col]
        brace_pos = text_before.rfind('{')
        token_start = brace_pos + 1 if brace_pos >= 0 else col
        if brace_pos >= 0:
            comma = text_before.rfind(",", brace_pos + 1)
            if comma >= 0:
                token_start = comma + 1
        while token_start < col and text_before[token_start].isspace():
            token_start += 1
        if token_start < col:
            self.setSelection(line, token_start, line, col)
            self.removeSelectedText()
            line, col = self.getCursorPosition()
        self.insert(key)
        new_col = col + len(key)
        line_text = self.text(line)
        if new_col < len(line_text) and line_text[new_col] == '}':
            self.setCursorPosition(line, new_col + 1)
        else:
            self.setCursorPosition(line, new_col)
            self.insert('}')
            self.setCursorPosition(line, new_col + 1)

    def _insert_and_close_brace(self, key: str) -> None:
        """Sostituisce l'ultimo token e chiude con il delimitatore giusto.

        Gestisce sia ``\\ref{``/``\\cite{`` sia ``\\hyperref[`` (chiusura
        ``]``), e sostituisce solo l'elemento dopo l'ultima virgola, così
        ``\\ref{a, b`` non perde ``a`` completando ``b``.
        """
        line, col = self.getCursorPosition()
        line_text = self.text(line)
        text_before = line_text[:col]
        brace_pos = text_before.rfind("{")
        bracket_pos = text_before.rfind("[")
        if bracket_pos > brace_pos:
            closer, open_pos = "]", bracket_pos
        else:
            closer, open_pos = "}", brace_pos
        token_start = open_pos + 1 if open_pos >= 0 else col
        if open_pos >= 0:
            comma = text_before.rfind(",", open_pos + 1)
            if comma >= 0:
                token_start = comma + 1
        while token_start < col and text_before[token_start].isspace():
            token_start += 1
        if token_start < col:
            self.setSelection(line, token_start, line, col)
            self.removeSelectedText()
            line, col = self.getCursorPosition()
        self.insert(key)
        # insert() non sposta il cursore → calcoliamo la nuova posizione
        new_col = col + len(key)
        line_text = self.text(line)
        if new_col < len(line_text) and line_text[new_col] == closer:
            # delimitatore già presente (inserito automaticamente) — salta oltre
            self.setCursorPosition(line, new_col + 1)
        else:
            # delimitatore assente (testo scritto manualmente) — lo aggiungiamo
            self.setCursorPosition(line, new_col)
            self.insert(closer)
            self.setCursorPosition(line, new_col + 1)

    # ── Tooltip Immagini (Hover) ──────────────────────────────────────────────

    def _hide_hover_popup(self) -> None:
        """Distrugge il popup dell'immagine se esiste."""
        self._cancel_hover_render()
        self._hover_popup_timer.stop()
        if hasattr(self, '_hover_popup') and self._hover_popup:
            self._hover_popup.hide()
            self._hover_popup.deleteLater()
            self._hover_popup = None

    def _on_dwell_end(self, position: int, x: int, y: int) -> None:
        """Il mouse si è spostato, nascondi l'immagine."""
        self._cancel_hover_render()
        self._hide_hover_popup()

    def _cancel_hover_render(self) -> None:
        self._hover_render_gen += 1
        worker = self._hover_render_worker
        if worker is None:
            return
        try:
            worker.done.disconnect()
        except (RuntimeError, TypeError):
            pass
        try:
            worker.cancel()
        except RuntimeError:
            pass
        self._old_hover_render_workers.append(worker)
        self._hover_render_worker = None

    def _start_hover_render(self, kind: str, payload, x: int, y: int,
                            cache_key=None) -> None:
        self._cancel_hover_render()
        generation = self._hover_render_gen
        worker = _HoverRenderWorker(generation, kind, payload)
        worker.done.connect(
            lambda gen, image, xx=x, yy=y, key=cache_key:
            self._on_hover_render_done(gen, image, xx, yy, key)
        )
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(
            lambda w=worker: self._forget_hover_render_worker(w)
        )
        self._hover_render_worker = worker
        self._old_hover_render_workers.append(worker)
        _ACTIVE_HOVER_WORKERS.add(worker)
        worker.finished.connect(
            lambda w=worker: _ACTIVE_HOVER_WORKERS.discard(w)
        )
        worker.start()

    def _forget_hover_render_worker(self, worker) -> None:
        try:
            self._old_hover_render_workers.remove(worker)
        except ValueError:
            pass
        if self._hover_render_worker is worker:
            self._hover_render_worker = None

    def _on_hover_render_done(self, generation: int, image, x: int, y: int,
                              cache_key=None) -> None:
        if generation != self._hover_render_gen:
            return
        self._hover_render_worker = None
        if image is None or image.isNull():
            return
        if cache_key is not None:
            if len(_MATH_HOVER_CACHE) >= _MATH_HOVER_CACHE_MAX:
                _MATH_HOVER_CACHE.pop(next(iter(_MATH_HOVER_CACHE)))
            _MATH_HOVER_CACHE[cache_key] = image
        from PyQt6.QtGui import QPixmap
        self._create_tooltip_popup(QPixmap.fromImage(image), x, y)

    def _resolve_hover_image(self, reference: str):
        """Risolve un riferimento immagine per l'hover (vedi _resolve_hover_image_path)."""
        return _resolve_hover_image_path(reference, self.file_path, self.text())

    def _math_formula_at(self, line_idx: int, relative_pos: int):
        """Formula grezza del blocco matematico attorno a (riga, colonna), o None."""
        try:
            from core.latex_math import extract_math_block
            first_line = max(0, line_idx - 30)
            last_line = min(self.lines(), line_idx + 31)
            # extract_math_block si aspetta righe SENZA terminatore (fa join
            # con \n): editor.text(i) include il \n finale, che altrimenti
            # sfalserebbe righe/offset e la formula inline non verrebbe trovata.
            window = [self.text(i).rstrip("\r\n")
                      for i in range(first_line, last_line)]
            block = extract_math_block(window, line_idx - first_line, relative_pos)
        except Exception:
            return None
        return block.formula if block is not None else None

    def _arm_inline_math_preview(self) -> None:
        """Riama il debounce della preview formula inline a ogni mossa cursore."""
        try:
            from config.settings import Settings
            if not Settings.instance().get("editor/inline_math_preview", True):
                self._inline_math_timer.stop()
                return
        except Exception:
            pass
        lang = getattr(self, "_current_language", "").lower()
        if not ("latex" in lang or "tex" in lang or "markdown" in lang):
            self._inline_math_timer.stop()
            return
        self._hide_hover_popup()
        self._inline_math_timer.start()

    def _show_inline_math_preview(self) -> None:
        """Mostra la formula renderizzata sotto la riga del cursore (se in math)."""
        line, col = self.getCursorPosition()
        raw = self._math_formula_at(line, col)
        if not raw:
            return
        try:
            x = int(self.SendScintilla(
                QsciScintilla.SCI_POINTXFROMPOSITION, line, col))
            y = int(self.SendScintilla(
                QsciScintilla.SCI_POINTYFROMPOSITION, line))
        except Exception:
            return
        color = self.palette().color(self.foregroundRole()).name()
        snapshot = self.text() if self.length() < 1_000_000 else ""
        self._start_hover_render(
            "math_resolve",
            (raw, str(self.file_path) if self.file_path else None,
             snapshot, color),
            x, y + 16)

    def _on_dwell_start(self, position: int, x: int, y: int) -> None:
        """Il mouse è fermo su una posizione, mostra l'immagine o l'equazione renderizzata."""
        if position < 0:
            return

        self._cancel_hover_render()
        self._hide_hover_popup()

        from editor.lexers import get_language_name

        # Ottieni le informazioni sul testo e sulla posizione
        line_idx = self.SendScintilla(self.SCI_LINEFROMPOSITION, position)
        line_start = self.SendScintilla(self.SCI_POSITIONFROMLINE, line_idx)
        relative_pos = position - line_start
        text = self.text(line_idx)
        lang = get_language_name(self).lower()

        # ---------------------------------------------------------
        # PARTE 1: RICERCA IMMAGINI (File locali, inclusi PDF)
        # ---------------------------------------------------------
        img_patterns = [
            r'\\includegraphics(?:\[.*?\])?\{([^}]+)\}',  # LaTeX
            r'!\[.*?\]\((.*?)\)',                         # Markdown
            r'<img\s+[^>]*src="([^"]+)"'                  # HTML
        ]

        img_path_str = None
        for p in img_patterns:
            for m in re.finditer(p, text):
                if m.start(1) <= relative_pos <= m.end(1):
                    img_path_str = m.group(1)
                    break
            if img_path_str:
                break

        if img_path_str and self.file_path:
            # Risoluzione nel worker: niente resolve()/is_file()/scan del
            # progetto sul GUI thread a ogni dwell.
            snapshot = self.text() if self.length() < 1_000_000 else ""
            self._start_hover_render(
                "image_resolve",
                (img_path_str, str(self.file_path), snapshot), x, y)
            return

        # ---------------------------------------------------------
        # PARTE 2: RICERCA FORMULE MATEMATICHE (LaTeX Math)
        # ---------------------------------------------------------
        if not ("latex" in lang or "tex" in lang or "markdown" in lang):
            # Non LaTeX/Markdown: emetti hover LSP e termina
            self.lsp_hover_requested.emit(line_idx, relative_pos)
            return

        # Cerca un blocco matematico attorno al cursore: le formule display
        # possono attraversare più righe (\[...\], equation, align...). In caso
        # di errore resta il vecchio estrattore a riga singola.
        try:
            raw_formula = self._math_formula_at(line_idx, relative_pos)
            formula_text = None
            if raw_formula is not None:
                block_formula = raw_formula
                # Macro di progetto raccolte nel worker (math_resolve):
                # qui solo l'estrazione del blocco dalla finestra locale.
                color = self.palette().color(self.foregroundRole()).name()
                snapshot = self.text() if self.length() < 1_000_000 else ""
                self._start_hover_render(
                    "math_resolve",
                    (block_formula,
                     str(self.file_path) if self.file_path else None,
                     snapshot, color),
                    x, y)
                return
        except Exception:
            formula_text = _extract_math_formula(text, relative_pos)

        if formula_text:
            from PyQt6.QtGui import QPixmap
            color = self.palette().color(self.foregroundRole()).name()
            cache_key = (formula_text, color)
            image = _MATH_HOVER_CACHE.get(cache_key)
            if image is not None and not image.isNull():
                self._create_tooltip_popup(QPixmap.fromImage(image), x, y)
                return
            self._start_hover_render(
                "math", (formula_text, color), x, y, cache_key
            )
            return

        # ---------------------------------------------------------
        # PARTE 3: RIFERIMENTI LOCALI E CITAZIONI
        # ---------------------------------------------------------
        semantic = self._latex_semantic_at_position(position)
        if semantic is not None:
            self._create_html_tooltip_popup(
                self._semantic_hover_text(semantic), x, y
            )
            return

        # ---------------------------------------------------------
        # PARTE 4: DOCUMENTAZIONE COMANDI LaTeX
        # ---------------------------------------------------------
        if "latex" in lang or "tex" in lang:
            from core.latex_parser import mask_latex_comments
            from editor.latex_tooltips import get_latex_tooltip_html

            # Un comando dentro un commento o in \verb|...| non deve mostrare
            # il tooltip: maschera prima di cercare i token.
            doc_text = mask_latex_comments(text)

            # Cerca \cmd sotto il cursore
            cmd_match = None
            for m in re.finditer(r'\\([a-zA-Z@]+\*?)', doc_text):
                if m.start() <= relative_pos < m.end():
                    cmd_match = m
                    break
            if cmd_match:
                cmd_name = cmd_match.group(1).rstrip('*')
                html = get_latex_tooltip_html(cmd_name)
                if not html:
                    html = get_latex_tooltip_html(cmd_match.group(1))
                if html:
                    self._create_html_tooltip_popup(html, x, y)
                    return

            # Cerca nome ambiente dentro \begin{...} o \end{...}
            for m in re.finditer(r'\\(?:begin|end)\{([a-zA-Z@*]+)\}', doc_text):
                if m.start(1) <= relative_pos <= m.end(1):
                    html = get_latex_tooltip_html(m.group(1))
                    if html:
                        self._create_html_tooltip_popup(html, x, y)
                        return
                    break

        # Nessuna immagine/formula/comando trovato — chiedi LSP
        self.lsp_hover_requested.emit(line_idx, relative_pos)


    # -- Helper per creare il popup con immagine
    def _create_tooltip_popup(self, pixmap, x, y):
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtWidgets import QLabel
        self._hover_popup = QLabel(self, Qt.WindowType.ToolTip)
        self._hover_popup.setPixmap(pixmap)
        background = self.palette().color(self.backgroundRole()).name()
        foreground = self.palette().color(self.foregroundRole()).name()
        self._hover_popup.setStyleSheet(
            f"border: 2px solid {foreground}; background-color: {background};"
            " border-radius: 4px;"
        )
        global_pos = self.mapToGlobal(QPoint(x, y))
        self._hover_popup.move(global_pos.x() + 15, global_pos.y() + 15)
        self._hover_popup.show()
        self._hover_popup_timer.start()

    # -- Helper per creare il popup con HTML (documentazione comandi)
    def _create_html_tooltip_popup(self, html: str, x: int, y: int) -> None:
        from PyQt6.QtCore import QPoint, Qt
        from PyQt6.QtWidgets import QApplication, QLabel
        lbl = QLabel(self, Qt.WindowType.ToolTip)
        # Sfondo fisso crema: uguale alla cella <td> nell'HTML così Qt non
        # inserisce il background nero del tema tra il bordo e il contenuto
        lbl.setStyleSheet(
            "QLabel { background-color: #fdf6d8; color: #1a1a1a;"
            " border: 1px solid #c8ad00; border-radius: 6px;"
            " padding: 0; margin: 0; }"
        )
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.setText(html)
        lbl.setWordWrap(True)
        lbl.setMaximumWidth(460)
        lbl.adjustSize()
        screen = QApplication.primaryScreen().availableGeometry()
        gp = self.mapToGlobal(QPoint(x + 16, y + 18))
        if gp.x() + lbl.width() > screen.right() - 10:
            gp.setX(screen.right() - lbl.width() - 10)
        if gp.y() + lbl.height() > screen.bottom() - 10:
            gp.setY(gp.y() - lbl.height() - 36)
        lbl.move(gp)
        lbl.show()
        self._hover_popup = lbl
        self._hover_popup_timer.start()


    # ── Metodi per compatibilità ─────────────────────────────────────────────

    def print(self, printer) -> None:
        """Stampa il contenuto dell'editor usando QPrinter."""
        from PyQt6.QtGui import QTextDocument

        # Crea un documento di testo dal contenuto dell'editor
        doc = QTextDocument()
        doc.setPlainText(self.text())
        doc.setDefaultFont(self.font())

        # Stampa il documento
        doc.print(printer)



# ─── Test standalone ──────────────────────────────────────────────────────────

if __name__ == "__main__":
    from PyQt6.QtWidgets import QLabel, QMainWindow

    app = QApplication(sys.argv)

    win = QMainWindow()
    win.setWindowTitle("EditorWidget — Test standalone")
    win.resize(900, 600)

    editor = EditorWidget()

    # Lexer Python di test
    lexer = QsciLexerPython()
    lexer.setDefaultFont(editor.font())
    editor.setLexer(lexer)

    # Carica testo di esempio
    sample = '''#!/usr/bin/env python3
"""Test NotePadPQ EditorWidget"""

from pathlib import Path
from i18n.i18n import tr

def saluta(nome: str) -> str:
    """Restituisce un saluto."""
    return f"Ciao, {nome}!"

if __name__ == "__main__":
    print(saluta("mondo"))
    print(tr("action.save"))
'''
    editor.load_content(sample, encoding="UTF-8", line_ending=LineEnding.LF)

    # Statusbar minimale
    sb = win.statusBar()
    info = QLabel("Riga 1, Col 1  |  UTF-8  |  LF")
    sb.addWidget(info)

    def update_cursor(line, col):
        enc  = editor.encoding
        le   = editor.line_ending.label()
        mod  = " [modificato]" if editor.is_modified() else ""
        info.setText(f"Riga {line}, Col {col}  |  {enc}  |  {le}{mod}")

    def update_modified(modified):
        update_cursor(*editor.get_cursor_position_1based())

    editor.cursor_changed.connect(update_cursor)
    editor.modified_changed.connect(update_modified)

    win.setCentralWidget(editor)
    win.show()

    print("=== EditorWidget test ===")
    print(f"Font:         {editor.font().family()} {editor.font().pointSize()}pt")
    print(f"Encoding:     {editor.encoding}")
    print(f"Line ending:  {editor.line_ending.label()}")
    print(f"Righe:        {editor.lines()}")
    print(f"Read-only:    {editor.is_read_only()}")

    sys.exit(app.exec())
