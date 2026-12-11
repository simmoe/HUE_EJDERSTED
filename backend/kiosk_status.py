"""Kiosk tablet heartbeat. Pi probes ADB and PATCHes Firestore.

Latest: ``ejdersted/kiosk_{site}`` on the hub's Firebase project (same REST
path as fossibot_garden). GET /api/kiosk/status is the fast local copy.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

import fossibot_log
import kiosk_battery

DOC = "ejdersted/kiosk_{site}"
INTERVAL_S = 60.0
FIXED_PORT = 5555
# Wireless debugging listens on a random port in this range after each toggle.
DEBUG_PORTS = range(30000, 50000)

_cache: dict[str, Any] = {"adb": False, "error": "not probed"}


def cached() -> dict[str, Any]:
    return dict(_cache)


def probe(serial: str, *, now: datetime | None = None, search: bool = True) -> dict[str, Any]:
    stamp = now or datetime.now(tz=timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    ts = stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if not serial:
        return {"ts": ts, "adb": False, "serial": "", "error": "no serial"}
    connect = _run(["adb", "connect", serial], timeout=5.0)
    state = _run(["adb", "-s", serial, "get-state"], timeout=5.0)
    adb = (state.get("out") or "").strip() == "device"
    if not adb and search:
        found = recover(serial.rsplit(":", 1)[0])
        if found:
            serial, adb, state = found, True, {"out": "device"}
    bat = kiosk_battery.read_via_adb(serial) if adb else None
    error = ""
    if not adb:
        error = (state.get("err") or connect.get("err") or state.get("out") or "unreachable")[:160]
    return {
        "ts": ts,
        "adb": adb,
        "serial": serial,
        "state": (state.get("out") or "").strip()[:40],
        "batteryPercent": None if not bat else bat.get("percent"),
        "charging": None if not bat else bat.get("charging"),
        "error": error,
    }


def recover(ip: str) -> str:
    """Find the phone after wireless debugging was switched on, and pin it to 5555.

    Android picks a new port each time; nobody should have to read it off the
    phone. Scan for it, connect, then `adb tcpip 5555` so the fixed serial the
    rest of the hub uses works again until the next reboot.
    """
    if not ip:
        return ""
    for port in open_ports(ip, DEBUG_PORTS):
        serial = f"{ip}:{port}"
        _run(["adb", "connect", serial], timeout=5.0)
        if _state(serial) != "device":
            continue
        _run(["adb", "-s", serial, "tcpip", str(FIXED_PORT)], timeout=8.0)
        fixed = f"{ip}:{FIXED_PORT}"
        for _ in range(5):
            time.sleep(1.0)
            _run(["adb", "connect", fixed], timeout=5.0)
            if _state(fixed) == "device":
                return fixed
        return serial
    return ""


def open_ports(ip: str, ports: range, *, timeout: float = 2.0) -> list[int]:
    """The phone drops SYNs to closed ports and the garden Wi-Fi is slow under a
    burst, so a short timeout misses the open port (0.6 s did). 2 s: ~2 min a scan."""
    async def one(port: int, gate: asyncio.Semaphore) -> int | None:
        async with gate:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
            except (OSError, asyncio.TimeoutError):
                return None
            writer.close()
            return port

    async def scan() -> list[int]:
        gate = asyncio.Semaphore(300)
        found = await asyncio.gather(*(one(port, gate) for port in ports))
        return [port for port in found if port]

    return asyncio.run(scan())


def _state(serial: str) -> str:
    return (_run(["adb", "-s", serial, "get-state"], timeout=5.0).get("out") or "").strip()


def _run(cmd: list[str], *, timeout: float) -> dict[str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"out": "", "err": str(exc)[:160]}
    return {"out": proc.stdout or "", "err": (proc.stderr or "")[-160:]}


def remember(row: dict[str, Any]) -> dict[str, Any]:
    global _cache
    _cache = dict(row)
    return cached()


async def persist(
    row: dict[str, Any],
    *,
    site: str,
    firebase_config: dict[str, Any],
    http_client: Any,
) -> bool:
    path = DOC.format(site=site)
    return await fossibot_log._patch_docs(
        [path],
        row,
        firebase_config=firebase_config,
        http_client=http_client,
        label="kiosk",
    )
