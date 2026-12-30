# SteaMidra - Steam game setup and manifest tool (SFF)
# Copyright (c) 2025-2026 Midrag (https://github.com/Midrags)
#
# This file is part of SteaMidra.
#
# SteaMidra is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# SteaMidra is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with SteaMidra.  If not, see <https://www.gnu.org/licenses/>.

"""Tiny stdlib-only WebSocket + Chrome DevTools Protocol client.

Steam's embedded browser exposes a local CDP endpoint when the
``.cef-enable-remote-debugging`` marker exists in the Steam root.  We only
need plain ``ws://127.0.0.1:8080/devtools/page/<id>`` connections and
``Runtime.evaluate`` commands, so a small self-contained client avoids
adding another runtime dependency to the PyInstaller/AppImage builds.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
from typing import Any
from urllib.parse import urlsplit


class CdpError(RuntimeError):
    pass


class WebSocketClosed(CdpError):
    pass


class MiniWebSocket:
    def __init__(self, url: str, *, timeout: float = 5.0, origin: str | None = None):
        parts = urlsplit(url)
        if parts.scheme != "ws":
            raise CdpError(f"Unsupported websocket scheme: {parts.scheme}")
        host = parts.hostname or "127.0.0.1"
        port = parts.port or 80
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query

        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._closed = False
        self._url = url

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if origin:
            lines.append(f"Origin: {origin}")
        request = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        self._sock.sendall(request)

        header = self._read_until(b"\r\n\r\n", timeout)
        status_line = header.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
        if " 101 " not in status_line and not status_line.endswith(" 101"):
            raise CdpError(f"WebSocket upgrade failed: {status_line}")
        headers = {}
        for raw_line in header.split(b"\r\n")[1:]:
            if b":" in raw_line:
                k, v = raw_line.split(b":", 1)
                headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        accept = headers.get("sec-websocket-accept")
        if accept and accept != expected:
            raise CdpError("WebSocket handshake accept mismatch")

    def _read_until(self, marker: bytes, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while marker not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out reading websocket handshake")
            self._sock.settimeout(max(0.05, remaining))
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketClosed("connection closed during handshake")
            self._buf.extend(chunk)
        idx = self._buf.index(marker) + len(marker)
        out = bytes(self._buf[:idx])
        del self._buf[:idx]
        return out

    def _read_exact(self, count: int, timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while len(self._buf) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out reading websocket frame")
            self._sock.settimeout(max(0.05, remaining))
            try:
                chunk = self._sock.recv(max(4096, count - len(self._buf)))
            except socket.timeout:
                raise TimeoutError("timed out reading websocket frame")
            if not chunk:
                self._closed = True
                raise WebSocketClosed("websocket closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:count])
        del self._buf[:count]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._closed:
            raise WebSocketClosed("websocket is closed")
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        try:
            self._sock.sendall(bytes(header) + masked)
        except OSError as exc:
            self._closed = True
            raise WebSocketClosed(str(exc))

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_pong(self, payload: bytes = b"") -> None:
        self._send_frame(0xA, payload)

    def recv_text(self, timeout: float = 5.0) -> str:
        deadline = time.monotonic() + timeout
        fragments: list[bytes] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for websocket message")
            hdr = self._read_exact(2, remaining)
            b0, b1 = hdr[0], hdr[1]
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, timeout))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, timeout))[0]
            mask = self._read_exact(4, timeout) if masked else None
            payload = self._read_exact(length, timeout) if length else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

            if opcode == 0x9:  # ping
                try:
                    self.send_pong(payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                self._closed = True
                raise WebSocketClosed("websocket closed")
            if opcode in (0x1, 0x2):
                fragments = [payload]
            elif opcode == 0x0:
                fragments.append(payload)
            else:
                continue
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._closed:
            try:
                self._sock.close()
            except Exception:
                pass
            return
        self._closed = True
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


class CdpClient:
    """Small CDP client wrapping ``Runtime.evaluate`` calls."""

    def __init__(self, ws_url: str, *, timeout: float = 5.0, origin: str | None = None):
        self.ws = MiniWebSocket(ws_url, timeout=timeout, origin=origin)
        self._next_id = 0
        self._timeout = timeout

    def close(self) -> None:
        self.ws.close()

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        payload = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        self.ws.send_text(json.dumps(payload))
        deadline = time.monotonic() + (timeout or self._timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP call {method} timed out")
            raw = self.ws.recv_text(timeout=remaining)
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise CdpError(str(msg.get("error")))
            return msg.get("result") or {}

    def evaluate(self, expression: str, *, timeout: float | None = None) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": False,
            },
            timeout=timeout,
        )
        if result.get("exceptionDetails"):
            details = result.get("exceptionDetails") or {}
            exc = details.get("exception") or {}
            raise CdpError(str(exc.get("description") or details.get("text") or "JS exception"))
        inner = result.get("result") or {}
        return inner.get("value")
