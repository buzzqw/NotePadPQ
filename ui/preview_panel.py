"""
ui/preview_panel.py — Pannello anteprima laterale
NotePadPQ

Split view opzionale affiancata all'editor. Supporta:
  - Markdown  → HTML renderizzato (via python-markdown)
  - HTML      → preview diretta nel QWebEngineView
   - LaTeX     → PDF compilato inline, con struttura ad albero come fallback
  - reStructuredText → HTML via docutils (se installato)

Il pannello si attiva per documento (F12 o menu Visualizza).
L'aggiornamento avviene con un delay configurabile (default 500 ms)
per non appesantire la digitazione.

Integrazione con tab_manager:
    tab_manager.toggle_preview(True/False)
    → crea/mostra/nasconde un PreviewPanel affiancato all'editor corrente.

La compilazione LaTeX è esplicita e usa il profilo configurato in BuildManager;
senza compilatore resta disponibile l'albero della struttura.
"""

from __future__ import annotations

import bisect

# QWebEngineView è opzionale: se non installato si usa QTextBrowser come fallback.
# Non importiamo QtWebEngine qui: caricarne il runtime costa ~31 MB di RAM anche
# se l'utente non apre mai un'anteprima HTML. La presenza si verifica con
# find_spec; le classi si importano solo quando serve creare davvero la view.
import importlib.util as _importlib_util
import json
import os
import re
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QScrollArea,
    QScrollBar,
    QStackedWidget,
    QTextBrowser,
    QToolBar,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from config.settings import Settings
from core.diagnostics import profile_operation
from core.external_open import open_url as _open_url
from core.memory import schedule_trim
from core.qt_thread import SafeQThread
from i18n.i18n import tr

_HAS_WEBENGINE = _importlib_util.find_spec("PyQt6.QtWebEngineWidgets") is not None

# python-markdown opzionale — caricato solo al primo rendering Markdown
_markdown_lib = None
_HAS_MARKDOWN: bool | None = None


def _get_markdown():
    """Carica python-markdown solo quando l'anteprima Markdown viene usata."""
    global _markdown_lib, _HAS_MARKDOWN
    if _HAS_MARKDOWN is None:
        try:
            import markdown as markdown_lib
            _markdown_lib = markdown_lib
            _HAS_MARKDOWN = True
        except ImportError:
            _HAS_MARKDOWN = False
    return _markdown_lib

import re as _re  # noqa: E402


def _fix_img_percent_dimensions(html: str, viewport_width: int = 800) -> str:
    """
    QTextBrowser non supporta width/height percentuali sulle immagini.
    Converte i valori percentuali in pixel usando la larghezza del viewport.
    Lascia invariati i valori già in pixel.
    Chiamare nel thread principale dove viewport_width è noto.
    """
    def _rewrite(m: re.Match) -> str:
        tag = m.group(0)
        changed = False
        for attr in ("width", "height"):
            pat = _re.compile(rf'\b({attr})=["\']?(\d+(?:\.\d+)?)%["\']?', _re.IGNORECASE)
            hit = pat.search(tag)
            if hit:
                pct = float(hit.group(2))
                px = max(1, int(viewport_width * pct / 100))
                tag = pat.sub(rf'{attr}="{px}"', tag)
                changed = True
        return tag if changed else m.group(0)

    return _re.sub(r'<img\b[^>]*>', _rewrite, html, flags=_re.IGNORECASE)

# docutils opzionale — caricato solo al primo rendering reStructuredText
_rst_publish = None
_HAS_DOCUTILS: bool | None = None


def _get_rst_publish():
    """Carica docutils solo quando l'anteprima reStructuredText viene usata."""
    global _rst_publish, _HAS_DOCUTILS
    if _HAS_DOCUTILS is None:
        try:
            from docutils.core import publish_parts
            _rst_publish = publish_parts
            _HAS_DOCUTILS = True
        except ImportError:
            _HAS_DOCUTILS = False
    return _rst_publish

# PyMuPDF opzionale — caricato in lazy loading al primo utilizzo
_fitz = None
_HAS_PYMUPDF: bool | None = None   # None = non ancora verificato

def _get_fitz():
    """Carica PyMuPDF (fitz) al primo utilizzo e ne memorizza l'esito."""
    global _fitz, _HAS_PYMUPDF
    if _HAS_PYMUPDF is None:
        try:
            import fitz as _fitz_mod
            _fitz = _fitz_mod
            _HAS_PYMUPDF = True
        except ImportError:
            _fitz = None
            _HAS_PYMUPDF = False
    return _HAS_PYMUPDF


# ─── Costanti ────────────────────────────────────────────────────────────────

_SUPPORTED_MODES = {"markdown", "html", "latex", "rst", "text", "pdf"}

_CSS_BASE = """
body {
    font-family: -apple-system, 'Segoe UI', sans-serif;
    font-size: 14px;
    line-height: 1.6;
    max-width: 900px;
    margin: 0 auto;
    padding: 1em 1.5em;
    color: #ddd;
    background: #1e1e1e;
}
h1,h2,h3,h4,h5,h6 { color: #9cdcfe; }
code { background: #2d2d2d; border-radius: 3px; padding: 2px 4px; }
pre code { display: block; padding: 0.8em; overflow-x: auto; }
a { color: #4fc1ff; }
blockquote { border-left: 3px solid #555; margin-left: 0; padding-left: 1em; color: #aaa; }
table { border-collapse: collapse; width: 100%; }
th, td { border: 1px solid #444; padding: 6px 10px; }
th { background: #2d2d2d; }
"""

# Scrollbar ad alto contrasto per le aree di scroll dell'anteprima PDF: lo
# sfondo scuro (#404040) del visualizzatore rende lo scrollbar nativo (sottile
# e privo di stile) quasi invisibile con temi di sistema scuri.
_PDF_SCROLLBAR_QSS = """
QScrollBar:vertical {
    background: #2b2b2b;
    width: 14px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #8a8a8a;
    min-height: 24px;
    border: none;
    border-radius: 7px;
}
QScrollBar::handle:vertical:hover {
    background: #aaaaaa;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}
QScrollBar:horizontal {
    background: #2b2b2b;
    height: 14px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #8a8a8a;
    min-width: 24px;
    border: none;
    border-radius: 7px;
}
QScrollBar::handle:horizontal:hover {
    background: #aaaaaa;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0px;
}
"""


class _PdfScrollBar(QScrollBar):
    """QScrollBar che resta visibile anche senza nulla da scorrere.

    Con ScrollBarAlwaysOn lo spazio della scrollbar viene riservato, ma
    quando minimum() == maximum() (pagina che combacia col pannello dopo
    "adatta a larghezza/pagina" o zoom 100%) molti stili nativi (GTK,
    Breeze, Kvantum...) non disegnano proprio la maniglia: lo spazio resta
    vuoto e sembra sparita. In quel caso specifico disegniamo la maniglia
    manualmente; con un range reale lasciamo fare allo stile nativo/QSS
    (già corretto e testato)."""

    def paintEvent(self, event) -> None:
        if self.minimum() != self.maximum():
            super().paintEvent(event)
            return
        from PyQt6.QtGui import QColor, QPainter
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#2b2b2b"))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#8a8a8a"))
        painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 5, 5)


class _ClickableLabel(QLabel):
    """QLabel con click (al rilascio, se non è un drag) e drag di selezione.

    ``clicked(x, y)`` scatta al rilascio quando lo spostamento è < 4px
    (prima scattava alla pressione: un drag per selezionare testo nel PDF
    avrebbe anche fatto partire il SyncTeX inverso). ``drag_moved`` segue
    il trascinamento, ``drag_selected`` lo chiude con il rettangolo finale.
    """
    from PyQt6.QtCore import pyqtSignal as _sig
    clicked = _sig(int, int)
    drag_moved = _sig(int, int, int, int)
    drag_selected = _sig(int, int, int, int)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._press_pos = None
        self._dragging = False

    def mousePressEvent(self, event):
        from PyQt6.QtCore import Qt as _Qt
        if event.button() == _Qt.MouseButton.LeftButton:
            self._press_pos = (int(event.position().x()), int(event.position().y()))
            self._dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            x, y = int(event.position().x()), int(event.position().y())
            x0, y0 = self._press_pos
            if abs(x - x0) > 4 or abs(y - y0) > 4:
                self._dragging = True
            if self._dragging:
                self.drag_moved.emit(x0, y0, x, y)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        from PyQt6.QtCore import Qt as _Qt
        if event.button() == _Qt.MouseButton.LeftButton and self._press_pos is not None:
            x, y = int(event.position().x()), int(event.position().y())
            x0, y0 = self._press_pos
            if self._dragging:
                self.drag_selected.emit(x0, y0, x, y)
            else:
                self.clicked.emit(x, y)
            self._press_pos = None
            self._dragging = False
        super().mouseReleaseEvent(event)


# ─── Preprocessore Markdown per sync bidirezionale ───────────────────────────

def _inject_md_line_anchors(text: str):
    """
    Pre-processa il sorgente Markdown iniettando ancoraggi HTML prima di ogni
    blocco significativo (titoli, capoversi, blocchi di codice, blockquote, ecc.).
    Ritorna (modified_text, sorted_anchor_lines) dove anchor_lines è la lista
    ordinata dei numeri di riga (1-based) per cui è stato inserito un ancoraggio.
    """
    lines = text.split('\n')
    result = []
    anchor_lines = []
    prev_empty = True
    in_fence = False

    for i, line in enumerate(lines):
        stripped = line.strip()
        is_empty = not stripped
        is_fence = stripped.startswith('```') or stripped.startswith('~~~')
        # L'ancora va inserita prima di aggiornare in_fence: in questo modo
        # anche l'apertura di un blocco Mermaid/code viene associata alla sua
        # prima riga. Le righe interne e la chiusura restano senza ancore.
        if not is_empty and not in_fence:
            if prev_empty or stripped.startswith('#') or is_fence:
                lineno = i + 1
                if not prev_empty:
                    result.append('')   # riga vuota prima dell'ancora se non c'è già
                result.append(f'<a name="line-{lineno}"></a>')
                result.append('')       # riga vuota dopo l'ancora per separare il blocco
                anchor_lines.append(lineno)
        result.append(line)
        if is_fence:
            in_fence = not in_fence
        prev_empty = is_empty

    return '\n'.join(result), anchor_lines


# ─── Sicurezza del rendering Markdown ───────────────────────────────────────────
#
# Python-Markdown usa espressioni regolari che diventano quadratiche (o
# peggiori) su input patologici: parentesi quadre non chiuse, '<' senza tag
# chiuso, sequenze molto dense di marcatori di enfasi o backtick. Un testo
# incollato di poche decine di KB può quindi saturare una CPU per minuti.
# Le regex sono in C e non rilasciano il GIL, perciò il worker QThread non
# basta: la GUI resta bloccata esattamente come se il rendering avvenisse sul
# thread principale. Neutralizziamo i pattern noti prima del rendering e,
# quando la densità di marcatori è troppo alta, ripieghiamo sul testo semplice
# invece di rischiare un blocco.

_MD_MIN_SANITIZE_CHARS = 10_000
_MD_MARKER_DENSITY_LIMIT = 0.20
_MD_BACKTICK_DENSITY_LIMIT = 0.25
_MD_MAX_BRACKET_DEPTH = 256
_MD_TOC_MAX_HEADINGS = 1000

_MD_FENCE_LINE_RE = re.compile(r"[ \t]{0,3}(`{3,}|~{3,})")
_MD_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+\S", re.MULTILINE)


def _markdown_code_mask(text: str) -> bytearray:
    """Marca con 1 i caratteri dentro blocchi/inline code (approssimativo).

    Serve solo a non alterare il codice quando neutralizziamo i pattern
    patologici: una stima leggermente conservativa va bene, l'importante è
    restare O(n).
    """
    n = len(text)
    mask = bytearray(n)
    in_fence = False
    fence_char = ""
    i = 0
    line_start = 0
    while i < n:
        if i == line_start:
            match = _MD_FENCE_LINE_RE.match(text, i)
            if match:
                char = match.group(1)[0]
                if not in_fence:
                    in_fence = True
                    fence_char = char
                elif char == fence_char:
                    in_fence = False
                end = text.find("\n", i)
                if end < 0:
                    end = n
                mask[i:end] = b"\x01" * (end - i)
                i = end
                continue
        if in_fence:
            mask[i] = 1
            if text[i] == "\n":
                line_start = i + 1
            i += 1
            continue
        if text[i] == "`":
            run = 1
            while i + run < n and text[i + run] == "`":
                run += 1
            end = text.find("`" * run, i + run)
            if end >= 0:
                mask[i:end + run] = b"\x01" * (end + run - i)
                i = end + run
                continue
        if text[i] == "\n":
            line_start = i + 1
        i += 1
    return mask


def _sanitize_markdown_source(text: str) -> tuple[str, bool]:
    """Rende innocuo il Markdown prima di passarlo a python-markdown.

    Ritorna ``(testo, troppo_complesso)``. Se ``troppo_complesso`` è True il
    chiamante deve mostrare il testo semplice: il rendering Markdown di quel
    contenuto non può essere interrotto in modo sicuro.
    """
    if not text:
        return text, False

    # Backtick: il processore inline di python-markdown è quadratico anche
    # quando le coppie sono formalmente chiuse, quindi contiamo anche quelli
    # dentro il codice.
    if len(text) >= _MD_MIN_SANITIZE_CHARS:
        if text.count("`") / len(text) > _MD_BACKTICK_DENSITY_LIMIT:
            return text, True

    mask = _markdown_code_mask(text)

    if len(text) >= _MD_MIN_SANITIZE_CHARS:
        content_chars = len(text) - sum(mask)
        if content_chars > 0:
            markers = sum(
                1 for index, char in enumerate(text)
                if not mask[index] and char in "_*"
            )
            if markers / content_chars > _MD_MARKER_DENSITY_LIMIT:
                return text, True

    # Parentesi quadre non chiuse: il parser dei link le prova a chiudere
    # ripetutamente, con costo quadratico. Renderle letterali non cambia
    # l'aspetto finale.
    unmatched_brackets: list[int] = []
    max_bracket_depth = 0
    for index, char in enumerate(text):
        if mask[index]:
            continue
        if char == "[":
            unmatched_brackets.append(index)
            if len(unmatched_brackets) > max_bracket_depth:
                max_bracket_depth = len(unmatched_brackets)
        elif char == "]" and unmatched_brackets:
            unmatched_brackets.pop()

    # Parentesi annidate molto in profondità: anche se formalmente chiuse il
    # parser dei link ha costo quadratico. Le parentesi non chiuse vengono
    # neutralizzate sotto, quindi valutiamo solo l'annidamento che rimane
    # davvero bilanciato dopo la sanificazione.
    if unmatched_brackets:
        unmatched = set(unmatched_brackets)
        depth = 0
        balanced_depth = 0
        for index, char in enumerate(text):
            if mask[index] or index in unmatched:
                continue
            if char == "[":
                depth += 1
                if depth > balanced_depth:
                    balanced_depth = depth
            elif char == "]" and depth:
                depth -= 1
    else:
        balanced_depth = max_bracket_depth
    if balanced_depth > _MD_MAX_BRACKET_DEPTH:
        return text, True

    # '<' senza un '>' successivo sulla stessa riga: il parser HTML inline
    # tenta di interpretarlo come tag. L'entità &lt; ha lo stesso aspetto.
    angles: list[int] = []
    for index, char in enumerate(text):
        if char != "<" or mask[index]:
            continue
        line_end = text.find("\n", index)
        if line_end < 0:
            line_end = len(text)
        if text.find(">", index + 1, line_end) < 0:
            angles.append(index)

    if not unmatched_brackets and not angles:
        return text, False

    chars = list(text)
    for index in unmatched_brackets:
        chars[index] = "\\["
    for index in angles:
        chars[index] = "&lt;"
    return "".join(chars), False


def _markdown_heading_count(text: str) -> int:
    """Conta i titoli veri, escludendo quelli dentro blocchi di codice."""
    if not text:
        return 0
    mask = _markdown_code_mask(text)
    return sum(
        1 for match in _MD_HEADING_RE.finditer(text)
        if not mask[match.start()]
    )


# ─── Worker thread per rendering Markdown ────────────────────────────────────────

class _MarkdownWorker(SafeQThread):
    """
    Esegue il rendering Markdown in un thread separato.
    Il thread principale non viene mai bloccato, indipendentemente
    dalla dimensione del documento.
    """
    result_ready = pyqtSignal(str, list, bool)  # (html, anchor_lines, needs_js)

    def __init__(self, text: str):
        super().__init__()
        self._text = text

    def run(self) -> None:
        try:
            import re as _re
            safe_text, too_complex = _sanitize_markdown_source(self._text)
            if too_complex:
                # Il rendering Markdown di questo contenuto non può essere
                # interrotto in modo sicuro: mostriamo il testo semplice
                # invece di bloccare la GUI per minuti.
                import html as _html
                self.result_ready.emit(
                    _wrap_html("<pre>" + _html.escape(safe_text) + "</pre>"),
                    [],
                    False,
                )
                return

            preprocessed, anchor_lines = _inject_md_line_anchors(safe_text)
            from core.markdown_features import expand_wikilinks_for_preview
            preprocessed = expand_wikilinks_for_preview(preprocessed)
            markdown_lib = _get_markdown()
            if markdown_lib is not None:
                # Inject markdown="1" into <div> tags that lack it so that
                # md_in_html renders Markdown inside them (GitHub-style behaviour).
                preprocessed = _re.sub(
                    r'<(div)(\s[^>]*)?>',
                    lambda m: f'<div{m.group(2) or ""} markdown="1">'
                              if 'markdown=' not in (m.group(2) or '') else m.group(0),
                    preprocessed,
                )
                # L'estensione toc diventa quadratica con migliaia di titoli:
                # sugli indici grandi la disattiviamo (le ancore di sync sono
                # comunque iniettate da _inject_md_line_anchors).
                extensions = ["tables", "fenced_code"]
                if _markdown_heading_count(safe_text) <= _MD_TOC_MAX_HEADINGS:
                    extensions.append("toc")
                extensions.append("md_in_html")
                body = markdown_lib.markdown(preprocessed, extensions=extensions)
            else:
                import html as _html
                body = "<pre>" + _html.escape(safe_text) + "</pre>"
                anchor_lines = []

            has_math = bool(
                "$" in self._text and _re.search(r'\$[\s\S]+?\$', self._text)
            )

            # Mermaid: rileva blocchi ```mermaid e converti per il renderer JS
            from config.settings import Settings as _S
            mermaid_enabled = _S.instance().get("preview/mermaid", True)
            has_mermaid = mermaid_enabled and bool(
                _re.search(r'```\s*mermaid', self._text)
            )
            if has_mermaid:
                # fenced_code produce <pre><code class="language-mermaid">...</code></pre>
                # mermaid.js si aspetta <div class="mermaid">...</div>
                body = _re.sub(
                    r'<pre><code class="language-mermaid">(.*?)</code></pre>',
                    lambda m: '<div class="mermaid">' + m.group(1) + '</div>',
                    body,
                    flags=_re.DOTALL,
                )

            needs_js = has_math or has_mermaid
            self.result_ready.emit(
                _wrap_html(body, math=has_math, mermaid=has_mermaid),
                anchor_lines,
                needs_js,
            )
        except Exception as e:
            import html as _html
            self.result_ready.emit(
                _wrap_html(f"<pre>Errore rendering: {_html.escape(str(e))}</pre>"),
                [],
                False,
            )


# ─── PreviewPanel ─────────────────────────────────────────────────────────────

class _SyncTeXFwdWorker(SafeQThread):
    """Esegue `synctex view` in background per non bloccare la UI."""

    done = pyqtSignal(int, object)  # (generation, result_dict or None)

    def __init__(self, tex_path, pdf_path, line: int, col: int, generation: int):
        super().__init__(None)
        self._tex_path  = tex_path
        self._pdf_path  = pdf_path
        self._line      = line
        self._col       = col
        self._gen       = generation
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            from editor.synctex import SyncTeX
            sx     = SyncTeX(self._tex_path, self._pdf_path)
            result = sx.tex_to_pdf(self._line, col=self._col)
            if not self._cancelled:
                self.done.emit(self._gen, result)
        except Exception:
            if not self._cancelled:
                self.done.emit(self._gen, None)


class _SyncTeXBwdWorker(SafeQThread):
    """Esegue `synctex edit` (pdf -> tex) in background: il click sul PDF
    per saltare al sorgente invocava il subprocess sul thread GUI."""

    done = pyqtSignal(int, object)  # (generation, result_dict or None)

    def __init__(self, tex_path, pdf_path, page: int, x: float, y: float, generation: int):
        super().__init__(None)
        self._tex_path  = tex_path
        self._pdf_path  = pdf_path
        self._page      = page
        self._x         = x
        self._y         = y
        self._gen       = generation
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            from editor.synctex import SyncTeX
            sx     = SyncTeX(self._tex_path, self._pdf_path)
            result = sx.pdf_to_tex(self._page, self._x, self._y)
            if not self._cancelled:
                self.done.emit(self._gen, result)
        except Exception:
            if not self._cancelled:
                self.done.emit(self._gen, None)


class _SyncTeXSelWorker(SafeQThread):
    """Esegue le chiamate `synctex view` per l'evidenziazione della
    selezione in background: `_do_selection_sync` veniva eseguita sul
    thread GUI e bloccava tutto l'editor (digitazione, scroll, tab)
    per la durata dei sottoprocessi synctex, specialmente su
    documenti con .synctex.gz grande."""

    done = pyqtSignal(int, object, object, object)  # (generation, r_start, r_end, rects)

    def __init__(self, tex_path, pdf_path, line_from: int, line_to: int,
                 selected_text: str, generation: int):
        super().__init__(None)
        self._tex_path      = tex_path
        self._pdf_path      = pdf_path
        self._line_from     = line_from
        self._line_to       = line_to
        self._selected_text = selected_text
        self._gen           = generation
        self._cancelled     = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            from editor.synctex import SyncTeX
            sx = SyncTeX(self._tex_path, self._pdf_path)
            r_start = sx.tex_to_pdf(self._line_from, col=1)
            r_end = (sx.tex_to_pdf(self._line_to, col=1)
                     if not self._cancelled and self._line_to != self._line_from else None)
            rects = None
            if not self._cancelled and r_start:
                rects = self._search_text_rects(r_start.get("page"), r_start.get("y"))
            if not self._cancelled:
                self.done.emit(self._gen, r_start, r_end, rects)
        except Exception:
            if not self._cancelled:
                self.done.emit(self._gen, None, None, None)

    def _search_text_rects(self, page_num, expected_y):
        """Cerca il testo selezionato nella pagina PDF per un'evidenziazione
        precisa. SyncTeX lavora a livello di riga sorgente: un intero paragrafo
        scritto su un'unica riga .tex (il caso comune in LaTeX, dato che il
        wrapping è solo visivo nell'editor) risolve sempre alla stessa
        posizione indipendentemente da quale porzione di quella riga è
        selezionata. Cercando il testo letteralmente nella pagina otteniamo
        il rettangolo esatto (o più rettangoli, se la selezione va a capo)
        invece di una fascia approssimata."""
        if not page_num:
            return None
        needle = " ".join(self._selected_text.split())
        if not needle or len(needle) > 400:
            return None
        try:
            import fitz as _fitz
            doc = _fitz.open(str(self._pdf_path))
            try:
                page = doc[page_num - 1]
                found = page.search_for(needle)
                if not found:
                    return None
                # Scarta eventuali occorrenze duplicate altrove nella pagina:
                # tiene solo i risultati vicini alla y stimata da SyncTeX.
                if expected_y is not None:
                    close = [r for r in found if abs(r.y0 - expected_y) < 200]
                    if close:
                        found = close
                return [(r.x0, r.y0, r.x1, r.y1) for r in found]
            finally:
                doc.close()
        except Exception:
            return None


class _PdfDocumentPool:
    """Documenti aperti riusati dai worker, uno per thread alla volta.

    Riaprire il PDF per ogni pagina costava più del rendering stesso (~43 ms
    contro ~18 ms su un file da 576 pagine). Il prestito è esclusivo perché un
    documento PyMuPDF non può essere usato da due thread insieme; la firma del
    file scarta i documenti superati da una ricompilazione.
    """

    MAX_IDLE = 2

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: list[tuple[tuple, object]] = []
        self._generation = 0

    @staticmethod
    def _signature(path: str) -> tuple:
        try:
            stat = os.stat(path)
        except OSError:
            return None  # lascia a fitz.open() il compito di segnalare l'errore
        return (path, stat.st_mtime_ns, stat.st_size)

    def acquire(self, path: str):
        """Restituisce (documento, gettone da ripassare a release)."""
        import fitz as _fitz

        signature = self._signature(path)
        stale = []
        document = None
        with self._lock:
            keep = []
            for item in self._idle:
                if item[0] != signature:
                    stale.append(item[1])
                elif document is None:
                    document = item[1]
                else:
                    keep.append(item)
            self._idle = keep
            token = (signature, self._generation)
        for old in stale:
            old.close()
        return (document if document is not None else _fitz.open(path)), token

    def release(self, document, token: tuple) -> None:
        signature, generation = token
        with self._lock:
            if (signature is not None and generation == self._generation
                    and len(self._idle) < self.MAX_IDLE):
                self._idle.append((signature, document))
                return
        document.close()

    def clear(self) -> None:
        """Chiude gli inattivi; quelli in prestito si chiudono alla restituzione."""
        with self._lock:
            self._generation += 1
            idle, self._idle = self._idle, []
        for _signature, document in idle:
            document.close()


_PDF_DOCUMENT_POOL = _PdfDocumentPool()


def _draw_pdf_annotations(img, clip_rect, zoom, page_idx,
                         cursor_hl, selection_hl, links) -> None:
    """Disegna highlight cursore/selezione e riquadri link su `img` (in place).

    Estratto dal worker di rendering: il pannello la usa anche per i soli
    cambi di highlight, riusando l'immagine base già rasterizzata (niente
    re-render fitz quando cambia solo la posizione del cursore)."""
    from PyQt6.QtGui import QBrush, QColor, QPainter, QPen
    ox, oy, z = clip_rect.x0, clip_rect.y0, zoom
    if cursor_hl is not None:
        c_page, c_y, c_h, c_W = cursor_hl
        if c_page == page_idx and c_y is not None:
            cy = int((c_y - oy) * z)
            if c_h is not None and c_W is not None and c_W > 2:
                cx0 = max(0, int((c_h - ox) * z))
                cw = max(4, int(c_W * z))
            else:
                cx0, cw = 0, img.width()
            p = QPainter(img)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor(255, 80, 0, 180), 2))
            p.setBrush(QBrush(QColor(255, 120, 0, 30)))
            p.drawRect(cx0, max(0, cy - 9), cw, 18)
            p.end()
    if selection_hl is not None:
        h_page, h_rects = selection_hl
        if h_page == page_idx and h_rects:
            p = QPainter(img)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor(255, 200, 0, 200), 1))
            p.setBrush(QBrush(QColor(255, 220, 0, 70)))
            for h_x0_pt, h_y0, h_x1_pt, h_y1 in h_rects:
                ry0 = int((h_y0 - oy) * z)
                ry1 = int((h_y1 - oy) * z)
                band_h = max(4, ry1 - ry0)
                if h_x0_pt is not None and h_x1_pt is not None:
                    rx0 = int((h_x0_pt - ox) * z)
                    band_w = max(4, int((h_x1_pt - ox) * z) - rx0)
                else:
                    rx0, band_w = 0, img.width()
                p.drawRect(rx0, ry0, band_w, band_h)
            p.end()
    if links:
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for lnk in links:
            r = lnk["from"]
            px0 = (r.x0 - ox) * z; py0 = (r.y0 - oy) * z
            pw2 = (r.x1 - r.x0) * z; ph2 = (r.y1 - r.y0) * z
            if pw2 < 2 or ph2 < 2:
                continue
            p.setPen(QPen(QColor(30, 120, 255, 210), 1))
            p.setBrush(QBrush(QColor(30, 120, 255, 40)))
            p.drawRoundedRect(int(px0), int(py0), int(pw2), int(ph2), 2, 2)
        p.end()


class _PdfRenderWorker(SafeQThread):
    """Rasterizza una pagina PDF con fitz in background.
    Emette done(gen, page_idx, QImage_or_None, clip_rect, links)."""

    done = pyqtSignal(int, int, object, object, list)

    def __init__(self, pdf_path: str, page_idx: int, zoom: float,
                 crop_params: dict, cursor_hl, selection_hl,
                 show_links: bool, generation: int):
        super().__init__(None)
        self._path         = pdf_path
        self._page_idx     = page_idx
        self._zoom         = zoom
        self._crop_params  = crop_params
        self._cursor_hl    = cursor_hl
        self._selection_hl = selection_hl
        self._show_links   = show_links
        self._gen          = generation
        self._cancelled    = False

    def cancel(self) -> None:
        self._cancelled = True

    @profile_operation("preview.pdf_render_page")
    def run(self) -> None:
        try:
            import fitz as _fitz
            from PyQt6.QtGui import QImage

            doc, lease = _PDF_DOCUMENT_POOL.acquire(self._path)
            rendered = False
            try:
                page = doc[self._page_idx]

                clip_rect = page.rect
                cp = self._crop_params
                if cp.get("enabled"):
                    c_t, c_b = cp["t"], cp["b"]
                    c_l, c_r = cp["l"], cp["r"]
                    if c_t == 0 and c_b == 0 and c_l == 0 and c_r == 0:
                        blocks = page.get_text("blocks")
                        if blocks:
                            x0 = min(b[0] for b in blocks); y0 = min(b[1] for b in blocks)
                            x1 = max(b[2] for b in blocks); y1 = max(b[3] for b in blocks)
                            clip_rect = _fitz.Rect(
                                max(0, x0-15), max(0, y0-15),
                                min(page.rect.width, x1+15), min(page.rect.height, y1+15))
                    else:
                        clip_rect = _fitz.Rect(
                            page.rect.x0+c_l, page.rect.y0+c_t,
                            page.rect.x1-c_r, page.rect.y1-c_b)

                mat = _fitz.Matrix(self._zoom, self._zoom)
                pix = page.get_pixmap(matrix=mat, alpha=False, clip=clip_rect)
                # A cancelled render must not create another large image copy.
                if self._cancelled:
                    return
                # bytes() copies the samples before fitz releases them.
                img = QImage(bytes(pix.samples), pix.width, pix.height,
                             pix.stride, QImage.Format.Format_RGB888).copy()
                # The QImage is independent; release the native pixmap now
                # instead of retaining it through the overlays below.
                del pix

                links = page.get_links()
                rendered = True
            finally:
                # La pagina appartiene al documento: va lasciata prima di
                # restituirlo, perché un altro worker può riusarlo subito.
                page = None
                if rendered:
                    _PDF_DOCUMENT_POOL.release(doc, lease)
                else:
                    # Anche il ramo "annullato" passa da qui: costa una riapertura
                    # ma non rimette in circolo un documento dopo un errore.
                    doc.close()

            if self._cancelled:
                return

            # Niente annotazioni qui: il worker emette la pagina BASE; highlight
            # cursore/selezione/link li disegna il pannello su una copia, così
            # i soli cambi di highlight riusano la base senza re-render fitz.
            _ = (self._cursor_hl, self._selection_hl, self._show_links)

            if not self._cancelled:
                self.done.emit(self._gen, self._page_idx, img, clip_rect, links)
        except Exception:
            if not self._cancelled:
                self.done.emit(self._gen, self._page_idx, None, None, [])


# Il pannello puo essere distrutto mentre fitz.get_pixmap() e ancora dentro a
# codice nativo non interrompibile. Questo registro indipendente dai widget
# impedisce che il wrapper QThread venga raccolto prima del segnale finished.
_PDF_ACTIVE_WORKERS: set[_PdfRenderWorker] = set()


def _retain_pdf_worker(worker: _PdfRenderWorker) -> None:
    _PDF_ACTIVE_WORKERS.add(worker)

    def _release(w=worker):
        _PDF_ACTIVE_WORKERS.discard(w)

    worker.finished.connect(_release)
    # QThread wrappers otherwise depend on delayed Python garbage collection.
    worker.finished.connect(worker.deleteLater)


class _PdfVirtualPage:
    """Pagina dello scroll continuo: solo geometria e pixmap, nessun widget.

    Espone la piccola parte dell'interfaccia di QLabel usata dal pannello. Con
    un widget per pagina (più un separatore) un PDF da 576 pagine bloccava la GUI
    per ~3 s al primo show, per il polish di oltre 1.100 widget con stile.
    """

    __slots__ = ("_owner", "index", "left", "top", "_width", "_height", "_pixmap")

    def __init__(self, owner: _PdfContContainer, index: int) -> None:
        self._owner = owner
        self.index = index
        self.left = 0
        self.top = 0
        self._width = 1
        self._height = 1
        self._pixmap = None

    def x(self) -> int:
        return self.left

    def y(self) -> int:
        return self.top

    def pos(self) -> QPoint:
        return QPoint(self.left, self.top)

    def width(self) -> int:
        return self._width

    def height(self) -> int:
        return self._height

    def setFixedSize(self, width: int, height: int) -> None:  # noqa: N802 - come QLabel
        """Le posizioni si aggiornano con _PdfContContainer.relayout()."""
        self._width = width
        self._height = height

    def pixmap(self):
        return self._pixmap

    def setPixmap(self, pixmap) -> None:  # noqa: N802 - come QLabel
        self._pixmap = pixmap if pixmap is not None and not pixmap.isNull() else None
        self._owner.update(self.left, self.top, self._width, self._height)

    def clear(self) -> None:
        self.setPixmap(None)


class _PdfContContainer(QWidget):
    """Area dello scroll continuo: disegna solo le pagine visibili.

    La sizeHint() resta piccola: QScrollArea.sizeHint() usa quella del contenuto
    e, con la somma delle altezze, il dock di anteprima diventerebbe enorme a ogni
    cambio modalità. L'estensione reale passa da minimumSize, che la scroll area
    rispetta anche con widgetResizable."""

    _MARGIN = 8
    # Spazio tra le pagine, con il separatore disegnato a metà.
    _GAP = 17

    def __init__(self, parent=None):
        super().__init__(parent)
        from PyQt6.QtCore import QSize
        self._size_hint = QSize(400, 480)
        self._pages: list[_PdfVirtualPage] = []
        self._tops: list[int] = []
        self.on_page_clicked = None
        self.on_page_drag_selected = None
        self._sel_rect = None        # (x0, y0, x1, y1) in coordinate contenitore
        self._press_pos = None
        self._dragging = False
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def sizeHint(self):
        return self._size_hint

    def create_pages(self, count: int) -> list[_PdfVirtualPage]:
        self._pages = [_PdfVirtualPage(self, index) for index in range(count)]
        return self._pages

    def relayout(self) -> None:
        """Ricalcola le posizioni e l'estensione totale (come layout.activate())."""
        top = self._MARGIN
        widest = 0
        self._tops = []
        for page in self._pages:
            page.top = top
            self._tops.append(top)
            top += page.height() + self._GAP
            widest = max(widest, page.width())
        total_height = top - self._GAP + self._MARGIN if self._pages else 0
        total_width = widest + 2 * self._MARGIN
        self.setMinimumSize(total_width, total_height)
        self._center_pages(max(self.width(), total_width))
        # resize() aggiorna subito il range della scrollbar: chi chiama relayout
        # può scorrere alla pagina corrente senza attendere il layout asincrono.
        self.resize(max(self.width(), total_width), total_height)
        self.update()

    def _center_pages(self, width: int) -> None:
        for page in self._pages:
            page.left = max(self._MARGIN, (width - page.width()) // 2)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._center_pages(event.size().width())

    def _pages_between(self, top: int, bottom: int) -> list[_PdfVirtualPage]:
        first = max(0, bisect.bisect_right(self._tops, top) - 1)
        last = bisect.bisect_right(self._tops, bottom)
        return self._pages[first:last]

    def paintEvent(self, event) -> None:
        from PyQt6.QtGui import QColor, QPainter

        area = event.rect()
        painter = QPainter(self)
        painter.fillRect(area, QColor("#404040"))
        white = QColor("white")
        separator = QColor("#555555")
        for page in self._pages_between(area.top(), area.bottom()):
            painter.fillRect(page.left, page.top, page.width(), page.height(), white)
            pixmap = page.pixmap()
            if pixmap is not None:
                offset = max(0, (page.width() - pixmap.width()) // 2)
                painter.drawPixmap(page.left + offset, page.top, pixmap)
            if page.index > 0:
                line_y = page.top - self._GAP // 2 - 1
                painter.fillRect(self._MARGIN, line_y, self.width() - 2 * self._MARGIN,
                                 1, separator)
        if self._sel_rect is not None:
            from PyQt6.QtGui import QColor as _QC
            sx0, sy0, sx1, sy1 = self._sel_rect
            painter.fillRect(sx0, sy0, sx1 - sx0, sy1 - sy0,
                             _QC(64, 128, 255, 70))
            painter.setPen(_QC(64, 128, 255, 200))
            painter.drawRect(sx0, sy0, sx1 - sx0, sy1 - sy0)
        painter.end()

    def clear_selection(self) -> None:
        if self._sel_rect is not None:
            self._sel_rect = None
            self.update()

    def _page_at(self, x: int, y: int):
        for page in self._pages_between(y, y):
            if (page.top <= y < page.top + page.height()
                    and page.left <= x < page.left + page.width()):
                return page
        return None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = (int(event.position().x()), int(event.position().y()))
            self._dragging = False
            self.clear_selection()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._press_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            x = int(event.position().x()); y = int(event.position().y())
            x0, y0 = self._press_pos
            if abs(x - x0) > 4 or abs(y - y0) > 4:
                self._dragging = True
            if self._dragging:
                self._sel_rect = (min(x0, x), min(y0, y), max(x0, x), max(y0, y))
                self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            x = int(event.position().x()); y = int(event.position().y())
            x0, y0 = self._press_pos
            page = self._page_at(x0, y0)
            if self._dragging:
                if page is not None and self.on_page_drag_selected:
                    self.on_page_drag_selected(
                        page.index, x0 - page.left, y0 - page.top,
                        x - page.left, y - page.top)
            elif page is not None and self.on_page_clicked:
                self.on_page_clicked(page.index, x - page.left, y - page.top)
            self._press_pos = None
            self._dragging = False
        super().mouseReleaseEvent(event)


class PreviewPanel(QWidget):
    """
    Pannello di anteprima laterale.
    Si collega a un EditorWidget tramite set_editor().
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._closing = False
        self._editor = None
        self._mode: str = "text"
        self._delay_ms: int = Settings.instance().get("preview/delay_ms", 500)
        self._sync_cursor: bool = Settings.instance().get("preview/sync_cursor", True)
        # SyncTeX inverso (click nel PDF -> sorgente) ha un flag SUO, separato
        # dal forward (cursore editor -> PDF): prima entrambi passavano da
        # _sync_cursor, quindi spegnendo il forward moriva anche il reverse.
        self._sync_reverse: bool = Settings.instance().get("preview/sync_reverse", True)
        self._sync_highlight: bool = Settings.instance().get("preview/sync_highlight", False)

        self._timer = QTimer(self)
        self._timer.setObjectName("preview_update")
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._update_preview)
        self._last_revision: int = -1  # evita snapshot completi inutili
        self._last_hash: int = 0       # fallback per editor compatibili

        self._latex_compile_timer = QTimer(self)
        self._latex_compile_timer.setObjectName("preview_latex_compile")
        self._latex_compile_timer.setSingleShot(True)
        self._latex_compile_timer.timeout.connect(self._compile_latex_preview)
        self._latex_compile_enabled = False
        self._latex_compile_run_id = ""
        self._latex_compile_source_hash: tuple | None = None
        try:
            from core.build_manager import BuildManager
            BuildManager.instance().build_done.connect(
                self._on_latex_preview_build_done,
                Qt.ConnectionType.UniqueConnection,
            )
        except Exception:
            pass

        # Debounce cursor sync: evita un SyncTeX subprocess o tree-walk
        # per ogni singolo tasto freccia. Aggiorna solo dopo un attimo di
        # quiete: un valore troppo basso fa "inseguire" il PDF ad ogni
        # micro-pausa durante la digitazione/scroll, con l'effetto di
        # un salto di pagina continuo e fastidioso.
        self._cursor_sync_timer = QTimer(self)
        self._cursor_sync_timer.setObjectName("preview_cursor_sync")
        self._cursor_sync_timer.setSingleShot(True)
        self._cursor_sync_timer.setInterval(450)
        self._cursor_sync_timer.timeout.connect(self._do_cursor_sync)
        self._cursor_sync_line: int = 0
        self._cursor_sync_col: int = 0
        # cursorPositionChanged scatta anche scrivendo (il cursore avanza a
        # ogni carattere): senza questo flag, digitare una parola con pause
        # naturali >450ms tra le lettere fa scattare più sync forward in
        # sequenza. Lo settiamo su ogni modifica testo e lo consumiamo al
        # primo cursorPositionChanged successivo, così la sync resta attiva
        # solo per la navigazione vera (click, frecce), non per la scrittura.
        # Soppressione sync forward dopo modifiche: finestra temporale,
        # non un bool "prossimo evento". Col bool, se l'ordine segnali
        # (textChanged/cursorPositionChanged) era sfavorevole, il flag
        # restava armato e il PRIMO click dell'utente veniva soppresso:
        # il sync sembrava rotto.
        self._suppress_sync_until: float = 0.0

        # Debounce selection sync: evidenzia nel PDF il testo selezionato nel .tex
        self._selection_sync_timer = QTimer(self)
        self._selection_sync_timer.setObjectName("preview_selection_sync")
        self._selection_sync_timer.setSingleShot(True)
        self._selection_sync_timer.setInterval(450)
        self._selection_sync_timer.timeout.connect(self._do_selection_sync)
        # (page_0based, y0_pt, y1_pt) in PDF points, o None
        self._pdf_selection_highlight: tuple | None = None

        # Debounce scroll continuo: aggiorna il numero di pagina corrente
        # senza bloccare ogni pixel di drag
        self._cont_scroll_timer = QTimer(self)
        self._cont_scroll_timer.setObjectName("preview_continuous_scroll")
        self._cont_scroll_timer.setSingleShot(True)
        self._cont_scroll_timer.setInterval(80)
        self._cont_scroll_timer.timeout.connect(self._pdf_on_cont_scroll)
        # Coalescing del render continuo da scrollbar: chiamare
        # _pdf_cont_render_visible a OGNI passo di valueChanged costava
        # 10-25ms di GUI per passo (loop su tutte le label + sort + evict),
        # rendendo il drag a scatti. 30ms di coalescing bastano: i worker
        # asincroni partono comunque appena la coda è aggiornata.
        self._cont_render_timer = QTimer(self)
        self._cont_render_timer.setObjectName("preview_continuous_render")
        self._cont_render_timer.setSingleShot(True)
        self._cont_render_timer.setInterval(30)
        self._cont_render_timer.timeout.connect(self._pdf_cont_render_visible)

        # Worker asincrono per rasterizzazione pagina PDF
        self._render_worker: _PdfRenderWorker | None = None
        self._old_render_workers: list = []   # tenuti vivi fino a finished
        self._render_gen: int = 0
        self._pdf_single_render_pending: bool = False
        self._synctex_scroll_y_pt: float | None = None  # scroll da applicare dopo render
        self._synctex_scroll_force: bool = True  # True = ricentra sempre, False solo se fuori viewport
        self._pdf_tex_path = None  # root .tex associato al PDF corrente

        # Worker asincrono per SyncTeX forward (tex→pdf)
        self._synctex_fwd_worker: _SyncTeXFwdWorker | None = None
        self._old_synctex_fwd_workers: list = []   # tenuti vivi fino a finished
        self._synctex_fwd_gen: int = 0

        # Worker asincrono per SyncTeX della selezione (evidenziazione)
        self._synctex_sel_worker: _SyncTeXSelWorker | None = None
        self._old_synctex_sel_workers: list = []   # tenuti vivi fino a finished
        self._synctex_sel_gen: int = 0

        # Worker asincrono per SyncTeX backward (pdf→tex, click sul PDF)
        self._synctex_bwd_worker: _SyncTeXBwdWorker | None = None
        self._old_synctex_bwd_workers: list = []   # tenuti vivi fino a finished
        self._synctex_bwd_gen: int = 0

        self._md_worker = None             # thread markdown corrente
        self._md_old_workers: list = []    # worker superati: tenuti vivi fino al termine
        self._needs_refresh: bool = False  # aggiornamento pendente mentre nascosto
        self._md_anchor_lines: list = []   # righe sorgente con ancoraggio (1-based, ordinata)
        self._md_anchor_pos_map: list = [] # [(doc_pos, line_no), ...] per backward sync
        # QWebEngineView carica setHtml() in modo asincrono. Conserviamo l'ultima
        # riga richiesta così la sincronizzazione del cursore può essere
        # applicata anche quando il nuovo documento Mermaid non è ancora pronto.
        self._pending_web_scroll_anchor: str | None = None

        self._build_ui()
        # Default: scroll continuo, così la scrollbar naviga tra tutte le
        # pagine del PDF invece di restare bloccata sulla pagina corrente.
        self._pdf_btn_continuous.setChecked(True)
        self._web_fallback.viewport().installEventFilter(self)
        self.setMinimumWidth(200)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        vl = QVBoxLayout(self)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(0)

        # Barra strumenti interna
        toolbar = QToolBar()
        toolbar.setMovable(False)
        toolbar.setFloatable(False)

        self._lbl_mode = QLabel("  ")
        toolbar.addWidget(self._lbl_mode)

        toolbar.addSeparator()

        btn_refresh = QToolButton()
        btn_refresh.setText("↺")
        btn_refresh.setToolTip(tr("preview.refresh"))
        btn_refresh.clicked.connect(self._update_preview)
        toolbar.addWidget(btn_refresh)

        self._latex_compile_btn = QToolButton()
        self._latex_compile_btn.setText("▶")
        self._latex_compile_btn.setToolTip(
            tr("preview.compile_latex", default="Compila LaTeX nell'anteprima")
        )
        self._latex_compile_btn.clicked.connect(self._compile_latex_preview)
        self._latex_compile_btn.setEnabled(False)
        toolbar.addWidget(self._latex_compile_btn)

        vl.addWidget(toolbar)

        # Stack: viewer web + tree LaTeX + fallback testo
        self._stack = QStackedWidget()

        # Pagina 0 — QTextBrowser per MD/RST/testo (sempre presente, istantaneo)
        self._web_fallback = QTextBrowser()
        self._web_fallback.setOpenExternalLinks(False)
        self._web_fallback.anchorClicked.connect(self._on_preview_link_clicked)
        self._stack.addWidget(self._web_fallback)    # indice 0 FISSO

        # QWebEngineView lazy: creato solo alla prima richiesta per HTML puro.
        # Viene aggiunto in fondo allo stack (indice dinamico).
        # Stack fisso: 0=TextBrowser, 1=LaTeX tree, 2=testo grezzo, 3=PDF, 4+=WebEngine
        self._web: object | None = None

        # Pagina 1 — albero struttura LaTeX
        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.itemClicked.connect(self._on_tree_item_clicked)
        self._stack.addWidget(self._tree)

        # Pagina 2 — testo grezzo fallback
        self._text_fallback = QTextBrowser()
        self._stack.addWidget(self._text_fallback)

        # Pagina 3 — anteprima PDF con PyMuPDF + SyncTeX
        self._pdf_widget = QWidget()
        pdf_vl = QVBoxLayout(self._pdf_widget)
        pdf_vl.setContentsMargins(0, 0, 0, 0)
        pdf_vl.setSpacing(2)

        pdf_nav = QHBoxLayout()
        self._pdf_btn_prev = QToolButton()
        self._pdf_btn_prev.setText("◀")
        self._pdf_btn_prev.setToolTip(tr("tooltip.preview_prev"))
        self._pdf_btn_prev.clicked.connect(self._pdf_prev_page)
        self._pdf_btn_next = QToolButton()
        self._pdf_btn_next.setText("▶")
        self._pdf_btn_next.setToolTip(tr("tooltip.preview_next"))
        self._pdf_btn_next.clicked.connect(self._pdf_next_page)
        self._pdf_lbl_page = QLabel("  —  ")
        self._pdf_lbl_page.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pdf_lbl_page.setMinimumWidth(80)
        self._pdf_zoom_in  = QToolButton()
        self._pdf_zoom_in.setText("🔍+")
        self._pdf_zoom_in.setToolTip(tr("tooltip.preview_zoom_in"))
        self._pdf_zoom_in.clicked.connect(self._pdf_zoom_in_action)
        self._pdf_zoom_out = QToolButton()
        self._pdf_zoom_out.setText("🔍−")
        self._pdf_zoom_out.setToolTip(tr("tooltip.preview_zoom_out"))
        self._pdf_zoom_out.clicked.connect(self._pdf_zoom_out_action)
        self._pdf_lbl_synctex = QLabel("")
        self._pdf_lbl_synctex.setStyleSheet("color: #4caf50; font-size: 10px; padding: 0 4px;")

        # Pulsanti fit
        self._pdf_btn_fit_width = QToolButton()
        self._pdf_btn_fit_width.setText("↔")
        self._pdf_btn_fit_width.setToolTip(tr("tooltip.preview_fit_width"))
        self._pdf_btn_fit_width.clicked.connect(self._pdf_fit_width)

        self._pdf_btn_fit_page = QToolButton()
        self._pdf_btn_fit_page.setText("⛶")
        self._pdf_btn_fit_page.setToolTip(tr("tooltip.preview_fit_page"))
        self._pdf_btn_fit_page.clicked.connect(self._pdf_fit_page)

        self._pdf_btn_crop = QToolButton()
        self._pdf_btn_crop.setText("✂")
        self._pdf_btn_crop.setToolTip(tr("tooltip.preview_crop"))
        self._pdf_btn_crop.setCheckable(True)
        self._pdf_btn_crop.clicked.connect(self._pdf_toggle_crop)

        self._pdf_btn_zoom_reset = QToolButton()
        self._pdf_btn_zoom_reset.setText("1:1")
        self._pdf_btn_zoom_reset.setToolTip(tr("tooltip.preview_zoom_reset"))
        self._pdf_btn_zoom_reset.clicked.connect(self._pdf_zoom_reset)

        self._pdf_btn_zoom_custom = QToolButton()
        self._pdf_btn_zoom_custom.setText("%")
        self._pdf_btn_zoom_custom.setToolTip(tr(
            "tooltip.preview_zoom_custom",
            default="Zoom personalizzato (percentuale)",
        ))
        self._pdf_btn_zoom_custom.clicked.connect(self._pdf_zoom_custom)

        self._pdf_btn_open_external = QToolButton()
        self._pdf_btn_open_external.setText("↗")
        self._pdf_btn_open_external.setToolTip(tr("tooltip.preview_open_external"))
        self._pdf_btn_open_external.clicked.connect(self._pdf_open_external)

        self._pdf_btn_sync = QToolButton()
        self._pdf_btn_sync.setText("⇄")
        self._pdf_btn_sync.setCheckable(True)
        self._pdf_btn_sync.setChecked(self._sync_cursor)
        self._pdf_btn_sync.setToolTip(tr("tooltip.preview_sync_toggle"))
        self._pdf_btn_sync.toggled.connect(self._toggle_sync)

        self._pdf_btn_sync_reverse = QToolButton()
        self._pdf_btn_sync_reverse.setText("↩")
        self._pdf_btn_sync_reverse.setCheckable(True)
        self._pdf_btn_sync_reverse.setChecked(self._sync_reverse)
        self._pdf_btn_sync_reverse.setToolTip(tr(
            "tooltip.preview_sync_reverse",
            default="SyncTeX inverso: clicca nel PDF per andare alla riga "
                    "del sorgente"))
        self._pdf_btn_sync_reverse.toggled.connect(self._toggle_sync_reverse)

        self._pdf_btn_sync_highlight = QToolButton()
        self._pdf_btn_sync_highlight.setText("⌖")
        self._pdf_btn_sync_highlight.setCheckable(True)
        self._pdf_btn_sync_highlight.setChecked(self._sync_highlight)
        self._pdf_btn_sync_highlight.setToolTip(
            tr("tooltip.preview_sync_highlight",
               default="Evidenzia il punto del cursore nel PDF (richiede un redraw della pagina)")
        )
        self._pdf_btn_sync_highlight.toggled.connect(self._toggle_sync_highlight)

        self._pdf_btn_links = QToolButton()
        self._pdf_btn_links.setText("🔗")
        self._pdf_btn_links.setCheckable(True)
        self._pdf_btn_links.setChecked(True)
        self._pdf_btn_links.setToolTip(tr("tooltip.preview_links_toggle",
                                         default="Mostra/nascondi hyperlink nel PDF"))
        self._pdf_btn_links.toggled.connect(self._pdf_toggle_links)

        # toggle scroll continuo / pagina singola
        self._pdf_btn_continuous = QToolButton()
        self._pdf_btn_continuous.setText("↕")
        self._pdf_btn_continuous.setCheckable(True)
        self._pdf_btn_continuous.setChecked(False)  # valore iniziale; il default reale
        # (scroll continuo) viene impostato in __init__ dopo _build_ui(), quando
        # gli attributi di stato PDF (_pdf_doc, ecc.) esistono già.
        self._pdf_btn_continuous.setToolTip(tr("tooltip.preview_continuous"))
        self._pdf_btn_continuous.toggled.connect(self._pdf_toggle_continuous)

        for w2 in [self._pdf_btn_continuous,
                   self._pdf_btn_prev, self._pdf_lbl_page, self._pdf_btn_next,
                   self._pdf_zoom_out, self._pdf_zoom_in,
                   self._pdf_btn_zoom_reset, self._pdf_btn_zoom_custom,
                   self._pdf_btn_fit_width,
                   self._pdf_btn_fit_page, self._pdf_btn_crop,
                    self._pdf_btn_links, self._pdf_btn_sync, self._pdf_btn_sync_reverse,
                    self._pdf_btn_sync_highlight,
                    self._pdf_btn_open_external, self._pdf_lbl_synctex]:
            pdf_nav.addWidget(w2)
        for btn in [self._pdf_btn_continuous,
                    self._pdf_btn_prev, self._pdf_btn_next,
                    self._pdf_zoom_out, self._pdf_zoom_in,
                    self._pdf_btn_zoom_reset, self._pdf_btn_zoom_custom,
                    self._pdf_btn_fit_width,
                    self._pdf_btn_fit_page, self._pdf_btn_crop,
                    self._pdf_btn_links, self._pdf_btn_sync, self._pdf_btn_sync_reverse,
                    self._pdf_btn_sync_highlight,
                    self._pdf_btn_open_external]:
            btn.setFixedSize(26, 26)

        # (Questa è la riga che abbiamo aggiunto prima)
        pdf_vl.addLayout(pdf_nav)

        # --- INIZIO AGGIUNTA CONTATORI TAGLIO ---
        from PyQt6.QtWidgets import QHBoxLayout as _QHBoxLayout, QSpinBox, QWidget as _QWidget
        self._crop_widget = _QWidget()
        crop_layout = _QHBoxLayout(self._crop_widget)
        crop_layout.setContentsMargins(4, 0, 4, 2)
        crop_layout.setSpacing(6)

        self._crop_t = QSpinBox(); self._crop_t.setToolTip(tr("tooltip.preview_crop_top"))
        self._crop_b = QSpinBox(); self._crop_b.setToolTip(tr("tooltip.preview_crop_bottom"))
        self._crop_l = QSpinBox(); self._crop_l.setToolTip(tr("tooltip.preview_crop_left"))
        self._crop_r = QSpinBox(); self._crop_r.setToolTip(tr("tooltip.preview_crop_right"))

        crop_layout.addStretch() # Spinge i contatori al centro
        for label, sp in [(tr("preview.crop_top"), self._crop_t),
                          (tr("preview.crop_bottom"), self._crop_b),
                          (tr("preview.crop_left"), self._crop_l),
                          (tr("preview.crop_right"), self._crop_r)]:
            sp.setRange(0, 500)  # Fino a 500 punti di taglio
            sp.setValue(0)
            sp.setFixedWidth(50)
            # Quando cambi il numero, aggiorna il PDF in tempo reale!
            sp.valueChanged.connect(lambda: self._pdf_refresh())
            crop_layout.addWidget(QLabel(label))
            crop_layout.addWidget(sp)
        crop_layout.addStretch()

        self._crop_widget.hide() # Nascondi la barra di default
        pdf_vl.addWidget(self._crop_widget)
        # --- FINE AGGIUNTA CONTATORI TAGLIO ---

        from PyQt6.QtWidgets import QScrollArea
        self._pdf_scroll = QScrollArea()
        self._pdf_scroll.setWidgetResizable(True)
        self._pdf_scroll.setStyleSheet(
            "QScrollArea { background: #404040; border: none; }" + _PDF_SCROLLBAR_QSS)
        # Sempre visibile: con "adatta a larghezza/pagina" o zoom 100% la
        # pagina può combaciare esattamente col pannello e la policy di
        # default (ScrollBarAsNeeded) nasconderebbe del tutto la scrollbar,
        # facendola sembrare sparita anche quando serve ancora per scorrere.
        self._pdf_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._pdf_scroll.setVerticalScrollBar(_PdfScrollBar(Qt.Orientation.Vertical))
        self._pdf_scroll.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._pdf_lbl_img = _ClickableLabel()
        self._pdf_lbl_img.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._pdf_lbl_img.setStyleSheet("background: #404040;")
        self._pdf_lbl_img.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._pdf_lbl_img.clicked.connect(self._on_pdf_clicked)
        self._pdf_lbl_img.drag_moved.connect(self._on_pdf_drag_moved)
        self._pdf_lbl_img.drag_selected.connect(self._on_pdf_drag_selected)
        self._pdf_scroll.setWidget(self._pdf_lbl_img)
        pdf_vl.addWidget(self._pdf_scroll, 1)

        # Scroll area per la modalità continua (tutte le pagine impilate)
        self._pdf_scroll_cont = QScrollArea()
        self._pdf_scroll_cont.setWidgetResizable(True)
        self._pdf_scroll_cont.setStyleSheet(
            "QScrollArea { background: #404040; border: none; }" + _PDF_SCROLLBAR_QSS)
        self._pdf_scroll_cont.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._pdf_scroll_cont.setVerticalScrollBar(_PdfScrollBar(Qt.Orientation.Vertical))
        self._pdf_scroll_cont.setAlignment(
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self._pdf_scroll_cont.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._pdf_cont_container = _PdfContContainer()
        self._pdf_cont_container.on_page_clicked = self._pdf_cont_clicked
        self._pdf_cont_container.on_page_drag_selected = self._on_pdf_cont_drag_selected
        self._pdf_scroll_cont.setWidget(self._pdf_cont_container)
        self._pdf_scroll_cont.verticalScrollBar().valueChanged.connect(
            self._pdf_on_cont_scrollbar_changed)
        # Rendering lazy: ad ogni scroll (senza debounce, è un controllo
        # economico su un set) rasterizza solo le pagine che stanno per
        # diventare visibili e non lo sono ancora. Vedi _pdf_cont_render_visible.
        self._pdf_scroll_cont.verticalScrollBar().valueChanged.connect(
            self._on_cont_scrollbar_for_render)
        pdf_vl.addWidget(self._pdf_scroll_cont, 1)
        self._pdf_scroll_cont.setVisible(False)

        self._stack.addWidget(self._pdf_widget)

        # Stato PDF
        self._pdf_doc        = None
        self._pdf_path       = None
        self._pdf_page_num   = 0
        self._pdf_zoom       = 1.5
        self._pdf_page_size  = (595.0, 842.0)  # punti A4 default
        self._pdf_show_links = True
        self._pdf_links: list = []
        self._pdf_cursor_highlight: tuple | None = None  # (page_0based, y_pt, h_pt, W_pt)
        self._pdf_continuous  = False   # True = scroll continuo
        self._pdf_building    = False   # guardia contro valueChanged durante rebuild
        self._pdf_cont_page_labels: list = []   # _PdfVirtualPage per ogni pagina in modo continuo
        self._pdf_sizes_signature = None
        self._pdf_page_sizes: list = []
        self._pdf_auto_clips: dict = {}
        self._pdf_idle_timer = QTimer(self)
        self._pdf_idle_timer.setSingleShot(True)
        self._pdf_idle_timer.setInterval(5000)
        self._pdf_idle_timer.timeout.connect(self._pdf_release_idle_resources)
        self._pdf_cont_clip_rects: list = []    # fitz.Rect clip per ogni pagina (coordinate conversion)
        self._pdf_cont_rendered: set = set()    # indici delle pagine già rasterizzate (rendering lazy)
        self._pdf_cont_render_workers: dict = {}  # worker -> indice pagina
        self._pdf_cont_pending: set = set()       # pagine attualmente in esecuzione
        self._pdf_cont_wanted: set = set()        # finestra corrente di prefetch/cache
        self._pdf_cont_priority: set = set()      # re-render urgenti (es. highlight)
        self._pdf_cont_render_queue: list = []

        vl.addWidget(self._stack)

    def _get_web_view(self):
        """
        Lazy-init di QWebEngineView: creato solo alla prima richiesta per HTML puro.
        Viene aggiunto in fondo allo stack (indice dinamico).
        Stack fisso: 0=TextBrowser, 1=LaTeX tree, 2=testo grezzo, 3=PDF, 4+=WebEngine
        """
        if self._web is None and _HAS_WEBENGINE:
            from core.webengine import safe_webview
            self._web = safe_webview()
            if self._web is not None:
                from PyQt6.QtWebEngineCore import QWebEngineSettings
                self._web.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
                self._web.settings().setAttribute(
                    QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True
                )
                # QWebEnginePage dipinge di bianco (colore di default) durante la
                # navigazione, prima che il CSS della nuova pagina (sfondo #1e1e1e,
                # vedi _CSS_BASE) venga applicato. Passando da un'anteprima scura
                # (PDF/testo) a Markdown/HTML con MathJax/Mermaid — che richiedono
                # WebEngine — questo si vede come un lampo bianco a tutto pannello,
                # percepito come un "flash" dell'intera finestra. Impostando lo
                # sfondo della pagina allo stesso colore scuro non c'è più nulla
                # da dipingere di bianco durante il caricamento.
                from PyQt6.QtGui import QColor as _QColor
                self._web.page().setBackgroundColor(_QColor("#1e1e1e"))
                self._web.loadFinished.connect(self._on_web_load_finished)
                self._stack.addWidget(self._web)
        return self._web

    def _on_web_load_finished(self, ok: bool) -> None:
        """Ripristina la posizione del cursore dopo un caricamento WebEngine."""
        if (ok and self._mode == "markdown"
                and self._stack.currentWidget() is self._web
                and self._pending_web_scroll_anchor):
            self._scroll_web_to_anchor(self._pending_web_scroll_anchor)

    # ── Collegamento editor ───────────────────────────────────────────────────

    def set_editor(self, editor) -> None:
        """Collega il pannello a un EditorWidget."""
        previous_editor = self._editor
        self._cancel_latex_preview_build()
        if editor is not previous_editor:
            self._latex_compile_enabled = False
        self._cancel_cursor_sync()
        self._cancel_selection_sync()
        self._cancel_backward_sync()
        if self._editor is not None:
            try:
                self._editor.textChanged.disconnect(self._on_text_changed)
            except Exception:
                pass
            try:
                self._editor.cursorPositionChanged.disconnect(self._on_cursor_changed)
            except Exception:
                pass
            try:
                self._editor.selectionChanged.disconnect(self._on_selection_changed)
            except Exception:
                pass

        self._editor = editor
        self._pdf_cursor_highlight = None
        self._pdf_tex_path = None

        # FIX: Forza il re-render invalidando la memoria dell'ultimo testo
        self._last_revision = -1
        self._last_hash = 0

        if editor is None:
            self._set_mode("text")
            return

        # 1. RIPRISTINIAMO la definizione di 'path' perché serve per i PDF
        path = getattr(editor, "file_path", None)

        # 2. Ma passiamo l'intero 'editor' a _detect_mode come avevamo detto
        mode = _detect_mode(editor)
        self._set_mode(mode)

        if mode == "pdf":
            # Se l'editor ha un .tex, punta al PDF corrispondente
            pdf_path = _tex_pdf_path(editor) or path
            if path and str(path).lower().endswith((".tex", ".ltx", ".latex")):
                try:
                    from core.latex_project import resolve_project_root
                    self._pdf_tex_path = resolve_project_root(path, _editor_text_prefix(editor))
                except Exception:
                    self._pdf_tex_path = path
            new_path = str(pdf_path) if pdf_path else None
            if new_path != self._pdf_path:
                if self._pdf_doc is not None:
                    try:
                        self._pdf_doc.close()
                    except Exception:
                        pass
                    self._pdf_doc = None
                self._pdf_path     = None
                self._pdf_page_num = 0
            self._update_synctex_label(pdf_path)

        # Connetti segnali
        # USA textChanged (1 segnale/keystroke) invece di SCN_MODIFIED
        # (che può sparare 4+ volte per singolo carattere)
        try:
            editor.textChanged.connect(
                self._on_text_changed,
                Qt.ConnectionType.UniqueConnection,
            )
        except Exception:
            pass
        if self._sync_cursor:
            try:
                editor.cursorPositionChanged.connect(
                    self._on_cursor_changed,
                    Qt.ConnectionType.UniqueConnection,
                )
            except Exception:
                pass
            try:
                editor.selectionChanged.connect(
                    self._on_selection_changed,
                    Qt.ConnectionType.UniqueConnection,
                )
            except Exception:
                pass

        self._schedule_update()

    def _update_latex_compile_button(self) -> None:
        if not hasattr(self, "_latex_compile_btn"):
            return
        path = getattr(self._editor, "file_path", None) if self._editor else None
        is_latex = bool(
            path and str(path).lower().endswith((".tex", ".ltx", ".latex"))
        )
        self._latex_compile_btn.setEnabled(
            is_latex and not self._latex_compile_run_id
        )

    def _cancel_latex_preview_build(self) -> None:
        self._latex_compile_timer.stop()
        run_id = self._latex_compile_run_id
        self._latex_compile_run_id = ""
        self._latex_compile_source_hash = None
        if run_id:
            try:
                from core.build_manager import BuildManager
                BuildManager.instance().stop(run_id)
            except Exception:
                pass
        self._update_latex_compile_button()

    @staticmethod
    def _latex_source_stamp(editor):
        """Identificatore economico dei contenuti dell'editor.

        ``hash(editor.text())`` copiava l'intero documento due volte per
        compilazione.  La revisione incrementale dell'editor è equivalente
        (textChanged la aggiorna) e non copia nulla.
        """
        revision = getattr(editor, "document_revision", None)
        if revision is not None:
            return ("rev", revision)
        return ("hash", hash(editor.text()))

    def _compile_latex_preview(self) -> None:
        editor = self._editor
        path = getattr(editor, "file_path", None) if editor else None
        if not editor or not path or not str(path).lower().endswith(
                (".tex", ".ltx", ".latex")):
            return
        try:
            from uuid import uuid4

            from core.build_manager import BuildManager
            manager = BuildManager.instance()
            if manager.is_running():
                if not self._latex_compile_run_id:
                    self._latex_compile_timer.start(max(300, self._delay_ms))
                return
            self._latex_compile_enabled = True
            self._latex_compile_source_hash = self._latex_source_stamp(editor)
            run_id = f"preview_latex_{uuid4().hex[:10]}"
            self._latex_compile_run_id = run_id
            self._update_latex_compile_button()
            if not manager.run("build", editor, run_id=run_id):
                self._latex_compile_run_id = ""
                self._latex_compile_source_hash = None
                self._update_latex_compile_button()
        except Exception as exc:
            self._latex_compile_run_id = ""
            self._latex_compile_source_hash = None
            self._update_latex_compile_button()
            self._text_fallback.setPlainText(f"Errore compilazione LaTeX: {exc}")

    @pyqtSlot(str, bool, str)
    def _on_latex_preview_build_done(
            self, run_id: str, success: bool, message: str) -> None:
        if run_id != self._latex_compile_run_id:
            return
        source_hash = self._latex_compile_source_hash
        self._latex_compile_run_id = ""
        self._latex_compile_source_hash = None
        self._update_latex_compile_button()
        editor = self._editor
        if not success or editor is None:
            if not success:
                self._text_fallback.setPlainText(tr(
                    "preview.latex_compile_failed",
                    default="Compilazione LaTeX non riuscita:\n{message}",
                    message=message,
                ))
                if self._mode == "latex":
                    self._stack.setCurrentIndex(2)
            return

        pdf_path = _tex_pdf_path(editor)
        if pdf_path is not None:
            tex_path = getattr(editor, "file_path", None)
            try:
                from core.latex_project import resolve_project_root
                tex_path = resolve_project_root(tex_path, _editor_text_prefix(editor))
            except Exception:
                pass
            self.set_pdf_path(pdf_path, tex_path=tex_path)
        elif self._mode == "latex":
            self._text_fallback.setPlainText(
                tr("preview.latex_pdf_missing",
                   default="Compilazione completata, ma il PDF non è stato trovato.")
            )
            self._stack.setCurrentIndex(2)

        # If the user edited while the compiler was running, compile the newest
        # buffer once more after the current process has fully terminated.
        try:
            if (source_hash is not None
                    and self._latex_source_stamp(editor) != source_hash):
                self._latex_compile_timer.start(max(500, self._delay_ms))
        except Exception:
            pass

    def set_pdf_path(self, pdf_path, tex_path=None) -> None:
        """
        Carica direttamente un PDF nel pannello senza passare per un EditorWidget.
        Usato da BuildPanel dopo la compilazione LaTeX.
        """
        from pathlib import Path as _Path
        path = _Path(str(pdf_path))
        path_str = str(path)
        self._pdf_tex_path = _Path(str(tex_path)) if tex_path else None

        if tex_path:
            # Marca subito questo PDF come "ultimo noto valido" per il file
            # radice: se _tex_pdf_path() viene interpellata prima ancora di
            # aver mai trovato da sola il PDF di questo progetto (es. subito
            # dopo la primissima build), deve comunque avere un fallback
            # pronto e non far ripiegare la preview sulla struttura.
            _LAST_GOOD_PDF[str(_Path(str(tex_path)))] = path_str

        # Imposta modalità pdf
        self._set_mode("pdf")
        self._update_synctex_label(path)

        if not _get_fitz():
            self._stack.setCurrentIndex(2)
            self._text_fallback.setPlainText("PyMuPDF non installato. Esegui: pip install pymupdf")
            return

        # Chiudi sempre il documento corrente prima di riaprire: è necessario
        # anche quando il path è identico, perché dopo una ricompilazione LaTeX
        # il file su disco è cambiato ma fitz ha ancora in cache il vecchio PDF.
        same_path = getattr(self, "_pdf_path", None) == path_str
        doc = getattr(self, "_pdf_doc", None)
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
            self._pdf_doc = None

        try:
            self._pdf_doc  = _fitz.open(path_str)
            self._pdf_path = path_str
            if not same_path:
                self._pdf_page_num = 0
        except Exception as e:
            self._pdf_doc  = None
            self._pdf_path = None
            self._stack.setCurrentIndex(2)
            self._text_fallback.setPlainText("Errore apertura PDF: " + str(e))
            return

        # Il documento è aperto e valido — mostra la pagina
        self._pdf_refresh()

    def detach_editor(self) -> None:
        self.set_editor(None)

    # ── Modalità ─────────────────────────────────────────────────────────────

    def _set_mode(self, mode: str) -> None:
        if mode != "pdf":
            self._pdf_selection_highlight = None
            self._pdf_single_render_pending = False
            if hasattr(self, "_pdf_cont_render_workers"):
                self._pdf_cancel_cont_renders(invalidate=True)
            if self._render_worker is not None:
                self._render_worker.cancel()
                self._park_worker(self._render_worker, self._old_render_workers)
                self._render_worker = None
            # Do not retain rendered pages while the preview shows another
            # format.  The document itself is also no longer needed here.
            if hasattr(self, "_pdf_lbl_img"):
                self._pdf_lbl_img.clear()
            for lbl in getattr(self, "_pdf_cont_page_labels", ()):
                lbl.clear()
            getattr(self, "_pdf_cont_rendered", set()).clear()
            doc = getattr(self, "_pdf_doc", None)
            if doc is not None:
                try:
                    doc.close()
                except Exception:
                    pass
            self._pdf_doc = None
            self._pdf_path = None
        self._mode = mode if mode in _SUPPORTED_MODES else "text"
        if self._mode != "markdown":
            self._pending_web_scroll_anchor = None
        labels = {
            "markdown": "Markdown",
            "html":     "HTML",
            "latex":    "LaTeX",
            "rst":      "reStructuredText",
            "pdf":      "PDF",
            "text":     tr("preview.plain_text", default="Testo"),
        }
        self._lbl_mode.setText(f"  {labels.get(self._mode, self._mode)}")
        self._update_latex_compile_button()

    # ── Segnali editor ────────────────────────────────────────────────────────

    @pyqtSlot()
    def _on_text_changed(self) -> None:
        self._suppress_sync_until = time.monotonic() + 0.35
        if self._mode == "pdf":
            # L'anteprima PDF riflette il file compilato su disco. Dopo che
            # l'utente ha attivato la compilazione dal pannello, ricompila il
            # buffer con debounce; prima di allora il PDF resta statico come
            # quello mostrato da BuildPanel.
            # Annulla anche una sync cursor avviata subito prima della
            # modifica: il risultato asincrono non deve ridisegnare il PDF
            # mentre l'utente completa \begin, \vspace o un altro comando.
            self._cancel_cursor_sync()
            if self._latex_compile_enabled and not self._latex_compile_run_id:
                self._latex_compile_timer.start(max(500, self._delay_ms))
            return
        if self.isVisible():
            self._timer.start(self._delay_ms)
        else:
            self._needs_refresh = True
        if (self._mode == "latex" and self._latex_compile_enabled
                and not self._latex_compile_run_id):
            self._latex_compile_timer.start(max(500, self._delay_ms))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._needs_refresh:
            self._needs_refresh = False
            self._timer.start(self._delay_ms)
        if (not getattr(self, "_closing", False)
                and getattr(self, "_mode", None) == "pdf"
                and getattr(self, "_pdf_doc", None) is not None):
            QTimer.singleShot(0, self._pdf_refresh)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # Se il pannello si allarga (es. drag del dock) senza che l'utente
        # scorra, nuove pagine possono diventare visibili: il rendering lazy
        # in modo continuo è agganciato allo scroll, quindi va rinfrescato
        # esplicitamente anche qui.
        # IMPORTANTE: _pdf_continuous è un flag dell'interfaccia (persiste
        # cambiando tab/modalità), non un indicatore che stiamo mostrando un
        # PDF adesso. Senza il controllo su self._mode, passare a un tab
        # Markdown/HTML dopo aver usato lo scroll continuo su un PDF di
        # centinaia di pagine faceva scattare qui una rasterizzazione
        # sincrona di tutte le pagine "visibili" nel vecchio layout,
        # bloccando l'intera UI per secondi e lasciando la preview bloccata.
        if self._mode == "pdf" and self._pdf_continuous:
            self._pdf_cont_render_visible()

    @pyqtSlot(bool)
    def _toggle_sync(self, enabled: bool) -> None:
        self._sync_cursor = enabled
        Settings.instance().set("preview/sync_cursor", enabled)
        if self._editor is not None:
            if enabled:
                try:
                    self._editor.cursorPositionChanged.connect(
                        self._on_cursor_changed,
                        Qt.ConnectionType.UniqueConnection,
                    )
                except Exception:
                    pass
                try:
                    self._editor.selectionChanged.connect(
                        self._on_selection_changed,
                        Qt.ConnectionType.UniqueConnection,
                    )
                except Exception:
                    pass
            else:
                try:
                    self._editor.cursorPositionChanged.disconnect(self._on_cursor_changed)
                except Exception:
                    pass
                try:
                    self._editor.selectionChanged.disconnect(self._on_selection_changed)
                except Exception:
                    pass
                # Rimuovi l'eventuale highlight residuo
                self._pdf_selection_highlight = None
                self._pdf_refresh()

    @pyqtSlot(bool)
    def _toggle_sync_reverse(self, enabled: bool) -> None:
        """Abilita/disabilita il click nel PDF che salta al sorgente."""
        self._sync_reverse = enabled
        Settings.instance().set("preview/sync_reverse", enabled)

    @pyqtSlot(bool)
    def _toggle_sync_highlight(self, enabled: bool) -> None:
        """Mostra o nasconde il riquadro SyncTeX senza alterare la navigazione pagina."""
        self._sync_highlight = enabled
        Settings.instance().set("preview/sync_highlight", enabled)
        if enabled:
            return
        self._cancel_selection_sync()
        self._pdf_cursor_highlight = None
        self._clear_pdf_selection_highlight()

    @pyqtSlot(int, int)
    def _on_cursor_changed(self, line: int, col: int) -> None:
        if not self._sync_cursor:
            return
        if time.monotonic() < self._suppress_sync_until:
            # Movimento cursore subito dopo una modifica (digitazione):
            # niente sync forward, altrimenti la preview salterebbe a
            # ogni tasto. Finestra temporale: dopo 350ms dall'ultima
            # modifica il prossimo movimento (click incluso) sincronizza.
            return
        # Debounce: accumulate rapid movements (arrow key held down) and
        # only sync after a moment of inactivity. Avoids a SyncTeX subprocess
        # (or tree walk) on every single keystroke.
        self._cursor_sync_line = line
        self._cursor_sync_col = col
        self._cursor_sync_timer.start()

    def _cancel_cursor_sync(self) -> None:
        self._cursor_sync_timer.stop()
        self._synctex_fwd_gen += 1
        if self._synctex_fwd_worker is not None:
            self._synctex_fwd_worker.cancel()
            self._park_worker(self._synctex_fwd_worker, self._old_synctex_fwd_workers)
            self._synctex_fwd_worker = None

    def _do_cursor_sync(self) -> None:
        line = self._cursor_sync_line
        if self._mode == "latex":
            self._highlight_tree_item(line)
        elif self._mode == "pdf":
            # Con una selezione attiva il cursore riposa sull'estremo dove è
            # terminato il trascinamento (spesso l'ultima riga selezionata,
            # non la prima): l'indicatore a riga singola finirebbe per
            # evidenziare la coda della selezione invece del testo scelto
            # dall'utente. In quel caso lasciamo fare a _do_selection_sync,
            # che evidenzia l'intero intervallo a partire dalla prima riga.
            if self._editor and self._editor.hasSelectedText():
                return
            self.go_to_pdf_page_for_line(line + 1, self._cursor_sync_col + 1)
        elif self._mode == "markdown":
            self._scroll_preview_to_line(line + 1)

    @pyqtSlot()
    def _on_selection_changed(self) -> None:
        if self._mode == "pdf" and self._sync_cursor and self._sync_highlight:
            # Una nuova selezione rende obsoleto un eventuale SyncTeX in
            # corso. Cancellarlo subito evita subprocess e refresh tardivi
            # mentre l'utente trascina o sostituisce una selezione ampia.
            self._cancel_selection_sync()
            if not self._editor or not self._editor.hasSelectedText():
                self._clear_pdf_selection_highlight()
                return
            self._selection_sync_timer.start()

    def _cancel_selection_sync(self) -> None:
        self._selection_sync_timer.stop()
        self._synctex_sel_gen += 1
        if self._synctex_sel_worker is not None:
            self._synctex_sel_worker.cancel()
            self._park_worker(self._synctex_sel_worker, self._old_synctex_sel_workers)
            self._synctex_sel_worker = None

    def _clear_pdf_selection_highlight(self) -> None:
        if self._pdf_selection_highlight is None:
            return
        old_sel_page = self._pdf_selection_highlight[0]
        self._pdf_selection_highlight = None
        if self._pdf_continuous:
            self._pdf_update_cont_highlight(None, old_sel_page)
        else:
            self._pdf_show_page()

    def _do_selection_sync(self) -> None:
        """Evidenzia nel PDF la regione corrispondente al testo selezionato nel .tex.
        Le chiamate a `synctex` (sottoprocesso esterno) girano su un thread
        separato: farle sul thread GUI bloccava tutto l'editor (digitazione,
        scroll, cambio tab) per la durata della chiamata, specialmente con
        un .synctex.gz grande — la selezione cambia ad ogni movimento del
        cursore, quindi capitava molto spesso."""
        if (not self._editor or not self._pdf_path
                or not self._editor.hasSelectedText()):
            return
        try:
            line_from, _idx_from, line_to, _idx_to = self._editor.getSelection()
        except Exception:
            return

        if line_from < 0:
            self._clear_pdf_selection_highlight()
            return

        tex_p = self._editor.file_path
        if not tex_p:
            return

        # La ricerca testuale nel PDF serve soltanto a selezioni corte sulla
        # stessa riga. Evita di copiare un'intera selezione grande dal buffer
        # Scintilla solo per scartarla poi nel worker.
        selected_text = ""
        if line_from == line_to and abs(_idx_to - _idx_from) <= 400:
            try:
                selected_text = self._editor.selectedText()
            except Exception:
                pass

        from pathlib import Path as _Path
        self._synctex_sel_gen += 1
        worker = _SyncTeXSelWorker(
            tex_p, _Path(self._pdf_path), line_from + 1, line_to + 1,
            selected_text, self._synctex_sel_gen,
        )
        worker.done.connect(self._on_synctex_sel_done)
        self._synctex_sel_worker = worker
        self._old_synctex_sel_workers.append(worker)
        def _cleanup_stx_sel(w=worker):
            try:
                self._old_synctex_sel_workers.remove(w)
            except ValueError:
                pass
        worker.finished.connect(_cleanup_stx_sel)
        worker.start()

    def _on_synctex_sel_done(self, gen: int, r_start, r_end, rects) -> None:
        if gen != self._synctex_sel_gen:
            return
        if self._synctex_sel_worker is not None:
            self._synctex_sel_worker = None   # cleanup dalla old_list avviene su finished

        if not r_start:
            self._pdf_selection_highlight = None
            self._pdf_refresh()
            return

        try:
            page = r_start["page"] - 1  # 0-based

            if rects:
                # Rettangoli esatti trovati cercando il testo selezionato nella
                # pagina: un riquadro per ogni riga effettivamente coperta
                # (accurato anche se la selezione copre solo una parte di un
                # paragrafo che nel sorgente .tex è tutto su un'unica riga:
                # SyncTeX da solo risolverebbe sempre alla stessa posizione,
                # indipendentemente da quale porzione della riga è selezionata).
                pad = 1.5
                hl_rects = [(x0 - pad, y0 - pad, x1 + pad, y1 + pad)
                            for x0, y0, x1, y1 in rects]
            else:
                # Fallback: nessun match testuale nella pagina (word-wrap
                # diverso, legature, sillabazione...). Fascia approssimata
                # basata sulla posizione del nodo SyncTeX, come in precedenza.
                y_start = r_start["y"]
                if r_end and r_end.get("page") == r_start["page"]:
                    y_end = r_end["y"]
                else:
                    y_end = y_start
                y0 = min(y_start, y_end) - 12.0   # spazio sopra la prima riga
                y1 = max(y_start, y_end) + 5.0    # spazio sotto l'ultima riga

                # h = bordo sinistro del nodo; W = larghezza del nodo.
                h = r_start.get("h")
                W = r_start.get("W")
                if h is not None:
                    x0_pt = max(0.0, h - 8.0)
                    x1_pt = (h + W + 8.0) if (W is not None and W > 10.0) else h + 250.0
                else:
                    x0_pt, x1_pt = 0.0, None   # x1_pt None = larghezza pagina intera
                hl_rects = [(x0_pt, y0, x1_pt, y1)]

            self._pdf_selection_highlight = (page, hl_rects)
            # Evita che resti visibile l'indicatore a riga singola del
            # cursore (impostato prima dell'inizio della selezione, o dalla
            # riga finale del trascinamento): con una selezione attiva conta
            # solo la fascia che copre l'intero testo scelto.
            self._pdf_cursor_highlight = None

            old_page = self._pdf_page_num
            if page != self._pdf_page_num:
                self._pdf_page_num = page
            if self._pdf_continuous:
                self._pdf_update_cont_highlight(page, old_page if old_page != page else None)
                QTimer.singleShot(0, lambda p=page: self._scroll_cont_to_page(p))
            else:
                self._pdf_show_page()
        except Exception:
            pass

    # ── Aggiornamento contenuto ───────────────────────────────────────────────

    def _schedule_update(self) -> None:
        if self.isVisible():
            self._timer.start(300)   # delay iniziale (era 100, troppo aggressivo)
        else:
            self._needs_refresh = True

    @pyqtSlot()
    @profile_operation("preview.update")
    def _update_preview(self) -> None:
        if self._editor is None:
            return

        # Un PDF viene letto dal disco e non dipende dal contenuto del buffer:
        # non copiare inutilmente l'intero documento LaTeX prima del render.
        if self._mode == "pdf":
            self._render_pdf()
            return

        revision = getattr(self._editor, "document_revision", None)
        if revision is not None and revision == self._last_revision:
            return

        try:
            text = self._editor.text()
        except Exception:
            return

        # Skip se il testo non è cambiato dall'ultimo render
        if revision is None:
            h = hash(text)
            if h == self._last_hash:
                return
            self._last_hash = h
        else:
            self._last_revision = revision
        if self._mode == "markdown":
            self._render_markdown(text)
        elif self._mode == "html":
            self._render_html(text)
        elif self._mode == "latex":
            self._render_latex_tree(text)
        elif self._mode == "rst":
            self._render_rst(text)
        else:
            self._render_plain(text)

    # ── Renderer ──────────────────────────────────────────────────────────────

    def _render_markdown(self, text: str) -> None:
        """Rendering MD in un QThread separato per non bloccare l'UI."""
        if not text.strip():
            self._md_anchor_lines = []
            self._md_anchor_pos_map = []
            self._pending_web_scroll_anchor = None
            self._web_fallback.setPlainText("")
            self._stack.setCurrentIndex(0)
            return

        if self._md_worker is not None:
            # Disconnetti il risultato del vecchio worker: lo ignoreremo.
            # NON chiamare deleteLater/quit: il thread è ancora in esecuzione.
            # Lo teniamo vivo in _md_old_workers finché non termina da solo.
            try:
                self._md_worker.result_ready.disconnect()
            except Exception:
                pass
            old = self._md_worker
            self._md_old_workers.append(old)
            def _cleanup(w=old):
                try:
                    self._md_old_workers.remove(w)
                except ValueError:
                    pass
            old.finished.connect(_cleanup)
            self._md_worker = None

        self._md_worker = _MarkdownWorker(text)
        self._md_worker.result_ready.connect(self._on_markdown_ready)
        self._md_worker.start()

    def _on_markdown_ready(self, html: str, anchor_lines: list, needs_js: bool = False) -> None:
        """Slot chiamato dal thread MD quando il rendering è pronto."""
        if self.sender() is self._md_worker and self._md_worker is not None:
            old = self._md_worker
            self._md_old_workers.append(old)
            def _cleanup(w=old):
                try:
                    self._md_old_workers.remove(w)
                except ValueError:
                    pass
            old.finished.connect(_cleanup)
            self._md_worker = None
        if self._mode == "markdown":
            self._md_anchor_lines = anchor_lines
            vp_w = self._web_fallback.viewport().width() or 800
            html = _fix_img_percent_dimensions(html, vp_w)
            # Resolve relative image paths using the directory of the open file
            from PyQt6.QtCore import QUrl
            file_path = getattr(self._editor, "file_path", None) if self._editor else None
            base_url = QUrl.fromLocalFile(str(file_path.parent) + "/") if file_path else QUrl()
            # MathJax e Mermaid richiedono WebEngine (JS); QTextBrowser non esegue JS
            uses_webengine = self._show_html(
                html, force_webengine=needs_js, base_url=base_url
            )
            if not uses_webengine:
                self._build_anchor_pos_map()

            # Dopo una modifica il segnale cursorPositionChanged può essere
            # soppresso (correttamente) per evitare una sync costosa a ogni
            # carattere. Riporta comunque la preview sul cursore corrente
            # appena il nuovo documento è stato renderizzato.
            if self._sync_cursor and self._editor is not None:
                try:
                    line, col = self._editor.getCursorPosition()
                    self._cursor_sync_line = line
                    self._cursor_sync_col = col
                    self._scroll_preview_to_line(line + 1)
                except Exception:
                    pass



    def _render_html(self, text: str) -> None:
        # HTML puro: usa WebEngine se disponibile (supporta JS e CSS complessi)
        self._show_html(text, force_webengine=True)

    def _render_rst(self, text: str) -> None:
        import html as _html
        rst_publish = _get_rst_publish()
        if rst_publish is not None:
            try:
                parts = rst_publish(text, writer_name="html")
                body  = parts.get("html_body", "")
                self._show_html(_wrap_html(body), force_webengine=False)
                return
            except Exception:
                pass
        self._show_html(_wrap_html("<pre>" + _html.escape(text) + "</pre>"),
                        force_webengine=False)

    def _render_plain(self, text: str) -> None:
        import html as _html
        self._show_html(_wrap_html("<pre>" + _html.escape(text) + "</pre>"),
                        force_webengine=False)

    _MAX_TREE_ITEMS = 4_000
    _MAX_TREE_EXPAND = 1_500

    def _render_latex_tree(self, text: str) -> None:
        """Costruisce l'albero LaTeX corrente e dei sorgenti inclusi."""
        self._stack.setCurrentIndex(1)
        self._tree.clear()

        # Pattern: \chapter, \section, \subsection, \subsubsection, \label
        LABEL_PAT = re.compile(r"\\label\{([^}]+)\}", re.MULTILINE)
        FIG_PAT   = re.compile(r"\\begin\{figure\}", re.MULTILINE)
        TAB_PAT   = re.compile(r"\\begin\{table\}", re.MULTILINE)

        level_map = {
            "chapter":        0,
            "section":        1,
            "subsection":     2,
            "subsubsection":  3,
            "paragraph":      4,
        }

        root = self._tree.invisibleRootItem()
        sources = [(None, text)]
        current_path = getattr(self._editor, "file_path", None) if self._editor else None
        if current_path:
            try:
                from editor.latex_support import LaTeXSupport, _cached_read_text
                current_path = Path(current_path).resolve()
                project_files = LaTeXSupport.collect_project_files(current_path)
                sources = [
                    (path, text if path == current_path else _cached_read_text(path))
                    for path in project_files
                ]
                if not any(path == current_path for path, _ in sources):
                    sources.insert(0, (current_path, text))
            except Exception:
                sources = [(current_path, text)]

        multi_file = len(sources) > 1
        base_dir = sources[0][0].parent if sources[0][0] else None

        item_count = 0
        truncated = False
        for source_path, source_text in sources:
            if truncated:
                break
            parent = root
            if multi_file and source_path:
                try:
                    label = str(source_path.relative_to(base_dir))
                except ValueError:
                    label = source_path.name
                parent = QTreeWidgetItem(root, [f"📄 {label}"])

            stack: list[tuple[int, QTreeWidgetItem]] = []
            location = str(source_path) if source_path else ""
            for lineno, line in enumerate(source_text.split("\n")):
                if item_count >= self._MAX_TREE_ITEMS:
                    truncated = True
                    break
                heading = _latex_section_on_line(line)
                if heading is not None:
                    cmd, title = heading
                    level = level_map.get(cmd, 1)
                    item = QTreeWidgetItem([f"{_sect_prefix(cmd)} {title}"])
                    item.setData(0, Qt.ItemDataRole.UserRole, {"file": location, "line": lineno})
                    item.setToolTip(0, f"Riga {lineno + 1}")
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    item_parent = stack[-1][1] if stack else parent
                    item_parent.addChild(item)
                    stack.append((level, item))
                    item_count += 1
                    continue

                for lm in LABEL_PAT.finditer(line):
                    if item_count >= self._MAX_TREE_ITEMS:
                        truncated = True
                        break
                    label_item = QTreeWidgetItem([f"🏷 {lm.group(1)}"])
                    label_item.setData(
                        0, Qt.ItemDataRole.UserRole,
                        {"file": location, "line": lineno},
                    )
                    label_item.setToolTip(0, f"\\label  riga {lineno + 1}")
                    (stack[-1][1] if stack else parent).addChild(label_item)
                    item_count += 1

            if truncated:
                break
            fig_count = len(FIG_PAT.findall(source_text))
            tab_count = len(TAB_PAT.findall(source_text))
            if fig_count:
                QTreeWidgetItem(parent, [f"📷 Figure ({fig_count})"])
                item_count += 1
            if tab_count:
                QTreeWidgetItem(parent, [f"📊 Tabelle ({tab_count})"])
                item_count += 1

        if truncated:
            QTreeWidgetItem(root, [f"… (prime {self._MAX_TREE_ITEMS} voci)"])
        if item_count <= self._MAX_TREE_EXPAND:
            self._tree.expandAll()
        else:
            self._tree.expandToDepth(1)

    # ── Helpers visualizzazione ───────────────────────────────────────────────

    def _show_html(self, html: str, force_webengine: bool = False, base_url=None) -> bool:
        """
        Mostra HTML nel viewer appropriato.
        Stack fisso: 0=QTextBrowser, 1=LaTeX tree, 2=testo grezzo, 3=PDF, 4+=WebEngine
        - force_webengine=True  → WebEngine (indice dinamico, solo HTML puro)
        - force_webengine=False → QTextBrowser all'indice 0 (istantaneo)

        Restituisce True se il contenuto è stato mostrato nel WebEngine.
        """
        from PyQt6.QtCore import QUrl
        if base_url is None:
            base_url = QUrl()
        if force_webengine and _HAS_WEBENGINE:
            view = self._get_web_view()
            if view is not None:
                idx = self._stack.indexOf(view)
                self._stack.setCurrentIndex(idx)
                view.setHtml(html, base_url)
                return True
        # QTextBrowser è sempre all'indice 0
        # PyQt6 6.11+: setHtml non accetta più base_url come argomento;
        # si imposta la base URL sul documento prima.
        if not base_url.isEmpty():
            self._web_fallback.document().setBaseUrl(base_url)
        self._web_fallback.setHtml(html)
        self._stack.setCurrentIndex(0)
        return False

    def _highlight_tree_item(self, line: int) -> None:
        """Evidenzia nell'albero la sezione più vicina alla riga corrente."""
        best: QTreeWidgetItem | None = None
        best_line = -1

        def _walk(item: QTreeWidgetItem) -> None:
            nonlocal best, best_line
            data = item.data(0, Qt.ItemDataRole.UserRole)
            item_line = data.get("line") if isinstance(data, dict) else data
            if isinstance(data, dict) and data.get("file"):
                current = getattr(self._editor, "file_path", None)
                if current:
                    try:
                        if Path(data["file"]).resolve() != Path(current).resolve():
                            return
                    except (OSError, TypeError, ValueError):
                        pass
            if item_line is not None and item_line <= line and item_line > best_line:
                best = item
                best_line = item_line
            for i in range(item.childCount()):
                _walk(item.child(i))

        root = self._tree.invisibleRootItem()
        for i in range(root.childCount()):
            _walk(root.child(i))

        if best:
            self._tree.setCurrentItem(best)
            self._tree.scrollToItem(best)

    @pyqtSlot(QTreeWidgetItem, int)
    def _on_tree_item_clicked(self, item: QTreeWidgetItem, col: int) -> None:
        """Navigazione: click sull'albero → salta alla riga nell'editor."""
        if self._editor is None:
            return
        location = item.data(0, Qt.ItemDataRole.UserRole)
        if isinstance(location, dict):
            lineno = location.get("line")
            target = location.get("file")
            current = getattr(self._editor, "file_path", None)
            if target and current:
                try:
                    if Path(target).resolve() != Path(current).resolve():
                        self._goto_tex_line(target, lineno + 1)
                        return
                except (OSError, TypeError, ValueError):
                    pass
        else:
            lineno = location
        if lineno is not None:
            try:
                self._editor.setCursorPosition(lineno, 0)
                self._editor.setFocus()
                self._editor.ensureLineVisible(lineno)
            except Exception:
                pass

    # ── Sync bidirezionale Markdown ───────────────────────────────────────────

    def _scroll_preview_to_line(self, line_1based: int) -> None:
        """Forward sync: scorri l'anteprima Markdown alla riga sorgente indicata."""
        if not self._md_anchor_lines:
            return
        idx = bisect.bisect_right(self._md_anchor_lines, line_1based) - 1
        if idx >= 0:
            anchor = f"line-{self._md_anchor_lines[idx]}"
            if self._stack.currentWidget() is self._web and self._web is not None:
                self._pending_web_scroll_anchor = anchor
                self._scroll_web_to_anchor(anchor)
            else:
                self._web_fallback.scrollToAnchor(anchor)

    def _scroll_web_to_anchor(self, anchor: str) -> None:
        """Scorri QWebEngineView all'ancora del blocco Markdown corrente."""
        if self._web is None:
            return
        # L'ancora deriva dal numero di riga, ma serializzarla come JSON evita
        # comunque di interpolare testo non previsto nello script JavaScript.
        script = (
            "(() => {"
            f"const anchor = document.getElementsByName({json.dumps(anchor)})[0];"
            "if (!anchor) return false;"
            "anchor.scrollIntoView({block: 'start', inline: 'nearest'});"
            "return true;"
            "})()"
        )
        try:
            self._web.page().runJavaScript(script)
        except Exception:
            pass

    def _build_anchor_pos_map(self) -> None:
        """
        Dopo setHtml(), itera il QTextDocument per costruire la mappa
        posizione-documento → numero-riga-sorgente usata dal backward sync.
        """
        self._md_anchor_pos_map = []
        doc = self._web_fallback.document()
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fragment = it.fragment()
                if fragment.isValid():
                    fmt = fragment.charFormat()
                    names = fmt.anchorNames()
                    if names:
                        for name in names:
                            if name.startswith('line-'):
                                try:
                                    self._md_anchor_pos_map.append(
                                        (fragment.position(), int(name[5:]))
                                    )
                                except ValueError:
                                    pass
                it += 1
            block = block.next()
        self._md_anchor_pos_map.sort()

    def _line_for_doc_pos(self, pos: int) -> int | None:
        """Ritorna il numero di riga sorgente (1-based) più vicino alla posizione pos nel documento."""
        if not self._md_anchor_pos_map:
            return None
        lo, hi, result = 0, len(self._md_anchor_pos_map) - 1, None
        while lo <= hi:
            mid = (lo + hi) // 2
            if self._md_anchor_pos_map[mid][0] <= pos:
                result = self._md_anchor_pos_map[mid][1]
                lo = mid + 1
            else:
                hi = mid - 1
        return result

    def _on_preview_link_clicked(self, url) -> None:
        """Handle external links and the private ``npq-wikilink:`` scheme."""
        from urllib.parse import unquote

        scheme = url.scheme().casefold()
        if scheme == "npq-wikilink":
            target = unquote(url.toString().split(":", 1)[1])
            handler = getattr(self.window(), "open_markdown_wikilink", None)
            if handler is not None:
                handler(target)
            return
        if scheme in {"http", "https", "ftp", "mailto", "file"}:
            _open_url(url)

    def eventFilter(self, obj, event) -> bool:
        """Backward sync: click nell'anteprima Markdown → salta alla riga nell'editor."""
        if (obj is self._web_fallback.viewport()
                and event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
                and self._mode == "markdown"
                and self._sync_reverse
                and self._editor is not None):
            cursor = self._web_fallback.cursorForPosition(event.pos())
            line = self._line_for_doc_pos(cursor.position())
            if line is not None:
                try:
                    self._editor.setCursorPosition(line - 1, 0)
                    self._editor.ensureLineVisible(line - 1)
                    self._editor.setFocus()
                except Exception:
                    pass
        return super().eventFilter(obj, event)

    # ── Aggiornamento impostazioni ────────────────────────────────────────────

    # ── PDF rendering ────────────────────────────────────────────────────────

    @profile_operation("preview.pdf_load")
    def _render_pdf(self) -> None:
        """Apre/renderizza il PDF dal path corrente usando PyMuPDF."""
        if not _get_fitz():
            self._stack.setCurrentIndex(2)
            self._text_fallback.setPlainText("PyMuPDF non installato. Esegui: pip install pymupdf")
            return
        path = getattr(self._editor, "file_path", None) if self._editor else None
        if path is None:
            self._stack.setCurrentIndex(2)
            self._text_fallback.setPlainText("Nessun file PDF.")
            return
        # Se l'editor ha un .tex, usa il PDF corrispondente
        path = _tex_pdf_path(self._editor) or path
        path_str = str(path)
        if self._pdf_path != path_str:
            try:
                if self._pdf_doc is not None:
                    self._pdf_doc.close()
                self._pdf_doc  = _fitz.open(path_str)
                self._pdf_path = path_str
                self._pdf_page_num = 0
            except Exception as e:
                self._stack.setCurrentIndex(2)
                self._text_fallback.setPlainText("Errore apertura PDF: " + str(e))
                return
        self._pdf_refresh()

    def _pdf_toggle_crop(self, checked: bool) -> None:
        """Attiva o disattiva il taglio dei margini e aggiorna la vista."""
        self._pdf_crop_margins = checked
        if hasattr(self, "_crop_widget"):
            self._crop_widget.setVisible(checked)
        self._pdf_refresh()

    def _compute_clip_rect(self, page):
        """Calcola il rettangolo di ritaglio (in punti PDF) di una pagina in
        base alle impostazioni di crop correnti. Economico: legge solo i
        metadati/il testo della pagina, non rasterizza nulla — può essere
        chiamato per ogni pagina di un documento anche molto grande senza
        impatto percepibile (a differenza di get_pixmap())."""
        clip_rect = page.rect
        if getattr(self, "_pdf_crop_margins", False):
            c_t = self._crop_t.value(); c_b = self._crop_b.value()
            c_l = self._crop_l.value(); c_r = self._crop_r.value()
            if c_t == 0 and c_b == 0 and c_l == 0 and c_r == 0:
                blocks = page.get_text("blocks")
                if blocks:
                    x0 = min(b[0] for b in blocks); y0 = min(b[1] for b in blocks)
                    x1 = max(b[2] for b in blocks); y1 = max(b[3] for b in blocks)
                    clip_rect = _fitz.Rect(
                        max(0, x0-15), max(0, y0-15),
                        min(page.rect.width, x1+15), min(page.rect.height, y1+15))
            else:
                clip_rect = _fitz.Rect(
                    page.rect.x0+c_l, page.rect.y0+c_t,
                    page.rect.x1-c_r, page.rect.y1-c_b)
        return clip_rect

    def _pdf_refresh_page_sizes(self) -> None:
        """Legge le dimensioni delle pagine senza caricarle, una volta per file.

        Caricare ogni pagina solo per misurarla bloccava la GUI a ogni zoom e
        ricompilazione su documenti lunghi. Una pagina con rotazione diversa
        dalla prima viene corretta quando arriva il suo rendering.
        """
        doc = self._pdf_doc
        try:
            stat = os.stat(self._pdf_path)
            signature = (self._pdf_path, stat.st_mtime_ns, stat.st_size, len(doc))
        except (OSError, TypeError):
            signature = None
        if signature is not None and signature == self._pdf_sizes_signature:
            return
        self._pdf_sizes_signature = signature
        self._pdf_auto_clips = {}
        self._pdf_page_sizes = []
        try:
            first = doc[0]
            swap = first.rotation in (90, 270)
            first = None
            for index in range(len(doc)):
                box = doc.page_cropbox(index)
                self._pdf_page_sizes.append(
                    (box.height, box.width) if swap else (box.width, box.height))
        except (AttributeError, IndexError, RuntimeError, ValueError):
            self._pdf_page_sizes = []

    def _pdf_cached_clip_rect(self, page_idx: int):
        sizes = self._pdf_page_sizes
        crop = getattr(self, "_pdf_crop_margins", False)
        crop_values = (
            (self._crop_t.value(), self._crop_b.value(),
             self._crop_l.value(), self._crop_r.value())
            if crop else (0, 0, 0, 0)
        )
        if crop and not any(crop_values):
            # Ritaglio automatico: dipende dal testo, ma non dallo zoom.
            clip = self._pdf_auto_clips.get(page_idx)
            if clip is None:
                clip = self._compute_clip_rect(self._pdf_doc[page_idx])
                self._pdf_auto_clips[page_idx] = clip
            return clip
        if page_idx < len(sizes):
            width, height = sizes[page_idx]
            top, bottom, left, right = crop_values
            return _fitz.Rect(left, top, width - right, height - bottom)
        return self._compute_clip_rect(self._pdf_doc[page_idx])

    def _pdf_page_placeholder_size(self, page_idx: int):
        """Dimensioni (in pixel, allo zoom corrente) e clip_rect di una
        pagina SENZA rasterizzarla. Usato per dimensionare correttamente i
        placeholder in modo continuo prima del rendering lazy vero e proprio."""
        clip_rect = self._pdf_cached_clip_rect(page_idx)
        z = self._pdf_zoom
        w_px = max(1, int(round(clip_rect.width * z)))
        h_px = max(1, int(round(clip_rect.height * z)))
        return clip_rect, w_px, h_px

    def _null_pixmap(self):
        """QPixmap vuoto condiviso — evita di crearne uno nuovo per ogni eviction."""
        if not hasattr(self, "_null_pm"):
            from PyQt6.QtGui import QPixmap
            self._null_pm = QPixmap()
        return self._null_pm

    def _render_page_pixmap(self, page_idx: int):
        """Rasterizza la pagina page_idx con crop, highlight cursore, selezione e link overlay.
        Ritorna (QPixmap, clip_rect) oppure (None, None) in caso di errore."""
        if self._pdf_doc is None or not _get_fitz():
            return None, None
        if not (0 <= page_idx < len(self._pdf_doc)):
            return None, None
        try:
            page = self._pdf_doc[page_idx]
            clip_rect = self._compute_clip_rect(page)

            mat = _fitz.Matrix(self._pdf_zoom, self._pdf_zoom)
            pix = page.get_pixmap(matrix=mat, alpha=False, clip=clip_rect)
            from PyQt6.QtGui import QBrush, QColor, QImage, QPainter, QPen, QPixmap
            # bytes() copia i samples prima che fitz li liberi; QImage non
            # deve tenere un riferimento alla memoria di fitz.
            img = QImage(bytes(pix.samples), pix.width, pix.height,
                         pix.stride, QImage.Format.Format_RGB888)
            del pix  # libera subito la memoria fitz
            pm = QPixmap.fromImage(img)
            del img  # libera subito il QImage, solo il QPixmap resta in memoria
            ox, oy, z = clip_rect.x0, clip_rect.y0, self._pdf_zoom

            # Cursor indicator (forward SyncTeX)
            if self._pdf_cursor_highlight is not None:
                c_page, c_y, c_h, c_W = self._pdf_cursor_highlight
                if c_page == page_idx and c_y is not None:
                    cy = int((c_y - oy) * z)
                    if c_h is not None and c_W is not None and c_W > 2:
                        cx0 = max(0, int((c_h - ox) * z))
                        cw  = max(4, int(c_W * z))
                    else:
                        cx0, cw = 0, pm.width()
                    p = QPainter(pm)
                    p.setRenderHint(QPainter.RenderHint.Antialiasing)
                    p.setPen(QPen(QColor(255, 80, 0, 180), 2))
                    p.setBrush(QBrush(QColor(255, 120, 0, 30)))
                    p.drawRect(cx0, max(0, cy-9), cw, 18)
                    p.end()

            # Selection highlight — un riquadro per ogni riga coperta dalla
            # selezione (vedi _on_synctex_sel_done)
            if self._pdf_selection_highlight is not None:
                h_page, h_rects = self._pdf_selection_highlight
                if h_page == page_idx and h_rects:
                    p = QPainter(pm)
                    p.setRenderHint(QPainter.RenderHint.Antialiasing)
                    p.setPen(QPen(QColor(255, 200, 0, 200), 1))
                    p.setBrush(QBrush(QColor(255, 220, 0, 70)))
                    for h_x0_pt, h_y0, h_x1_pt, h_y1 in h_rects:
                        ry0 = int((h_y0 - oy) * z)
                        ry1 = int((h_y1 - oy) * z)
                        band_h = max(4, ry1 - ry0)
                        if h_x0_pt is not None and h_x1_pt is not None:
                            rx0   = int((h_x0_pt - ox) * z)
                            band_w = max(4, int((h_x1_pt - ox) * z) - rx0)
                        else:
                            rx0, band_w = 0, pm.width()
                        p.drawRect(rx0, ry0, band_w, band_h)
                    p.end()

            # Links overlay (get_links() interroga il PDF: evitarlo se i link
            # non vengono nemmeno disegnati)
            if self._pdf_show_links and (pdf_links := page.get_links()):
                p = QPainter(pm)
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                for lnk in pdf_links:
                    r = lnk["from"]
                    px0 = (r.x0 - ox) * z; py0 = (r.y0 - oy) * z
                    pw2 = (r.x1 - r.x0) * z; ph2 = (r.y1 - r.y0) * z
                    if pw2 < 2 or ph2 < 2:
                        continue
                    p.setPen(QPen(QColor(30, 120, 255, 210), 1))
                    p.setBrush(QBrush(QColor(30, 120, 255, 40)))
                    p.drawRoundedRect(int(px0), int(py0), int(pw2), int(ph2), 2, 2)
                p.end()

            return pm, clip_rect
        except Exception:
            return None, None

    def _pdf_show_page(self) -> None:
        """Avvia la rasterizzazione asincrona della pagina corrente."""
        if self._pdf_doc is None:
            return
        self._hide_pdf_selection()
        try:
            _ = self._pdf_doc.page_count
        except (ValueError, AttributeError):
            if getattr(self, "_pdf_path", None):
                try:
                    self._pdf_doc = _fitz.open(self._pdf_path)
                except Exception as e:
                    self._stack.setCurrentIndex(2)
                    self._text_fallback.setPlainText("Errore riapertura PDF: " + str(e))
                    self._pdf_doc = None
                    return
            else:
                self._pdf_doc = None
                return

        total = len(self._pdf_doc)
        self._pdf_page_num = max(0, min(self._pdf_page_num, total - 1))
        self._pdf_lbl_page.setText(f"  {self._pdf_page_num + 1} / {total}  ")
        self._pdf_btn_prev.setEnabled(self._pdf_page_num > 0)
        self._pdf_btn_next.setEnabled(self._pdf_page_num < total - 1)

        # Fast-path: stessa pagina/zoom/crop già rasterizzata -> ridisegna
        # solo le annotazioni sulla copia della base (cambio highlight).
        _cache = getattr(self, "_pdf_base_cache", None)
        if _cache is not None and _cache[0] == self._pdf_cache_key():
            if self._render_worker is not None:
                self._render_worker.cancel()
                self._park_worker(self._render_worker, self._old_render_workers)
                self._render_worker = None
            self._render_gen += 1
            _base_img, _clip, _links = _cache[1], _cache[2], _cache[3]
            _annotated = _base_img.copy()
            _draw_pdf_annotations(
                _annotated, _clip, self._pdf_zoom, self._pdf_page_num,
                self._pdf_cursor_highlight, self._pdf_selection_highlight,
                _links if self._pdf_show_links else [])
            self._apply_single_page_image(_annotated, _clip, _links)
            return

        if self._render_worker is not None:
            self._render_worker.cancel()
            self._park_worker(self._render_worker, self._old_render_workers)
            self._render_worker = None

        self._render_gen += 1
        if self._pdf_running_worker_count() >= self._PDF_MAX_WORKERS:
            self._pdf_single_render_pending = True
            self._stack.setCurrentIndex(3)
            return
        self._pdf_single_render_pending = False
        worker = _PdfRenderWorker(
            self._pdf_path,
            self._pdf_page_num,
            self._pdf_zoom,
            self._get_crop_params(),
            self._pdf_cursor_highlight,
            self._pdf_selection_highlight,
            self._pdf_show_links,
            self._render_gen,
        )
        worker.done.connect(self._on_pdf_page_rendered)
        worker.finished.connect(self._on_pdf_render_worker_finished)
        self._render_worker = worker
        self._old_render_workers.append(worker)
        _retain_pdf_worker(worker)
        worker.start()
        self._stack.setCurrentIndex(3)

    def _park_worker(self, worker, old_list: list) -> None:
        """Sposta un worker nella lista di quelli in attesa di terminare.
        Mantiene il riferimento Python vivo finché il thread C++ non termina,
        evitando il crash 'QThread: Destroyed while still running'."""
        if worker not in old_list:
            old_list.append(worker)
        def _cleanup(w=worker, lst=old_list):
            try:
                lst.remove(w)
            except ValueError:
                pass
        worker.finished.connect(_cleanup)

    def _pdf_running_worker_count(self) -> int:
        # isRunning() puo essere ancora False subito dopo start(); isFinished()
        # conta correttamente anche quel breve intervallo ed evita di superare 2.
        return sum(1 for worker in self._old_render_workers if not worker.isFinished())

    def _get_crop_params(self) -> dict:
        if not getattr(self, "_pdf_crop_margins", False):
            return {"enabled": False}
        return {
            "enabled": True,
            "t": self._crop_t.value(),
            "b": self._crop_b.value(),
            "l": self._crop_l.value(),
            "r": self._crop_r.value(),
        }

    def _pdf_cache_key(self):
        try:
            crop = tuple(sorted(self._get_crop_params().items()))
        except Exception:
            crop = ()
        return (self._pdf_path, self._pdf_page_num, self._pdf_zoom, crop)

    def _apply_single_page_image(self, img, clip_rect, links: list) -> None:
        """Mostra l'immagine annotata della pagina singola (+ scroll SyncTeX)."""
        from PyQt6.QtGui import QPixmap
        pm = QPixmap.fromImage(img)
        self._pdf_page_size = (clip_rect.width, clip_rect.height)
        self._pdf_current_clip = clip_rect
        self._pdf_links = links
        self._pdf_lbl_img.setPixmap(pm)
        self._stack.setCurrentIndex(3)
        # scroll richiesto da forward SyncTeX (applicato dopo che la pagina è pronta)
        y_pt = self._synctex_scroll_y_pt
        if y_pt is not None:
            self._synctex_scroll_y_pt = None
            force = self._synctex_scroll_force
            self._synctex_scroll_force = True
            oy_val = clip_rect.y0 if clip_rect else 0.0
            cy = int((y_pt - oy_val) * self._pdf_zoom)
            vbar = self._pdf_scroll.verticalScrollBar()
            viewport_h = self._pdf_scroll.viewport().height()

            def _do_scroll(vbar=vbar, cy=cy, viewport_h=viewport_h, force=force):
                if not force:
                    visible_top = vbar.value()
                    visible_bottom = visible_top + viewport_h
                    if visible_top <= cy <= visible_bottom:
                        return
                vbar.setValue(max(0, cy - viewport_h // 2))

            QTimer.singleShot(0, _do_scroll)

    def _on_pdf_page_rendered(self, gen: int, _page_idx: int, img, clip_rect, links: list) -> None:
        if self._closing or self._mode != "pdf" or gen != self._render_gen:
            return
        if self.sender() is self._render_worker:
            self._render_worker = None   # il cleanup dalla old_list avviene su finished
        if img is None:
            self._stack.setCurrentIndex(2)
            self._text_fallback.setPlainText("Errore rendering pagina")
            return
        # Cache della pagina BASE (senza annotazioni): i cambi del solo
        # highlight riusano questa immagine senza re-render fitz.
        self._pdf_base_cache = (
            self._pdf_cache_key(), img, clip_rect, links)
        annotated = img.copy()
        _draw_pdf_annotations(
            annotated, clip_rect, self._pdf_zoom, _page_idx,
            self._pdf_cursor_highlight, self._pdf_selection_highlight,
            links if self._pdf_show_links else [])
        self._apply_single_page_image(annotated, clip_rect, links)

    def _on_pdf_render_worker_finished(self) -> None:
        self._pdf_idle_timer.start()
        worker = self.sender()
        if worker is self._render_worker:
            self._render_worker = None
        try:
            self._old_render_workers.remove(worker)
        except ValueError:
            pass
        if self._closing or self._mode != "pdf":
            return
        if self._pdf_continuous:
            self._pdf_start_cont_render_workers()
        elif self._pdf_single_render_pending:
            self._pdf_show_page()



    def _pdf_prev_page(self) -> None:
        if self._pdf_doc is not None and self._pdf_page_num > 0:
            self._pdf_page_num -= 1
            self._pdf_show_page()

    def _pdf_next_page(self) -> None:
        if self._pdf_doc is not None and self._pdf_page_num < len(self._pdf_doc) - 1:
            self._pdf_page_num += 1
            self._pdf_show_page()

    # Sotto questa soglia una variazione di zoom è impercettibile (< 1px
    # su una pagina A4 a zoom 1.0): non vale la pena ridisegnare tutto.
    _ZOOM_EPSILON = 0.001

    def _set_pdf_zoom(self, new_zoom: float) -> None:
        """Applica il nuovo zoom e aggiorna la vista solo se è cambiato
        davvero. In modo continuo _pdf_refresh() ridisegna TUTTE le pagine
        in modo sincrono: evitare re-render quando il valore è identico
        (click ripetuti, zoom già al limite min/max) evita di bloccare
        l'interfaccia per nulla su documenti con molte pagine."""
        if abs(new_zoom - self._pdf_zoom) < self._ZOOM_EPSILON:
            return
        self._pdf_zoom = new_zoom
        self._pdf_refresh()

    def _pdf_zoom_in_action(self) -> None:
        self._set_pdf_zoom(min(4.0, self._pdf_zoom + 0.25))

    def _pdf_zoom_out_action(self) -> None:
        self._set_pdf_zoom(max(0.5, self._pdf_zoom - 0.25))

    def _pdf_zoom_reset(self) -> None:
        """Zoom 100% (1 punto PDF = 1 pixel × devicePixelRatio)."""
        self._set_pdf_zoom(1.0)

    def _pdf_zoom_custom(self) -> None:
        """Chiede una percentuale di zoom e la applica (25%–400%)."""
        if self._pdf_doc is None:
            return
        current = int(round(self._pdf_zoom * 100))
        percent, ok = QInputDialog.getInt(
            self,
            tr("preview.zoom_custom_title", default="Zoom personalizzato"),
            tr("preview.zoom_custom_prompt", default="Percentuale di zoom:"),
            current, 25, 400, 5,
        )
        if ok:
            self._set_pdf_zoom(percent / 100.0)

    def _active_pdf_scroll(self) -> QScrollArea:
        """Scroll area effettivamente visibile: pagina singola o scroll continuo."""
        return self._pdf_scroll_cont if self._pdf_continuous else self._pdf_scroll

    def _pdf_fit_width(self) -> None:
        """Adatta lo zoom alla larghezza del pannello."""
        if self._pdf_doc is None:
            return
        # Rimuoviamo 20 pixel per far respirare i bordi e la scrollbar.
        # Usa la scroll area realmente visibile (in modo continuo
        # self._pdf_scroll è nascosta e la sua viewport resta ferma
        # all'ultima larghezza nota, causando uno zoom scorretto).
        panel_w = self._active_pdf_scroll().viewport().width() - 20
        pw, ph = self._pdf_page_size
        if pw <= 0:
            return

        # In PyMuPDF, 1 punto con zoom 1.0 genera 1 pixel.
        # Quindi lo zoom esatto è: (pixel desiderati) / (punti della pagina)
        self._set_pdf_zoom(max(0.25, min(4.0, panel_w / pw)))

    def _pdf_fit_page(self) -> None:
        """Adatta lo zoom per mostrare l'intera pagina nel pannello."""
        if self._pdf_doc is None:
            return
        vp = self._active_pdf_scroll().viewport()
        # Togliamo 20 pixel per non appiccicare il foglio ai bordi del pannello
        panel_w = vp.width() - 20
        panel_h = vp.height() - 20
        pw, ph = self._pdf_page_size
        if pw <= 0 or ph <= 0:
            return

        zoom_w = panel_w / pw
        zoom_h = panel_h / ph
        self._set_pdf_zoom(max(0.25, min(4.0, min(zoom_w, zoom_h))))

    def _pdf_open_external(self) -> None:
        """Apre il PDF corrente con il visualizzatore esterno predefinito."""
        if not self._pdf_path:
            return
        import os
        import shlex

        from PyQt6.QtCore import QProcess

        from config.settings import Settings
        configured = Settings.instance().get("preview/external_viewer_command", "")
        if isinstance(configured, str) and configured.strip():
            try:
                argv = shlex.split(configured, posix=os.name != "nt")
                argv = [
                    token.replace("{PDF}", str(self._pdf_path)).replace(
                        "%PDF%", str(self._pdf_path)
                    )
                    for token in argv
                ]
                if argv and QProcess.startDetached(argv[0], argv[1:]):
                    return
            except (ValueError, OSError):
                pass
        from PyQt6.QtCore import QUrl
        _open_url(QUrl.fromLocalFile(self._pdf_path))

    def _pdf_toggle_links(self, checked: bool) -> None:
        self._pdf_show_links = checked
        self._pdf_refresh()

    def _pdf_toggle_continuous(self, checked: bool) -> None:
        """Alterna tra scroll continuo e modalità pagina singola nell'anteprima TeX."""
        self._pdf_continuous = checked
        self._pdf_btn_prev.setVisible(not checked)
        self._pdf_btn_next.setVisible(not checked)
        if checked:
            if self._render_worker is not None:
                self._render_worker.cancel()
                self._park_worker(self._render_worker, self._old_render_workers)
                self._render_worker = None
            page_to_restore = self._pdf_page_num
            y_pt_restore = (
                self._pdf_cursor_highlight[1]
                if self._pdf_cursor_highlight and
                   self._pdf_cursor_highlight[0] == page_to_restore
                else None
            )
            # Costruisce le pagine mentre _pdf_scroll_cont è ancora nascosto
            self._pdf_show_all_pages()
            # Forza il calcolo del layout prima di rendere visibile la scroll area
            self._pdf_cont_container.relayout()
            # Rende visibile la scroll continua: Qt aggiorna il range della scrollbar
            self._pdf_scroll_cont.setVisible(True)
            # Posiziona subito alla pagina corretta — prima che avvenga qualsiasi repaint
            if y_pt_restore is not None:
                self._scroll_cont_to_page_y(page_to_restore, y_pt_restore)
            else:
                self._scroll_cont_to_page(page_to_restore)
            # Garantisce il rendering lazy della pagina target anche se lo
            # scroll qui sopra non ha generato valueChanged (es. si resta a
            # y=0) o se prima di setVisible(True) la viewport aveva ancora
            # dimensioni non valide.
            self._pdf_cont_render_visible()
            # Stesso discorso per il contatore di pagina: _pdf_on_cont_scroll
            # scatta solo su valueChanged della scrollbar, quindi se si
            # rimane a y=0 (tipico quando la pagina da ripristinare è la
            # prima) il contatore restava bloccato sul testo residuo della
            # modalità pagina-singola invece di riflettere lo scroll continuo.
            self._pdf_on_cont_scroll()
            # Nasconde la vista pagina singola solo ora (nessun flash visibile)
            self._pdf_scroll.setVisible(False)
        else:
            self._pdf_cancel_cont_renders(invalidate=True)
            self._pdf_scroll_cont.setVisible(False)
            self._pdf_scroll.setVisible(True)
            self._update_synctex_label(self._pdf_path if self._pdf_path else None)
            self._pdf_show_page()

    def _pdf_show_all_pages(self) -> None:
        """Impila verticalmente un placeholder per ogni pagina del PDF nel
        contenitore continuo, dimensionato correttamente ma SENZA rasterizzare
        nulla. Su documenti di centinaia di pagine, rasterizzare tutto ad ogni
        cambio di zoom o ogni volta che si attiva lo scroll continuo bloccava
        l'interfaccia per secondi. Il rendering vero avviene in modo lazy in
        _pdf_cont_render_visible(), chiamata subito dopo su questa stessa vista
        e poi ad ogni scroll, solo per le pagine vicine a quelle visibili."""
        if self._pdf_doc is None or not _get_fitz():
            return
        self._hide_pdf_selection()
        self._pdf_cancel_cont_renders(invalidate=True)
        self._pdf_building = True
        try:
            self._pdf_refresh_page_sizes()
            total = len(self._pdf_doc)
            pages = self._pdf_cont_container.create_pages(total)
            self._pdf_cont_page_labels = pages
            self._pdf_cont_clip_rects = [None] * total
            self._pdf_cont_rendered = set()
            for i, page in enumerate(pages):
                clip_rect, w_px, h_px = self._pdf_page_placeholder_size(i)
                page.setFixedSize(w_px, h_px)
                self._pdf_cont_clip_rects[i] = clip_rect
            self._stack.setCurrentIndex(3)
            # Calcola subito le posizioni: servono a
            # _pdf_cont_render_visible() per sapere cosa è a schermo.
            self._pdf_cont_container.relayout()
        finally:
            self._pdf_building = False
        self._pdf_cont_render_visible()

    def _pdf_cont_render_visible(self) -> None:
        """Aggiorna la coda asincrona delle pagine vicine al viewport.

        Le pagine realmente visibili precedono il prefetch; i pixmap lontani
        vengono rimossi e i job non più utili cancellati. La rasterizzazione
        produce solo QImage nei worker, mentre QPixmap viene creato nello slot
        sul thread GUI."""
        if self._mode != "pdf" or not self._pdf_continuous or not self._pdf_cont_page_labels:
            return
        if getattr(self, "_pdf_building", False):
            return
        if not self._pdf_scroll_cont.isVisible():
            # _pdf_show_all_pages()/_pdf_cont_relayout() chiamano questo
            # metodo appena finito il rebuild, ma _pdf_toggle_continuous
            # rende visibile _pdf_scroll_cont SOLO dopo. Finché è nascosto,
            # il layout non ha mai eseguito un vero ciclo di show/paint e
            # QVBoxLayout non ha ancora assegnato posizioni geometriche reali
            # alle label: lbl.y() torna 0 per TUTTE, quindi ogni pagina
            # risulterebbe "visibile" e verrebbe rasterizzata — sull'intero
            # documento, non solo sulla finestra scrollata. È esattamente
            # così che un PDF di alcune centinaia di pagine finiva per
            # consumare ~2 GB di RAM nell'istante dell'attivazione. Il
            # chiamante (_pdf_toggle_continuous) invoca comunque di nuovo
            # questo metodo subito dopo aver reso visibile la scroll area,
            # quando le posizioni sono finalmente valide.
            return
        vp_h   = self._pdf_scroll_cont.viewport().height()
        if vp_h <= 0:
            return
        vp_top = self._pdf_scroll_cont.verticalScrollBar().value()
        lo_y   = vp_top - vp_h
        hi_y   = vp_top + vp_h + vp_h
        visible_lo = vp_top
        visible_hi = vp_top + vp_h
        viewport_center = vp_top + vp_h / 2
        wanted = set(self._pdf_cont_priority)
        visible = set()
        # Solo le pagine nel range (bisect sulle top già ordinate del
        # contenitore): prima si iteravano TUTTE le pagine a ogni tick.
        for page in self._pdf_cont_container._pages_between(lo_y, hi_y):
            idx = page.index
            top = page.top
            bot = top + page.height()
            if bot >= lo_y and top <= hi_y:
                wanted.add(idx)
            if bot >= visible_lo and top <= visible_hi:
                visible.add(idx)

        # Keep all visible/priority pages, then only the nearest prefetch
        # pages. This gives the continuous viewer a deterministic memory cap
        # instead of relying only on the distance from the viewport.
        protected = visible | self._pdf_cont_priority
        if len(protected) > self._PDF_MAX_CACHED_PAGES:
            # A very large viewport or many highlight requests must not turn
            # the nominal cache size into an unbounded set of pixmaps.
            def _page_distance(idx):
                lbl = self._pdf_cont_page_labels[idx]
                return abs((lbl.y() + lbl.height() / 2) - viewport_center)

            priority = sorted(self._pdf_cont_priority, key=_page_distance)
            visible_only = sorted(visible - self._pdf_cont_priority,
                                  key=_page_distance)
            protected = set((priority + visible_only)[:self._PDF_MAX_CACHED_PAGES])
        prefetch = sorted(
            wanted - protected,
            key=lambda idx: abs((self._pdf_cont_page_labels[idx].y()
                                 + self._pdf_cont_page_labels[idx].height() / 2)
                                - viewport_center),
        )
        wanted = protected | set(
            prefetch[:max(0, self._PDF_MAX_CACHED_PAGES - len(protected))]
        )

        for idx in self._pdf_cont_rendered - wanted:
            lbl = self._pdf_cont_page_labels[idx]
            lbl.clear()
            lbl.setPixmap(self._null_pixmap())
            self._pdf_cont_rendered.discard(idx)

        self._pdf_cont_wanted = wanted
        for worker, idx in list(self._pdf_cont_render_workers.items()):
            if idx not in wanted:
                worker.cancel()
                self._pdf_cont_pending.discard(idx)

        active_pages = {
            idx for worker, idx in self._pdf_cont_render_workers.items()
            if not worker._cancelled
        }
        candidates = wanted - self._pdf_cont_rendered - active_pages
        self._pdf_cont_render_queue = sorted(
            candidates,
            key=lambda idx: (
                0 if idx in self._pdf_cont_priority else 1 if idx in visible else 2,
                abs((self._pdf_cont_page_labels[idx].y()
                     + self._pdf_cont_page_labels[idx].height() / 2) - viewport_center),
            ),
        )
        self._pdf_start_cont_render_workers()
        # Uno gc.collect() sincrono qui bloccava la GUI per decine di ms quando
        # si scorreva un PDF con molte pagine rasterizzate: i QPixmap evict
        # vengono già liberati dal refcounting / deleteLater.

    _PDF_MAX_WORKERS = 4
    # Keep the visible pages plus a small nearby cache.  Distance-based
    # eviction alone can retain too many large QPixmaps while scrolling a
    # long document.
    _PDF_MAX_CACHED_PAGES = 12

    def _pdf_start_cont_render_workers(self) -> None:
        """Avvia al massimo pochi rasterizer, rispettando l'ordine della coda."""
        if self._closing or self._mode != "pdf" or not self._pdf_continuous:
            return
        while (self._pdf_cont_render_queue
               and self._pdf_running_worker_count() < self._PDF_MAX_WORKERS):
            idx = self._pdf_cont_render_queue.pop(0)
            if (idx not in self._pdf_cont_wanted or idx in self._pdf_cont_rendered
                    or not self._pdf_path):
                self._pdf_cont_pending.discard(idx)
                continue
            worker = _PdfRenderWorker(
                self._pdf_path,
                idx,
                self._pdf_zoom,
                self._get_crop_params(),
                self._pdf_cursor_highlight,
                self._pdf_selection_highlight,
                self._pdf_show_links,
                self._render_gen,
            )
            worker.done.connect(self._on_pdf_cont_page_rendered)
            worker.finished.connect(self._on_pdf_cont_worker_finished)
            self._pdf_cont_pending.add(idx)
            self._pdf_cont_render_workers[worker] = idx
            self._old_render_workers.append(worker)
            _retain_pdf_worker(worker)
            worker.start()

    def _on_pdf_cont_page_rendered(self, gen: int, page_idx: int,
                                   img, clip_rect, _links: list) -> None:
        """Converte e applica il risultato sul thread GUI, se ancora attuale."""
        if (self._closing or self._mode != "pdf" or not self._pdf_continuous
                or gen != self._render_gen or img is None
                or page_idx not in self._pdf_cont_wanted
                or page_idx >= len(self._pdf_cont_page_labels)):
            return
        from PyQt6.QtGui import QPixmap
        page = self._pdf_cont_page_labels[page_idx]
        if page.width() != img.width() or page.height() != img.height():
            # Dimensione stimata errata (rotazione o box diversi dalla prima pagina).
            page.setFixedSize(img.width(), img.height())
            self._pdf_cont_container.relayout()
        page.setPixmap(QPixmap.fromImage(img))
        self._pdf_cont_rendered.add(page_idx)
        self._pdf_cont_priority.discard(page_idx)
        if clip_rect is not None and page_idx < len(self._pdf_cont_clip_rects):
            self._pdf_cont_clip_rects[page_idx] = clip_rect

    def _on_pdf_cont_worker_finished(self) -> None:
        worker = self.sender()
        page_idx = self._pdf_cont_render_workers.get(worker)
        self._pdf_cont_render_workers.pop(worker, None)
        try:
            self._old_render_workers.remove(worker)
        except ValueError:
            pass
        # Non rimuovere il marker se nel frattempo la stessa pagina è stata
        # nuovamente accodata con una generazione più recente.
        if page_idx is not None and page_idx not in self._pdf_cont_render_workers.values():
            self._pdf_cont_pending.discard(page_idx)
        if (not self._closing and self._mode == "pdf"
                and not self._pdf_continuous and self._pdf_single_render_pending):
            self._pdf_show_page()
        elif not self._closing:
            self._pdf_start_cont_render_workers()
        if not self._closing and not self._pdf_cont_render_workers:
            self._pdf_idle_timer.start()

    def _pdf_release_idle_resources(self) -> None:
        """A rendering fermo: chiude i documenti in cache e svuota lo store MuPDF.

        Lo store nativo arriva a 256 MB e non si riduce da solo: scorrendo un PDF
        con molte immagini la memoria restava occupata anche con poche pagine in
        cache. Il file non resta nemmeno aperto (conta su Windows durante la build).
        """
        if self._pdf_running_worker_count():
            self._pdf_idle_timer.start()
            return
        _PDF_DOCUMENT_POOL.clear()
        if _get_fitz():
            try:
                _fitz.TOOLS.store_shrink(100)
            except (AttributeError, RuntimeError):
                pass
        schedule_trim()

    def _pdf_cancel_cont_renders(self, invalidate: bool = False) -> None:
        """Invalida coda/risultati senza attendere i thread in esecuzione."""
        if invalidate:
            self._render_gen += 1
        for worker in list(self._pdf_cont_render_workers):
            worker.cancel()
        self._pdf_cont_render_queue = []
        self._pdf_cont_pending.clear()
        self._pdf_cont_wanted.clear()
        self._pdf_cont_priority.clear()

    @profile_operation("preview.pdf_relayout")
    def _pdf_cont_relayout(self) -> None:
        """Ridimensiona i placeholder già esistenti al nuovo zoom/crop invece
        di distruggerli e ricrearli (widget + pixmap) da zero come fa
        _pdf_show_all_pages(). Usata da _pdf_refresh() per zoom, fit e crop:
        su un documento di centinaia di pagine evita di ricostruire tutta la
        gerarchia di widget ad ogni piccola modifica, quando la maggior parte
        delle pagine non ha nemmeno bisogno di essere rasterizzata."""
        if self._pdf_doc is None or not _get_fitz():
            return
        total = len(self._pdf_doc)
        if len(self._pdf_cont_page_labels) != total:
            # Documento diverso (o mai costruito prima): serve la build completa.
            self._pdf_show_all_pages()
            self._pdf_on_cont_scroll()
            return
        self._pdf_cancel_cont_renders(invalidate=True)
        self._pdf_building = True
        try:
            self._stack.setCurrentIndex(3)
            self._pdf_cont_rendered = set()
            self._pdf_refresh_page_sizes()
            for i, lbl in enumerate(self._pdf_cont_page_labels):
                try:
                    clip_rect, w_px, h_px = self._pdf_page_placeholder_size(i)
                except Exception:
                    continue
                lbl.setFixedSize(w_px, h_px)
                lbl.clear()   # rimuove il pixmap alla vecchia scala
                self._pdf_cont_clip_rects[i] = clip_rect
            self._pdf_cont_container.relayout()
        finally:
            self._pdf_building = False
        self._pdf_cont_render_visible()
        # Il totale (o la pagina corrente) può essere cambiato dal
        # ricalcolo qui sopra (es. dopo una ricompilazione con un numero
        # diverso di pagine): _pdf_on_cont_scroll aggiorna il contatore
        # senza aspettare un valueChanged della scrollbar, che qui non
        # scatta mai perché il relayout non tocca la posizione di scroll.
        self._pdf_on_cont_scroll()

    def _pdf_refresh(self) -> None:
        """Aggiorna la vista PDF nella modalità corrente."""
        if self._pdf_continuous:
            self._pdf_cont_relayout()
        else:
            self._pdf_show_page()

    def _pdf_update_cont_highlight(self, new_page, old_page) -> None:
        """Accoda senza bloccare le pagine interessate dal nuovo highlight."""
        if not _get_fitz() or not self._pdf_cont_page_labels:
            return
        pages = set()
        if old_page is not None and old_page != new_page:
            pages.add(old_page)
        if new_page is not None:
            pages.add(new_page)
        pages = {idx for idx in pages if 0 <= idx < len(self._pdf_cont_page_labels)}
        if not pages:
            return
        self._pdf_cancel_cont_renders(invalidate=True)
        for idx in pages:
            self._pdf_cont_page_labels[idx].clear()
            self._pdf_cont_rendered.discard(idx)
        self._pdf_cont_priority = pages
        self._pdf_cont_render_visible()

    def _scroll_cont_to_page(self, page_idx: int) -> None:
        """In modalità continua, scrolla alla pagina indicata."""
        if page_idx >= len(self._pdf_cont_page_labels):
            return
        lbl = self._pdf_cont_page_labels[page_idx]
        y = lbl.pos().y()
        self._pdf_scroll_cont.verticalScrollBar().setValue(max(0, y - 8))

    def _scroll_cont_to_page_y(self, page_idx: int, y_pt: float, force: bool = True) -> None:
        """In modalità continua, scrolla alla posizione y_pt (punti PDF) sulla pagina page_idx.
        Se force è False lo scroll viene ricentrato solo quando il punto non è
        già visibile nel viewport corrente (evita salti ad ogni click)."""
        if page_idx >= len(self._pdf_cont_page_labels):
            return
        lbl      = self._pdf_cont_page_labels[page_idx]
        clip_rect = (self._pdf_cont_clip_rects[page_idx]
                     if page_idx < len(self._pdf_cont_clip_rects) else None)
        oy        = clip_rect.y0 if clip_rect else 0.0
        page_top  = lbl.pos().y()
        cy        = int((y_pt - oy) * self._pdf_zoom)
        target    = page_top + cy
        vbar      = self._pdf_scroll_cont.verticalScrollBar()
        viewport_h = self._pdf_scroll_cont.viewport().height()
        if not force:
            visible_top    = vbar.value()
            visible_bottom = visible_top + viewport_h
            if visible_top <= target <= visible_bottom:
                return
        vbar.setValue(max(0, target - viewport_h // 2))

    def _pdf_cont_clicked(self, page_idx: int, x: int, y: int) -> None:
        """Click su una pagina in modalità scroll continuo: gestisce link e backward SyncTeX."""
        if self._pdf_doc is None or not self._pdf_path:
            return
        if page_idx >= len(self._pdf_cont_page_labels):
            return
        lbl       = self._pdf_cont_page_labels[page_idx]
        clip_rect = (self._pdf_cont_clip_rects[page_idx]
                     if page_idx < len(self._pdf_cont_clip_rects) else None)
        # La dimensione del label è affidabile anche se la pagina non è
        # ancora stata rasterizzata (rendering lazy): il placeholder viene
        # dimensionato in base a clip_rect/zoom fin dalla sua creazione,
        # mentre lbl.pixmap() potrebbe essere nullo (larghezza 0 → crash).
        pix_w     = max(1, lbl.width())
        pix_h     = max(1, lbl.height())
        ox        = clip_rect.x0     if clip_rect else 0.0
        oy        = clip_rect.y0     if clip_rect else 0.0
        pw        = clip_rect.width  if clip_rect else pix_w / self._pdf_zoom
        ph        = clip_rect.height if clip_rect else pix_h / self._pdf_zoom
        pdf_x     = ox + (x / pix_w) * pw
        pdf_y     = oy + (y / pix_h) * ph

        # Link click
        if self._pdf_show_links and _get_fitz():
            try:
                page = self._pdf_doc[page_idx]
                pt   = _fitz.Point(pdf_x, pdf_y)
                for lnk in page.get_links():
                    if pt in lnk["from"]:
                        uri = lnk.get("uri", "")
                        if uri:
                            from PyQt6.QtCore import QUrl
                            _open_url(QUrl(uri))
                            return
                        link_page = lnk.get("page", -1)
                        if link_page >= 0:
                            QTimer.singleShot(0, lambda p=link_page: self._scroll_cont_to_page(p))
                            return
            except Exception:
                pass

        # Backward SyncTeX (controllato dal suo check dedicato, ↩)
        if not self._sync_reverse:
            return
        from pathlib import Path as _Path
        pdf_p = _Path(self._pdf_path)
        self._run_synctex_bwd(
            self._synctex_source_path() or pdf_p.with_suffix(".tex"),
            pdf_p, page_idx + 1, pdf_x, pdf_y)

    def _on_cont_scrollbar_for_render(self, _value: int = 0) -> None:
        if not self._cont_render_timer.isActive():
            self._cont_render_timer.start()

    def _pdf_on_cont_scrollbar_changed(self, _value: int = 0) -> None:
        """Fa partire il timer di aggiornamento pagina solo se non è già in
        corsa (throttle, non debounce): durante uno scroll continuo (rotella
        con smooth-scroll, drag della barra) valueChanged può scattare più
        spesso dell'intervallo del timer. Riavviarlo ad ogni segnale (come
        faceva prima) lo terrebbe perennemente riarmato senza farlo mai
        scattare, lasciando il contatore di pagina bloccato finché lo scroll
        non si ferma del tutto."""
        if not self._cont_scroll_timer.isActive():
            self._cont_scroll_timer.start()

    def _pdf_on_cont_scroll(self) -> None:
        """Aggiorna l'indicatore di pagina corrente durante lo scroll continuo.
        Richiamato periodicamente (throttle di 80 ms) mentre lo scroll è in
        corso, e anche subito dopo build/relayout della vista continua che
        non generano di per sé un valueChanged della scrollbar.

        Usa self._pdf_cont_page_labels (la stessa lista, con le stesse
        coordinate, usata da _pdf_cont_render_visible per decidere quali
        pagine rasterizzare) invece di camminare self._pdf_cont_layout
        item per item: più semplice, ed evita di dover distinguere i
        separatori QFrame tra una label e l'altra nel conteggio."""
        if (self._mode != "pdf" or self._pdf_doc is None or not self._pdf_continuous
                or not self._pdf_cont_page_labels):
            return
        vp_h = self._pdf_scroll_cont.viewport().height()
        if vp_h <= 0:
            # Viewport non ancora layoutata (widget appena reso visibile):
            # meglio non aggiornare che calcolare una pagina sbagliata.
            return
        try:
            vp_top = self._pdf_scroll_cont.verticalScrollBar().value()
            vp_bot = vp_top + vp_h
            best_idx     = 0
            best_overlap = -1
            for page in self._pdf_cont_container._pages_between(vp_top, vp_bot):
                lbl_top = page.top
                lbl_bot = lbl_top + page.height()
                overlap = max(0, min(lbl_bot, vp_bot) - max(lbl_top, vp_top))
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_idx     = page.index
        except RuntimeError:
            # Le label possono essere in fase di ricostruzione (rebuild dopo
            # ricompilazione/zoom): un widget già distrutto qui non deve far
            # sparire l'aggiornamento per le chiamate successive.
            return
        total = len(self._pdf_doc)
        self._pdf_lbl_page.setText(f"  {best_idx + 1} / {total}  ")
        self._pdf_page_num = best_idx

    # ── SyncTeX ───────────────────────────────────────────────────────────────

    def _synctex_source_path(self):
        """Restituisce il root sorgente associato al PDF visualizzato."""
        from pathlib import Path as _Path
        if self._pdf_tex_path is not None:
            return self._pdf_tex_path
        if self._editor and getattr(self._editor, "file_path", None):
            try:
                from core.latex_project import resolve_project_root
                return resolve_project_root(
                    self._editor.file_path, self._editor.text())
            except Exception:
                return self._editor.file_path
        return _Path(self._pdf_path).with_suffix(".tex") if self._pdf_path else None

    def _update_synctex_label(self, pdf_path) -> None:
        """Aggiorna la label SyncTeX in base alla disponibilità del file .synctex.gz."""
        if not hasattr(self, "_pdf_lbl_synctex"):
            return
        if pdf_path is None:
            self._pdf_lbl_synctex.setText("")
            return
        from pathlib import Path as _Path
        sz = _Path(str(pdf_path)).with_suffix(".synctex.gz")
        s  = _Path(str(pdf_path)).with_suffix(".synctex")
        if sz.exists() or s.exists():
            self._pdf_lbl_synctex.setText("⟷ SyncTeX")
            self._pdf_lbl_synctex.setToolTip(tr("tooltip.preview_synctex"))
        else:
            self._pdf_lbl_synctex.setText("")

    # ── Selezione testo nel PDF (drag) ───────────────────────────────────────

    def _pdf_sel_overlay_widget(self):
        """Overlay (figlio del label pagina singola) per il rettangolo di selezione."""
        ov = getattr(self, "_pdf_sel_overlay", None)
        if ov is None:
            from PyQt6.QtWidgets import QLabel as _QL
            ov = _QL(self._pdf_lbl_img)
            ov.setStyleSheet(
                "background-color: rgba(64,128,255,70);"
                "border: 1px solid rgba(64,128,255,200);")
            ov.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            ov.hide()
            self._pdf_sel_overlay = ov
        return ov

    def _hide_pdf_selection(self) -> None:
        ov = getattr(self, "_pdf_sel_overlay", None)
        if ov is not None:
            ov.hide()
        cont = getattr(self, "_pdf_cont_container", None)
        if cont is not None:
            cont.clear_selection()

    def _on_pdf_drag_moved(self, x0: int, y0: int, x1: int, y1: int) -> None:
        ov = self._pdf_sel_overlay_widget()
        ov.setGeometry(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        ov.show()
        ov.raise_()

    def _pdf_extract_selected_text(self, page_idx: int, x0: int, y0: int,
                                   x1: int, y1: int, pix_w: float,
                                   pix_h: float, clip_rect) -> str:
        """Testo del PDF nel rettangolo di selezione (coordinate pixel pagina)."""
        if self._pdf_doc is None or not _get_fitz():
            return ""
        try:
            page = self._pdf_doc[page_idx]
        except Exception:
            return ""
        ox = clip_rect.x0 if clip_rect else 0.0
        oy = clip_rect.y0 if clip_rect else 0.0
        pw = clip_rect.width if clip_rect else pix_w / max(self._pdf_zoom, 1e-6)
        ph = clip_rect.height if clip_rect else pix_h / max(self._pdf_zoom, 1e-6)
        xa, xb = sorted((x0, x1)); ya, yb = sorted((y0, y1))
        rect = _fitz.Rect(
            ox + (xa / max(pix_w, 1)) * pw, oy + (ya / max(pix_h, 1)) * ph,
            ox + (xb / max(pix_w, 1)) * pw, oy + (yb / max(pix_h, 1)) * ph)
        try:
            return page.get_text("text", clip=rect).strip()
        except Exception:
            return ""

    def _pdf_copy_selected_text(self, text: str) -> None:
        if text:
            from PyQt6.QtWidgets import QApplication as _QA
            _QA.clipboard().setText(text)

    def _on_pdf_drag_selected(self, x0: int, y0: int, x1: int, y1: int) -> None:
        """Drag concluso in pagina singola: copia il testo selezionato."""
        if self._pdf_doc is None or not self._pdf_path:
            return
        pix = self._pdf_lbl_img.pixmap()
        if pix is None or pix.isNull():
            return
        clip = getattr(self, "_pdf_current_clip", None)
        # _pdf_page_size è già il clip in pt: passo un clip fittizio coerente
        # solo se manca quello reale (crop attivo lo fornisce sempre).
        if clip is None and hasattr(self, "_pdf_page_size"):
            class _C:  # x0/y0 0, width/height dalla pagina
                x0 = y0 = 0.0
                width, height = self._pdf_page_size
            clip = _C()
        text = self._pdf_extract_selected_text(
            self._pdf_page_num, x0, y0, x1, y1, pix.width(), pix.height(), clip)
        self._pdf_copy_selected_text(text)

    def _on_pdf_cont_drag_selected(self, page_idx: int,
                                   x0: int, y0: int, x1: int, y1: int) -> None:
        """Drag concluso in scroll continuo: copia il testo della pagina."""
        if self._pdf_doc is None or not self._pdf_path:
            return
        if page_idx >= len(self._pdf_cont_page_labels):
            return
        lbl = self._pdf_cont_page_labels[page_idx]
        if lbl.pixmap() is None:
            return  # pagina non ancora rasterizzata: niente coordinate affidabili
        clip = (self._pdf_cont_clip_rects[page_idx]
                if page_idx < len(self._pdf_cont_clip_rects) else None)
        text = self._pdf_extract_selected_text(
            page_idx, x0, y0, x1, y1, lbl.width(), lbl.height(), clip)
        self._pdf_copy_selected_text(text)

    def _on_pdf_clicked(self, x: int, y: int) -> None:
        """
        Click sul PDF: prima controlla se è su un hyperlink, poi usa SyncTeX.
        x, y sono coordinate pixel sull'immagine.
        """
        if self._pdf_doc is None or not self._pdf_path:
            return
        self._hide_pdf_selection()

        # Converti pixel → punti PDF
        pix_w = self._pdf_lbl_img.pixmap().width()  if self._pdf_lbl_img.pixmap() else 1
        pix_h = self._pdf_lbl_img.pixmap().height() if self._pdf_lbl_img.pixmap() else 1
        pw, ph = self._pdf_page_size

        # --- COMPENSAZIONE RITAGLIO ---
        offset_x = 0
        offset_y = 0
        if getattr(self, "_pdf_crop_margins", False) and hasattr(self, "_pdf_current_clip"):
            offset_x = self._pdf_current_clip.x0
            offset_y = self._pdf_current_clip.y0

        pdf_x = offset_x + (x / pix_w) * pw
        pdf_y = offset_y + (y / pix_h) * ph

        # --- LINK CLICK ---
        if self._pdf_show_links and self._pdf_links and _get_fitz():
            pt = _fitz.Point(pdf_x, pdf_y)
            for lnk in self._pdf_links:
                if pt in lnk["from"]:
                    uri = lnk.get("uri", "")
                    if uri:
                        from PyQt6.QtCore import QUrl
                        _open_url(QUrl(uri))
                        return
                    page_num = lnk.get("page", -1)
                    if page_num >= 0:
                        self._pdf_page_num = page_num
                        self._pdf_show_page()
                        return

        # --- SYNCTEX inverso (check ↩) ---
        if not self._sync_reverse:
            return
        try:
            from pathlib import Path as _Path
            pdf_p = _Path(self._pdf_path)
            self._run_synctex_bwd(
                                   self._synctex_source_path() or pdf_p.with_suffix(".tex"), pdf_p,
                                   self._pdf_page_num + 1, pdf_x, pdf_y)
        except Exception:
            pass

    def _goto_tex_line(self, tex_file: str, line: int, column: int = 1) -> None:
        """Naviga all'editor del file .tex alla riga (e colonna, se nota)."""
        from pathlib import Path as _Path
        mw = self.window()
        if not hasattr(mw, "_tab_manager"):
            return
        # Cerca se il file è già aperto
        target = _Path(tex_file) if tex_file else None
        editor = None
        if target:
            for ed in mw._tab_manager.all_editors():
                if ed.file_path and ed.file_path.resolve() == target.resolve():
                    mw._tab_manager.set_current_editor(ed)
                    editor = ed
                    break
        if editor is None:
            editor = mw._tab_manager.current_editor()
        current_path = getattr(editor, "file_path", None) if editor else None
        if target and target.exists() and (
                current_path is None or current_path.resolve() != target.resolve()):
            try:
                mw.open_files([target])
                editor = mw._tab_manager.current_editor()
            except Exception:
                pass
        if editor:
            editor.go_to_line(line)
            # Word-level: posiziona sulla colonna riportata da SyncTeX
            # (1-based), entro i limiti della riga.
            if column and column > 1:
                try:
                    row = max(0, line - 1)
                    max_col = len(editor.text(row))
                    editor.setCursorPosition(row, min(column - 1, max_col))
                except Exception:
                    pass

    def _run_synctex_bwd(self, tex_path, pdf_path, page: int, x: float, y: float) -> None:
        """Avvia `synctex edit` (pdf→tex) in background e naviga al risultato."""
        if self._synctex_bwd_worker is not None:
            self._synctex_bwd_worker.cancel()
            self._park_worker(self._synctex_bwd_worker, self._old_synctex_bwd_workers)
            self._synctex_bwd_worker = None

        self._synctex_bwd_gen += 1
        worker = _SyncTeXBwdWorker(tex_path, pdf_path, page, x, y, self._synctex_bwd_gen)
        worker.done.connect(self._on_synctex_bwd_done)
        self._synctex_bwd_worker = worker
        self._old_synctex_bwd_workers.append(worker)

        def _cleanup(w=worker):
            try:
                self._old_synctex_bwd_workers.remove(w)
            except ValueError:
                pass
        worker.finished.connect(_cleanup)
        worker.start()

    def _cancel_backward_sync(self) -> None:
        self._synctex_bwd_gen += 1
        if self._synctex_bwd_worker is not None:
            self._synctex_bwd_worker.cancel()
            self._park_worker(self._synctex_bwd_worker, self._old_synctex_bwd_workers)
            self._synctex_bwd_worker = None

    def _on_synctex_bwd_done(self, gen: int, result) -> None:
        if gen != self._synctex_bwd_gen:
            return
        if self._synctex_bwd_worker is not None:
            self._synctex_bwd_worker = None  # cleanup dalla old_list avviene su finished
        if result and "line" in result:
            self._goto_tex_line(result.get("file"), result["line"],
                                int(result.get("column") or 1))
        elif hasattr(self, "_pdf_lbl_synctex"):
            # Click senza esito: quasi sempre manca il .synctex.gz
            # (compilazione senza -synctex=1). Dillo, invece del silenzio.
            self._pdf_lbl_synctex.setText("⟷ SyncTeX ✗")
            self._pdf_lbl_synctex.setToolTip(tr(
                "tooltip.preview_synctex_missing",
                default="SyncTeX inverso non riuscito: questo PDF non ha "
                        "il file .synctex.gz. Ricompila con -synctex=1 "
                        "(i profili predefiniti lo includono già)."))

    def go_to_pdf_page_for_line(self, line: int, col: int = 1) -> None:
        """
        Pubblico: dato una riga nel .tex, scrolla il PDF alla pagina e posizione corrispondente.
        Chiamato dall'editor quando il cursore si sposta (integrazione tex->pdf).
        Il subprocess synctex viene eseguito in background per non bloccare la UI.
        """
        if self._mode != "pdf" or not self._pdf_path:
            return
        editor = self._editor
        if not editor or not getattr(editor, "file_path", None):
            return

        if self._synctex_fwd_worker is not None:
            self._synctex_fwd_worker.cancel()
            self._park_worker(self._synctex_fwd_worker, self._old_synctex_fwd_workers)
            self._synctex_fwd_worker = None

        from pathlib import Path as _Path
        self._synctex_fwd_gen += 1
        worker = _SyncTeXFwdWorker(
            self._editor.file_path,
            _Path(self._pdf_path),
            line,
            max(1, col),
            self._synctex_fwd_gen,
        )
        worker.done.connect(self._on_synctex_fwd_done)
        self._synctex_fwd_worker = worker
        self._old_synctex_fwd_workers.append(worker)
        def _cleanup_stx(w=worker):
            try:
                self._old_synctex_fwd_workers.remove(w)
            except ValueError:
                pass
        worker.finished.connect(_cleanup_stx)
        worker.start()

    def _on_synctex_fwd_done(self, gen: int, result) -> None:
        if gen != self._synctex_fwd_gen:
            return
        if self._synctex_fwd_worker is not None:
            self._synctex_fwd_worker = None   # cleanup dalla old_list avviene su finished
        if result and "page" in result:
            new_page = result["page"] - 1
            y_pt     = result.get("y") or result.get("v")
            h_pt     = result.get("h")
            W_pt     = result.get("W")
            old_page = self._pdf_page_num
            # Se la riga cliccata ricade sulla pagina già visibile, evitiamo
            # di ricentrare lo scroll ad ogni singolo click nell'editor: è
            # sufficiente aggiornare l'indicatore, il salto va fatto solo
            # quando la sincronizzazione porta davvero su un'altra pagina.
            force_scroll = (old_page != new_page)
            self._pdf_cursor_highlight = (
                (new_page, y_pt, h_pt, W_pt) if self._sync_highlight else None
            )
            self._pdf_page_num         = new_page
            if self._pdf_continuous:
                if self._sync_highlight:
                    self._pdf_update_cont_highlight(new_page, old_page)
                if y_pt is not None:
                    # force=False: scrolla solo se il punto NON è già
                    # visibile (anche sulla stessa pagina) — prima con lo
                    # stesso numero di pagina non si scrollava mai, e il
                    # PDF non si "allineava" al cursore fuori viewport.
                    QTimer.singleShot(
                        0, lambda: self._scroll_cont_to_page_y(new_page, y_pt, False))
            elif force_scroll or self._sync_highlight:
                self._synctex_scroll_y_pt = y_pt   # applicato in _on_pdf_page_rendered
                self._synctex_scroll_force = force_scroll
                self._pdf_show_page()
        else:
            if self._sync_highlight and self._pdf_cursor_highlight is not None:
                old_page = self._pdf_cursor_highlight[0]
                self._pdf_cursor_highlight = None
                if self._pdf_continuous:
                    self._pdf_update_cont_highlight(None, old_page)
                else:
                    self._pdf_show_page()

    def wheelEvent(self, event) -> None:
        """Gestisce lo scroll con la rotella: cambio pagina e zoom."""
        if self._mode != "pdf" or self._pdf_doc is None:
            super().wheelEvent(event)
            return

        # --- 1. ZOOM CON CTRL + ROTELLA ---
        if event.modifiers() == Qt.KeyboardModifier.ControlModifier:
            if event.angleDelta().y() > 0:
                self._pdf_zoom_in_action()
            else:
                self._pdf_zoom_out_action()
            event.accept()
            return

        # --- 2. CAMBIO PAGINA INTELLIGENTE ---
        # Recuperiamo la barra di scorrimento verticale
        v_bar = self._pdf_scroll.verticalScrollBar()
        delta = event.angleDelta().y()

        # Se giriamo la rotella verso l'alto e siamo già in cima alla pagina
        if delta > 0 and v_bar.value() == v_bar.minimum():
            if self._pdf_page_num > 0:
                self._pdf_prev_page()
                # Dopo il cambio pagina, ci posizioniamo in fondo alla pagina precedente
                QTimer.singleShot(10, lambda: v_bar.setValue(v_bar.maximum()))
                event.accept()
                return

        # Se giriamo la rotella verso il basso e siamo già in fondo alla pagina
        elif delta < 0 and v_bar.value() == v_bar.maximum():
            if self._pdf_page_num < len(self._pdf_doc) - 1:
                self._pdf_next_page()
                # Dopo il cambio pagina, ci posizioniamo in cima alla pagina nuova
                QTimer.singleShot(10, lambda: v_bar.setValue(v_bar.minimum()))
                event.accept()
                return

        # Altrimenti, lascia che lo scroll funzioni normalmente dentro la pagina
        super().wheelEvent(event)

    def hideEvent(self, event) -> None:
        """Release rendered page images while the preview is hidden."""
        if not getattr(self, "_closing", False):
            self._pdf_cancel_cont_renders(invalidate=True)
            if self._render_worker is not None:
                self._render_worker.cancel()
                self._park_worker(self._render_worker, self._old_render_workers)
                self._render_worker = None
            if hasattr(self, "_pdf_lbl_img"):
                self._pdf_lbl_img.clear()
            for lbl in getattr(self, "_pdf_cont_page_labels", ()):
                lbl.clear()
            getattr(self, "_pdf_cont_rendered", set()).clear()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        if self._closing:
            super().closeEvent(event)
            return
        self._closing = True
        self._pdf_idle_timer.stop()
        _PDF_DOCUMENT_POOL.clear()
        self._pdf_cancel_cont_renders(invalidate=True)
        # Attendi i vecchi worker ancora in esecuzione
        for w in list(self._md_old_workers):
            try:
                w.wait(300)
            except Exception:
                pass
        self._md_old_workers.clear()
        # Termina thread MD corrente se attivo
        if self._md_worker is not None:
            try:
                self._md_worker.result_ready.disconnect()
                self._md_worker.quit()
                self._md_worker.wait(500)
            except Exception:
                pass
            self._md_worker = None
        # get_pixmap() non e interrompibile: disconnetti il pannello e attendi
        # solo brevemente. I thread ancora attivi restano nel registro globale
        # _PDF_ACTIVE_WORKERS fino al loro finished.
        pdf_workers = set(self._old_render_workers)
        pdf_workers.update(self._pdf_cont_render_workers)
        if self._render_worker is not None:
            pdf_workers.add(self._render_worker)
        for w in pdf_workers:
            w.cancel()
            try:
                w.done.disconnect(self._on_pdf_page_rendered)
            except Exception:
                pass
            try:
                w.done.disconnect(self._on_pdf_cont_page_rendered)
            except Exception:
                pass
            try:
                w.finished.disconnect(self._on_pdf_render_worker_finished)
            except Exception:
                pass
            try:
                w.finished.disconnect(self._on_pdf_cont_worker_finished)
            except Exception:
                pass
            try:
                w.wait(300)
            except Exception:
                pass
        self._old_render_workers.clear()
        self._pdf_cont_render_workers.clear()
        for w in list(self._old_synctex_fwd_workers):
            w.cancel()
            try:
                w.wait(300)
            except Exception:
                pass
        self._old_synctex_fwd_workers.clear()
        for w in list(self._old_synctex_sel_workers):
            w.cancel()
            try:
                w.wait(300)
            except Exception:
                pass
        self._old_synctex_sel_workers.clear()
        for w in list(self._old_synctex_bwd_workers):
            w.cancel()
            try:
                w.wait(300)
            except Exception:
                pass
        self._old_synctex_bwd_workers.clear()
        self._render_worker       = None
        self._synctex_fwd_worker  = None
        self._synctex_sel_worker  = None
        self._synctex_bwd_worker  = None
        # Chiudi documento PDF
        if self._pdf_doc is not None:
            try:
                self._pdf_doc.close()
            except Exception:
                pass
        # Disconnetti dall'editor
        self.set_editor(None)
        super().closeEvent(event)

    def update_settings(self) -> None:
        s = Settings.instance()
        self._delay_ms    = s.get("preview/delay_ms",   500)
        self._sync_cursor = s.get("preview/sync_cursor", True)
        self._sync_highlight = s.get("preview/sync_highlight", False)
        if hasattr(self, "_pdf_btn_sync_highlight"):
            self._pdf_btn_sync_highlight.blockSignals(True)
            self._pdf_btn_sync_highlight.setChecked(self._sync_highlight)
            self._pdf_btn_sync_highlight.blockSignals(False)


# ─── Helpers ─────────────────────────────────────────────────────────────────

_LAST_GOOD_PDF: dict[str, str] = {}
_LAST_GOOD_PDF_MAX = 256


def _editor_text_prefix(editor) -> str:
    """Prefisso limitato del buffer dell'editor per la root detection LaTeX.

    `resolve_project_root` usa il contenuto solo per il marker ``%!TEX root``
    (prime righe) e per ``\\documentclass`` (in testa al file): copiare l'intero
    documento era superfluo e costoso sui file grandi. Se l'editor non espone
    ``text_prefix`` si ripiega su ``text()``.
    """
    getter = getattr(editor, "text_prefix", None)
    if getter is not None:
        try:
            return getter()
        except Exception:
            pass
    return editor.text()


def _tex_pdf_path(editor):
    """Ritorna il Path del PDF corrispondente al .tex dell'editor, o None."""
    from pathlib import Path as _Path
    path = getattr(editor, "file_path", None)
    if path is None:
        return None
    p = _Path(str(path))
    if p.suffix.lower() not in (".tex", ".latex", ".ltx"):
        return None
    key = str(p)
    # resolve_project_root usa il contenuto solo per il marker "%!TEX root"
    # (prime righe) e per "\documentclass" (in testa al file): una copia
    # dell'intero buffer era superflua e costosa sui documenti grandi. Leggiamo
    # un prefisso limitato una sola volta e lo riusiamo per entrambe le istanze.
    text = _editor_text_prefix(editor)
    try:
        from core.latex_project import LatexProjectContext
        context = LatexProjectContext(p, text)
        try:
            from core.build_manager import BuildManager
            manager = BuildManager.instance()
            profile_name = manager.get_profile_for_file(p)
            profile = (manager.get_project_profiles(p).get(profile_name, {})
                       if profile_name else {})
            if not profile:
                profile = manager.get_profiles().get(profile_name, {}) if profile_name else {}
            output_ref = (profile.get("output_directory")
                          or profile.get("output_dir"))
            # Il PDF definitivo è sempre nella cartella di output: la copia
            # dal RAM disk avviene prima di build_done. Preferire il tmpfs
            # faceva puntare la preview a un file che sparisce al logout.
            if output_ref:
                context = LatexProjectContext(p, text, output_ref)
        except Exception:
            pass
        pdf = context.pdf_path
    except Exception:
        pdf = p.with_suffix(".pdf")

    if pdf.exists():
        if len(_LAST_GOOD_PDF) >= _LAST_GOOD_PDF_MAX:
            _LAST_GOOD_PDF.clear()
        _LAST_GOOD_PDF[key] = str(pdf)
        return pdf

    # Strumenti esterni (backup, sync, antivirus) possono rinominare o
    # sostituire per un istante il PDF appena scritto da latexmk: non far
    # ripiegare subito la preview sulla struttura del documento, riusa
    # l'ultimo PDF noto valido per lo stesso file finché non sparisce
    # davvero (o non ne esiste uno più recente altrove).
    last_good = _LAST_GOOD_PDF.get(key)
    if last_good:
        last_path = _Path(last_good)
        if last_path.exists():
            return last_path
        del _LAST_GOOD_PDF[key]
    return None


def _detect_mode(editor) -> str:
    """Determina la modalità preview dall'estensione o dal lexer."""
    if editor is None:
        return "text"

    # 1. Prova dall'estensione del file
    path = getattr(editor, "file_path", None)
    if path:
        ext = str(path).rsplit(".", 1)[-1].lower() if "." in str(path) else ""
        # Per .tex: se esiste il PDF corrispondente, mostra quello direttamente
        if ext in ("tex", "latex", "ltx"):
            return "pdf" if _tex_pdf_path(editor) else "latex"
        ext_map = {
            "md": "markdown", "markdown": "markdown", "mdown": "markdown",
            "mkdn": "markdown", "mdwn": "markdown", "rmd": "markdown",
            "html": "html", "htm": "html",
            "rst": "rst", "rest": "rst", "pdf": "pdf"
        }
        if ext in ext_map:
            return ext_map[ext]

    # 2. Prova dal lexer (utile per i file Nuovi/Non salvati)
    try:
        lexer = editor.lexer()
        if lexer:
            lang = lexer.language().lower()
            if "markdown" in lang: return "markdown"
            if "html" in lang: return "html"
            if "tex" in lang or "latex" in lang: return "latex"
    except Exception:
        pass

    return "text"


def _wrap_html(body: str, math: bool = False, mermaid: bool = False) -> str:
    mathjax_tag = (
        "<script>MathJax={tex:{inlineMath:[['$','$'],['\\\\(','\\\\)']]},"
        "svg:{fontCache:'global'}};</script>"
        "<script src='https://cdn.jsdelivr.net/npm/mathjax@3/es5/tex-svg.js'"
        " async></script>"
    ) if math else ""
    mermaid_tag = (
        "<script src='https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js'></script>"
        "<script>mermaid.initialize({startOnLoad:true,theme:'neutral'});</script>"
    ) if mermaid else ""
    return (
        f"<!DOCTYPE html><html><head>"
        f"<meta charset='utf-8'>"
        f"<style>{_CSS_BASE}</style>"
        f"{mathjax_tag}"
        f"{mermaid_tag}"
        f"</head><body>{body}</body></html>"
    )


def _sect_prefix(cmd: str) -> str:
    return {
        "chapter":       "◆",
        "section":       "●",
        "subsection":    "○",
        "subsubsection": "·",
        "paragraph":     "▸",
    }.get(cmd, "•")


# Il vecchio pattern ``^[^%]*\\(chapter|section|...)`` veniva applicato con
# re.match a ogni riga: su una singola riga lunghissima senza comandi (o con
# comandi malformati) il motore regex tornava indietro per ogni posizione,
# con costo quadratico e blocco della GUI durante l'aggiornamento
# dell'anteprima. Cerchiamo prima il comando con una regex lineare e poi
# leggiamo il titolo con str.find, che è O(n) e non può andare in backtracking.
_LATEX_SECTION_RE = re.compile(
    r"(?<!\\)\\(chapter|section|subsection|subsubsection|paragraph)\b\*?\s*"
)


def _strip_latex_comment(line: str) -> str:
    """Rimuove un commento ``%`` rispettando i percentuali escapati (``\\%``)."""
    index = 0
    while True:
        index = line.find("%", index)
        if index < 0:
            return line
        backslashes = 0
        cursor = index - 1
        while cursor >= 0 and line[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2 == 0:
            return line[:index]
        index += 1


def _latex_section_on_line(line: str) -> tuple[str, str] | None:
    """Estrae il primo comando di sezione non commentato della riga."""
    code = _strip_latex_comment(line)
    match = _LATEX_SECTION_RE.search(code)
    if match is None:
        return None
    index = match.end()
    length = len(code)
    while index < length and code[index] in " \t":
        index += 1
    if index >= length or code[index] != "{":
        return None
    end = code.find("}", index + 1)
    if end < 0:
        return None
    return match.group(1), code[index + 1:end]


def _item_level(item: QTreeWidgetItem) -> int:
    """Ricava il livello gerarchico di un item dall'indentazione nell'albero."""
    level = 0
    p = item.parent()
    while p is not None:
        level += 1
        p = p.parent()
    return level
