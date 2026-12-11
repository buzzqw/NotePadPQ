"""
editor/lexers.py — Mapping estensioni → lexer QScintilla
NotePadPQ

Gestisce:
- Mapping estensione file → lexer QScintilla
- Configurazione token per ogni lexer (via apply_theme_tokens)
- Funzioni per impostare il lexer su un EditorWidget
- Rilevamento linguaggio da contenuto (shebang, DOCTYPE, ecc.)
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.Qsci import (
    QsciLexer,
    QsciLexerBash,
    QsciLexerBatch,
    QsciLexerCMake,
    QsciLexerCPP,
    QsciLexerCSharp,
    QsciLexerCSS,
    QsciLexerDiff,
    QsciLexerFortran,
    QsciLexerHTML,
    QsciLexerJava,
    QsciLexerJavaScript,
    QsciLexerJSON,
    QsciLexerLua,
    QsciLexerMakefile,
    QsciLexerMarkdown,
    QsciLexerPascal,
    QsciLexerPerl,
    QsciLexerPostScript,
    QsciLexerProperties,
    QsciLexerPython,
    QsciLexerRuby,
    QsciLexerSpice,
    QsciLexerSQL,
    QsciLexerTeX,
    QsciLexerVerilog,
    QsciLexerVHDL,
    QsciLexerXML,
    QsciLexerYAML,
)

from editor.lexer_latex_custom import LaTeXLexer

if TYPE_CHECKING:
    from editor.editor_widget import EditorWidget

# ─── Mapping estensione → (classe lexer, nome linguaggio) ────────────────────

_EXT_MAP: dict[str, tuple[type, str]] = {
    # Python
    ".py":    (QsciLexerPython,     "Python"),
    ".pyw":   (QsciLexerPython,     "Python"),
    ".pyi":   (QsciLexerPython,     "Python"),
    # C / C++
    ".c":     (QsciLexerCPP,        "C/C++"),
    ".h":     (QsciLexerCPP,        "C/C++"),
    ".cpp":   (QsciLexerCPP,        "C/C++"),
    ".cxx":   (QsciLexerCPP,        "C/C++"),
    ".cc":    (QsciLexerCPP,        "C/C++"),
    ".hpp":   (QsciLexerCPP,        "C/C++"),
    ".hxx":   (QsciLexerCPP,        "C/C++"),
    # C#
    ".cs":    (QsciLexerCSharp,     "C#"),
    # Java
    ".java":  (QsciLexerJava,       "Java"),
    # JavaScript / TypeScript
    ".js":    (QsciLexerJavaScript, "JavaScript"),
    ".mjs":   (QsciLexerJavaScript, "JavaScript"),
    ".cjs":   (QsciLexerJavaScript, "JavaScript"),
    ".ts":    (QsciLexerJavaScript, "TypeScript"),
    ".tsx":   (QsciLexerJavaScript, "TypeScript"),
    ".jsx":   (QsciLexerJavaScript, "JavaScript"),
    # Web
    ".html":  (QsciLexerHTML,       "HTML"),
    ".htm":   (QsciLexerHTML,       "HTML"),
    ".xhtml": (QsciLexerHTML,       "HTML"),
    ".css":   (QsciLexerCSS,        "CSS"),
    ".xml":   (QsciLexerXML,        "XML"),
    ".svg":   (QsciLexerXML,        "XML"),
    ".xsl":   (QsciLexerXML,        "XML"),
    ".xslt":  (QsciLexerXML,        "XML"),
    # Data
    ".json":  (QsciLexerJSON,       "JSON"),
    ".yaml":  (QsciLexerYAML,       "YAML"),
    ".yml":   (QsciLexerYAML,       "YAML"),
    ".ini":   (QsciLexerProperties, "INI"),
    ".cfg":   (QsciLexerProperties, "INI"),
    ".conf":  (QsciLexerProperties, "Config"),
    # Database
    ".sql":   (QsciLexerSQL,        "SQL"),
    # Shell
    ".sh":    (QsciLexerBash,       "Bash"),
    ".bash":  (QsciLexerBash,       "Bash"),
    ".zsh":   (QsciLexerBash,       "Bash"),
    ".fish":  (QsciLexerBash,       "Bash"),
    ".ksh":   (QsciLexerBash,       "Bash"),
    ".bat":   (QsciLexerBatch,      "Batch"),
    ".cmd":   (QsciLexerBatch,      "Batch"),
    # Build
    ".mk":    (QsciLexerMakefile,   "Makefile"),
    ".cmake": (QsciLexerCMake,      "CMake"),
    # LaTeX — lexer custom con highlighting stile TeXstudio
    ".tex":   (LaTeXLexer,          "LaTeX"),
    ".latex": (LaTeXLexer,          "LaTeX"),
    ".ltx":   (LaTeXLexer,          "LaTeX"),
    ".sty":   (LaTeXLexer,          "LaTeX"),
    ".cls":   (LaTeXLexer,          "LaTeX"),
    ".dtx":   (LaTeXLexer,          "LaTeX"),
    # BibTeX — mantiene QsciLexerTeX (sintassi diversa)
    ".bib":   (QsciLexerTeX,        "BibTeX"),
    # Markdown
    ".md":    (QsciLexerMarkdown,   "Markdown"),
    ".markdown": (QsciLexerMarkdown,"Markdown"),
    ".mdown": (QsciLexerMarkdown,  "Markdown"),
    ".mkdn":  (QsciLexerMarkdown,   "Markdown"),
    ".mdwn":  (QsciLexerMarkdown,   "Markdown"),
    ".rmd":   (QsciLexerMarkdown,   "Markdown"),
    ".rst":   (None,                "reStructuredText"),
    ".rest":  (None,                "reStructuredText"),
    # Script
    ".lua":   (QsciLexerLua,        "Lua"),
    ".rb":    (QsciLexerRuby,       "Ruby"),
    ".pl":    (QsciLexerPerl,       "Perl"),
    ".pm":    (QsciLexerPerl,       "Perl"),
    # Diff
    ".diff":  (QsciLexerDiff,       "Diff"),
    ".patch": (QsciLexerDiff,       "Diff"),
    # Pascal / Delphi
    ".pas":   (QsciLexerPascal,     "Pascal"),
    ".dpr":   (QsciLexerPascal,     "Pascal"),
    # Fortran
    ".f90":   (QsciLexerFortran,    "Fortran"),
    ".f95":   (QsciLexerFortran,    "Fortran"),
    ".f":     (QsciLexerFortran,    "Fortran"),
    # Hardware
    ".v":     (QsciLexerVerilog,    "Verilog"),
    ".sv":    (QsciLexerVerilog,    "SystemVerilog"),
    ".vhd":   (QsciLexerVHDL,      "VHDL"),
    ".vhdl":  (QsciLexerVHDL,      "VHDL"),
    # Altro
    ".ps":    (QsciLexerPostScript, "PostScript"),
    ".cir":   (QsciLexerSpice,     "SPICE"),
    ".sp":    (QsciLexerSpice,     "SPICE"),
}

# Mapping nome linguaggio → estensione canonica (per set_lexer_by_name)
_NAME_TO_EXT: dict[str, str] = {
    "python":        ".py",
    "c/c++":         ".cpp",
    "c#":            ".cs",
    "java":          ".java",
    "javascript":    ".js",
    "typescript":    ".ts",
    "html":          ".html",
    "css":           ".css",
    "xml":           ".xml",
    "json":          ".json",
    "yaml":          ".yaml",
    "sql":           ".sql",
    "bash/shell":    ".sh",
    "bash":          ".sh",
    "batch":         ".bat",
    "makefile":      ".mk",
    "cmake":         ".cmake",
    "latex":         ".tex",
    "markdown":      ".md",
    "restructuredtext": ".rst",
    "lua":           ".lua",
    "ruby":          ".rb",
    "perl":          ".pl",
    "diff":          ".diff",
    "ini/config":    ".ini",
    "testo normale": "",
    # Pygments-backed
    "go":            ".go",
    "rust":          ".rs",
    "php":           ".php",
    "swift":         ".swift",
    "kotlin":        ".kt",
    "scala":         ".scala",
    "dart":          ".dart",
    "r":             ".r",
    "toml":          ".toml",
    "haskell":       ".hs",
    "elixir":        ".ex",
    "julia":         ".jl",
}

# Estensioni gestite tramite Pygments (nessun lexer nativo QScintilla)
_PYGMENTS_EXT_MAP: dict[str, tuple[str, str]] = {
    # ext: (alias Pygments, nome display)
    # Linguaggi non supportati nativamente da QScintilla
    ".go":    ("go",      "Go"),
    ".rs":    ("rust",    "Rust"),
    ".php":   ("php",     "PHP"),
    ".phtml": ("php",     "PHP"),
    ".swift": ("swift",   "Swift"),
    ".kt":    ("kotlin",  "Kotlin"),
    ".kts":   ("kotlin",  "Kotlin"),
    ".r":     ("r",       "R"),
    ".scala": ("scala",   "Scala"),
    ".dart":  ("dart",    "Dart"),
    ".hs":    ("haskell", "Haskell"),
    ".lhs":   ("haskell", "Haskell"),
    ".ex":    ("elixir",  "Elixir"),
    ".exs":   ("elixir",  "Elixir"),
    ".jl":    ("julia",   "Julia"),
    ".toml":  ("toml",    "TOML"),
}

# ─── Funzioni pubbliche ───────────────────────────────────────────────────────

def set_lexer_by_extension(editor: EditorWidget, ext: str) -> bool:
    """
    Imposta il lexer sull'editor in base all'estensione file.
    Restituisce True se il lexer è stato impostato.
    """
    ext = ext.lower()
    entry = _EXT_MAP.get(ext)
    if entry is not None:
        lexer_class, lang_name = entry
        return _apply_lexer(editor, lexer_class, lang_name)
    # Fallback Pygments per estensioni non supportate nativamente
    pg = _PYGMENTS_EXT_MAP.get(ext)
    if pg:
        alias, display = pg
        return _set_pygments_lexer(editor, alias, display)
    return False


def set_lexer_by_path(editor: EditorWidget, path: Path) -> bool:
    """
    Imposta il lexer in base al percorso file.
    Prova estensione, poi filename speciali, poi shebang/content.
    """
    # Estensione
    ext = path.suffix.lower()
    if ext and set_lexer_by_extension(editor, ext):
        return True

    # Filename speciali senza estensione
    name = path.name.lower()
    special = {
        "makefile":    (".mk",  QsciLexerMakefile, "Makefile"),
        "dockerfile":  (".sh",  QsciLexerBash,     "Dockerfile"),
        "cmakelists.txt": (".cmake", QsciLexerCMake, "CMake"),
        ".gitignore":  (".sh",  QsciLexerBash,     "gitignore"),
        ".env":        (".ini", QsciLexerProperties, "Env"),
        "requirements.txt": (".ini", QsciLexerProperties, "Requirements"),
    }
    if name in special:
        _, cls, lang = special[name]
        return _apply_lexer(editor, cls, lang)

    # Shebang / content detection
    try:
        getter = getattr(editor, "text_prefix", None)
        content = getter(200) if getter else editor.text()[:200]
        detected = _detect_from_content(content)
        if detected:
            return set_lexer_by_extension(editor, detected)
    except Exception:
        pass

    return False


def set_lexer_auto(editor: EditorWidget) -> bool:
    """Rileva e imposta automaticamente il lexer (dal path o dal contenuto)."""
    path = getattr(editor, "file_path", None)
    if path:
        if set_lexer_by_path(editor, path):
            return True
    # Nessun path: prova dal contenuto
    try:
        getter = getattr(editor, "text_prefix", None)
        content = getter(500) if getter else editor.text()[:500]
        detected = _detect_from_content(content)
        if detected:
            return set_lexer_by_extension(editor, detected)
    except Exception:
        pass
    # Nessun linguaggio rilevato → testo normale
    _clear_lexer(editor)
    return True


def set_lexer_by_name(editor: EditorWidget, lang_name: str) -> bool:
    """Imposta il lexer per nome linguaggio (dal menu Documento)."""
    key = lang_name.lower()
    if key == "automatico":
        return set_lexer_auto(editor)
    ext = _NAME_TO_EXT.get(key)
    if ext is None:
        return False
    if not ext:
        # Testo normale: rimuove il lexer
        _clear_lexer(editor)
        return True
    return set_lexer_by_extension(editor, ext)


def get_language_name(editor: EditorWidget) -> str:
    """Restituisce il nome del linguaggio dell'editor corrente."""
    # Usa il nome salvato da _apply_lexer (es. "LaTeX"), più preciso di lexer.language()
    # che può restituire nomi interni diversi (es. QsciLexerTeX → "TeX").
    stored = getattr(editor, "_current_language", None)
    if stored:
        return stored
    lexer = editor.lexer()
    if lexer is None:
        return "Text"
    return lexer.language() or "Text"


def get_comment_chars(language: str) -> tuple[str, str]:
    """
    Restituisce (commento_riga, commento_blocco_apri, commento_blocco_chiudi)
    per il linguaggio dato. Usato da text_tools per commenta/decommenta.
    """
    lc = language.lower()
    line_comments = {
        "python":     "#",
        "bash":       "#",
        "ruby":       "#",
        "perl":       "#",
        "lua":        "--",
        "sql":        "--",
        "haskell":    "--",
        "c/c++":      "//",
        "c#":         "//",
        "java":       "//",
        "javascript": "//",
        "typescript": "//",
        "go":         "//",
        "rust":       "//",
        "swift":      "//",
        "kotlin":     "//",
        "latex":      "%",
        "matlab":     "%",
        "batch":      "REM ",
        "vbscript":   "'",
        "ini":        ";",
        "properties": "#",
        "php":        "//",
        "scala":      "//",
        "dart":       "//",
        "r":          "#",
        "toml":       "#",
        "elixir":     "#",
        "julia":      "#",
    }
    block_comments = {
        "c/c++":      ("/*", "*/"),
        "c#":         ("/*", "*/"),
        "java":       ("/*", "*/"),
        "javascript": ("/*", "*/"),
        "typescript": ("/*", "*/"),
        "css":        ("/*", "*/"),
        "html":       ("<!--", "-->"),
        "xml":        ("<!--", "-->"),
        "lua":        ("--[[", "]]"),
        "python":     ('"""', '"""'),
        "go":         ("/*", "*/"),
        "rust":       ("/*", "*/"),
        "php":        ("/*", "*/"),
        "swift":      ("/*", "*/"),
        "kotlin":     ("/*", "*/"),
        "scala":      ("/*", "*/"),
        "dart":       ("/*", "*/"),
        "haskell":    ("{-", "-}"),
        "julia":      ("#=", "=#"),
    }
    return (
        line_comments.get(lc, "#"),
        block_comments.get(lc, ("#", ""))
    )

# ─── Helpers interni ──────────────────────────────────────────────────────────

def _retire_lexer(editor: EditorWidget) -> None:
    """Distrugge il lexer corrente invece di lasciarlo figlio dell'editor.

    ``setLexer`` non elimina il lexer precedente: restava vivo come figlio
    dell'editor, connesso a textChanged/SCN_MODIFIED (LaTeXLexer), con la
    sua copia integrale del documento in cache. A ogni cambio lingua si
    accumulavano lexer morti che lavoravano su ogni tasto."""
    try:
        old = editor.lexer()
    except Exception:
        return
    if old is None:
        return
    for signal_name, slot_name in (("textChanged", "_on_text_changed"),
                                   ("SCN_MODIFIED", "_on_scn_modified")):
        slot = getattr(old, slot_name, None)
        if slot is not None:
            try:
                getattr(editor, signal_name).disconnect(slot)
            except (RuntimeError, TypeError):
                pass
    try:
        old.setParent(None)
    except Exception:
        pass
    old.deleteLater()


def _deactivate_language_support(editor: EditorWidget) -> None:
    """Rimuove supporti, checker e handler del linguaggio precedente."""
    from editor.latex_support import LaTeXSupport
    from editor.markdown_support import MarkdownSupport

    LaTeXSupport.deactivate(editor)
    MarkdownSupport.deactivate(editor)

    checker = getattr(editor, "_latex_checker", None)
    if checker is not None:
        checker.stop()
        editor._latex_checker = None
    if hasattr(editor, "_env_rename_watch"):
        editor._env_rename_watch = None

    ac = getattr(editor, "_autocomplete", None)
    if ac is not None:
        try:
            editor.textChanged.disconnect(ac.on_document_changed)
        except (RuntimeError, TypeError):
            pass


def _clear_lexer(editor: EditorWidget, language: str = "Text") -> None:
    """Imposta testo normale e chiude ogni stato del linguaggio precedente."""
    _deactivate_language_support(editor)
    _retire_lexer(editor)
    editor.setLexer(None)
    editor._current_language = language
    editor.SendScintilla(editor.SCI_SETIDLESTYLING, 0)
    ac = getattr(editor, "_autocomplete", None)
    if ac is not None:
        ac.set_language(language.lower())
    try:
        editor.language_changed.emit(language)
    except (RuntimeError, TypeError):
        pass


def refresh_language_support(editor: EditorWidget, force_check: bool = False,
                             refresh_autocomplete: bool = True) -> None:
    """Ricollega supporti e aggiorna API/checker dopo una modifica di contenuto."""
    language = getattr(editor, "_current_language", "")
    language_key = language.lower()

    if language == "Markdown":
        from editor.markdown_support import MarkdownSupport
        if not getattr(editor, "_markdown_support_active", False):
            MarkdownSupport.activate(editor)
        else:
            MarkdownSupport._apply_yaml_fm(editor)

    if language_key in ("latex", "bibtex"):
        from editor.latex_checker import LaTeXChecker
        from editor.latex_support import LaTeXSupport

        if not getattr(editor, "_latex_support_active", False):
            LaTeXSupport.activate(editor)

        ac = getattr(editor, "_autocomplete", None)
        if ac is not None and refresh_autocomplete:
            if getattr(ac, "_language", "") != language_key:
                ac.set_language(language_key)
            else:
                ac.refresh()

        checker = getattr(editor, "_latex_checker", None)
        if checker is None:
            checker = LaTeXChecker(editor, parent=editor)
            checker.start()
            editor._latex_checker = checker
        elif not getattr(checker, "_started", False):
            checker.start()
        if force_check:
            checker.force_check()

def _apply_lexer(editor: EditorWidget,
                 lexer_class: type | None,
                 lang_name: str) -> bool:
    """Instanzia e applica il lexer all'editor."""
    _deactivate_language_support(editor)
    if lexer_class is None:
        _clear_lexer(editor, lang_name)
        return True

    font = editor.font()
    lexer = lexer_class(editor)
    lexer.setDefaultFont(font)
    lexer.setFont(font)

    # Configurazione specifica per linguaggio
    _configure_lexer(lexer, lang_name)

    _retire_lexer(editor)
    editor.setLexer(lexer)
    # Memorizza il nome linguaggio sull'editor per _update_file_type_menu
    editor._current_language = lang_name

    # Per i lexer Python custom (es. LaTeX), ogni modifica del testo fa chiamare
    # styleText(start, document_length): con documenti grandi questo blocca la UI
    # per centinaia di ms per ogni tasto. SC_IDLESTYLING_TOVISIBLE (1) limita la
    # chiamata sincrona all'area visibile e differisce il resto all'idle time.
    if isinstance(lexer, LaTeXLexer):
        editor.SendScintilla(editor.SCI_SETIDLESTYLING, 1)
    else:
        editor.SendScintilla(editor.SCI_SETIDLESTYLING, 0)

    # Forza il refresh dell'highlighting di Scintilla
    editor.SendScintilla(editor.SCI_COLOURISE, 0, -1)

    # Applica il tema corrente al nuovo lexer.
    # Il QTimer garantisce che Scintilla abbia terminato di inizializzare
    # il lexer prima che vengano impostati i colori dei token.
    try:
        from PyQt6 import sip
        from PyQt6.QtCore import QTimer

        from config.themes import ThemeManager
        tm = ThemeManager.instance()
        # Applica subito i colori UI (sfondo, margini, caret...)
        tm.apply_to_editor(editor)
        # Riapplica dopo 50ms per essere sicuri che i token siano pronti
        def apply_theme_later():
            if not sip.isdeleted(editor):
                tm.apply_to_editor(editor)

        QTimer.singleShot(50, apply_theme_later)
    except Exception:
        pass

    # Imposta il linguaggio nell'autocompletamento
    try:
        ac = getattr(editor, "_autocomplete", None)
        if ac:
            ac.set_language(lang_name.lower())
    except Exception:
        pass

    # Attiva il supporto Markdown avanzato (auto-chiusura marcatori, continuazione liste)
    if lang_name == "Markdown":
        try:
            from editor.markdown_support import MarkdownSupport
            MarkdownSupport.activate(editor)
        except Exception:
            pass

    # Attiva il supporto LaTeX avanzato (auto-end, completamento contestuale)
    if lang_name in ("LaTeX", "BibTeX"):
        try:
            from editor.latex_support import LaTeXSupport
            LaTeXSupport.activate(editor)
        except Exception:
            pass
        # Avvia il checker sintattico in tempo reale
        try:
            from editor.latex_checker import LaTeXChecker
            checker = LaTeXChecker(editor, parent=editor)
            checker.start()
            editor._latex_checker = checker
        except Exception:
            pass

    # Aggiorna la cache dei completamenti a ogni modifica. Per LaTeX/BibTeX
    # ricostruisce l'indice API; per gli altri linguaggi avvia solo il worker
    # leggero delle parole del documento.
    try:
        ac = getattr(editor, "_autocomplete", None)
        if ac:
            try:
                editor.textChanged.disconnect(ac.on_document_changed)
            except Exception:
                pass
            editor.textChanged.connect(ac.on_document_changed)
    except Exception:
        pass

    try:
        editor.language_changed.emit(lang_name)
    except Exception:
        pass

    return True


def _set_pygments_lexer(editor: EditorWidget, alias: str, display_name: str) -> bool:
    """Istanzia un PygmentsLexer e lo applica all'editor."""
    _deactivate_language_support(editor)
    try:
        from editor.pygments_lexer import PygmentsLexer
        lexer = PygmentsLexer(alias, display_name, editor)
        if lexer._pygments_lexer is None:
            return False
    except Exception:
        return False

    _retire_lexer(editor)
    editor.setLexer(lexer)
    editor._current_language = display_name
    editor.SendScintilla(editor.SCI_COLOURISE, 0, -1)

    try:
        from PyQt6 import sip
        from PyQt6.QtCore import QTimer

        from config.themes import ThemeManager
        tm = ThemeManager.instance()
        tm.apply_to_editor(editor)

        def apply_theme_later():
            if not sip.isdeleted(editor):
                tm.apply_to_editor(editor)

        QTimer.singleShot(50, apply_theme_later)
    except Exception:
        pass

    try:
        ac = getattr(editor, "_autocomplete", None)
        if ac:
            ac.set_language(display_name.lower())
    except Exception:
        pass

    # Come in _apply_lexer: senza questo, dopo una lingua Pygments la cache
    # parole del documento non si aggiornava più a ogni modifica.
    try:
        ac = getattr(editor, "_autocomplete", None)
        if ac:
            try:
                editor.textChanged.disconnect(ac.on_document_changed)
            except Exception:
                pass
            editor.textChanged.connect(ac.on_document_changed)
    except Exception:
        pass

    if display_name == "Markdown":
        try:
            from editor.markdown_support import MarkdownSupport
            MarkdownSupport.activate(editor)
        except Exception:
            pass

    try:
        editor.language_changed.emit(display_name)
    except Exception:
        pass

    return True


def _configure_lexer(lexer: QsciLexer, lang_name: str) -> None:
    """Configurazione specifica per tipo di lexer."""
    if isinstance(lexer, QsciLexerPython):
        lexer.setIndentationWarning(
            QsciLexerPython.IndentationWarning.Inconsistent
        )
        lexer.setFoldCompact(False)
        lexer.setFoldQuotes(True)
        lexer.setFoldComments(True)
        lexer.setStringsOverNewlineAllowed(False)

    elif isinstance(lexer, QsciLexerCPP):
        lexer.setFoldComments(True)
        lexer.setFoldCompact(False)
        lexer.setFoldAtElse(True)
        lexer.setDollarsAllowed(False)

    elif isinstance(lexer, (QsciLexerHTML, QsciLexerXML)):
        lexer.setFoldCompact(False)
        lexer.setFoldPreprocessor(True)

    elif isinstance(lexer, QsciLexerCSS):
        lexer.setFoldComments(True)
        lexer.setFoldCompact(False)

    elif isinstance(lexer, QsciLexerSQL):
        lexer.setFoldComments(True)
        lexer.setFoldCompact(False)

    elif isinstance(lexer, QsciLexerBash):
        lexer.setFoldComments(True)
        lexer.setFoldCompact(False)

    elif isinstance(lexer, QsciLexerTeX):
        lexer.setFoldComments(True)

    elif isinstance(lexer, QsciLexerJSON):
        lexer.setFoldCompact(False)

    elif isinstance(lexer, QsciLexerYAML):
        pass  # nessuna config extra necessaria


def _detect_from_content(content: str) -> str:
    """Rilevamento linguaggio da shebang o content type."""
    if not content:
        return ""
    first_line = content.split("\n")[0].strip()

    if first_line.startswith("#!"):
        # join all tokens so "#!/usr/bin/env python3" is fully matched
        shebang = " ".join(first_line[2:].split()) if len(first_line) > 2 else ""
        if "python" in shebang:
            return ".py"
        if "bash" in shebang or "sh" in shebang:
            return ".sh"
        if "ruby" in shebang:
            return ".rb"
        if "perl" in shebang:
            return ".pl"
        if "lua" in shebang:
            return ".lua"
        if "node" in shebang:
            return ".js"

    if content.strip().startswith("<!DOCTYPE html") or \
       content.strip().startswith("<html"):
        return ".html"
    if content.strip().startswith("<?xml"):
        return ".xml"
    if content.strip().startswith("{") or content.strip().startswith("["):
        try:
            import json
            json.loads(content)
            return ".json"
        except Exception:
            pass
    if "\\documentclass" in content or "\\begin{document}" in content:
        return ".tex"
    if content.strip().startswith("---"):
        return ".yaml"
    if "SELECT " in content.upper() and "FROM " in content.upper():
        return ".sql"

    return ""
