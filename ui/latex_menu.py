"""
ui/latex_menu.py — Menu LaTeX dinamico
NotePadPQ

Appare nella barra dei menu solo quando il tab attivo è un file .tex.

NOTA ARCHITETTURALE: _rebuild_menus() in main_window.py chiama mb.clear(),
che rimuove tutti i menu aggiuntivi. LatexMenuManager._attach() viene
chiamato alla fine di _rebuild_menus() per re-inserire il menu ogni volta.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from PyQt6.QtGui import QAction, QKeySequence
from PyQt6.QtWidgets import QFileDialog, QMenu, QMessageBox

from i18n.i18n import tr

if TYPE_CHECKING:
    from editor.editor_widget import EditorWidget
    from ui.main_window import MainWindow


class LatexMenuManager:
    """Installa e gestisce il menu LaTeX nella barra dei menu principale."""

    @staticmethod
    def install(main_window: MainWindow) -> None:
        mgr = LatexMenuManager(main_window)
        main_window._latex_menu_mgr = mgr
        main_window._tab_manager.current_editor_changed.connect(mgr._on_editor_changed)
        # Non chiamiamo _attach() qui: lo farà _rebuild_menus() in _setup_i18n()

    def __init__(self, mw: MainWindow) -> None:
        self._mw = mw
        self._menu = QMenu(tr("latex_menu.title", default="La&TeX"), mw)
        self._build_menu()

    # ── Attach / detach dalla menubar ─────────────────────────────────────────

    def _attach(self) -> None:
        """(Re-)aggiunge il menu alla menubar prima di Aiuto dopo un mb.clear()."""
        mb = self._mw.menuBar()
        help_menu = getattr(self._mw, "_menus", {}).get("help")
        if help_menu:
            mb.insertMenu(help_menu.menuAction(), self._menu)
        else:
            mb.addMenu(self._menu)
        self._on_editor_changed(self._mw._tab_manager.current_editor())

    # ── Visibilità ────────────────────────────────────────────────────────────

    def _on_editor_changed(self, editor: EditorWidget | None) -> None:
        self._menu.menuAction().setVisible(self._is_latex(editor))

    @staticmethod
    def _is_latex(editor: EditorWidget | None) -> bool:
        if editor is None:
            return False
        if editor.file_path and editor.file_path.suffix.lower() in {".tex", ".ltx", ".latex"}:
            return True
        return getattr(editor, "_current_language", "").lower() == "latex"

    # ── Editor corrente ───────────────────────────────────────────────────────

    def _ed(self) -> EditorWidget | None:
        return self._mw._tab_manager.current_editor()

    # ── Helpers inserimento ───────────────────────────────────────────────────

    def _insert(self, text: str) -> None:
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        if ed.hasSelectedText():
            ed.replaceSelectedText(text)
        else:
            ed.insert(text)
        ed.endUndoAction()
        ed.setFocus()

    def _insert_cmd(self, cmd: str) -> None:
        r"""\cmd{selezione} oppure \cmd{} con cursore dentro le graffe."""
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        if ed.hasSelectedText():
            sel = ed.selectedText()
            ed.replaceSelectedText(f"{cmd}{{{sel}}}")
        else:
            line, col = ed.getCursorPosition()
            ed.insert(f"{cmd}{{}}")
            ed.setCursorPosition(line, col + len(cmd) + 1)
        ed.endUndoAction()
        ed.setFocus()

    def _insert_env(self, env: str, options: str = "") -> None:
        r"""\begin{env}...\end{env}."""
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        if ed.hasSelectedText():
            sel = ed.selectedText()
            ed.replaceSelectedText(f"\\begin{{{env}}}{options}\n{sel}\n\\end{{{env}}}")
        else:
            line, _ = ed.getCursorPosition()
            ed.insert(f"\\begin{{{env}}}{options}\n    \n\\end{{{env}}}")
            ed.setCursorPosition(line + 1, 4)
        ed.endUndoAction()
        ed.setFocus()

    # ── Helper azione ─────────────────────────────────────────────────────────

    def _act(self, parent: QMenu, label: str, callback,
             shortcut: str = "") -> QAction:
        a = QAction(label, parent)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        a.triggered.connect(lambda: callback())
        parent.addAction(a)
        return a

    def _sub(self, label: str) -> QMenu:
        """Crea un QMenu figlio (senza aggiungerlo al genitore — lo fa _build_menu)."""
        return QMenu(label, self._menu)

    # ── Costruzione menu principale ───────────────────────────────────────────

    def _build_menu(self) -> None:
        m = self._menu
        m.clear()

        # Preambolo
        self._act(m, "\\documentclass", self._insert_documentclass)
        self._act(m, "\\usepackage{}", lambda: self._insert_cmd("\\usepackage"))
        self._act(m, tr("latex_menu.ams_packages", default="Pacchetti AMS"),
                  lambda: self._insert(
                      "\\usepackage{amsmath}\n\\usepackage{amsthm}\n\\usepackage{amssymb}\n"
                  ))
        self._act(m, "\\begin{document}", self._insert_begin_document)
        m.addSeparator()

        # Metadati documento
        self._act(m, "\\title{}", lambda: self._insert_cmd("\\title"))
        self._act(m, "\\author{}", lambda: self._insert_cmd("\\author"))
        self._act(m, "\\date{}", lambda: self._insert_cmd("\\date"))
        self._act(m, "\\maketitle", lambda: self._insert("\\maketitle\n"))
        self._act(m, "\\tableofcontents", lambda: self._insert("\\tableofcontents\n"))
        m.addSeparator()

        # Azioni rapide di inserimento
        self._act(m, tr("latex_menu.insert_image", default="Inserisci immagine…"),
                  self._open_image_dialog)
        self._act(m, tr("latex_menu.quick_table", default="Tabella rapida…"),
                  self._insert_table_env)
        m.addMenu(self._build_wrap_selection())
        self._act(
            m,
            tr("latex_menu.toggle_math",
               default="Alterna delimitatori matematica"),
            lambda: self._mw.toggle_math_delimiters(),
        )
        m.addSeparator()

        # Submenus — ogni _build_X() restituisce un QMenu già pronto
        m.addMenu(self._build_sezionamento())
        m.addMenu(self._build_ambienti())
        m.addMenu(self._build_ambienti_lista())
        m.addMenu(self._build_scatole())
        m.addMenu(self._build_stili_carattere())
        m.addMenu(self._build_dimensione_font())
        m.addMenu(self._build_ambienti_tabella())
        m.addMenu(self._build_spazio_orizzontale())
        m.addMenu(self._build_spaziatura_verticale())
        m.addMenu(self._build_accenti())
        m.addMenu(self._build_inserisci_file())
        m.addSeparator()
        m.addMenu(self._build_commenti_revisione())
        m.addMenu(self._build_riferimenti())
        m.addMenu(self._build_bibliografia())
        m.addSeparator()

        self._act(m,
            tr("latex_menu.ref_next",
               default="Inserisci riferimento all'etichetta successiva"),
            self._insert_ref_next, "Ctrl+Alt+R")
        self._act(m,
            tr("latex_menu.ref_prev",
               default="Inserisci riferimento all'etichetta precedente"),
            self._insert_ref_prev)
        m.addSeparator()

        m.addMenu(self._build_modifica_tabelle())
        m.addMenu(self._build_commenti_magici())
        m.addMenu(self._build_project_tools())

    def _build_project_tools(self) -> QMenu:
        """Strumenti aggiuntivi composti sulle infrastrutture già esistenti."""
        s = self._sub(tr("latex_menu.project_tools", default="Strumenti progetto"))
        self._act(
            s,
            tr("latex_menu.wizard", default="Assistente tabelle/equazioni/ambienti…"),
            self._open_latex_wizard,
        )
        self._act(
            s,
            tr("latex_menu.symbol_palette", default="Palette simboli LaTeX…"),
            self._open_symbol_palette,
        )
        self._act(
            s,
            tr("latex_menu.project_dashboard", default="Dashboard progetto…"),
            lambda: self._mw._show_latex_project_dashboard(),
        )
        self._act(
            s,
            tr("latex_menu.recipe_manager", default="Ricette di compilazione…"),
            lambda: self._mw._show_latex_recipe_manager(),
        )
        self._act(
            s,
            tr("latex_menu.toolchain", default="Verifica toolchain…"),
            lambda: self._mw._show_latex_toolchain(),
        )
        self._act(
            s,
            tr("latex_menu.references_panel", default="Riferimenti globali"),
            lambda: self._mw._toggle_latex_references_panel(True),
        )
        self._act(
            s,
            tr("latex_menu.external_tools",
               default="ChkTeX / lacheck / latexindent / tex-fmt…"),
            lambda: self._mw._show_latex_external_tools(),
        )
        chktex_auto = QAction(
            tr("latex_menu.chktex_background",
               default="ChkTeX automatico al salvataggio"),
            s,
        )
        chktex_auto.setCheckable(True)
        from config.settings import Settings
        chktex_auto.setChecked(bool(
            Settings.instance().get("latex/chktex_background", False)))
        chktex_auto.toggled.connect(
            lambda checked: Settings.instance().set(
                "latex/chktex_background", checked))
        s.addAction(chktex_auto)
        s.addSeparator()
        aux = s.addMenu(tr("latex_menu.auxiliary_tools", default="Indici e glossari"))
        self._act(aux, r"\makeindex", lambda: self._insert(r"\makeindex" + "\n"))
        self._act(aux, r"\makeglossaries", lambda: self._insert(r"\makeglossaries" + "\n"))
        self._act(aux, r"\makenomenclature", lambda: self._insert(r"\makenomenclature" + "\n"))
        aux.addSeparator()
        for label, kind in [
            ("Esegui makeindex", "makeindex"),
            ("Esegui makeglossaries", "makeglossaries"),
            ("Esegui nomencl", "nomencl"),
        ]:
            self._act(aux, label, lambda k=kind: self._mw._run_latex_auxiliary_tool(k))

        # Voce informativa non interattiva: rende immediatamente visibile quale
        # backend sta usando il lexer LaTeX del processo corrente.
        s.addSeparator()
        if self._native_latex_accelerator_available():
            backend_label = tr(
                "latex_menu.native_backend_cpp",
                default="✓ Acceleratore C++ LaTeX attivo",
            )
            backend_tip = tr(
                "latex_menu.native_backend_cpp_tip",
                default="Syntax highlighting LaTeX: scanner nativo C++",
            )
        else:
            backend_label = tr(
                "latex_menu.native_backend_python",
                default="○ Fallback Python LaTeX attivo",
            )
            backend_tip = tr(
                "latex_menu.native_backend_python_tip",
                default="Syntax highlighting LaTeX: scanner Python",
            )
        backend_action = QAction(backend_label, s)
        backend_action.setEnabled(False)
        backend_action.setToolTip(backend_tip)
        s.addAction(backend_action)
        return s

    @staticmethod
    def _native_latex_accelerator_available() -> bool:
        """Return whether the optional scanner is importable in this process."""
        try:
            from core import _latex_native
            return _latex_native is not None
        except (ImportError, OSError):
            return False

    def _open_symbol_palette(self) -> None:
        ed = self._ed()
        if not ed:
            return
        from ui.latex_symbol_palette import LatexSymbolPaletteDialog
        LatexSymbolPaletteDialog(ed, parent=self._mw).exec()

    def _open_latex_wizard(self) -> None:
        ed = self._ed()
        if not ed:
            return
        from editor.latex_wizard import LaTeXWizardDialog
        LaTeXWizardDialog(ed, parent=self._mw).exec()

    # ── Submenus ──────────────────────────────────────────────────────────────

    def _build_sezionamento(self) -> QMenu:
        s = self._sub(tr("latex_menu.sectioning", default="Sezionamento"))
        for cmd in ["part", "chapter", "section", "subsection",
                    "subsubsection", "paragraph", "subparagraph"]:
            self._act(s, f"\\{cmd}{{}}", lambda c=cmd: self._insert_cmd(f"\\{c}"))
        s.addSeparator()
        for cmd in ["part", "chapter", "section", "subsection", "subsubsection"]:
            self._act(s, f"\\{cmd}*{{}}", lambda c=cmd: self._insert_cmd(f"\\{c}*"))
        s.addSeparator()
        self._act(
            s,
            tr("latex_menu.promote_section", default="Promuovi sezione"),
            lambda: self._mw.promote_section(),
        )
        self._act(
            s,
            tr("latex_menu.demote_section", default="Abbassa sezione"),
            lambda: self._mw.demote_section(),
        )
        return s

    def _build_wrap_selection(self) -> QMenu:
        s = self._sub(tr("latex_menu.wrap_selection",
                         default="Avvolgi selezione"))
        for environment in [
            "itemize", "enumerate", "center", "quote",
            "equation", "align", "figure", "table", "verbatim",
        ]:
            self._act(
                s,
                environment,
                lambda env=environment: self._mw.surround_selection(env),
            )
        return s

    def _build_ambienti(self) -> QMenu:
        s = self._sub(tr("latex_menu.environments", default="Ambienti"))
        for env in ["abstract", "center", "flushleft", "flushright",
                    "verbatim", "verbatim*", "quote", "quotation", "verse"]:
            self._act(s, f"\\begin{{{env}}}", lambda e=env: self._insert_env(e))
        s.addSeparator()
        self._act(s, "\\begin{minipage}",
                  lambda: self._insert_env("minipage", "{\\linewidth}"))
        self._act(s, "\\begin{figure}", self._insert_figure)
        self._act(s, "\\begin{equation}", lambda: self._insert_env("equation"))
        self._act(s, "\\begin{align}", lambda: self._insert_env("align"))
        self._act(s, "\\begin{align*}", lambda: self._insert_env("align*"))
        return s

    def _build_ambienti_lista(self) -> QMenu:
        s = self._sub(tr("latex_menu.list_envs", default="Ambienti lista"))
        self._act(s, "\\begin{itemize}",
                  lambda: self._insert_list("itemize"))
        self._act(s, "\\begin{enumerate}",
                  lambda: self._insert_list("enumerate"))
        self._act(s, "\\begin{description}",
                  lambda: self._insert_list("description", item="\\item[]"))
        s.addSeparator()
        self._act(s, "\\item", lambda: self._insert("\\item "))
        self._act(s, "\\item[]", lambda: self._insert("\\item[] "))
        return s

    def _build_scatole(self) -> QMenu:
        s = self._sub(tr("latex_menu.boxes", default="Scatole"))
        self._act(s, "\\mbox{}", lambda: self._insert_cmd("\\mbox"))
        self._act(s, "\\fbox{}", lambda: self._insert_cmd("\\fbox"))
        self._act(s, "\\makebox[]{}", self._insert_makebox)
        self._act(s, "\\framebox[]{}", self._insert_framebox)
        self._act(s, "\\parbox{}{}", lambda: self._insert("\\parbox{}{}"))
        self._act(s, "\\raisebox{}{}", lambda: self._insert("\\raisebox{}{}"))
        self._act(s, "\\rule{}{}", lambda: self._insert("\\rule{}{}"))
        return s

    def _build_stili_carattere(self) -> QMenu:
        s = self._sub(tr("latex_menu.char_styles", default="Stili di carattere"))
        for label, cmd in [
            ("\\textbf{}",    "\\textbf"),
            ("\\textit{}",    "\\textit"),
            ("\\texttt{}",    "\\texttt"),
            ("\\textrm{}",    "\\textrm"),
            ("\\textsf{}",    "\\textsf"),
            ("\\textsc{}",    "\\textsc"),
            ("\\textsl{}",    "\\textsl"),
            ("\\emph{}",      "\\emph"),
            ("\\underline{}", "\\underline"),
            ("\\textnormal{}","\\textnormal"),
        ]:
            self._act(s, label, lambda c=cmd: self._insert_cmd(c))
        return s

    def _build_dimensione_font(self) -> QMenu:
        s = self._sub(tr("latex_menu.font_sizes", default="Dimensione font"))
        for sz in ["tiny", "scriptsize", "footnotesize", "small", "normalsize",
                   "large", "Large", "LARGE", "huge", "Huge"]:
            self._act(s, f"\\{sz}", lambda z=sz: self._insert(f"\\{z} "))
        return s

    def _build_ambienti_tabella(self) -> QMenu:
        s = self._sub(tr("latex_menu.table_envs", default="Ambienti tabella"))
        self._act(s, "\\begin{table}", self._insert_table_env)
        self._act(s, "\\begin{tabular}",
                  lambda: self._insert_tabular("tabular"))
        self._act(s, "\\begin{tabularx}",
                  lambda: self._insert_tabular("tabularx"))
        self._act(s, "\\begin{longtable}",
                  lambda: self._insert_tabular("longtable"))
        self._act(s, "\\begin{xltabular}",
                  lambda: self._insert_tabular("xltabular"))
        self._act(s, "\\begin{tblr}",
                  lambda: self._insert_tabular("tblr"))
        self._act(s, "\\begin{array}",
                  lambda: self._insert_tabular("array"))
        return s

    def _build_spazio_orizzontale(self) -> QMenu:
        s = self._sub(tr("latex_menu.hspace", default="Spazio Orizzontale"))
        self._act(s, "\\hspace{}", lambda: self._insert_cmd("\\hspace"))
        self._act(s, "\\hspace*{}", lambda: self._insert_cmd("\\hspace*"))
        self._act(s, "\\hfill", lambda: self._insert("\\hfill"))
        self._act(s, "\\hrulefill", lambda: self._insert("\\hrulefill"))
        self._act(s, "\\dotfill", lambda: self._insert("\\dotfill"))
        s.addSeparator()
        self._act(s, "\\quad", lambda: self._insert("\\quad"))
        self._act(s, "\\qquad", lambda: self._insert("\\qquad"))
        self._act(s, "\\enspace", lambda: self._insert("\\enspace"))
        self._act(s, "\\,  (spazio sottile)", lambda: self._insert("\\,"))
        self._act(s, "\\:  (spazio medio)", lambda: self._insert("\\:"))
        self._act(s, "\\;  (spazio spesso)", lambda: self._insert("\\;"))
        self._act(s, "\\ (spazio forzato)", lambda: self._insert("\\ "))
        s.addSeparator()
        self._act(s, "\\noindent", lambda: self._insert("\\noindent "))
        self._act(s, "\\indent", lambda: self._insert("\\indent "))
        return s

    def _build_spaziatura_verticale(self) -> QMenu:
        s = self._sub(tr("latex_menu.vspace", default="Spaziatura verticale"))
        self._act(s, "\\vspace{}", lambda: self._insert_cmd("\\vspace"))
        self._act(s, "\\vspace*{}", lambda: self._insert_cmd("\\vspace*"))
        self._act(s, "\\vfill", lambda: self._insert("\\vfill"))
        s.addSeparator()
        self._act(s, "\\smallskip", lambda: self._insert("\\smallskip"))
        self._act(s, "\\medskip", lambda: self._insert("\\medskip"))
        self._act(s, "\\bigskip", lambda: self._insert("\\bigskip"))
        s.addSeparator()
        self._act(s, "\\\\ (a capo)", lambda: self._insert("\\\\"))
        self._act(s, "\\\\[] (a capo con spazio)", lambda: self._insert("\\\\[]"))
        self._act(s, "\\newline", lambda: self._insert("\\newline"))
        self._act(s, "\\newpage", lambda: self._insert("\\newpage"))
        self._act(s, "\\clearpage", lambda: self._insert("\\clearpage"))
        self._act(s, "\\cleardoublepage", lambda: self._insert("\\cleardoublepage"))
        return s

    def _build_accenti(self) -> QMenu:
        s = self._sub(tr("latex_menu.accents", default="Accenti internazionali"))
        accents = [
            ("\\'{} — acuto (á é)",       "\\'{}"),
            ("\\`{} — grave (à è)",        "\\`{}"),
            ("\\^{} — circonflesso (â ê)", "\\^{}"),
            ("\\\"{}  — dieresi (ä ë)",    "\\\"{}"),
            ("\\~{} — tilde (ã ñ)",        "\\~{}"),
            ("\\={} — macron (ā ē)",       "\\={}"),
            ("\\.{} — punto (ḃ ċ)",        "\\.{}"),
            ("\\u{} — breve (ă ĕ)",        "\\u{}"),
            ("\\v{} — caron (č š)",        "\\v{}"),
            ("\\c{} — cediglia (ç)",       "\\c{}"),
            ("\\H{} — doppio acuto (ő)",   "\\H{}"),
            ("\\d{} — punto sotto (ạ)",    "\\d{}"),
            ("\\b{} — barra sotto (ḇ)",    "\\b{}"),
        ]
        for label, cmd in accents:
            self._act(s, label, lambda c=cmd: self._insert_accent(c))
        return s

    def _build_inserisci_file(self) -> QMenu:
        s = self._sub(tr("latex_menu.insert_file", default="Inserisci/includi File"))
        self._act(s, "\\input{}", lambda: self._insert_cmd("\\input"))
        self._act(s, "\\include{}", lambda: self._insert_cmd("\\include"))
        self._act(s, "\\includeonly{}", lambda: self._insert_cmd("\\includeonly"))
        s.addSeparator()
        self._act(s, tr("latex_menu.insert_image", default="Inserisci immagine…"),
                  self._open_image_dialog)
        s.addSeparator()
        self._act(s, "\\bibliography{}", lambda: self._insert_cmd("\\bibliography"))
        self._act(s, "\\bibliographystyle{}", lambda: self._insert_cmd("\\bibliographystyle"))
        return s

    def _build_commenti_revisione(self) -> QMenu:
        s = self._sub(tr("latex_menu.changes",
                         default="Commenti di revisione (changes)"))
        self._act(s, "\\added{}", lambda: self._insert_cmd("\\added"))
        self._act(s, "\\deleted{}", lambda: self._insert_cmd("\\deleted"))
        self._act(s, "\\replaced{}{}", lambda: self._insert("\\replaced{}{}"))
        self._act(s, "\\comment{}", lambda: self._insert_cmd("\\comment"))
        s.addSeparator()
        self._act(s, "\\usepackage[final]{changes}",
                  lambda: self._insert("\\usepackage[final]{changes}\n"))
        return s

    def _build_riferimenti(self) -> QMenu:
        s = self._sub(tr("latex_menu.cross_ref", default="Riferimenti incrociati"))
        self._act(s, "\\label{}", lambda: self._insert_cmd("\\label"))
        self._act(s, "\\ref{}", lambda: self._insert_cmd("\\ref"))
        self._act(s, "\\pageref{}", lambda: self._insert_cmd("\\pageref"))
        self._act(s, "\\eqref{}", lambda: self._insert_cmd("\\eqref"))
        s.addSeparator()
        self._act(s, "\\cite{}", lambda: self._insert_cmd("\\cite"))
        self._act(s, "\\cite[]{}", self._insert_cite_opt)
        self._act(
            s,
            tr("latex_menu.choose_citation", default="Scegli citazione..."),
            self._open_citation_chooser,
        )
        self._act(s, "\\nocite{}", lambda: self._insert_cmd("\\nocite"))
        s.addSeparator()
        self._act(s, "\\footnote{}", lambda: self._insert_cmd("\\footnote"))
        self._act(s, "\\endnote{}", lambda: self._insert_cmd("\\endnote"))
        return s

    def _build_bibliografia(self) -> QMenu:
        s = self._sub(tr("latex_menu.bibliography", default="Bibliografia"))
        entries = [
            ("@article",
             "@article{key,\n    author  = {},\n    title   = {},\n"
             "    journal = {},\n    year    = {},\n    volume  = {},\n    pages   = {}\n}"),
            ("@book",
             "@book{key,\n    author    = {},\n    title     = {},\n"
             "    publisher = {},\n    year      = {},\n    address   = {}\n}"),
            ("@inproceedings",
             "@inproceedings{key,\n    author    = {},\n    title     = {},\n"
             "    booktitle = {},\n    year      = {},\n    pages     = {}\n}"),
            ("@incollection",
             "@incollection{key,\n    author    = {},\n    title     = {},\n"
             "    booktitle = {},\n    publisher = {},\n    year      = {},\n"
             "    pages     = {}\n}"),
            ("@misc",
             "@misc{key,\n    author = {},\n    title  = {},\n"
             "    year   = {},\n    note   = {}\n}"),
            ("@phdthesis",
             "@phdthesis{key,\n    author = {},\n    title  = {},\n"
             "    school = {},\n    year   = {}\n}"),
            ("@techreport",
             "@techreport{key,\n    author      = {},\n    title       = {},\n"
             "    institution = {},\n    year        = {}\n}"),
            ("@unpublished",
             "@unpublished{key,\n    author = {},\n    title  = {},\n"
             "    note   = {},\n    year   = {}\n}"),
        ]
        for label, text in entries:
            self._act(s, label, lambda t=text: self._insert(t))
        s.addSeparator()
        self._act(s, tr("latex_menu.bibtex_wizard", default="BibTeX Wizard..."),
                  self._open_bibtex_wizard)
        self._act(s, tr("latex_menu.import_bibtex", default="Importa file BibTeX..."),
                  self._import_bibtex_file)
        self._act(s, tr("latex_menu.bib_editor", default="Editor BibTeX..."),
                  self._open_bibtex_editor)
        s.addSeparator()
        self._act(
            s,
            tr("latex_menu.bibtex_format", default="Formatta file .bib"),
            lambda: self._mw.format_bibtex_file(),
        )
        self._act(
            s,
            tr("latex_menu.bibtex_sort_key", default="Ordina per chiave"),
            lambda: self._mw.sort_bibtex_file("key"),
        )
        self._act(
            s,
            tr("latex_menu.bibtex_sort_year", default="Ordina per anno (discendente)"),
            lambda: self._mw.sort_bibtex_file("year-desc"),
        )
        self._act(
            s,
            tr("latex_menu.bibtex_duplicates", default="Controlla chiavi duplicate"),
            lambda: self._mw.check_bibtex_duplicates(),
        )
        return s

    def _open_bibtex_editor(self) -> None:
        ed = self._mw._tab_manager.current_editor()
        bib_path = None
        if ed is not None and getattr(ed, "file_path", None) is not None:
            if ed.file_path.suffix.lower() == ".bib":
                bib_path = ed.file_path
            else:
                candidates = sorted(ed.file_path.parent.glob("*.bib"))
                if len(candidates) == 1:
                    bib_path = candidates[0]
                elif candidates:
                    from PyQt6.QtWidgets import QInputDialog
                    picked, ok = QInputDialog.getItem(
                        self._mw.active_tab_widget()
                        if hasattr(self._mw, "active_tab_widget") else self._mw,
                        tr("latex_menu.bib_editor", default="Editor BibTeX..."),
                        tr("plugin.bib_editor.choose_file", default="Bibliography file:"),
                        [str(c) for c in candidates], 0, False)
                    if ok and picked:
                        from pathlib import Path as _P
                        bib_path = _P(picked)
        if bib_path is None:
            from PyQt6.QtWidgets import QFileDialog
            picked, _ = QFileDialog.getOpenFileName(
                self._mw, tr("latex_menu.bib_editor", default="Editor BibTeX..."),
                "", tr("plugin.bib_editor.bib_filter",
                       default="Bibliography (*.bib);;All files (*)"))
            if not picked:
                return
            from pathlib import Path as _P
            bib_path = _P(picked)
        from ui.bibtex_editor_dialog import BibtexEditorDialog
        BibtexEditorDialog(self._mw, bib_path).exec()

    def _open_bibtex_wizard(self) -> None:
        ed = self._mw._tab_manager.current_editor()
        if not ed:
            return
        from editor.bibtex_wizard import BibTeXWizardDialog
        dlg = BibTeXWizardDialog(ed, parent=self._mw)
        dlg.exec()

    def _open_citation_chooser(self) -> None:
        """Select an existing project key, then use the normal insertion path."""
        ed = self._ed()
        if not ed:
            return
        from PyQt6.QtWidgets import QDialog

        from ui.latex_citation_dialog import (
            LatexCitationChooserDialog,
            project_bibtex_keys,
            project_bibtex_metadata,
        )

        dlg = LatexCitationChooserDialog(
            project_bibtex_keys(ed), parent=self._mw,
            metadata=project_bibtex_metadata(ed),
        )
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selected_key:
            ed.setFocus()
            return
        self._insert_citation_key(dlg.selected_key)

    def _insert_citation_key(self, key: str) -> None:
        """Insert a complete citation, or replace a partial active argument."""
        ed = self._ed()
        if not ed:
            return
        line, col = ed.getCursorPosition()
        prefix = ed.text(line)[:col]
        in_citation = re.search(
            r"\\(?:cite[a-zA-Z]*|(?:paren|text|foot|auto|smart|super)cites?)\*?"
            r"(?:\s*\[[^\]]*\]){0,2}\s*\{[^{}\n]*$",
            prefix,
        )
        if in_citation and hasattr(ed, "_insert_replacing_partial_and_close_brace"):
            ed.beginUndoAction()
            try:
                ed._insert_replacing_partial_and_close_brace(key)
            finally:
                ed.endUndoAction()
        else:
            self._insert(f"\\cite{{{key}}}")
        ed.setFocus()

    def _import_bibtex_file(self) -> None:
        """Apre in un tab il file esportato da Zotero/JabRef."""
        from pathlib import Path
        path, _ = QFileDialog.getOpenFileName(
            self._mw, "Importa BibTeX", "", "BibTeX (*.bib);;Tutti i file (*)")
        if not path:
            return
        try:
            self._mw.open_files([Path(path)])
        except OSError as exc:
            QMessageBox.warning(self._mw, "Importa BibTeX", str(exc))

    def _build_modifica_tabelle(self) -> QMenu:
        s = self._sub(tr("latex_menu.edit_tables", default="Modifica tabelle"))
        ops = [
            (tr("tooltip.table_row_above", default="Inserisci riga sopra"),
             "row", "above"),
            (tr("tooltip.table_row_below", default="Inserisci riga sotto"),
             "row", "below"),
            (tr("tooltip.table_col_left",  default="Inserisci colonna sinistra"),
             "col", "left"),
            (tr("tooltip.table_col_right", default="Inserisci colonna destra"),
             "col", "right"),
        ]
        for label, act, where in ops:
            self._act(s, label, lambda a=act, w=where: self._table_op(a, w))
        s.addSeparator()
        self._act(s, tr("tooltip.table_delete_row", default="Elimina riga"),
                  lambda: self._table_op("del_row", None))
        self._act(s, tr("tooltip.table_delete_col", default="Elimina colonna"),
                  lambda: self._table_op("del_col", None))
        return s

    def _build_commenti_magici(self) -> QMenu:
        s = self._sub(tr("latex_menu.magic_comments",
                         default="Aggiungi commenti magici…"))
        items = [
            ("% !TEX root =",             "% !TEX root = "),
            ("% !TEX program = pdflatex", "% !TEX program = pdflatex\n"),
            ("% !TEX program = lualatex", "% !TEX program = lualatex\n"),
            ("% !TEX program = xelatex",  "% !TEX program = xelatex\n"),
            ("% !TEX program = tectonic", "% !TEX program = tectonic\n"),
            ("% !TEX encoding = UTF-8",   "% !TEX encoding = UTF-8\n"),
            ("% !TEX spellcheck = it_IT", "% !TEX spellcheck = it_IT\n"),
            ("% !TEX spellcheck = en_US", "% !TEX spellcheck = en_US\n"),
            ("% !BIB program = bibtex",   "% !BIB program = bibtex\n"),
            ("% !BIB program = biber",    "% !BIB program = biber\n"),
            ("% !arara: pdflatex",        "% !arara: pdflatex\n"),
            ("% !arara: xelatex",         "% !arara: xelatex\n"),
            ("% !arara: lualatex",        "% !arara: lualatex\n"),
        ]
        for label, text in items:
            self._act(s, label, lambda t=text: self._insert_magic_comment(t))
        return s

    # ── Implementazioni specifiche ────────────────────────────────────────────

    def _insert_documentclass(self) -> None:
        ed = self._ed()
        if not ed:
            return
        line, col = ed.getCursorPosition()
        ed.insert("\\documentclass[]{article}")
        ed.setCursorPosition(line, col + len("\\documentclass["))

    def _insert_begin_document(self) -> None:
        ed = self._ed()
        if not ed:
            return
        line, _ = ed.getCursorPosition()
        ed.insert("\\begin{document}\n\n\\end{document}")
        ed.setCursorPosition(line + 1, 0)

    def _insert_figure(self) -> None:
        ed = self._ed()
        if not ed:
            return
        line, _ = ed.getCursorPosition()
        text = ("\\begin{figure}[htbp]\n"
                "    \\centering\n"
                "    \\includegraphics[width=0.8\\linewidth]{}\n"
                "    \\caption{}\n"
                "    \\label{fig:}\n"
                "\\end{figure}")
        ed.beginUndoAction()
        ed.insert(text)
        ed.setCursorPosition(line + 2,
                             len("    \\includegraphics[width=0.8\\linewidth]{"))
        ed.endUndoAction()
        ed.setFocus()

    def _insert_list(self, env: str, item: str = "\\item") -> None:
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        line, _ = ed.getCursorPosition()
        text = f"\\begin{{{env}}}\n    {item} \n\\end{{{env}}}"
        ed.insert(text)
        ed.setCursorPosition(line + 1, len(f"    {item} "))
        ed.endUndoAction()
        ed.setFocus()

    def _insert_table_env(self) -> None:
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        line, _ = ed.getCursorPosition()
        text = ("\\begin{table}[htbp]\n"
                "    \\centering\n"
                "    \\caption{}\n"
                "    \\label{tab:}\n"
                "    \\begin{tabular}{cc}\n"
                "        A & B \\\\\n"
                "    \\end{tabular}\n"
                "\\end{table}")
        ed.insert(text)
        ed.setCursorPosition(line + 2, len("    \\caption{"))
        ed.endUndoAction()
        ed.setFocus()

    def _insert_tabular(self, env: str) -> None:
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        line, col = ed.getCursorPosition()
        if env in ("tabularx", "xltabular"):
            header = f"\\begin{{{env}}}{{\\textwidth}}{{}}"
            cursor_col = col + len(f"\\begin{{{env}}}{{\\textwidth}}{{")
        elif env == "tblr":
            header = "\\begin{tblr}{colspec={}}"
            cursor_col = col + len("\\begin{tblr}{colspec={")
        else:
            header = f"\\begin{{{env}}}{{}}"
            cursor_col = col + len(f"\\begin{{{env}}}{{")
        text = f"{header}\n    \n\\end{{{env}}}"
        ed.insert(text)
        ed.setCursorPosition(line, cursor_col)
        ed.endUndoAction()
        ed.setFocus()

    def _insert_makebox(self) -> None:
        ed = self._ed()
        if not ed:
            return
        line, col = ed.getCursorPosition()
        ed.insert("\\makebox[]{}")
        ed.setCursorPosition(line, col + len("\\makebox["))

    def _insert_framebox(self) -> None:
        ed = self._ed()
        if not ed:
            return
        line, col = ed.getCursorPosition()
        ed.insert("\\framebox[]{}")
        ed.setCursorPosition(line, col + len("\\framebox["))

    def _insert_cite_opt(self) -> None:
        ed = self._ed()
        if not ed:
            return
        line, col = ed.getCursorPosition()
        ed.insert("\\cite[]{}")
        ed.setCursorPosition(line, col + len("\\cite["))

    def _insert_accent(self, cmd: str) -> None:
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        if ed.hasSelectedText():
            sel = ed.selectedText()
            ed.replaceSelectedText(cmd.replace("{}", f"{{{sel}}}"))
        else:
            line, col = ed.getCursorPosition()
            ed.insert(cmd)
            brace = cmd.index("{}")
            ed.setCursorPosition(line, col + brace + 1)
        ed.endUndoAction()
        ed.setFocus()

    def _open_image_dialog(self) -> None:
        ed = self._ed()
        if not ed:
            return
        from PyQt6.QtWidgets import QDialog

        from ui.latex_insert_image_dialog import LatexInsertImageDialog
        base_dir = ed.file_path.parent if ed.file_path else None
        dlg = LatexInsertImageDialog(parent=self._mw, base_dir=base_dir)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            ed.setFocus()
            return
        code = dlg.get_latex_code()
        if code:
            toolbar = getattr(self._mw, "_lang_toolbar", None)
            if toolbar and hasattr(toolbar, "_ensure_latex_package"):
                toolbar._ensure_latex_package(ed, "graphicx")
            self._insert(code)

    def _insert_magic_comment(self, text: str) -> None:
        """Inserisce il commento magico all'inizio del file."""
        ed = self._ed()
        if not ed:
            return
        ed.beginUndoAction()
        saved_line, saved_col = ed.getCursorPosition()
        ed.setCursorPosition(0, 0)
        ed.insert(text if text.endswith("\n") else text + "\n")
        ed.setCursorPosition(saved_line + 1, saved_col)
        ed.endUndoAction()
        ed.setFocus()

    # ── Navigazione etichette ─────────────────────────────────────────────────

    def _collect_labels(self, ed: EditorWidget) -> list[tuple[int, int, str]]:
        """Restituisce [(line, col, key)] per ogni \\label{key} nel documento."""
        result = []
        for i in range(ed.lines()):
            for m in re.finditer(r"\\label\{([^}]+)\}", ed.text(i)):
                result.append((i, m.start(), m.group(1)))
        return result

    def _insert_ref_next(self) -> None:
        ed = self._ed()
        if not ed:
            return
        labels = self._collect_labels(ed)
        if not labels:
            return
        cur = ed.getCursorPosition()
        key = next((k for (l, c, k) in labels if (l, c) > cur), labels[0][2])
        ed.beginUndoAction()
        ed.insert(f"\\ref{{{key}}}")
        ed.endUndoAction()
        ed.setFocus()

    def _insert_ref_prev(self) -> None:
        ed = self._ed()
        if not ed:
            return
        labels = self._collect_labels(ed)
        if not labels:
            return
        cur = ed.getCursorPosition()
        key = next((k for (l, c, k) in reversed(labels) if (l, c) < cur),
                   labels[-1][2])
        ed.beginUndoAction()
        ed.insert(f"\\ref{{{key}}}")
        ed.endUndoAction()
        ed.setFocus()

    # ── Modifica tabelle (delega alla toolbar) ────────────────────────────────

    def _table_op(self, action: str, where: str | None) -> None:
        toolbar = getattr(self._mw, "_lang_toolbar", None)
        if toolbar and hasattr(toolbar, "_table_edit"):
            toolbar._table_edit(action, where)
