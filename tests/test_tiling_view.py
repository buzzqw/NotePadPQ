"""Test dell'editor tiling: albero dei pannelli, zone di drop e spostamento tab."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QApplication, QMainWindow, QWidget

from core.session import _valid_session, _valid_tiling_layout
from ui import named_sessions
from ui.split_view import (
    ZONE_BOTTOM,
    ZONE_CENTER,
    ZONE_LEFT,
    ZONE_RIGHT,
    ZONE_TOP,
    SplitViewManager,
    _TileDropOverlay,
)
from ui.tab_manager import TILING_TAB_MIME


class _FakeWindow(QMainWindow):
    """Finestra minimal per verificare le chiamate a open_files dal drop."""

    def __init__(self):
        super().__init__()
        self.opened = []

    def open_files(self, paths, *, target_tile=None, force_new=False):
        self.opened.append((list(paths), target_tile, force_new))

    def _on_file_changed_externally(self, editor, path):
        pass


class TilingViewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _manager(self):
        manager = SplitViewManager()
        self.addCleanup(manager.deleteLater)
        return manager

    def test_split_is_recursive(self):
        manager = self._manager()
        first = manager._active
        editor = manager.new_tab()
        editor.setText("primo")

        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        editor2 = manager.new_tab()
        editor2.setText("secondo")
        manager.split_tile(second, manager.SPLIT_TOP_BOTTOM)
        editor3 = manager.new_tab()
        editor3.setText("terzo")

        leaves = manager._leaves()
        self.assertEqual(len(leaves), 3)
        self.assertEqual(len({leaf.id for leaf in leaves}), 3)
        self.assertEqual(manager.count(), 3)
        self.assertIsInstance(manager._root, object)
        self.assertEqual(
            [ed.text() for ed in manager.all_editors()],
            ["primo", "secondo", "terzo"],
        )

    def test_drop_zones(self):
        manager = self._manager()
        tile = manager._active
        tile.resize(400, 200)
        cases = [
            (QPointF(10, 100), ZONE_LEFT),
            (QPointF(390, 100), ZONE_RIGHT),
            (QPointF(200, 5), ZONE_TOP),
            (QPointF(200, 195), ZONE_BOTTOM),
            (QPointF(200, 100), ZONE_CENTER),
        ]
        for point, expected in cases:
            self.assertEqual(manager._zone_at(tile, point), expected)

    def test_move_tab_between_tiles_preserves_editor(self):
        manager = self._manager()
        source = manager._active
        editor = manager.new_tab()
        editor.insert("undo me")
        watcher = editor._watcher
        widget = source.tab_manager.currentWidget()

        destination = manager.split_tile(source, manager.SPLIT_SIDE_BY_SIDE)
        manager.move_tab(source, destination, widget)

        self.assertIs(destination.tab_manager.current_editor(), editor)
        self.assertIs(editor._watcher, watcher)
        self.assertTrue(editor.isUndoAvailable())
        editor.undo()
        self.assertEqual(editor.text(), "")
        # Il pannello di partenza viene chiuso: nessun tab vuoto di riserva.
        self.assertEqual(len(manager._leaves()), 1)
        self.assertEqual(len(manager.all_editors()), 1)

    def test_merge_adopts_tabs_from_nested_branch(self):
        manager = self._manager()
        first = manager._active
        e1 = manager.new_tab()
        e1.setText("a")
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        e2 = manager.new_tab()
        e2.setText("b")
        manager.split_tile(second, manager.SPLIT_TOP_BOTTOM)
        e3 = manager.new_tab()
        e3.setText("c")

        manager.merge_tile(first)

        self.assertEqual(len(manager._leaves()), 1)
        self.assertEqual(sorted(ed.text() for ed in manager.all_editors()), ["a", "b", "c"])

    def test_layout_state_roundtrip(self):
        manager = self._manager()
        first = manager._active
        manager.new_tab()
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.new_tab()
        manager.split_tile(second, manager.SPLIT_TOP_BOTTOM)
        state = manager.layout_state()

        restored = self._manager()
        restored.restore_layout(state)
        self.assertEqual([t.id for t in restored._leaves()], [t.id for t in manager._leaves()])
        self.assertEqual(restored.layout_state()["type"], "branch")
        self.assertEqual(len(restored.layout_state()["children"]), 2)

    def test_session_layout_validation(self):
        good = {"layout": {"type": "branch", "orientation": "horizontal",
                           "children": [{"type": "leaf", "id": "a"},
                                        {"type": "leaf", "id": "b"}]}}
        self.assertTrue(_valid_session(good))
        self.assertFalse(_valid_session({"layout": {"type": "branch"}}))
        self.assertFalse(_valid_session({"layout": {"type": "leaf", "id": 3}}))

    def test_drop_overlay_is_child_and_covers_target_half(self):
        window = _FakeWindow()
        self.window = window
        manager = SplitViewManager(window)
        window.setCentralWidget(manager)
        window.resize(500, 300)
        window.show()
        QApplication.instance().processEvents()

        tile = manager._active
        editor = manager.new_tab()
        QApplication.instance().processEvents()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile("/tmp/dropped.txt")])
        # QDragEnterEvent vuole un QPoint (PyQt6 recenti rifiutano QPointF)
        edge = QPoint(tile.rect().width() - 5, tile.rect().height() // 2)
        event = QDragEnterEvent(
            edge, Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        QApplication.instance().sendEvent(editor.viewport(), event)

        overlay = tile._overlay
        self.assertTrue(overlay.isVisible())
        self.assertIs(overlay.parent(), tile)  # figlio del tile, non top-level
        self.assertEqual(overlay.geometry().width(), tile.rect().width() // 2)
        self.assertEqual(overlay.geometry().height(), tile.rect().height())
        self.assertEqual(overlay.geometry().left(), tile.rect().width() // 2)
        tile.hide_drop_zone()
        self.assertFalse(overlay.isVisible())

    def test_drop_overlay_dies_with_its_tile(self):
        manager = self._manager()
        manager.resize(500, 300)
        manager.show()
        QApplication.instance().processEvents()
        first = manager._active
        manager.new_tab()
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.new_tab()
        overlay = second._overlay

        manager.close_tile(second)
        QApplication.instance().sendPostedEvents(None, QEvent.Type.DeferredDelete)
        QApplication.instance().processEvents()

        self.assertTrue(sip.isdeleted(overlay))
        self.assertFalse(any(isinstance(w, _TileDropOverlay)
                             for w in QApplication.topLevelWidgets()))

    def test_center_drop_zone_preview_covers_whole_tile(self):
        manager = self._manager()
        manager.resize(500, 300)
        manager.show()
        QApplication.instance().processEvents()
        tile = manager._active
        tile.show_drop_zone(ZONE_CENTER)
        self.assertTrue(tile._overlay.isVisible())
        self.assertEqual(tile._overlay.geometry(), tile.rect())
        tile.hide_drop_zone()

    def test_closing_last_tab_removes_tile(self):
        manager = self._manager()
        first = manager._active
        manager.new_tab()
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.new_tab()

        second.tab_manager.close_current_tab()
        self.assertEqual(len(manager._leaves()), 1)
        self.assertIs(manager._active, first)
        self.assertEqual(manager.count(), 1)

        # L'ultimo tile rimane con un tab vuoto.
        first.tab_manager.close_current_tab()
        self.assertEqual(len(manager._leaves()), 1)
        self.assertEqual(manager._active.tab_manager.count(), 1)

    def test_file_drop_on_edge_splits_and_targets_new_tile(self):
        window = _FakeWindow()
        self.window = window  # mantiene vivo il genitore fino alla fine del test
        manager = SplitViewManager(window)
        window.setCentralWidget(manager)
        tile = manager._active
        tile.resize(400, 200)

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "dropped.txt"
            path.write_text("contenuto", encoding="utf-8")
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(path))])
            event = QDropEvent(
                QPointF(390, 100), Qt.DropAction.CopyAction, mime,
                Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            )
            manager._tile_drop_event(tile, tile, event)

        self.assertEqual(len(manager._leaves()), 2)
        self.assertEqual(len(window.opened), 1)
        paths, target, force_new = window.opened[0]
        self.assertEqual(paths[0].name, "dropped.txt")
        self.assertIs(target, manager._leaves()[1])
        self.assertTrue(force_new)

    def test_tab_drop_moves_existing_tab(self):
        manager = self._manager()
        source = manager._active
        editor = manager.new_tab()
        editor.setText("spostami")
        token = manager.register_tab_drag(source.tab_manager, 0)
        self.assertIsNotNone(token)

        target = manager.split_tile(source, manager.SPLIT_SIDE_BY_SIDE)
        target.resize(400, 200)
        mime = QMimeData()
        mime.setData(TILING_TAB_MIME, token.encode("utf-8"))
        event = QDropEvent(
            QPointF(390, 100), Qt.DropAction.MoveAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        manager._tile_drop_event(target, target, event)

        found = [ed for ed in manager.all_editors() if ed.text() == "spostami"]
        self.assertEqual(len(found), 1)
        self.assertIs(found[0], editor)
        # Il drop sul bordo destro del secondo tile crea un terzo pannello;
        # quello di partenza, rimasto vuoto, viene chiuso.
        self.assertEqual(len(manager._leaves()), 2)
        self.assertIs(manager.tile_for_editor(editor), manager._leaves()[-1])


    def _nested_manager(self):
        """Crea l'albero (A, (B, C)) e restituisce manager e pannelli."""
        manager = self._manager()
        first = manager._active
        e1 = manager.new_tab()
        e1.setText("A")
        e1.setModified(False)
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        e2 = manager.new_tab()
        e2.setText("B")
        e2.setModified(False)
        third = manager.split_tile(second, manager.SPLIT_TOP_BOTTOM)
        e3 = manager.new_tab()
        e3.setText("C")
        e3.setModified(False)
        return manager, first, second, third, e1, e2, e3

    def test_closing_last_tab_in_nested_tile_keeps_other_panels(self):
        manager, first, second, third, _e1, _e2, e3 = self._nested_manager()

        manager.set_active_tile(second)
        second.tab_manager.close_current_tab()

        # (A, (B, C)) deve diventare (A, C): il pannello C non va distrutto.
        self.assertEqual(len(manager._leaves()), 2)
        self.assertIs(manager.tile_for_editor(e3), third)
        self.assertNotIn(second, manager._leaves())
        self.assertEqual(sorted(ed.text() for ed in manager.all_editors()),
                         ["A", "C"])

    def test_moving_last_tab_out_of_nested_tile_keeps_layout(self):
        manager, first, second, third, _e1, e2, _e3 = self._nested_manager()
        widget = second.tab_manager.currentWidget()

        manager.move_tab(second, first, widget)

        self.assertEqual(len(manager._leaves()), 2)
        self.assertIs(manager.tile_for_editor(e2), first)
        self.assertIs(manager.tile_for_editor(_e3), third)
        self.assertEqual(sorted(ed.text() for ed in manager.all_editors()),
                         ["A", "B", "C"])

    def test_close_tile_moves_tabs_into_surviving_sibling(self):
        manager = self._manager()
        first = manager._active
        e1 = manager.new_tab()
        e1.setText("A")
        e1.setModified(False)
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        e2 = manager.new_tab()
        e2.setText("B")
        e2.setModified(False)

        self.assertTrue(manager.close_tile(second))

        self.assertEqual(manager._leaves(), [first])
        self.assertIs(manager._active, first)
        self.assertIs(manager.tile_for_editor(e2), first)
        self.assertEqual(sorted(ed.text() for ed in manager.all_editors()),
                         ["A", "B"])

    def test_rotate_on_single_panel_uses_chosen_orientation(self):
        manager = self._manager()
        first = manager._active
        manager.new_tab()
        expected = (manager.SPLIT_SIDE_BY_SIDE
                    if first.width() >= first.height()
                    else manager.SPLIT_TOP_BOTTOM)

        manager.rotate_split()

        parent, _ = manager._find_parent(first)
        self.assertIsNotNone(parent)
        self.assertEqual(parent.orientation(), expected)

    def test_tiling_disabled_still_moves_tabs(self):
        manager = self._manager()
        first = manager._active
        e1 = manager.new_tab()
        e1.setText("muovimi")
        e1.setModified(False)
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.new_tab()
        token = manager.register_tab_drag(first.tab_manager, 0)
        self.assertIsNotNone(token)

        manager._tiling_enabled = False
        second.resize(400, 200)
        mime = QMimeData()
        mime.setData(TILING_TAB_MIME, token.encode("utf-8"))
        event = QDropEvent(
            QPointF(390, 100), Qt.DropAction.MoveAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        manager._tile_drop_event(second, second, event)

        # Nessun nuovo pannello: il drop sul bordo si comporta come il centro.
        self.assertEqual(len(manager._leaves()), 1)
        self.assertIs(manager.tile_for_editor(e1), second)

    def test_drop_on_tab_bar_moves_tab_instead_of_splitting(self):
        window = _FakeWindow()
        self.window = window
        manager = SplitViewManager(window)
        window.setCentralWidget(manager)
        window.resize(600, 400)
        window.show()
        QApplication.instance().processEvents()

        first = manager._active
        editor = manager.new_tab()
        editor.setText("tab")
        editor.setModified(False)
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.new_tab()
        QApplication.instance().processEvents()

        token = manager.register_tab_drag(first.tab_manager, 0)
        bar = second.tab_manager.tabBar()
        mime = QMimeData()
        mime.setData(TILING_TAB_MIME, token.encode("utf-8"))
        event = QDropEvent(
            QPointF(bar.rect().center()), Qt.DropAction.MoveAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        manager._tile_drop_event(second, bar, event)

        # Il drop sulla striscia dei tab non deve creare un terzo pannello.
        self.assertEqual(len(manager._leaves()), 1)
        self.assertIs(manager.tile_for_editor(editor), second)

    def test_custom_tab_signal_not_duplicated_on_move(self):
        class _FakeCustom(QWidget):
            modified_changed = pyqtSignal(bool)

            def __init__(self):
                super().__init__()
                self.file_path = None

            def is_modified(self):
                return False

        manager = self._manager()
        first = manager._active
        manager.new_tab()
        widget = _FakeCustom()
        first.tab_manager.add_spreadsheet_tab(widget, "foglio")
        self.assertEqual(widget.receivers(widget.modified_changed), 1)

        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.move_tab(first, second, widget)
        self.assertEqual(widget.receivers(widget.modified_changed), 1)

        third = manager.split_tile(second, manager.SPLIT_TOP_BOTTOM)
        manager.move_tab(second, third, widget)
        self.assertEqual(widget.receivers(widget.modified_changed), 1)

    def test_activating_empty_tile_emits_none(self):
        manager = self._manager()
        first = manager._active
        manager.new_tab()
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        received = []
        manager.current_editor_changed.connect(received.append)

        manager.set_active_tile(second)

        self.assertEqual(received, [None])

    def test_activate_path_selects_tab_in_its_own_panel(self):
        window = _FakeWindow()
        self.window = window
        manager = SplitViewManager(window)
        window.setCentralWidget(manager)
        first = manager._active
        with TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "one.txt"
            p1.write_text("uno", encoding="utf-8")
            editor1 = manager.new_tab(path=p1)
            manager.new_tab()
            second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
            manager.new_tab()
            # L'editor del primo tile non è attivo: activate_path deve
            # attivare il tile giusto, non applicare l'indice al tile attivo.
            manager.set_active_tile(second)
            self.assertTrue(manager.activate_path(p1))

        self.assertIs(manager.tile_for_editor(editor1), first)
        self.assertIs(manager._active, first)
        self.assertEqual(first.tab_manager.current_editor(), editor1)

    def test_compact_empty_tiles(self):
        manager = self._manager()
        first = manager._active
        manager.new_tab()
        second = manager.split_tile(first, manager.SPLIT_SIDE_BY_SIDE)
        manager.split_tile(second, manager.SPLIT_TOP_BOTTOM)
        self.assertEqual(len(manager._leaves()), 3)

        manager.compact_empty_tiles()

        self.assertEqual(len(manager._leaves()), 1)
        self.assertEqual(manager._active.tab_manager.count(), 1)

    def test_named_session_load_cancel_keeps_current_layout(self):
        manager = self._manager()
        window = _FakeWindow()
        window._tab_manager = manager
        data = {
            "tabs": [],
            "layout": {"type": "leaf", "id": "only"},
            "current_tile": "only",
        }
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "sess.json").write_text(
                json.dumps(data), encoding="utf-8"
            )
            with (
                patch.object(named_sessions, "_sessions_dir",
                             return_value=Path(tmp)),
                patch.object(manager, "close_all_tabs", return_value=False),
                patch.object(manager, "restore_layout") as restore,
            ):
                self.assertIsNone(
                    named_sessions.load_named_session("sess", window)
                )
                restore.assert_not_called()

    def test_named_session_load_replaces_layout_after_close(self):
        manager = self._manager()
        window = _FakeWindow()
        window._tab_manager = manager
        data = {
            "tabs": [],
            "layout": {"type": "leaf", "id": "only"},
        }
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "sess.json").write_text(
                json.dumps(data), encoding="utf-8"
            )
            with (
                patch.object(named_sessions, "_sessions_dir",
                             return_value=Path(tmp)),
                patch.object(manager, "close_all_tabs", return_value=True),
                patch.object(manager, "restore_layout") as restore,
            ):
                self.assertTrue(
                    named_sessions.load_named_session("sess", window)
                )
                restore.assert_called_once_with(data["layout"])

    def test_layout_validation_rejects_too_deep_and_bad_sizes(self):
        node = {"type": "leaf"}
        for _ in range(40):
            node = {"type": "branch", "orientation": "horizontal",
                    "children": [node, {"type": "leaf"}]}
        self.assertFalse(_valid_tiling_layout(node))
        self.assertFalse(_valid_tiling_layout({
            "type": "branch", "orientation": "horizontal",
            "sizes": [100], "children": [{"type": "leaf"}, {"type": "leaf"}],
        }))


if __name__ == "__main__":
    unittest.main()
