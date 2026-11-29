"""Regressioni sulla persistenza del popup di completamento.

Il popup deve chiudersi quando non è più pertinente: Esc, frecce, click
nell'editor, cambio di riga, perdita del focus e timeout di inattività.
"""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLineEdit

from editor.editor_widget import EditorWidget


class CompletionDismissalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = EditorWidget()
        self.editor.resize(600, 400)
        self.editor.show()
        self.app.processEvents()

    def tearDown(self):
        self.editor._hide_user_list_popup()
        self.editor.deleteLater()
        self.app.processEvents()

    def _show(self, text: str = "pri", line: int = 0, col: int = 3):
        self.editor.setText(text)
        self.editor.setCursorPosition(line, col)
        EditorWidget.showUserList(self.editor, 30, ["print", "printf"])
        self.app.processEvents()
        self.assertIsNotNone(self.editor._user_list_popup)

    def test_escape_closes_popup_when_editor_has_focus(self):
        self._show()
        self.editor.setFocus()
        QApplication.sendEvent(
            self.editor,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape,
                      Qt.KeyboardModifier.NoModifier, ""),
        )
        self.assertIsNone(self.editor._user_list_popup)
        self.assertFalse(self.editor._user_list_timer.isActive())

    def test_arrow_key_closes_popup_when_editor_has_focus(self):
        self._show()
        self.editor.setFocus()
        QApplication.sendEvent(
            self.editor,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Left,
                      Qt.KeyboardModifier.NoModifier, ""),
        )
        self.assertIsNone(self.editor._user_list_popup)

    def test_escape_handled_by_focused_popup_emits_dismissal(self):
        self._show()
        popup = self.editor._user_list_popup
        dismissed = []
        self.editor.user_list_dismissed.connect(lambda: dismissed.append(1))
        QApplication.sendEvent(
            popup,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape,
                      Qt.KeyboardModifier.NoModifier, ""),
        )
        self.assertIsNone(self.editor._user_list_popup)
        self.assertEqual(dismissed, [1])

    def test_external_text_change_closes_popup(self):
        self._show("pri")
        self.editor.setText("testo cambiato")
        self.app.processEvents()
        self.assertIsNone(self.editor._user_list_popup)

    def test_timeout_does_not_suppress_future_completion(self):
        self._show()
        dismissed = []
        closed = []
        self.editor.user_list_dismissed.connect(lambda: dismissed.append(1))
        self.editor.user_list_closed.connect(lambda: closed.append(1))
        self.editor._on_user_list_timeout()
        self.assertIsNone(self.editor._user_list_popup)
        self.assertEqual(dismissed, [])
        self.assertEqual(closed, [1])

    def test_navigation_and_enter_work_without_popup_focus(self):
        self._show()
        self.editor.setFocus()
        popup = self.editor._user_list_popup
        QApplication.sendEvent(
            self.editor,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down,
                      Qt.KeyboardModifier.NoModifier, ""),
        )
        self.assertIs(self.editor._user_list_popup, popup)
        self.assertEqual(popup.currentRow(), 1)

        QApplication.sendEvent(
            self.editor,
            QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return,
                      Qt.KeyboardModifier.NoModifier, ""),
        )
        self.assertIsNone(self.editor._user_list_popup)

    def test_click_in_editor_closes_popup(self):
        self._show()
        QTest.mouseClick(self.editor.viewport(), Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertIsNone(self.editor._user_list_popup)

    def test_idle_timeout_closes_popup(self):
        self._show()
        self.assertTrue(self.editor._user_list_timer.isActive())
        self.editor._user_list_timer.timeout.emit()
        self.app.processEvents()
        self.assertIsNone(self.editor._user_list_popup)

    def test_moving_to_another_line_closes_popup(self):
        self._show("pri\nseconda riga")
        self.editor.setCursorPosition(1, 0)
        self.app.processEvents()
        self.assertIsNone(self.editor._user_list_popup)

    def test_focus_outside_editor_and_popup_closes_popup(self):
        self._show()
        other = QLineEdit()
        other.show()
        other.setFocus()
        self.app.processEvents()
        try:
            self.assertIsNone(self.editor._user_list_popup)
        finally:
            other.deleteLater()
            self.editor.setFocus()

    def test_showing_popup_keeps_focus_on_popup(self):
        self._show()
        # Il focus che passa dall'editor alla lista non deve chiuderla.
        self.assertIs(self.editor._user_list_popup, self.app.focusWidget())


if __name__ == "__main__":
    unittest.main()
