# SPDX-License-Identifier: GPL-3.0-only
"""One asynchronous request lane per visible Qt playback dock."""

import json
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest


class PlaybackClient:
    def __init__(self, parent, snapshot_url, action_url, token_file):
        self.net = QNetworkAccessManager(parent)
        self.net.setProxy(QNetworkProxy(QNetworkProxy.NoProxy))
        self.snapshot_url = snapshot_url
        self.action_url = action_url
        self.token_file = token_file
        self.reply = None
        self.action = ""
        self.discovering = False

    def cancel(self):
        # abort() may emit finished synchronously. Retire the reply first.
        reply, self.reply = self.reply, None
        self.action = ""
        self.discovering = False
        if reply is not None:
            reply.abort()

    def request(self, callback, *, body=None, discover=False):
        action = body["action"] if body else ""
        if self.reply is not None:
            if self.action or (not action and (not discover or self.discovering)):
                return False
            # A pre-command snapshot must never overwrite its acknowledgement.
            self.cancel()
        try:
            token = Path(self.token_file).read_bytes().strip()
        except OSError:
            return False
        if not token or b"\r" in token or b"\n" in token:
            return False
        url = QUrl(self.action_url if action else self.snapshot_url)
        if discover:
            url.setQuery("discover_tracks=1")
        request = QNetworkRequest(url)
        request.setAttribute(
            QNetworkRequest.RedirectPolicyAttribute, QNetworkRequest.ManualRedirectPolicy
        )
        request.setRawHeader(b"X-RelayTV-Control-Token", token)
        if action:
            slow = action in {"next", "select_audio", "select_subtitle"}
            request.setTransferTimeout(12000 if slow else 4000)
            request.setRawHeader(b"Content-Type", b"application/json")
            reply = self.net.post(request, json.dumps(body).encode())
        else:
            request.setTransferTimeout(6500 if discover else 3000)
            reply = self.net.get(request)
        self.reply = reply
        self.action = action
        self.discovering = discover

        def finished():
            reply.deleteLater()
            if self.reply is not reply:
                return
            self.reply = None
            self.action = ""
            self.discovering = False
            status = reply.attribute(QNetworkRequest.HttpStatusCodeAttribute)
            data = {}
            if status == 200 and reply.error() == reply.NetworkError.NoError:
                try:
                    data = json.loads(bytes(reply.readAll()))
                except ValueError:
                    pass
            callback(status, data if isinstance(data, dict) else {})

        reply.finished.connect(finished)
        return True
