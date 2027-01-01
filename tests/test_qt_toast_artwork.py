# SPDX-License-Identifier: GPL-3.0-only
"""Exercise real Qt network replies and image decoding offscreen."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import locale
import threading

import pytest


def test_native_toast_http_artwork(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication, QLabel

    from relaytv_app.qt_shell_widgets import _NativeToastLayer

    class Artwork(BaseHTTPRequestHandler):
        def do_GET(self):
            # Even the error response carries a decodable image.
            self.send_response(200 if self.path == "/ok" else 404)
            self.end_headers()
            self.wfile.write(b"P6\n1 1\n255\n\xff\x00\x00")

    app = QApplication.instance() or QApplication([])
    locale.setlocale(locale.LC_NUMERIC, "C")
    with HTTPServer(("127.0.0.1", 0), Artwork) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        try:
            layer = _NativeToastLayer(None, overlay_url=f"http://127.0.0.1:{server.server_port}")
            for path, expected in [("/ok", True), ("/missing", False)]:
                label = QLabel(layer)
                loop = QEventLoop()
                layer._load_image(label, path)
                (reply,) = layer._replies
                reply.finished.connect(loop.quit)
                QTimer.singleShot(5000, loop.quit)
                loop.exec()
                assert not layer._replies
                assert (not label.pixmap().isNull()) is expected
            layer.deleteLater()
            app.processEvents()
        finally:
            server.shutdown()
            worker.join()
