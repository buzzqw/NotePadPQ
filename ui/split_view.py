"""
ui/split_view.py — Editor "tiling" con albero binario di pannelli
NotePadPQ

Il widget centrale di MainWindow espone sempre la stessa API di TabManager,
ma internamente ospita un albero binario di tile:

    _TileBranch (QSplitter)
    ├── _Tile  → TabManager
    └── _TileBranch
        ├── _Tile → TabManager
        └── _Tile → TabManager

Ogni drop su un bordo di un tile sostituisce quella foglia con un branch,
quindi è possibile costruire layout arbitrari con il solo drag & drop.
Le scorciatoie storiche dello split a 2 pannelli continuano a funzionare.

Funzionalità:
    split(orientation, clone_current)   → splitta il tile attivo
    unsplit() / close_tile(tile)        → chiude il pannello spostando i tab
                                          nel fratello che sopravvive
    rotate_split()                      → ruota il branch del tile attivo
    move_to_other_panel()               → sposta la tab nel tile vicino
    set_sync_cursor(bool) / set_sync_zoom(bool)
    layout_state() / restore_layout()   → persistenza del layout
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from i18n.i18n import tr

# ─── Costanti ─────────────────────────────────────────────────────────────────

SPLIT_SIDE_BY_SIDE = Qt.Orientation.Horizontal
SPLIT_TOP_BOTTOM = Qt.Orientation.Vertical

ZONE_CENTER = "center"
ZONE_LEFT = "left"
ZONE_RIGHT = "right"
ZONE_TOP = "top"
ZONE_BOTTOM = "bottom"

_ZONE_ORIENTATION = {
    ZONE_LEFT: SPLIT_SIDE_BY_SIDE,
    ZONE_RIGHT: SPLIT_SIDE_BY_SIDE,
    ZONE_TOP: SPLIT_TOP_BOTTOM,
    ZONE_BOTTOM: SPLIT_TOP_BOTTOM,
}

# ─── _PanelCorner ─────────────────────────────────────────────────────────────


class _PanelCorner(QWidget):
    """Etichetta + chiudi, sulla stessa riga dei tab del tile."""

    close_requested = pyqtSignal()

    def __init__(self, label: str, parent=None):
        super().__init__(parent)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 2, 0)
        layout.setSpacing(4)

        self._label = QLabel(label)
        self._label.setStyleSheet("font-size: 11px; color: #888;")
        layout.addWidget(self._label)

        btn = QToolButton()
        btn.setText("✕")
        btn.setFixedSize(18, 18)
        btn.setToolTip(tr("tooltip.split_close", default="Chiudi pannello"))
        btn.setStyleSheet(
            "QToolButton{border:none;color:#888;font-size:11px;}"
            "QToolButton:hover{color:#fff;background:#c0392b;border-radius:2px;}"
        )
        btn.clicked.connect(self.close_requested)
        layout.addWidget(btn)

    def set_label(self, text: str) -> None:
        self._label.setText(text)


# ─── Overlay di preview ───────────────────────────────────────────────────────


class _TileDropOverlay(QWidget):
    """Rettangolo scuro che mostra dove verrà creato il nuovo tile.

    È un figlio del tile, non una finestra separata: su Wayland le finestre
    top-level non possono essere posizionate liberamente e un overlay figlio
    viene anche distrutto insieme al tile (niente finestre orfane).
    WA_TransparentForMouseEvents lascia passare drag e click al pannello
    sottostante.
    """

    def __init__(self, tile: _Tile):
        super().__init__(tile)
        self.tile = tile
        self._zone = ZONE_CENTER
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hide()

    def set_zone(self, zone: str) -> None:
        if zone == self._zone:
            return
        self._zone = zone
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        if self._zone == ZONE_CENTER:
            # Il centro non crea un nuovo pannello: il file si apre nel tile
            # sotto il cursore, quindi basta un'evidenziazione soffusa.
            painter.fillRect(self.rect(), QColor(110, 165, 255, 34))
            painter.setPen(QPen(QColor(110, 165, 255, 150), 2))
            painter.drawRect(self.rect().adjusted(1, 1, -1, -1))
            return
        painter.fillRect(self.rect(), QColor(0, 0, 0, 58))
        painter.setPen(QPen(QColor(110, 165, 255, 190), 2))
        painter.drawRect(self.rect().adjusted(1, 1, -1, -1))


# ─── _Tile (foglia) ───────────────────────────────────────────────────────────


class _Tile(QWidget):
    """Una foglia dell'albero: un TabManager più l'overlay di drop."""

    def __init__(self, manager, label: str, parent=None):
        super().__init__(parent)

        from ui.tab_manager import TabManager

        self.manager = manager
        self.id = uuid4().hex

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.tab_manager = TabManager(manager)
        layout.addWidget(self.tab_manager, 1)

        self._corner = _PanelCorner(label)
        self.tab_manager.setCornerWidget(self._corner, Qt.Corner.TopRightCorner)
        self._corner.close_requested.connect(lambda: manager.close_tile(self))

        self._overlay = _TileDropOverlay(self)
        self._drop_zone: str | None = None
        self.setMinimumSize(180, 100)

    def header(self) -> _PanelCorner:
        return self._corner

    def _zone_rect(self, zone: str) -> QRect:
        rect = self.rect()
        half_w = rect.width() // 2
        half_h = rect.height() // 2
        if zone == ZONE_LEFT:
            return QRect(0, 0, half_w, rect.height())
        if zone == ZONE_RIGHT:
            return QRect(half_w, 0, rect.width() - half_w, rect.height())
        if zone == ZONE_TOP:
            return QRect(0, 0, rect.width(), half_h)
        if zone == ZONE_BOTTOM:
            return QRect(0, half_h, rect.width(), rect.height() - half_h)
        return QRect(rect)

    def show_drop_zone(self, zone: str) -> None:
        # Una sola anteprima alla volta: se il drag passa da un pannello
        # all'altro, quella vecchia deve sparire anche senza DragLeave.
        for other in self.manager._leaves():
            if other is not self:
                other.hide_drop_zone()
        rect = self._zone_rect(zone)
        self._drop_zone = zone
        self._overlay.set_zone(zone)
        if self._overlay.geometry() != rect:
            self._overlay.setGeometry(rect)
        if not self._overlay.isVisible():
            self._overlay.raise_()
            self._overlay.show()

    def hide_drop_zone(self) -> None:
        self._drop_zone = None
        self._overlay.hide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._drop_zone is not None and self._overlay.isVisible():
            self._overlay.setGeometry(self._zone_rect(self._drop_zone))


# ─── _TileBranch (nodo interno) ───────────────────────────────────────────────


class _TileBranch(QSplitter):
    """Nodo interno: due figli (tile o branch) divisi da un QSplitter."""

    def __init__(self, manager, orientation, first=None, second=None,
                 sizes=None, parent=None):
        super().__init__(orientation, parent or manager)
        self.setChildrenCollapsible(False)
        self.setHandleWidth(5)
        if first is not None:
            self.addWidget(first)
        if second is not None:
            self.addWidget(second)
        if sizes and len(sizes) == 2:
            self.setSizes([int(sizes[0]), int(sizes[1])])


# ─── Filtro eventi drag ───────────────────────────────────────────────────────


class _DropEventFilter(QObject):
    """Intercetta il drag & drop sopra i tile prima che lo veda l'editor."""

    _EVENT_TYPES = {
        QEvent.Type.DragEnter,
        QEvent.Type.DragMove,
        QEvent.Type.DragLeave,
        QEvent.Type.Drop,
    }

    def __init__(self, manager):
        super().__init__(manager)
        self._manager = manager

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() not in self._EVENT_TYPES:
            return False
        # Il filtro è installato sull'intera applicazione: ignora i drag che
        # avvengono in altre finestre (dialoghi, dock staccati, plugin).
        try:
            if obj.window() is not self._manager.window():
                return False
        except (AttributeError, RuntimeError):
            pass
        # Ogni drop, anche fuori dai tile, deve rimuovere le anteprime: senza
        # questa rete di sicurezza l'overlay resterebbe bloccata sullo schermo.
        if event.type() == QEvent.Type.Drop:
            self._manager._hide_all_drop_zones()
        # Il drop può arrivare a un widget che non è figlio del tile: la
        # striscia dei tab non accetta drop, quindi l'evento risale fino alla
        # MainWindow. In quel caso il tile si risolve dalla posizione globale.
        if isinstance(obj, _TileDropOverlay):
            tile = obj.tile
        else:
            tile = self._manager._tile_for_widget(obj)
            if tile is None:
                pos = self._manager._event_positions_global(obj, event)
                if pos is not None:
                    tile = self._manager._tile_at_global(pos)
        if tile is None:
            if event.type() == QEvent.Type.DragLeave:
                self._manager._hide_all_drop_zones()
            return False
        return self._manager._tile_drop_event(tile, obj, event)


# ─── SplitViewManager ─────────────────────────────────────────────────────────


class SplitViewManager(QWidget):
    """
    Widget centrale di MainWindow. Gestisce un albero di pannelli TabManager
    mantenendo la stessa API pubblica di TabManager verso MainWindow.
    """

    current_editor_changed = pyqtSignal(object)
    tab_modified_changed = pyqtSignal(object, bool)
    tab_closed = pyqtSignal(object)

    SPLIT_SIDE_BY_SIDE = SPLIT_SIDE_BY_SIDE
    SPLIT_TOP_BOTTOM = SPLIT_TOP_BOTTOM

    def __init__(self, parent=None):
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(5)
        layout.addWidget(self._splitter)

        self._root: _Tile | _TileBranch | None = None
        self._active: _Tile | None = None
        self._tab_drags: dict[str, tuple[_Tile, QWidget]] = {}

        self._sync_cursor = False
        self._sync_zoom = False
        self._sync_zoom_guard = False
        self._sync_scroll_guard = False
        self._sync_rebuild_guard = False
        self._sync_connections: dict = {}
        self._sync_zoom_connections: dict = {}

        # Cache delle opzioni di tiling: _zone_at() viene chiamata a ogni
        # DragMove e non deve leggere QSettings per ogni movimento del mouse.
        self._tiling_enabled = True
        self._tiling_edge_ratio = 0.25
        self._load_tiling_settings()
        try:
            from config.settings import Settings
            Settings.instance().settings_changed.connect(self._on_settings_changed)
        except Exception:
            pass

        root = self._new_tile()
        self._splitter.addWidget(root)
        self._root = root
        self._active = root
        self._refresh_aliases()

        self._drop_filter = _DropEventFilter(self)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self._drop_filter)

    # ── Albero ────────────────────────────────────────────────────────────────

    def _new_tile(self, tile_id: str | None = None) -> _Tile:
        tile = _Tile(self, tr("split_view.panel_n", n=1,
                              default="Panel 1"))
        if tile_id:
            tile.id = tile_id
        tile.tab_manager._keep_empty_tab = False
        tile.tab_manager.last_tab_closed.connect(
            lambda p=tile: self._on_last_tab_closed(p)
        )
        self._connect_panel(tile)
        return tile

    def _load_tiling_settings(self) -> None:
        try:
            from config.settings import Settings
            s = Settings.instance()
            self._tiling_enabled = bool(s.get("view/tiling_enabled", True))
            try:
                ratio = float(s.get("view/tiling_edge_ratio", 0.25))
            except (TypeError, ValueError):
                ratio = 0.25
            self._tiling_edge_ratio = max(0.10, min(0.45, ratio))
        except Exception:
            self._tiling_enabled = True
            self._tiling_edge_ratio = 0.25

    def _on_settings_changed(self, key: str, value) -> None:
        if key in ("view/tiling_enabled", "view/tiling_edge_ratio", "*"):
            self._load_tiling_settings()

    def _on_last_tab_closed(self, tile: _Tile) -> None:
        """Chiude il tile quando l'ultimo tab viene chiuso dall'utente."""
        self._remove_empty_tile(tile)

    def _remove_empty_tile(self, tile: _Tile) -> None:
        """Rimuove un tile rimasto senza tab, senza lasciare tab vuoti."""
        if tile not in self._leaves() or tile.tab_manager.count() != 0:
            return
        # Chiude solo il pannello vuoto insieme al suo branch padre: il
        # fratello (con i suoi tab) prende il posto del branch. Non va usato
        # merge_tile(others[0]) perché in un layout annidato "others[0]" può
        # non essere il fratello e si rischierebbe di distruggere un pannello
        # non correlato.
        if self._collapse_tile(tile):
            return
        # Deve restare almeno un editor: un solo tab vuoto nel tile unico.
        tile.tab_manager.new_tab()

    def _collapse_tile(self, tile: _Tile) -> bool:
        """Rimuove ``tile`` e il suo branch padre, promuovendo il fratello.

        Il tile deve essere vuoto: questa operazione non sposta tab, elimina
        solo il ramo dell'albero. Per chiudere un pannello con dei tab in esso
        usare :meth:`close_tile`.
        """
        parent, idx = self._find_parent(tile)
        if parent is None or parent.count() < 2:
            return False
        sibling = parent.widget(1 - idx)
        if sibling is None:
            return False
        grandparent, gidx = self._find_parent(parent)
        if grandparent is not None:
            gidx = grandparent.indexOf(parent)

        tile.setParent(None)
        parent.setParent(None)
        if grandparent is None:
            while self._splitter.count():
                self._splitter.widget(0).setParent(None)
            self._splitter.addWidget(sibling)
            self._root = sibling
        else:
            grandparent.insertWidget(
                max(0, min(gidx, grandparent.count())), sibling
            )

        if self._active is tile:
            sibling_leaves = self._leaves(sibling)
            self._active = sibling_leaves[0] if sibling_leaves else None
        # Un drag di tab può essere in corso mentre il pannello viene chiuso:
        # i token che puntano al tile eliminato non devono più essere usati.
        self._tab_drags = {
            token: info for token, info in self._tab_drags.items()
            if info[0] is not tile
        }
        tile.deleteLater()
        parent.deleteLater()
        self._refresh_aliases()
        return True

    def _discard_subtree(self, node) -> None:
        """Segnala la chiusura degli editor di un sotto-albero in demolizione.

        Usato prima di sostituire la radice (restore del layout): senza questo
        MainWindow resterebbe con riferimenti a loader/salvataggi in corso di
        editor che stanno per essere distrutti.
        """
        if isinstance(node, _Tile):
            for editor in list(node.tab_manager.all_editors()):
                try:
                    node.tab_manager.tab_closed.emit(editor)
                except RuntimeError:
                    pass
            node.tab_manager._editors.clear()
            node.tab_manager._containers.clear()
            node.tab_manager._custom_tabs.clear()
            node.hide_drop_zone()
            return
        if node is not None:
            for i in range(node.count()):
                self._discard_subtree(node.widget(i))

    def compact_empty_tiles(self) -> None:
        """Elimina i pannelli rimasti vuoti dopo un ripristino di sessione."""
        while len(self._leaves()) > 1:
            empty = next((t for t in self._leaves()
                          if t.tab_manager.count() == 0), None)
            if empty is None:
                break
            self._remove_empty_tile(empty)
        leaves = self._leaves()
        if leaves and leaves[0].tab_manager.count() == 0:
            leaves[0].tab_manager.new_tab()

    def _leaves(self, node=None) -> list[_Tile]:
        node = self._root if node is None else node
        if isinstance(node, _Tile):
            return [node]
        result: list[_Tile] = []
        if node is not None:
            for i in range(node.count()):
                result.extend(self._leaves(node.widget(i)))
        return result

    def _find_parent(self, node, current=None):
        """Restituisce (branch_padre, indice) oppure (None, -1) per la radice."""
        current = self._root if current is None else current
        if not isinstance(current, _TileBranch):
            return None, -1
        for i in range(current.count()):
            child = current.widget(i)
            if child is node:
                return current, i
            found = self._find_parent(node, child)
            if found[0] is not None:
                return found
        return None, -1

    def _siblings(self, tile: _Tile) -> list[_Tile]:
        parent, idx = self._find_parent(tile)
        if parent is None:
            return []
        return [parent.widget(i) for i in range(parent.count())
                if i != idx and isinstance(parent.widget(i), _Tile)]

    def _tile_for_widget(self, obj) -> _Tile | None:
        while obj is not None:
            if isinstance(obj, _Tile):
                return obj
            obj = obj.parent()
        return None

    def _editor_for_widget(self, obj):
        from editor.editor_widget import EditorWidget
        while obj is not None:
            if isinstance(obj, EditorWidget):
                return obj
            obj = obj.parent()
        return None

    def tile_for_tab_manager(self, tm) -> _Tile | None:
        for tile in self._leaves():
            if tile.tab_manager is tm:
                return tile
        return None

    def tile_for_editor(self, editor) -> _Tile | None:
        for tile in self._leaves():
            if editor in tile.tab_manager._containers:
                return tile
        return None

    def tile_id_for_editor(self, editor) -> str | None:
        tile = self.tile_for_editor(editor)
        return tile.id if tile is not None else None

    def tile_by_id(self, tile_id: str) -> _Tile | None:
        for tile in self._leaves():
            if tile.id == tile_id:
                return tile
        return None

    def _refresh_aliases(self) -> None:
        leaves = self._leaves()
        if not leaves:
            return
        self._primary = leaves[0]
        self._secondary = leaves[1] if len(leaves) > 1 else None
        if self._active not in leaves:
            self._active = leaves[0]
        for i, tile in enumerate(leaves):
            tile.header().set_label(
                tr("split_view.panel_n", n=i + 1, default=f"Panel {i + 1}")
            )
            tile.header().setVisible(len(leaves) > 1)
        # Il layout può essere cambiato mentre la sincronizzazione è attiva:
        # ricollega i nuovi editor e scollega quelli dei tile eliminati.
        self._rebuild_sync()

    def _replace_root(self, node) -> None:
        old = self._root
        self._tab_drags.clear()
        if old is not None:
            self._discard_subtree(old)
            while self._splitter.count():
                self._splitter.widget(0).setParent(None)
            old.setParent(None)
            old.deleteLater()
        self._root = node
        self._splitter.addWidget(node)
        leaves = self._leaves()
        self._active = leaves[0] if leaves else None
        self._refresh_aliases()

    # ── Proxy API (compatibile con MainWindow) ────────────────────────────────

    def current_editor(self):
        return self._active.tab_manager.current_editor() if self._active else None

    def active_tab_manager(self):
        return self._active.tab_manager if self._active else None

    def notify_editor_focus(self, editor) -> None:
        tile = self.tile_for_editor(editor)
        if tile is not None:
            self._active = tile

    def new_tab(self, **kwargs):
        tile = self._active
        tile_id = kwargs.pop("tile_id", None)
        if tile_id is not None:
            for candidate in self._leaves():
                if candidate.id == tile_id:
                    tile = candidate
                    break
        return tile.tab_manager.new_tab(**kwargs)

    def open_files(self, paths: list) -> None:
        """Compatibilità: MainWindow.open_files gestisce il vero caricamento."""
        pass

    def all_editors(self) -> list:
        result = []
        for tile in self._leaves():
            result.extend(tile.tab_manager.all_editors())
        return result

    def all_custom_tabs(self) -> list:
        result = []
        for tile in self._leaves():
            result.extend(tile.tab_manager.all_custom_tabs())
        return result

    def set_tab_deferred(self, editor, deferred: bool) -> None:
        tile = self.tile_for_editor(editor)
        if tile is not None:
            tile.tab_manager.set_tab_deferred(editor, deferred)

    def find_tab_by_path(self, path: Path) -> int | None:
        found = self.find_tab(path)
        return found[1] if found else None

    def find_tab(self, path: Path):
        """Restituisce (tile, indice) del tab che mostra path, o None."""
        resolved = Path(path).resolve()
        for tile in self._leaves():
            idx = tile.tab_manager.find_tab_by_path(resolved)
            if idx is not None:
                return tile, idx
        return None

    def activate_tab(self, tile: _Tile, idx: int) -> None:
        """Attiva un tab in un tile specifico (non necessariamente l'attivo)."""
        if tile is None or tile not in self._leaves():
            return
        if idx < 0 or idx >= tile.tab_manager.count():
            return
        self.set_active_tile(tile)
        tile.tab_manager.setCurrentIndex(idx)

    def activate_path(self, path: Path) -> bool:
        """Attiva il tab che mostra ``path`` in qualunque pannello.

        Sostituisce la combinazione find_tab_by_path() + set_current_index(),
        che applicava l'indice del tile trovato al tile attivo (sbagliato
        quando il file era aperto in un altro pannello).
        """
        found = self.find_tab(path)
        if found is None:
            return False
        self.activate_tab(found[0], found[1])
        return True

    def set_current_index(self, idx: int) -> None:
        if self._active:
            self._active.tab_manager.set_current_index(idx)

    def set_current_editor(self, editor) -> None:
        tile = self.tile_for_editor(editor)
        if tile is not None:
            self.set_active_tile(tile)
            tile.tab_manager.set_current_editor(editor)

    def set_active_tile(self, tile: _Tile) -> None:
        if tile in self._leaves():
            self._active = tile
            # Emette anche None: un tile vuoto non deve lasciare MainWindow
            # agganciata all'editor del pannello precedente.
            self.current_editor_changed.emit(tile.tab_manager.current_editor())

    def close_current_tab(self) -> None:
        if self._active:
            self._active.tab_manager.close_current_tab()

    def close_other_tabs(self) -> None:
        if self._active:
            self._active.tab_manager.close_other_tabs()

    def close_all_tabs(self) -> bool:
        # Chiudere l'ultimo tab di un tile lo rimuove dall'albero: iterare su
        # una copia diventerebbe pericoloso, quindi si rileggono le foglie a
        # ogni passo.
        while True:
            leaves = self._leaves()
            if len(leaves) == 1:
                return leaves[0].tab_manager.close_all_tabs()
            target = next((t for t in leaves if t.tab_manager.count() > 0), None)
            if target is None:
                return True
            if not target.tab_manager.close_all_tabs():
                return False

    def tab_manager_for(self, editor):
        tile = self.tile_for_editor(editor)
        return tile.tab_manager if tile else None

    def currentIndex(self) -> int:
        return self._active.tab_manager.currentIndex() if self._active else -1

    def count(self) -> int:
        return sum(tile.tab_manager.count() for tile in self._leaves())

    def indexOf(self, widget) -> int:
        for tile in self._leaves():
            idx = tile.tab_manager.indexOf(widget)
            if idx >= 0:
                return idx
        return -1

    def set_tab_text_for_widget(self, widget, text: str) -> None:
        for tile in self._leaves():
            idx = tile.tab_manager.indexOf(widget)
            if idx >= 0:
                tile.tab_manager.setTabText(idx, text)
                return

    def setTabText(self, index: int, text: str) -> None:
        if self._active:
            try:
                self._active.tab_manager.setTabText(index, text)
            except Exception:
                pass

    def add_spreadsheet_tab(self, widget, title: str, path=None) -> int:
        return self._active.tab_manager.add_spreadsheet_tab(widget, title, path)

    def current_custom_path(self):
        return self._active.tab_manager.current_custom_path() if self._active else None

    def current_custom_widget(self):
        return self._active.tab_manager.current_custom_widget() if self._active else None

    # ── Split / merge ────────────────────────────────────────────────────────

    def _balance(self, branch: _TileBranch, orientation) -> None:
        try:
            total = (branch.width() if orientation == SPLIT_SIDE_BY_SIDE
                     else branch.height())
            if total > 360:
                half = total // 2
                branch.setSizes([half, total - half])
        except RuntimeError:
            # Il branch è stato distrutto prima che il timer a 0 ms scattasse.
            pass

    def split_tile(self, tile: _Tile | None, orientation, *, paths=None,
                   clone: bool = False) -> _Tile:
        """Splitta tile, creando un nuovo pannello; apre eventuali path nel nuovo."""
        tile = tile or self._active
        parent, idx = self._find_parent(tile)
        new_tile = self._new_tile()

        if parent is None:
            while self._splitter.count():
                self._splitter.widget(0).setParent(None)
        branch = _TileBranch(self, orientation, tile, new_tile)
        if parent is None:
            self._splitter.addWidget(branch)
            self._root = branch
        else:
            parent.insertWidget(idx, branch)

        QTimer.singleShot(0, lambda b=branch, o=orientation: self._balance(b, o))

        if paths:
            win = self.window()
            if hasattr(win, "open_files"):
                win.open_files([Path(p) for p in paths],
                               target_tile=new_tile, force_new=True)
        elif clone:
            editor = tile.tab_manager.current_editor()
            if editor is not None:
                new_ed = new_tile.tab_manager.new_tab(path=editor.file_path)
                new_ed.load_content(editor.get_content(), editor.encoding,
                                    editor.line_ending)
                line, col = editor.getCursorPosition()
                new_ed.setCursorPosition(line, col)
                new_ed.ensureLineVisible(line)
            else:
                new_tile.tab_manager.new_tab()

        self._active = new_tile
        self._refresh_aliases()
        return new_tile

    def split(self, orientation: Qt.Orientation = SPLIT_SIDE_BY_SIDE,
              clone_current: bool = True) -> None:
        self.split_tile(self._active, orientation, clone=clone_current)

    def merge_tile(self, tile: _Tile) -> None:
        """Unisce tile ai fratelli, adottando tutti i loro tab.

        Il fratello può essere a sua volta un branch: in quel caso vengono
        adottati i tab di tutte le foglie del sotto-albero, così nessun
        documento viene perso durante la fusione.
        """
        parent, _ = self._find_parent(tile)
        if parent is None:
            return
        siblings = [parent.widget(i) for i in range(parent.count())
                    if parent.widget(i) is not tile]

        for sibling in siblings:
            for leaf in self._leaves(sibling):
                tile.tab_manager.transfer_all_from(leaf.tab_manager)

        # Stacca tile dal branch, poi rimuove il branch dall'albero.
        tile.setParent(None)
        if parent is self._root:
            while self._splitter.count():
                self._splitter.widget(0).setParent(None)
            destination = self._splitter
            position = 0
            new_root = tile
        else:
            gparent, gidx = self._find_parent(parent)
            if gparent is None:
                destination = self._splitter
                position = 0
            else:
                gidx = gparent.indexOf(parent)
                parent.setParent(None)
                destination = gparent
                position = max(0, min(gidx, destination.count()))
            new_root = None

        destination.insertWidget(position, tile)
        for sibling in siblings:
            sibling.setParent(None)
            sibling.deleteLater()
        parent.deleteLater()

        if new_root is not None:
            self._root = new_root
        self._active = tile
        self._refresh_aliases()

    def _hide_all_drop_zones(self) -> None:
        for tile in self._leaves():
            tile.hide_drop_zone()

    def close_tile(self, tile: _Tile) -> bool:
        """Chiude un pannello spostando i suoi tab nel fratello.

        Il pannello che sopravvive è il fratello (con la sua posizione e le
        sue dimensioni): è il comportamento atteso quando si preme ✕ o
        Ctrl+Alt+W. Nessun documento viene chiuso, quindi non serve un
        prompt di salvataggio.
        """
        if tile is None or tile not in self._leaves() or len(self._leaves()) <= 1:
            return False
        parent, idx = self._find_parent(tile)
        if parent is None:
            return False
        sibling = parent.widget(1 - idx)
        sibling_leaves = self._leaves(sibling)
        if not sibling_leaves:
            return False
        destination = sibling_leaves[0]
        destination.tab_manager.transfer_all_from(tile.tab_manager)
        if not self._collapse_tile(tile):
            return False
        self.set_active_tile(destination)
        return True

    def unsplit(self) -> None:
        if self._active is not None:
            self.close_tile(self._active)

    def rotate_split(self) -> None:
        parent, _ = self._find_parent(self._active)
        if parent is None:
            # Nessuno split: crea il primo pannello nell'orientamento scelto,
            # senza ruotarlo subito nell'opposto.
            orientation = (SPLIT_SIDE_BY_SIDE
                           if self._active.width() >= self._active.height()
                           else SPLIT_TOP_BOTTOM)
            self.split_tile(self._active, orientation)
            return
        new = (SPLIT_TOP_BOTTOM if parent.orientation() == SPLIT_SIDE_BY_SIDE
               else SPLIT_SIDE_BY_SIDE)
        parent.setOrientation(new)
        QTimer.singleShot(0, lambda b=parent, o=new: self._balance(b, o))

    def is_split(self) -> bool:
        return len(self._leaves()) > 1

    def split_orientation(self) -> Qt.Orientation:
        parent, _ = self._find_parent(self._active)
        return parent.orientation() if parent is not None else self._splitter.orientation()

    # ── Spostamento tab tra tile ─────────────────────────────────────────────

    def register_tab_drag(self, tm, index: int) -> str | None:
        tile = self.tile_for_tab_manager(tm)
        widget = tm.widget(index)
        if tile is None or widget is None:
            return None
        token = uuid4().hex
        self._tab_drags[token] = (tile, widget)
        return token

    def unregister_tab_drag(self, token: str) -> None:
        self._tab_drags.pop(token, None)

    def move_tab(self, src: _Tile, dst: _Tile, widget, index: int = -1) -> None:
        src_tm = src.tab_manager
        try:
            old_index = src_tm.indexOf(widget)
        except RuntimeError:
            # Tile distrutto durante un drag (layout cambiato nel frattempo).
            return
        if old_index < 0:
            return
        if src is dst:
            if index < 0 or index == old_index:
                return
            if index > old_index:
                index -= 1
        meta = src_tm.detach_tab(old_index)
        if meta is None:
            return
        dst.tab_manager.attach_tab(meta, index)
        # Se era l'ultimo tab del pannello di partenza, chiude il pannello:
        # non deve restare un tab "senza_nome" vuoto come segno del passaggio.
        self._remove_empty_tile(src)
        self.set_active_tile(dst)

    def move_to_other_panel(self) -> None:
        tile = self._active
        if tile is None:
            return
        editor = tile.tab_manager.current_editor()
        widget = tile.tab_manager.currentWidget()
        if editor is None or widget is None:
            return
        siblings = self._siblings(tile)
        if siblings:
            dst = siblings[0]
        else:
            orientation = (SPLIT_SIDE_BY_SIDE if tile.width() >= tile.height()
                           else SPLIT_TOP_BOTTOM)
            dst = self.split_tile(tile, orientation)
            # Il pannello di partenza non deve sparire subito dopo: senza un
            # tab verrebbe rimosso e lo split appena creato si richiuderebbe.
            if tile.tab_manager.count() <= 1:
                tile.tab_manager.new_tab()
        self.move_tab(tile, dst, widget)

    # ── Drag & drop ──────────────────────────────────────────────────────────

    def _zone_at(self, tile: _Tile, position) -> str:
        rect = tile.rect()
        if rect.width() <= 0 or rect.height() <= 0:
            return ZONE_CENTER
        ratio = self._tiling_edge_ratio
        dx = position.x() / rect.width()
        dy = position.y() / rect.height()
        distances = {
            ZONE_LEFT: dx,
            ZONE_RIGHT: 1.0 - dx,
            ZONE_TOP: dy,
            ZONE_BOTTOM: 1.0 - dy,
        }
        nearest = min(distances, key=distances.get)
        if distances[nearest] < ratio:
            return nearest
        return ZONE_CENTER

    @staticmethod
    def _over_tab_bar(tile: _Tile, global_pos) -> bool:
        """True se il punto globale cade sulla striscia dei tab del tile."""
        bar = tile.tab_manager.tabBar()
        if bar is None or not bar.isVisible():
            return False
        return bar.rect().contains(bar.mapFromGlobal(global_pos))

    def _tile_at_global(self, global_pos) -> _Tile | None:
        """Tile visibile sotto una posizione globale dello schermo."""
        for tile in self._leaves():
            if not tile.isVisible() or tile.width() <= 0 or tile.height() <= 0:
                continue
            if tile.rect().contains(tile.mapFromGlobal(global_pos)):
                return tile
        return None

    @staticmethod
    def _event_positions_global(obj, event):
        """Posizione globale di un evento di drag, se il tipo la espone."""
        try:
            return event.globalPosition().toPoint()
        except AttributeError:
            pass
        try:
            return obj.mapToGlobal(event.position().toPoint())
        except Exception:
            return None

    def _is_special_editor_drop(self, editor, mime) -> bool:
        """Immagini LaTeX/Markdown e .tex interno: gestione storica dell'editor."""
        urls = [u for u in mime.urls() if u.isLocalFile()]
        if not urls:
            return False
        from pathlib import Path as _Path
        paths = [_Path(u.toLocalFile()) for u in urls]
        try:
            from ui.file_browser import FILEBROWSER_MIME
            internal = mime.hasFormat(FILEBROWSER_MIME)
        except Exception:
            internal = False
        language = str(getattr(editor, "_current_language", "")).lower()
        fp = getattr(editor, "file_path", None)
        is_latex = (language == "latex" or
                    bool(fp and fp.suffix.lower() in {".tex", ".ltx", ".latex"}))
        is_markdown = (language in {"markdown", "md"} or
                       bool(fp and fp.suffix.lower() in {".md", ".markdown"}))
        image_exts = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif",
                      ".tiff", ".webp", ".svg", ".pdf", ".eps"}
        if (is_latex or is_markdown) and any(p.suffix.lower() in image_exts for p in paths):
            return True
        if is_latex and internal and any(
                p.suffix.lower() in {".tex", ".ltx", ".latex"} for p in paths):
            return True
        return False

    def _tile_drop_event(self, tile: _Tile, obj, event) -> bool:
        from ui.tab_manager import TILING_TAB_MIME

        mime = event.mimeData()
        kind = event.type()
        drop_pos, global_pos = self._event_positions(tile, obj, event)
        # Con il tiling disattivato restano possibili spostamento e riordino
        # dei tab, ma un drop non crea mai un nuovo pannello.
        zone = (self._zone_at(tile, drop_pos) if self._tiling_enabled
                else ZONE_CENTER)
        # La striscia dei tab è nella fascia alta del tile: senza questo
        # controllo un drop su di essa verrebbe letto come ZONE_TOP e
        # creerebbe uno split invece di inserire/muovere il tab.
        if self._over_tab_bar(tile, global_pos):
            zone = ZONE_CENTER

        if mime.hasFormat(TILING_TAB_MIME):
            if kind == QEvent.Type.DragLeave:
                tile.hide_drop_zone()
                return False
            if kind == QEvent.Type.Drop:
                tile.hide_drop_zone()
                token = bytes(mime.data(TILING_TAB_MIME).data()).decode("utf-8", "replace")
                info = self._tab_drags.get(token)
                if info is None:
                    return False
                src, widget = info
                if zone == ZONE_CENTER:
                    bar = tile.tab_manager._tab_bar
                    index = bar.tabAt(bar.mapFromGlobal(global_pos))
                    if src is tile and index < 0:
                        # Drop nell'area di testo dello stesso pannello:
                        # non è un riordino, lascia l'ordine invariato.
                        event.acceptProposedAction()
                        return True
                    self.move_tab(src, tile, widget, index)
                else:
                    dst = self.split_tile(tile, _ZONE_ORIENTATION[zone])
                    self.move_tab(src, dst, widget)
                event.acceptProposedAction()
                return True
            tile.show_drop_zone(zone)
            event.acceptProposedAction()
            return True

        if not mime.hasUrls():
            return False

        editor = self._editor_for_widget(obj)
        if editor is None and isinstance(obj, _TileDropOverlay):
            editor = tile.tab_manager.current_editor()
        if editor is not None and self._is_special_editor_drop(editor, mime):
            return False

        if kind == QEvent.Type.DragLeave:
            tile.hide_drop_zone()
            return False

        if kind == QEvent.Type.Drop:
            tile.hide_drop_zone()
            paths = [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile()]
            win = self.window()
            if paths and hasattr(win, "open_files"):
                if zone == ZONE_CENTER:
                    win.open_files(paths, target_tile=tile, force_new=False)
                else:
                    self.split_tile(tile, _ZONE_ORIENTATION[zone], paths=paths)
            event.acceptProposedAction()
            return True

        tile.show_drop_zone(zone)
        event.acceptProposedAction()
        return True

    def _event_positions(self, tile: _Tile, obj, event):
        """Coordinate del drop nel sistema del tile e sullo schermo.

        Le coordinate native dell'evento sono relative al widget che lo
        riceve (viewport dell'editor, tab bar o MainWindow): vanno sempre
        convertite in coordinate del tile, altrimenti la zona di bordo
        risulterebbe sfalsata dell'altezza della tab bar.
        """
        try:
            raw = event.position()
            global_pos = obj.mapToGlobal(raw.toPoint())
            local = tile.mapFromGlobal(global_pos)
        except Exception:
            global_pos = tile.mapToGlobal(QPoint(0, 0))
            local = QPoint(0, 0)
        return local, global_pos

    # ── Sincronizzazione ──────────────────────────────────────────────────────

    def _rebuild_sync(self) -> None:
        if self._sync_rebuild_guard:
            return
        self._sync_rebuild_guard = True
        try:
            if self._sync_cursor:
                self.set_sync_cursor(True)
            if self._sync_zoom:
                self.set_sync_zoom(True)
        finally:
            self._sync_rebuild_guard = False

    def set_sync_cursor(self, enabled: bool) -> None:
        self._sync_cursor = enabled
        self._sync_scroll_guard = False
        for ed, slots in list(self._sync_connections.items()):
            cursor_slot, scroll_slot = slots
            try:
                ed.cursor_changed.disconnect(cursor_slot)
            except Exception:
                pass
            try:
                ed.verticalScrollBar().valueChanged.disconnect(scroll_slot)
            except Exception:
                pass
        self._sync_connections = {}
        if not enabled:
            return
        for tile in self._leaves():
            for ed in tile.tab_manager.all_editors():
                def cursor_slot(ln, col, e=ed):
                    return self._on_sync_cursor_from(e, ln, col)
                def scroll_slot(val, e=ed):
                    return self._on_sync_scroll_from(e, val)
                try:
                    ed.cursor_changed.connect(cursor_slot)
                    ed.verticalScrollBar().valueChanged.connect(scroll_slot)
                    self._sync_connections[ed] = (cursor_slot, scroll_slot)
                except Exception:
                    pass

    def set_sync_zoom(self, enabled: bool) -> None:
        self._sync_zoom = enabled
        self._sync_zoom_guard = False
        for ed, slot in list(self._sync_zoom_connections.items()):
            try:
                ed.zoom_changed.disconnect(slot)
            except Exception:
                pass
        self._sync_zoom_connections = {}
        if not enabled:
            return
        for tile in self._leaves():
            for ed in tile.tab_manager.all_editors():
                def slot(level, e=ed):
                    return self._on_sync_zoom_from(e, level)
                try:
                    ed.zoom_changed.connect(slot)
                    self._sync_zoom_connections[ed] = slot
                except Exception:
                    pass
        eds = [t.tab_manager.current_editor() for t in self._leaves()]
        if len(eds) > 1 and all(e is not None for e in eds):
            self._on_sync_zoom_from(eds[0], eds[0].zoom_level)

    def _sync_targets(self, sender_ed):
        tile = self.tile_for_editor(sender_ed)
        if tile is None:
            return []
        result = []
        for sibling in self._siblings(tile):
            ed = sibling.tab_manager.current_editor()
            if ed is not None and ed is not sender_ed:
                result.append(ed)
        return result

    def _on_sync_zoom_from(self, sender_ed, level: int) -> None:
        if self._sync_zoom_guard:
            return
        self._sync_zoom_guard = True
        try:
            for ed in self._sync_targets(sender_ed):
                ed.zoomTo(level)
        finally:
            self._sync_zoom_guard = False

    def _on_sync_cursor_from(self, sender_ed, line: int, col: int) -> None:
        for ed in self._sync_targets(sender_ed):
            line0 = max(0, min(line - 1, ed.lines() - 1))
            col0 = max(0, col - 1)
            ed.blockSignals(True)
            ed.setCursorPosition(line0, col0)
            ed.ensureLineVisible(line0)
            ed.blockSignals(False)

    def _on_sync_scroll_from(self, sender_ed, value: int) -> None:
        if self._sync_scroll_guard:
            return
        self._sync_scroll_guard = True
        try:
            for ed in self._sync_targets(sender_ed):
                ed.verticalScrollBar().setValue(value)
        finally:
            self._sync_scroll_guard = False

    # ── Connessioni pannelli ─────────────────────────────────────────────────

    def _connect_panel(self, tile: _Tile) -> None:
        tm = tile.tab_manager
        tm.current_editor_changed.connect(
            lambda ed, p=tile: self._on_panel_editor_changed(ed, p)
        )
        tm.tab_modified_changed.connect(self.tab_modified_changed)
        tm.tab_closed.connect(self.tab_closed)

    def _on_panel_editor_changed(self, editor, tile: _Tile) -> None:
        self._active = tile
        self._rebuild_sync()
        self.current_editor_changed.emit(editor)

    def _panels(self) -> list[_Tile]:
        return self._leaves()

    # ── Persistenza layout ───────────────────────────────────────────────────

    def layout_state(self) -> dict:
        def node_state(node):
            if isinstance(node, _Tile):
                return {"type": "leaf", "id": node.id}
            orientation = ("horizontal" if node.orientation() == SPLIT_SIDE_BY_SIDE
                           else "vertical")
            sizes = [round(v) for v in node.sizes()]
            result = {
                "type": "branch",
                "orientation": orientation,
                "children": [node_state(node.widget(i)) for i in range(node.count())],
            }
            if len(sizes) == 2 and all(s > 0 for s in sizes):
                result["sizes"] = sizes
            return result
        return node_state(self._root)

    def restore_layout(self, state: dict) -> None:
        def build(node_state):
            if not isinstance(node_state, dict):
                return self._new_tile()
            if node_state.get("type") == "leaf":
                return self._new_tile(str(node_state.get("id") or uuid4().hex))
            orientation = (SPLIT_TOP_BOTTOM if node_state.get("orientation") == "vertical"
                           else SPLIT_SIDE_BY_SIDE)
            children = [build(c) for c in node_state.get("children", [])[:2]]
            while len(children) < 2:
                children.append(self._new_tile())
            return _TileBranch(self, orientation, children[0], children[1],
                               node_state.get("sizes"))

        root = build(state)
        self._replace_root(root)
        # Le dimensioni dei QSplitter sono significative solo dopo il primo
        # layout: applicarle nel stesso tick verrebbero ricalcolate a zero.
        QTimer.singleShot(
            0, lambda r=root, s=state: self._apply_saved_sizes(r, s)
        )

    def _apply_saved_sizes(self, widget, state) -> None:
        if not isinstance(widget, _TileBranch) or not isinstance(state, dict):
            return
        try:
            sizes = state.get("sizes")
            if isinstance(sizes, list) and len(sizes) == 2:
                widget.setSizes([int(sizes[0]), int(sizes[1])])
            children = state.get("children", [])
            if isinstance(children, list):
                for i in range(min(widget.count(), len(children))):
                    self._apply_saved_sizes(widget.widget(i), children[i])
        except RuntimeError:
            # Layout sostituito prima che il timer differito scattasse.
            pass

    def active_tile_id(self) -> str | None:
        return self._active.id if self._active else None

    def set_active_tile_id(self, tile_id: str) -> None:
        for tile in self._leaves():
            if tile.id == tile_id:
                self.set_active_tile(tile)
                return
