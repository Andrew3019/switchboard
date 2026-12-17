"""The server half of a WebSocket (RFC 6455), and one herdr terminal carried over it."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import subprocess
import threading
from typing import Any, BinaryIO, Callable, Optional

from .herdr import HerdrError

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 4 * 1024 * 1024
WATCH_SIZE_EVERY = 3
_watched: set["subprocess.Popen[bytes]"] = set()
TEXT, BINARY, CLOSE, PING, PONG = 1, 2, 8, 9, 10


def accept(key: str) -> str:
    """The answer to a handshake's `Sec-WebSocket-Key`."""
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


class Socket:
    """An open WebSocket. Several threads may send; one reads."""

    def __init__(self, rfile: BinaryIO, wfile: BinaryIO):
        self.rfile, self.wfile = rfile, wfile
        self.lock = threading.Lock()
        self.closed = False

    def send(self, op: int, data: bytes) -> None:
        n = len(data)
        size = bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n < 65536 \
            else b"\x7f" + struct.pack(">Q", n)
        with self.lock:
            if self.closed:
                return
            self.closed = op == CLOSE
            self.wfile.write(bytes([0x80 | op]) + size + data)
            self.wfile.flush()

    def say(self, message: dict) -> None:
        self.send(TEXT, json.dumps(message).encode())

    def _exactly(self, n: int) -> bytes:
        data = self.rfile.read(n)
        if len(data) < n:
            raise ConnectionError("the browser went away")
        return data

    def receive(self) -> Optional[bytes]:
        """The next message, or None once the browser closes the connection."""
        whole = b""
        while True:
            first, second = self._exactly(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._exactly(2))[0]
            elif size == 127:
                size = struct.unpack(">Q", self._exactly(8))[0]
            if not second & 0x80 or size + len(whole) > MAX_MESSAGE:
                raise ConnectionError("a frame that is unmasked or too big")
            mask, data = self._exactly(4), self._exactly(size)
            data = (int.from_bytes(data, "big") ^ int.from_bytes(
                (mask * (size // 4 + 1))[:size], "big")).to_bytes(size, "big")
            op = first & 0x0F
            if op == CLOSE:
                self.send(CLOSE, data[:2])
                return None
            if op == PING:
                self.send(PONG, data)
            elif op != PONG:
                whole += data
                if first & 0x80:
                    return whole


def _command(message: Any, wraps_paste: Callable[[], bool]) -> Optional[dict]:
    """What the browser may ask of a terminal, as herdr's own command, or None."""
    kind = message.get("type")
    if kind in ("input", "paste") and isinstance(text := message.get("text"), str):
        if kind == "paste":
            text = text.replace("\r\n", "\r").replace("\n", "\r")
            text = text.replace("\x1b", "").replace("\x9b", "")
            if wraps_paste():
                text = f"\x1b[200~{text}\x1b[201~"
        return {"type": "terminal.input", "text": text}
    if kind == "resize":
        return {"type": "terminal.resize", "cols": int(message["cols"]),
                "rows": int(message["rows"])}
    if kind == "scroll" and message.get("direction") in ("up", "down"):
        return {"type": "terminal.scroll", "direction": message["direction"],
                "lines": int(message["lines"])}
    return None


def _show(ws: Socket, herdr: "subprocess.Popen[bytes]") -> None:
    """Send the browser what herdr draws, and why it ended."""
    reason = "herdr stopped"
    try:
        for line in herdr.stdout:
            said = json.loads(line)
            if said["type"] == "terminal.frame":
                ws.send(BINARY, base64.b64decode(said["bytes"]))
            elif said["type"] == "terminal.closed":
                reason = said.get("reason") or reason
        ws.say({"type": "closed", "reason": reason})
        ws.send(CLOSE, struct.pack(">H", 1000))
    except OSError:
        pass


def watch(ws: Socket, herdr: "subprocess.Popen[bytes]", size: tuple[int, int],
          size_now: Callable[[], Optional[tuple[int, int]]]) -> None:
    """Show one terminal at its own `size` and pass nothing to it. Ends when that size changes."""
    _watched.add(herdr)
    left = threading.Event()

    def resized() -> None:
        while not left.wait(WATCH_SIZE_EVERY):
            try:
                if (now := size_now()) and now != size:
                    ws.say({"type": "closed", "reason": "resized"})
                    return ws.send(CLOSE, struct.pack(">H", 1000))
            except (OSError, HerdrError):
                return

    try:
        ws.say({"type": "size", "cols": size[0], "rows": size[1]})
        threading.Thread(target=_show, args=(ws, herdr), daemon=True).start()
        threading.Thread(target=resized, daemon=True).start()
        while ws.receive() is not None:
            pass
    except (OSError, ValueError):
        pass
    finally:
        left.set()
        _watched.discard(herdr)
        herdr.terminate()
        herdr.wait()


def stop_watching() -> None:
    """End every `watch`. herdr's side outlives this process otherwise."""
    for herdr in list(_watched):
        herdr.terminate()


def carry(ws: Socket, herdr: "subprocess.Popen[bytes]", wraps_paste: Callable[[], bool]) -> None:
    """Pass one terminal between the browser and herdr until either side ends it."""
    shown = threading.Thread(target=_show, args=(ws, herdr), daemon=True)
    shown.start()
    try:
        while (raw := ws.receive()) is not None:
            if command := _command(json.loads(raw), wraps_paste):
                herdr.stdin.write(json.dumps(command).encode() + b"\n")
                herdr.stdin.flush()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    finally:
        try:
            herdr.stdin.close()
        except OSError:
            pass
        try:
            herdr.wait(timeout=5)
        except subprocess.TimeoutExpired:
            herdr.terminate()
            herdr.wait()
        shown.join(timeout=5)
