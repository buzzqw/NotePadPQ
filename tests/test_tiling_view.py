"""Test dell'editor tiling: albero dei pannelli, zone di drop e spostamento tab."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtWidgets import QApplication, QMainWindow

from core.session import _valid_session
from ui.split_view import (
    ZONE_BOTTOM,
    ZONE_CENTER,
    ZONE_LEFT,
    ZONE_RIGHT,
    ZONE_TOP,
    SplitViewManager,
)
from ui.tab_manager import TILING_TAB_MIME


class _FakeWindow(QMainWindow):
    """Finestra minimal per verificare le chiamate a open_files dal drop."""

    def __init__(self):
        super().__init__()
        self.opened = []

    def open_files(self, paths, *, target_tile=None, force_new=False):
        self.opened.append((list(paths), target_tile, force_new))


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

    def test_drop_overlay_is_top_level_and_covers_target_half(self):
        window = _FakeWindow()
        self.window = window
        manager = SplitViewManager(window)
        window.setCentralWidget(manager)
        manager.resize(400, 200)
        manager.show()
        QApplication.instance().processEvents()

        tile = manager._active
        editor = manager.new_tab()
        QApplication.instance().processEvents()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile("/tmp/dropped.txt")])
        edge = QPointF(tile.rect().width() - 5, tile.rect().height() // 2)
        event = QDragEnterEvent(
            edge, Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        QApplication.instance().sendEvent(editor.viewport(), event)

        overlay = tile._overlay
        self.assertTrue(overlay.isVisible())
        self.assertIsNone(overlay.parent())  # finestra sovrapposta, non figlia
        self.assertEqual(overlay.geometry().width(), tile.rect().width() // 2)
        self.assertEqual(overlay.geometry().height(), tile.rect().height())
        self.assertEqual(overlay.geometry().left(), tile.mapToGlobal(QPoint(0, 0)).x()
                         + tile.rect().width() // 2)
        tile.hide_drop_zone()
        self.assertFalse(overlay.isVisible())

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


if __name__ == "__main__":
    unittest.main()
