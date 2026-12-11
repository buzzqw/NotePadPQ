"""Selezione testo nel PDF (viewer fitz): drag -> clipboard, entrambe le modalità."""

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_APP = None


def _app():
    global _APP
    from PyQt6.QtWidgets import QApplication
    if QApplication.instance() is None:
        _APP = QApplication([])
    return QApplication.instance()


def _settle(app, seconds=2.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.02)


def _drag(app, widget, x0, y0, x1, y1):
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from PyQt6.QtGui import QMouseEvent

    def send(etype, x, y):
        buttons = (Qt.MouseButton.NoButton
                   if etype == QEvent.Type.MouseButtonRelease
                   else Qt.MouseButton.LeftButton)
        ev = QMouseEvent(etype, QPointF(x, y), QPointF(x, y),
                         Qt.MouseButton.LeftButton, buttons,
                         Qt.KeyboardModifier.NoModifier)
        app.sendEvent(widget, ev)

    send(QEvent.Type.MouseButtonPress, x0, y0)
    app.processEvents()
    for frac in (0.25, 0.5, 0.75):
        send(QEvent.Type.MouseMove,
             int(x0 + (x1 - x0) * frac), int(y0 + (y1 - y0) * frac))
        app.processEvents()
    send(QEvent.Type.MouseButtonRelease, x1, y1)
    app.processEvents()


class PdfTextSelectionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import fitz  # noqa: F401
        except Exception:
            raise unittest.SkipTest("PyMuPDF non disponibile")
        cls.app = _app()
        cls._tmp = tempfile.mkdtemp(prefix="npq-pdfsel-")
        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 150), "Hello selection world", fontsize=16)
        cls.pdf_path = str(Path(cls._tmp) / "sel.pdf")
        doc.save(cls.pdf_path)
        doc.close()

    def _panel(self):
        from ui.preview_panel import PreviewPanel
        panel = PreviewPanel()
        panel.show()
        panel.resize(900, 700)
        panel.set_pdf_path(self.pdf_path)
        return panel

    def test_single_page_drag_copies_text(self):
        panel = self._panel()
        try:
            panel._pdf_toggle_continuous(False)
            _settle(self.app, 0.3)
            panel._pdf_show_page()
            _settle(self.app, 2.0)
            pix = panel._pdf_lbl_img.pixmap()
            self.assertIsNotNone(pix)
            # Area del testo: pt x 72..300, y ~140..160 -> pixel a zoom 1.5
            z = panel._pdf_zoom
            _drag(self.app, panel._pdf_lbl_img,
                  int(60 * z), int(135 * z), int(320 * z), int(165 * z))
            self.assertIn("Hello", self.app.clipboard().text())
        finally:
            panel.close()

    def test_continuous_drag_copies_text(self):
        panel = self._panel()
        try:
            panel._pdf_toggle_continuous(True)
            _settle(self.app, 2.0)
            page0 = panel._pdf_cont_page_labels[0]
            self.assertIsNotNone(page0.pixmap())
            z = panel._pdf_zoom
            x0 = page0.left + int(60 * z)
            y0 = page0.top + int(135 * z)
            _drag(self.app, panel._pdf_cont_container,
                  x0, y0, x0 + int(260 * z), y0 + int(30 * z))
            _settle(self.app, 0.5)
            self.assertIn("Hello", self.app.clipboard().text())
        finally:
            panel.close()


if __name__ == "__main__":
    unittest.main()
