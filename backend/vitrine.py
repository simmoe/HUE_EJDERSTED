"""Display-cabinet light (Vitrine M5 Atom) at Ejderstedgade, home profile only.

The M5 listens on the private broker (TLS only; port 1883 on that name is the
school broker, so never use it). Commands go to ``hjem/vitrine`` as one word
(levende, fast, puls, flimmer, sluk) or JSON ``{"cmd": "styrke", "value": n}``.
The board keeps its choice across restarts and publishes a retained JSON status
on ``hjem/vitrine/status`` (last will ``{"online": false}``).
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
from typing import Any, Callable

import gate_light

BROKER = "mqtt-privat.nextservices.dk"
PORT = 8883
TOPIC = "hjem/vitrine"
STATUS_TOPIC = "hjem/vitrine/status"
MODES = ("levende", "fast", "puls", "flimmer", "sluk")
# Older app versions called "fast" "glød"; the board still accepts both.
ALIASES = {"glød": "fast"}


def _connect(client: bytes, keepalive: int, timeout: float) -> ssl.SSLSocket:
    raw = socket.create_connection((BROKER, PORT), timeout=timeout)
    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=BROKER)
    sock.settimeout(timeout)
    connect = (
        b"\x00\x04MQTT\x04\x02"
        + keepalive.to_bytes(2, "big")
        + len(client).to_bytes(2, "big")
        + client
    )
    sock.sendall(gate_light._packet(0x10, connect))
    ack = sock.recv(4)
    if len(ack) < 4 or ack[0] != 0x20 or ack[3] != 0:
        sock.close()
        raise OSError("mqtt refused the connection")
    return sock


def command_payload(cmd: str, value: Any = None) -> str:
    """Validate a kiosk command and return the MQTT payload. Raises ValueError."""
    word = str(cmd or "").strip().lower()
    word = ALIASES.get(word, word)
    if word in MODES:
        return word
    if word == "styrke":
        level = int(value)
        if not 0 <= level <= 100:
            raise ValueError("value")
        return json.dumps({"cmd": "styrke", "value": level})
    raise ValueError("cmd")


def publish(payload: str) -> None:
    sock = _connect(b"hue-vitrine", 15, 5)
    try:
        topic = TOPIC.encode()
        body = len(topic).to_bytes(2, "big") + topic + payload.encode()
        sock.sendall(gate_light._packet(0x30, body))
        sock.sendall(b"\xe0\x00")
    finally:
        sock.close()


def parse_status(raw: bytes | str) -> dict[str, Any]:
    """Reduce the board's status JSON to what the kiosk shows."""
    try:
        data = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    level = state.get("level")
    mode = ALIASES.get(state.get("mode"), state.get("mode"))
    return {
        "online": data.get("online") is True,
        "mode": mode if mode in MODES else None,
        "level": level if isinstance(level, int) else None,
    }


def start_status_watch(
    on_status: Callable[[dict[str, Any]], None],
    stop: threading.Event,
) -> threading.Thread:
    """Daemon thread: follow the retained status topic, reconnecting on errors."""

    def loop() -> None:
        while not stop.is_set():
            sock = None
            try:
                sock = _connect(b"hue-vitrine-watch", 30, 8)
                topic = STATUS_TOPIC.encode()
                subscribe = b"\x00\x01" + len(topic).to_bytes(2, "big") + topic + b"\x00"
                sock.sendall(gate_light._packet(0x82, subscribe))
                sock.settimeout(45)
                gate_light._drain_watch(sock, lambda p: on_status(parse_status(p)), stop)
            except Exception as exc:
                print(f"[vitrine] mqtt watch: {exc}", flush=True)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            stop.wait(5)

    thread = threading.Thread(target=loop, name="vitrine-mqtt", daemon=True)
    thread.start()
    return thread
