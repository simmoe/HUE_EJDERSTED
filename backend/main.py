"""
Home Automation Hub — FastAPI backend

• B&O Mozart REST API (volumen)
• Philips Hue bridge (lysstyrke pr. rum)
• WebSocket push til alle tilsluttede klienter
• mDNS auto-opdagelse
• Serverer SvelteKit static build
"""

import asyncio
import errno
import email.utils
import json
import os
import signal
import shutil
import socket
import contextlib
import wave
import time
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
import xml.etree.ElementTree as ET

import threading

import httpx
from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from zeroconf import ServiceBrowser, Zeroconf

import airbnb_mode
import audio_log
import bo_dlna
import bo_link
import player_state
import podcast_catalog
import sr
import audio_targets
import camera_presence
import fossibot_ble
import air_log
import fossibot_log
import gate_light
import vitrine
import garden_lights
import hub_config
import kiosk_battery
import kiosk_status
import light_bus
import light_scenes
import lights_log
import power
import outdoor_air
import zigbee_air
import zigbee_lights
import solar
import switchbot_bot
from hue import HueBridge, start_hue_mdns
from spotify import Spotify, BEO_A9_IP, BEO_M5_IP, garden_player_is_stale

# ─── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
REPO_ROOT = BASE_DIR.parent
DEVICES_FILE = REPO_ROOT / "devices.json"
STATIC_DIR = BASE_DIR / "static"
# The live page. hubctl static is the only writer. A backend copy cannot reach it.
SERVED_DIR = BASE_DIR.parent / "served"
HUB_GLOBALS_FILE = REPO_ROOT / "hub_globals.json"
MULTIAPP_PACKAGE = hub_config.multiapp_package()
CAMERA_DIR = REPO_ROOT / "runtime" / "camera"
CAMERA_SNAPSHOT_FILE = CAMERA_DIR / "latest.jpg"
CAMERA_PRESENCE_FILE = CAMERA_DIR / "presence.json"
CAMERA_PRESENCE_BASELINE_FILE = CAMERA_DIR / "presence_baseline.raw"
CAMERA_PERSON_MODEL_FILE = REPO_ROOT / "runtime" / "models" / "yolov8n.onnx"
MAX_CAMERA_SNAPSHOT_BYTES = 2_500_000
CAMERA_PRESENCE_WINDOW_SECONDS = 10 * 60
SILENCE_WAV_FILE = REPO_ROOT / "runtime" / "audio" / "silence_2s.wav"
GARDEN_KEEPALIVE_SECONDS = 15 * 60
GARDEN_KEEPALIVE_PULSE_SECONDS = 2
GARDEN_KEEPALIVE_INTERVAL_SECONDS = 60

# ─── HTTP client ──────────────────────────────────────────────────────────────
_http = httpx.AsyncClient(timeout=2.5)
_camera_http = httpx.AsyncClient(
    timeout=httpx.Timeout(5.0),
    verify=True,
    follow_redirects=False,
)

# ─── Device storage ───────────────────────────────────────────────────────────
def load_devices() -> dict:
    if DEVICES_FILE.exists():
        try:
            return json.loads(DEVICES_FILE.read_text())
        except Exception:
            pass
    return {}

def save_devices(devices: dict) -> None:
    DEVICES_FILE.write_text(json.dumps(devices, indent=2))

devices: dict = load_devices()
devices_lock = asyncio.Lock()


def _speaker_key(name: str) -> str:
    return " ".join((name or "").casefold().split())


def _known_speaker_ips() -> set[str]:
    configured = hub_config.known_speakers()
    if configured:
        return {s["ip"] for s in configured if s.get("ip")}
    return {BEO_A9_IP, BEO_M5_IP}


def _prune_duplicate_speakers(prefer_id: str | None = None) -> list[str]:
    """Keep one device per speaker name. Prefer the configured home IPs.

    DHCP can give A9/M5 a new address; mDNS would otherwise accumulate ghosts.
    """
    known_ips = _known_speaker_ips()
    groups: dict[str, list[str]] = {}
    for dev_id, dev in devices.items():
        key = _speaker_key(str(dev.get("name") or ""))
        if not key:
            continue
        groups.setdefault(key, []).append(dev_id)
    removed: list[str] = []
    for ids in groups.values():
        if len(ids) < 2:
            continue
        keep = sorted(
            ids,
            key=lambda did: (
                (devices[did].get("ip") or "") in known_ips,
                did == (prefer_id or ""),
                devices[did].get("ip") or "",
            ),
            reverse=True,
        )[0]
        for did in ids:
            if did == keep:
                continue
            devices.pop(did, None)
            removed.append(did)
    return removed


def _forget_runtime_state(dev_id: str) -> None:
    volume_cache.pop(dev_id, None)
    now_playing_cache.pop(dev_id, None)
    task = _notify_tasks.pop(dev_id, None)
    if task:
        task.cancel()


def _ensure_known_speakers() -> None:
    """Pre-seed devices for the fixed B&O speakers, so UI is never empty even
    if mDNS is silent at boot. mDNS may overwrite name/IP later when it sees them.

    Home-only: garden uses audio output targets, not the Vesterbro B&O units."""
    if not hub_config.bo_speakers_enabled():
        return
    configured = hub_config.known_speakers()
    known = configured or [
        {"ip": BEO_A9_IP, "name": "BeoPlay A9"},
        {"ip": BEO_M5_IP, "name": "Beoplay M5"},
    ]
    changed = False
    for speaker in known:
        ip = speaker["ip"]
        name = speaker["name"]
        dev_id = ip.replace(".", "_")
        if dev_id not in devices:
            devices[dev_id] = {
                "id": dev_id,
                "name": name,
                "ip": ip,
                "auto_discovered": True,
            }
            changed = True
    removed = _prune_duplicate_speakers()
    if changed or removed:
        save_devices(devices)


_ensure_known_speakers()

# ─── Volume cache ─────────────────────────────────────────────────────────────
volume_cache: dict[str, dict] = {}       # device_id → {level, online}

# ─── Now-playing cache ────────────────────────────────────────────────────────
now_playing_cache: dict[str, dict] = {}  # device_id → {name, artist, album}
_notify_tasks: dict[str, asyncio.Task] = {}

# ─── Solar charge relay ───────────────────────────────────────────────────────
SOLAR_STATE_FILE = REPO_ROOT / "solar_state.json"
POWER_STATE_FILE = REPO_ROOT / "power_state.json"
FOSSIBOT_OUTBOX_FILE = REPO_ROOT / "fossibot_outbox.json"
AIR_OUTBOX_FILE = REPO_ROOT / "air_outbox.json"
solar_ctrl: solar.SolarController | None = None
solar_status_cache: dict = {}
power_ctrl: power.PowerPolicy | None = None
gate_ctrl: gate_light.GateController | None = None
_gate_stop = threading.Event()
_gate_loop: asyncio.AbstractEventLoop | None = None


def _solar_status() -> dict:
    return solar_ctrl.status() if solar_ctrl else {"enabled": False}


fossibot_monitor: fossibot_ble.FossibotMonitor | None = None
fossibot_status_cache: dict = {"enabled": False}
_fossibot_log_at: float = 0.0
_fossibot_log_key: tuple | None = None
_air_log_at: float = 0.0
_air_log_key: tuple | None = None
_last_ac_on: bool | None = None
_lights_after_ac_task: asyncio.Task | None = None


def _fossibot_status() -> dict:
    if fossibot_monitor is not None:
        return fossibot_monitor.status()
    return {"enabled": False}


def _power_status() -> dict:
    if power_ctrl is None:
        return {"hold": None, "mode": ""}
    return power_ctrl.status(
        _fossibot_status(), sun_up=_sun_up(), someone_home=_someone_home()
    )


def _sun_up() -> bool:
    """Civil daylight. Untrusted clock fail-opens (treat as day → no night cut)."""
    if solar_ctrl is None or not solar.clock_is_trusted():
        return True
    return solar_ctrl.daylight()


def _someone_home() -> bool | None:
    """True only when the camera says home. None/empty still night-cuts."""
    if not hub_config.feature_enabled("camera"):
        return None
    presence = str(camera_security.public_state().get("presence") or "")
    if presence == "home":
        return True
    if presence in ("empty", "checking"):
        return False
    return None


async def _attach_kiosk_battery(status: dict) -> dict:
    serial = await _get_adb_serial()
    if not serial:
        return status
    bat = await asyncio.to_thread(kiosk_battery.read_via_adb, serial)
    if not bat:
        return status
    return {
        **status,
        "kioskBatteryPercent": bat["percent"],
        "kioskCharging": bat["charging"],
    }


def _hold_until(duration: str) -> float | None:
    """Wall-clock deadline for a wheel choice. "tomorrow" = when tomorrow's
    solar window opens (sunrise + offset); 08:00 local if solar is off."""
    if duration in power.HOLD_DURATIONS:
        return time.time() + power.HOLD_DURATIONS[duration]
    if duration != power.HOLD_TOMORROW:
        return None
    tz = solar_ctrl.tz if solar_ctrl is not None else ZoneInfo("Europe/Copenhagen")
    tomorrow = datetime.now(tz).date() + timedelta(days=1)
    on_dt = solar_ctrl.window(tomorrow)[0] if solar_ctrl is not None else None
    if on_dt is None:
        on_dt = datetime.combine(tomorrow, dt_time(8, 0), tzinfo=tz)
    return on_dt.timestamp()


async def _set_power_hold(ac_on: bool, duration: str) -> tuple[bool, str]:
    if power_ctrl is None:
        return False, "Kun på haven-hubben"
    until = _hold_until(duration)
    if until is None:
        return False, "duration skal være 1h, 2h, 5h eller tomorrow"
    power_ctrl.set_hold(ac_on, until=until, duration=duration)
    await manager.broadcast({"type": "power_status", **_power_status()})
    await _apply_power_policy(_fossibot_status())
    return True, ""


async def _clear_power_hold() -> None:
    if power_ctrl is None:
        return
    power_ctrl.clear_hold()
    await manager.broadcast({"type": "power_status", **_power_status()})
    await _apply_power_policy(_fossibot_status())


async def _set_power_mode(mode: str) -> tuple[bool, str]:
    if power_ctrl is None:
        return False, "Kun på haven-hubben"
    if mode not in power.VALID_MODES:
        return False, "mode skal være on eller off"
    power_ctrl.set_mode(mode)
    await manager.broadcast({"type": "power_status", **_power_status()})
    await _apply_power_policy(_fossibot_status())
    return True, ""


def _fossibot_broadcast_key(status: dict) -> dict:
    return {key: value for key, value in status.items() if key != "error"}


async def _fossibot_loop() -> None:
    global fossibot_status_cache, _fossibot_log_at, _fossibot_log_key
    monitor = fossibot_monitor
    if monitor is None:
        return
    try:
        log_sec = float(hub_config.fossibot_config().get("logSec") or fossibot_log.DEFAULT_LOG_SEC)
    except (TypeError, ValueError):
        log_sec = fossibot_log.DEFAULT_LOG_SEC
    while True:
        try:
            status = await asyncio.to_thread(monitor.poll_once)
            compare = _fossibot_broadcast_key(status)
            if compare != fossibot_status_cache:
                fossibot_status_cache = compare
                await manager.broadcast({"type": "fossibot_status", **status})
            status = await _attach_kiosk_battery(status)
            now = time.time()
            firebase = _load_firebase_config()
            if fossibot_log.should_log(
                status,
                last_at=_fossibot_log_at,
                last_key=_fossibot_log_key,
                now=now,
                interval_sec=log_sec,
            ):
                await fossibot_log.persist(
                    status,
                    firebase_config=firebase,
                    http_client=_http,
                    outbox_path=FOSSIBOT_OUTBOX_FILE,
                )
                _fossibot_log_at = now
                _fossibot_log_key = fossibot_log.event_key(status)
            await fossibot_log.flush_outbox(
                FOSSIBOT_OUTBOX_FILE,
                firebase_config=firebase,
                http_client=_http,
            )
            await _apply_power_policy(status)
            await _note_ac_edge(status)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[fossibot] poll failed: {exc}")
        await asyncio.sleep(max(5.0, monitor.poll_sec))


async def _air_log_loop() -> None:
    global _air_log_at, _air_log_key
    if hub_config.site() != "garden":
        return
    log_sec = air_log.DEFAULT_LOG_SEC
    while True:
        try:
            row = zigbee_air.status()
            if not row.get("online"):
                row = await zigbee_air.refresh()
            row.update(await outdoor_air.snapshot(_http))
            now = time.time()
            firebase = _load_firebase_config()
            if air_log.should_log(
                row,
                last_at=_air_log_at,
                last_key=_air_log_key,
                now=now,
                interval_sec=log_sec,
            ):
                await air_log.persist(
                    row,
                    firebase_config=firebase,
                    http_client=_http,
                    outbox_path=AIR_OUTBOX_FILE,
                )
                _air_log_at = now
                _air_log_key = air_log.sample_key(row)
            await air_log.flush_outbox(
                AIR_OUTBOX_FILE,
                firebase_config=firebase,
                http_client=_http,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[air] log failed: {exc}")
        await asyncio.sleep(max(30.0, zigbee_air.POLL_S))

# ─── Hue ───────────────────────────────────────────────────────────────────────
hue_bridge: HueBridge                    # initialised in lifespan
hue_rooms_cache: list[dict] = []
hue_status_cache: dict = {}
lights_cache: list[dict] = []


def _garden_light_dev(light_id: str) -> dict | None:
    return next(
        (
            d
            for d in garden_lights.configured_devices()
            if d.get("id") == light_id or (not d.get("id") and light_id == "flare")
        ),
        None,
    )


def _store_light_state(state: dict) -> None:
    global lights_cache
    if any(r.get("id") == state.get("id") for r in lights_cache):
        lights_cache = [state if r.get("id") == state.get("id") else r for r in lights_cache]
    else:
        lights_cache = [*lights_cache, state]


def _light_apply(dev: dict, command: light_bus.LightCommand, source: str, stop_scene: bool = True) -> dict:
    return light_bus.apply(dev, command, stop_scene=stop_scene, source=source)


def _zigbee_light_state(state: dict) -> None:
    _store_light_state(state)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(manager.broadcast({"type": "lights", "lights": lights_cache}))


async def _note_ac_edge(status: dict) -> None:
    global _last_ac_on
    online = bool(status.get("online"))
    ac_on = bool(status.get("acOn"))
    # Any rising edge, including kiosk tænd and a finger on the Fossibot.
    # The toilet boots on; sweep only that lamp so the motion sensor owns it.
    # A known mains cut is the opposite: the lamps are already off, so say so
    # here. Asking them would fail, and the last Zigbee read would stay "on".
    was_dark = light_bus.mains_is_dark()
    if online:
        light_bus.set_mains_dark(not ac_on)
    by_rule = bool(power_ctrl and power_ctrl.pressed_recently(power.SOURCE_RULE))
    sweep = light_bus.should_force_off_after_ac(
        ac_was_on=_last_ac_on,
        ac_on=ac_on,
        online=online,
    )
    if online and ac_on != _last_ac_on:
        lights_log.log(
            "ac.edge",
            was="unknown" if _last_ac_on is None else _last_ac_on,
            now=ac_on,
            by_rule=by_rule,
            sweep=sweep,
            dark=light_bus.mains_is_dark(),
        )
    if light_bus.mains_is_dark() and not was_dark:
        for state in light_bus.remember_mains_off():
            _store_light_state(state)
        lights_log.log("ac.dark", n=len(lights_cache))
        await manager.broadcast({"type": "lights", "lights": lights_cache})
    if sweep:
        _start_lights_after_ac()
    if online:
        _last_ac_on = ac_on


def _start_lights_after_ac() -> None:
    global _lights_after_ac_task
    if not hub_config.feature_enabled("lights"):
        return
    if _lights_after_ac_task and not _lights_after_ac_task.done():
        _lights_after_ac_task.cancel()
    _lights_after_ac_task = asyncio.create_task(_lights_off_after_ac())


async def _lights_off_after_ac() -> None:
    lights_log.log("ac.sweep.start")
    await asyncio.sleep(light_bus.AFTER_AC_FIRST_WAIT_S)
    deadline = time.monotonic() + light_bus.AFTER_AC_GIVE_UP_S
    while time.monotonic() < deadline:
        # The Pi itself has no Wi-Fi until the router has booted. A failed Tuya
        # scan is a retry, not the end of the sweep — Zigbee lamps hang off the
        # Pi's own coordinator and must go off regardless.
        try:
            await asyncio.to_thread(light_bus.refresh_for_apply)
        except Exception as exc:
            lights_log.log("ac.sweep.lan", ok=False, error=str(exc)[:160])
        states = await asyncio.to_thread(light_bus.apply_toilet_off)
        if not states:
            lights_log.log("ac.sweep.done", ok=False, detail="no toilet")
            return
        for state in states:
            _store_light_state(state)
        await manager.broadcast({"type": "lights", "lights": lights_cache})
        if light_bus.all_off_and_online(states):
            lights_log.log("ac.sweep.done", ok=True, n=len(states))
            return
        lights_log.log("ac.sweep.retry", n=len(states))
        await asyncio.sleep(light_bus.AFTER_AC_RETRY_S)
    lights_log.log("ac.sweep.done", ok=False, detail="gave up")


# ─── Spotify ───────────────────────────────────────────────────────────────
spotify = Spotify()

# ─── Garden camera security/presence pipeline ─────────────────────────────
camera_security = camera_presence.CameraPresenceService(
    camera_dir=CAMERA_DIR,
    snapshot_file=CAMERA_SNAPSHOT_FILE,
    state_file=CAMERA_PRESENCE_FILE,
    baseline_file=CAMERA_PRESENCE_BASELINE_FILE,
    model_path=CAMERA_PERSON_MODEL_FILE,
)

# ─── Garden audio keepalive ───────────────────────────────────────────────────
garden_keepalive_until = 0.0
garden_keepalive_last = 0.0
garden_keepalive_no_pulse_until = 0.0
garden_rss_player: asyncio.subprocess.Process | None = None
garden_rss_player_task: asyncio.Task | None = None
garden_sr_player: asyncio.subprocess.Process | None = None
garden_sr_player_task: asyncio.Task | None = None
garden_sr_stream_url = ""
garden_sr_stream_title = ""
podcast_player_state: dict = {
    "active": False,
    "source": "",
    "showId": "",
    "showTitle": "",
    "episodeId": "",
    "episodeUri": "",
    "episodeTitle": "",
    "episodeIndex": 0,
    "queue": [],
    "playing": False,
    "positionMs": 0,
    "durationMs": 0,
    "updatedAt": 0.0,
    "error": "",
}

# ─── WebSocket connection manager ─────────────────────────────────────────────
class ConnectionManager:
    def __init__(self):
        self._connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self._connections.append(ws)

    def disconnect(self, ws: WebSocket):
        try:
            self._connections.remove(ws)
        except ValueError:
            pass

    async def broadcast(self, msg: dict):
        data = json.dumps(msg)
        dead = []
        for ws in list(self._connections):
            try:
                await ws.send_text(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

manager = ConnectionManager()

# ─── B&O Mozart API ───────────────────────────────────────────────────────────
async def beo_get_volume(ip: str) -> int:
    r = await _http.get(
        f"http://{ip}:8080/BeoZone/Zone/Sound/Volume/Speaker/Level"
    )
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict):
        return int(data.get("level", 0))
    return int(data)

async def beo_set_volume(ip: str, level: int) -> None:
    r = await _http.put(
        f"http://{ip}:8080/BeoZone/Zone/Sound/Volume/Speaker/Level",
        json={"level": level},
    )
    r.raise_for_status()

def _beo_text(value) -> str:
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    return str(value or "").strip()


def _merge_beo_now_playing(dev_id: str, notification: dict) -> dict | None:
    """Map a BeoNotify event to speaker now-playing state.

    Returns the new cache dict, ``{}`` to clear, or ``None`` if nothing changed.
    """
    ntype = str(notification.get("type") or "")
    nd = notification.get("data") if isinstance(notification.get("data"), dict) else {}
    current = dict(now_playing_cache.get(dev_id) or {})
    if ntype == "NOW_PLAYING_ENDED":
        return {} if current else None
    if ntype.startswith("NOW_PLAYING_"):
        state = {
            "name": _beo_text(nd.get("name") or nd.get("title")),
            "artist": _beo_text(nd.get("artist") or nd.get("station") or nd.get("liveDescription")),
            "album": _beo_text(nd.get("album")),
            "playing": True,
        }
        if not state["name"]:
            return None
        return None if state == current else state
    if ntype == "PROGRESS_INFORMATION" and current.get("name"):
        st = str(nd.get("state") or "").lower()
        playing = st in ("play", "playing")
        if current.get("playing") == playing:
            return None
        return {**current, "playing": playing}
    return None


# ─── BeoNotify stream ─────────────────────────────────────────────────────────
_stream_http = httpx.AsyncClient(timeout=httpx.Timeout(None, connect=5.0))

async def beo_notify_listener(dev_id: str, ip: str):
    """Stream BeoNotify and keep speaker now-playing in sync for the NP card."""
    url = f"http://{ip}:8080/BeoNotify/Notifications"
    while True:
        try:
            async with _stream_http.stream("GET", url) as r:
                async for line in r.aiter_lines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    n = data.get("notification") if isinstance(data.get("notification"), dict) else {}
                    state = _merge_beo_now_playing(dev_id, n)
                    if state is None:
                        continue
                    if not state.get("name"):
                        if dev_id in now_playing_cache:
                            del now_playing_cache[dev_id]
                            await manager.broadcast({
                                "type": "now_playing",
                                "device_id": dev_id,
                                "name": "",
                                "artist": "",
                                "album": "",
                                "playing": False,
                            })
                        continue
                    now_playing_cache[dev_id] = state
                    await manager.broadcast({
                        "type": "now_playing",
                        "device_id": dev_id,
                        **state,
                    })
        except asyncio.CancelledError:
            return
        except Exception:
            await asyncio.sleep(5)


def _mark_garden_audio_active(extra_seconds: int = GARDEN_KEEPALIVE_SECONDS) -> None:
    """Keep Bluetooth output warm after playback so the speaker does not sleep."""
    global garden_keepalive_until, garden_keepalive_no_pulse_until
    if hub_config.site() != "garden" or not hub_config.feature_enabled("audio"):
        return
    now = time.time()
    extra_seconds = max(0, extra_seconds)
    garden_keepalive_until = max(garden_keepalive_until, now + extra_seconds)
    if extra_seconds > GARDEN_KEEPALIVE_SECONDS:
        # The caller knows real audio should be playing for the first part of
        # the window. Do not inject silent keepalive audio until that is over.
        garden_keepalive_no_pulse_until = max(
            garden_keepalive_no_pulse_until,
            now + extra_seconds - GARDEN_KEEPALIVE_SECONDS,
        )


def _allow_garden_idle_keepalive_pulses() -> None:
    """Playback has stopped/paused, so silent pulses may maintain the idle window."""
    global garden_keepalive_no_pulse_until
    garden_keepalive_no_pulse_until = min(garden_keepalive_no_pulse_until, time.time())


def _ensure_silence_wav() -> Path:
    SILENCE_WAV_FILE.parent.mkdir(parents=True, exist_ok=True)
    if SILENCE_WAV_FILE.exists():
        return SILENCE_WAV_FILE
    sample_rate = 44100
    frames = b"\x00\x00" * sample_rate * GARDEN_KEEPALIVE_PULSE_SECONDS
    with wave.open(str(SILENCE_WAV_FILE), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(frames)
    return SILENCE_WAV_FILE


async def _spotify_is_playing() -> bool:
    try:
        np = await spotify.now_playing()
    except Exception:
        return False
    a2dp_online = True
    if hub_config.site() == "garden" and hub_config.feature_enabled("audio"):
        targets = _configured_audio_targets()
        target = next((t for t in targets if t.default), targets[0] if targets else None)
        if target:
            status = await audio_targets.target_status(target)
            a2dp_online = bool(status.get("online"))
    if garden_player_is_stale(np, a2dp_online):
        return False
    return bool(np and np.get("is_playing"))


async def _pulse_garden_audio_keepalive() -> None:
    """Play a short silent PCM buffer to keep the A2DP link awake while idle."""
    targets = _configured_audio_targets()
    target = next((t for t in targets if t.default), targets[0] if targets else None)
    if not target or target.type != "bluealsa" or not target.mac:
        return
    status = await audio_targets.target_status(target)
    if not status.get("online"):
        return
    wav = _ensure_silence_wav()
    device = f"bluealsa:DEV={target.mac},PROFILE=a2dp"
    proc = await asyncio.create_subprocess_exec(
        "aplay", "-q", "-D", device, str(wav),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.communicate(), timeout=GARDEN_KEEPALIVE_PULSE_SECONDS + 3)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()


async def _garden_audio_keepalive_tick() -> None:
    global garden_keepalive_last
    if time.time() >= garden_keepalive_until:
        return
    if time.time() - garden_keepalive_last < GARDEN_KEEPALIVE_INTERVAL_SECONDS:
        return
    if time.time() < garden_keepalive_no_pulse_until:
        garden_keepalive_last = time.time()
        return
    if podcast_player_state.get("active") and podcast_player_state.get("playing"):
        garden_keepalive_last = time.time()
        _mark_garden_audio_active()
        return
    if garden_rss_player and garden_rss_player.returncode is None:
        garden_keepalive_last = time.time()
        _mark_garden_audio_active()
        return
    if await _spotify_is_playing():
        garden_keepalive_last = time.time()
        _mark_garden_audio_active()
        return
    garden_keepalive_last = time.time()
    try:
        await _pulse_garden_audio_keepalive()
    except Exception as exc:
        print(f"[audio] keepalive failed: {exc}")


async def _podcast_player_tick() -> None:
    state = _public_podcast_state()
    if not state.get("active") or not state.get("playing"):
        return
    duration = int(state.get("durationMs") or 0)
    position = int(state.get("positionMs") or 0)
    if duration <= 0 or position < max(0, duration - 1500):
        return
    if state.get("source") == "rss":
        idx = int(state.get("episodeIndex") or 0)
        queue = state.get("queue") if isinstance(state.get("queue"), list) else []
        show_id = str(state.get("showId") or "")
        sh = _find_show(show_id)
        if sh and idx + 1 < len(queue):
            await _play_rss_index(sh, idx + 1)
        else:
            await _stop_rss_player()
            _allow_garden_idle_keepalive_pulses()
            _set_podcast_state(active=False, playing=False, positionMs=0)
    else:
        _allow_garden_idle_keepalive_pulses()
        _set_podcast_state(playing=False, positionMs=0)


# ─── Background volume polling ────────────────────────────────────────────────
async def poll_loop():
    """Poll B&O og Hue hvert 2. sekund og push ændringer via WebSocket."""
    while True:
        await asyncio.sleep(2)

        # ── B&O (home-only; garden uses audio output targets) ─────────────────
        if hub_config.bo_speakers_enabled():
            async with devices_lock:
                devs = list(devices.values())

            for dev in devs:
                dev_id = dev["id"]
                # Start notify stream task if not already running
                task = _notify_tasks.get(dev_id)
                if task is None or task.done():
                    _notify_tasks[dev_id] = asyncio.create_task(
                        beo_notify_listener(dev_id, dev["ip"])
                    )
                try:
                    level = await beo_get_volume(dev["ip"])
                    state = {"level": level, "online": True}
                except Exception:
                    cached_level = volume_cache.get(dev_id, {}).get("level", 0)
                    state = {"level": cached_level, "online": False}

                if volume_cache.get(dev_id) != state:
                    volume_cache[dev_id] = state
                    await manager.broadcast({
                        "type": "volume_update",
                        "device_id": dev_id,
                        **state,
                    })

        # ── Solar charge relay (sun-cycle auto schedule) ─────────────────────
        global solar_status_cache
        if solar_ctrl is not None:
            solar_ctrl.apply()
            status = solar_ctrl.status()
            # Broadcast when the relevant state changes (ignore the ticking clock).
            compare = {k: v for k, v in status.items() if k != "now"}
            if compare != solar_status_cache:
                solar_status_cache = compare
                await manager.broadcast({"type": "solar_status", **status})

        if hub_config.site() == "garden":
            await _garden_audio_keepalive_tick()
            await _gate_tick()
        await _podcast_player_tick()

        # ── Garden WiFi lights (LEDVANCE / Tuya) ─────────────────────────────
        global lights_cache
        if hub_config.feature_enabled("lights"):
            lights = await asyncio.to_thread(garden_lights.poll_snapshot)
            if lights is not None and lights != lights_cache:
                lights_cache = lights
                await manager.broadcast({"type": "lights", "lights": lights_cache})
        # ── Hue ──────────────────────────────────────────────────────────────
        global hue_rooms_cache, hue_status_cache
        if hub_config.feature_enabled("hue"):
            new_status = hue_bridge.status()
            if new_status != hue_status_cache:
                hue_status_cache = new_status
                await manager.broadcast({"type": "hue_status", **new_status})
            if hue_bridge.paired:
                rooms = await hue_bridge.get_rooms()
                if rooms is not None and rooms != hue_rooms_cache:
                    hue_rooms_cache = rooms
                    await manager.broadcast({"type": "hue_rooms", "rooms": rooms})

# ─── mDNS discovery ───────────────────────────────────────────────────────────
def _device_id(ip: str) -> str:
    return ip.replace(".", "_")

class BeoListener:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop

    def _register(self, ip: str, name: str):
        dev_id = _device_id(ip)

        async def _add():
            async with devices_lock:
                existed = dev_id in devices
                if not existed:
                    devices[dev_id] = {
                        "id": dev_id,
                        "name": name,
                        "ip": ip,
                        "auto_discovered": True,
                    }
                stale = _prune_duplicate_speakers(prefer_id=dev_id)
                kept = dev_id in devices
                if existed and not stale:
                    return
                save_devices(devices)
                added = devices.get(dev_id) if kept and not existed else None
            for did in stale:
                _forget_runtime_state(did)
                await manager.broadcast({"type": "device_removed", "device_id": did})
            if added:
                await manager.broadcast({"type": "device_added", "device": added})

        asyncio.run_coroutine_threadsafe(_add(), self._loop)

    def add_service(self, zc, type_, name):
        info = zc.get_service_info(type_, name)
        if not info or not info.addresses:
            return
        ip = socket.inet_ntoa(info.addresses[0])
        props = info.properties or {}
        friendly = (
            (props.get(b"fn") or b"").decode("utf-8", errors="ignore")
            or (props.get(b"md") or b"").decode("utf-8", errors="ignore")
            or name.split(".")[0]
        )
        self._register(ip, friendly or f"B&O ({ip})")

    def remove_service(self, zc, type_, name):
        pass

    def update_service(self, zc, type_, name):
        self.add_service(zc, type_, name)

# ─── App lifespan ─────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global hue_bridge
    loop = asyncio.get_event_loop()
    audio_log.configure(BASE_DIR / "var" / "audio.jsonl", site=hub_config.site())
    lights_log.configure(BASE_DIR / "var" / "lights.jsonl", site=hub_config.site())

    # Force Android kiosk settings on startup (reuses /api/kiosk logic)
    if hub_config.feature_enabled("adbKiosk"):
        serial = await _get_adb_serial()
        if serial:
            print(f"[ADB] Kiosk phone connected: {serial}")
            # Trigger full kiosk lockdown via the endpoint handler
            await trigger_kiosk()

    global fossibot_monitor
    if hub_config.feature_enabled("fossibot"):
        cfg = hub_config.fossibot_config()
        address = str(cfg.get("address") or "").strip()
        if address:
            try:
                poll_sec = float(cfg.get("pollSec") or 20)
            except (TypeError, ValueError):
                poll_sec = 20.0
            fossibot_monitor = fossibot_ble.FossibotMonitor(address, poll_sec=poll_sec)
            print(f"[fossibot] monitor ready ({address}, {poll_sec:.0f}s)")
        else:
            print("[fossibot] enabled but no address configured")

    global solar_ctrl
    if hub_config.feature_enabled("solar"):
        try:
            solar_ctrl = solar.SolarController(hub_config.solar_config(), SOLAR_STATE_FILE)
            print(f"[solar] controller ready (mode={solar_ctrl.mode}, simulated={solar_ctrl.simulated})")
        except Exception as exc:
            print(f"[solar] failed to start: {exc}")
            solar_ctrl = None

    global power_ctrl
    if hub_config.site() == "garden":
        power_cfg = hub_config.power_config()
        band = power.Band(
            off=float(power_cfg.get("offPercent", power.OFF_PERCENT)),
            on=float(power_cfg.get("onPercent", power.ON_PERCENT)),
        )
        power_ctrl = power.PowerPolicy(POWER_STATE_FILE, band=band)
        print(f"[power] policy ready (band={band.off:g}/{band.on:g} %, mode={power_ctrl.mode}, hold={power_ctrl.hold})")
        await _start_gate()

    if hub_config.feature_enabled("podcasts"):
        await podcast_catalog.hydrate(
            firebase_config=_load_firebase_config(),
            http_client=_http,
            force=True,
        )
        await _hydrate_podcast_from_firestore()

    hue_bridge = HueBridge()
    global lights_cache
    if hub_config.feature_enabled("lights"):
        def _boot_lights():
            garden_lights.adopt_scan(garden_lights.scan_lan())
            return garden_lights.snapshot()
        try:
            lights_cache = await asyncio.to_thread(_boot_lights)
            lights_log.log("boot", n=len(lights_cache))
        except Exception as exc:
            lights_log.log("boot", ok=False, error=str(exc)[:160])
        try:
            zigbee_lights.set_state_hook(_zigbee_light_state)
            await zigbee_lights.start()
            lights_cache = await asyncio.to_thread(garden_lights.snapshot)
            await zigbee_air.start()
        except Exception as exc:
            lights_log.log("zigbee.up", ok=False, error=str(exc)[:160])
    poll_task = asyncio.create_task(poll_loop())
    fossibot_task = asyncio.create_task(_fossibot_loop()) if fossibot_monitor else None
    air_log_task = (
        asyncio.create_task(_air_log_loop())
        if hub_config.site() == "garden" and hub_config.feature_enabled("lights")
        else None
    )
    kiosk_task = asyncio.create_task(_kiosk_status_loop())
    airbnb_task = asyncio.create_task(_airbnb_loop()) if _airbnb_enabled() else None
    if hub_config.site() != "garden":
        _vitrine_stop.clear()
        vitrine.start_status_watch(_on_vitrine_status, _vitrine_stop)

    zc = Zeroconf()
    if hub_config.bo_speakers_enabled():
        beo_listener = BeoListener(loop)
        ServiceBrowser(zc, "_beoremote._tcp.local.", beo_listener)

    async def on_hue_found(ip: str):
        await manager.broadcast({"type": "hue_status", **hue_bridge.status()})

    if hub_config.feature_enabled("hue"):
        start_hue_mdns(hue_bridge, loop, zc, on_found=on_hue_found)

    yield

    poll_task.cancel()
    _gate_stop.set()
    _vitrine_stop.set()
    if fossibot_task is not None:
        fossibot_task.cancel()
    if air_log_task is not None:
        air_log_task.cancel()
    kiosk_task.cancel()
    if airbnb_task:
        airbnb_task.cancel()
    if _lights_after_ac_task is not None:
        _lights_after_ac_task.cancel()
    light_scenes.stop_all()
    await zigbee_air.stop()
    await zigbee_lights.stop()
    for t in _notify_tasks.values():
        t.cancel()
    if solar_ctrl is not None:
        solar_ctrl.close()
    zc.close()
    await _http.aclose()
    await _camera_http.aclose()
    await _stream_http.aclose()

# ─── FastAPI app ──────────────────────────────────────────────────────────────
app = FastAPI(lifespan=lifespan)

# ─── WebSocket ────────────────────────────────────────────────────────────────
@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    global hue_rooms_cache, lights_cache
    await manager.connect(ws)
    print(f"[WS] Client connected ({len(manager._connections)} total)")
    try:
        # Send initial state on connect
        async with devices_lock:
            devs = list(devices.values())
        await ws.send_text(json.dumps({
            "type": "init",
            "devices": devs,
            "volumes": volume_cache,
            "hue_status": hue_bridge.status(),
            "hue_rooms": hue_rooms_cache,
            "lights": lights_cache,
            "now_playing": now_playing_cache,
            "config": hub_config.public_config(),
            "solar": _solar_status(),
            "fossibot": _fossibot_status(),
            "power": _power_status(),
            "gate": _gate_snapshot(),
        }))

        async for text in ws.iter_text():
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue

            if msg.get("type") == "ping":
                try:
                    await ws.send_text(json.dumps({"type": "pong", "t": msg.get("t")}))
                except Exception:
                    pass
                continue

            if msg.get("type") == "set_volume":
                if not hub_config.feature_enabled("audio"):
                    continue
                dev_id = str(msg.get("device_id", ""))
                try:
                    level = max(0, min(100, int(msg["level"])))
                except (KeyError, ValueError, TypeError):
                    continue

                async with devices_lock:
                    dev = devices.get(dev_id)

                if dev:
                    try:
                        await beo_set_volume(dev["ip"], level)
                        volume_cache[dev_id] = {"level": level, "online": True}
                        await manager.broadcast({
                            "type": "volume_update",
                            "device_id": dev_id,
                            "level": level,
                            "online": True,
                        })
                    except Exception as e:
                        await ws.send_text(json.dumps({
                            "type": "error",
                            "device_id": dev_id,
                            "message": str(e),
                        }))
            elif msg.get("type") == "set_solar_mode":
                if solar_ctrl is None:
                    continue
                mode = str(msg.get("mode", ""))
                if mode not in solar.VALID_MODES:
                    continue
                global solar_status_cache
                solar_ctrl.set_mode(mode)
                status = solar_ctrl.status()
                solar_status_cache = {k: v for k, v in status.items() if k != "now"}
                await manager.broadcast({"type": "solar_status", **status})
            elif msg.get("type") == "set_power_hold":
                if power_ctrl is None:
                    continue
                ok, error = await _set_power_hold(bool(msg.get("acOn")), str(msg.get("duration") or ""))
                if not ok:
                    print(f"[power] hold rejected: {error}")
            elif msg.get("type") == "clear_power_hold":
                await _clear_power_hold()
            elif msg.get("type") == "set_power_mode":
                ok, error = await _set_power_mode(str(msg.get("mode") or ""))
                if not ok:
                    print(f"[power] mode rejected: {error}")
            elif msg.get("type") == "set_gate_mode":
                await _set_gate_mode(str(msg.get("mode") or ""))
            elif msg.get("type") == "set_gate_cycle":
                try:
                    await _set_gate_cycle(int(msg.get("scene") or msg.get("cycle")))
                except (TypeError, ValueError):
                    pass
            elif msg.get("type") == "set_hue_brightness":
                if not hub_config.feature_enabled("hue"):
                    continue
                room_id = str(msg.get("room_id", ""))
                try:
                    brightness = max(0, min(100, int(msg["brightness"])))
                except (KeyError, ValueError, TypeError):
                    continue
                ok = await hue_bridge.set_brightness(room_id, brightness)
                if ok:
                    hue_rooms_cache = [
                        {**r, "brightness": brightness, "on": brightness > 0}
                        if r["id"] == room_id else r
                        for r in hue_rooms_cache
                    ]
                    await manager.broadcast({
                        "type": "hue_rooms",
                        "rooms": hue_rooms_cache,
                    })
            elif msg.get("type") == "set_light_brightness":
                if not hub_config.feature_enabled("lights"):
                    continue
                light_id = str(msg.get("light_id", ""))
                try:
                    brightness = max(0, min(100, int(msg["brightness"])))
                except (KeyError, ValueError, TypeError):
                    continue
                dev = _garden_light_dev(light_id)
                if not dev:
                    continue
                state = await asyncio.to_thread(
                    _light_apply,
                    dev,
                    light_bus.LightCommand(on=brightness > 0, brightness=brightness),
                    "kiosk.brightness",
                )
                _store_light_state(state)
                await manager.broadcast({"type": "lights", "lights": lights_cache})
            elif msg.get("type") == "set_light_color":
                if not hub_config.feature_enabled("lights"):
                    continue
                light_id = str(msg.get("light_id", ""))
                try:
                    hue = max(0, min(360, int(msg["hue"])))
                    sat = max(0, min(100, int(msg.get("sat", 80))))
                except (KeyError, ValueError, TypeError):
                    continue
                dev = _garden_light_dev(light_id)
                if not dev:
                    continue
                current = next((r for r in lights_cache if r.get("id") == light_id), None)
                brightness = max(1, int((current or {}).get("brightness") or 80))
                state = await asyncio.to_thread(
                    _light_apply,
                    dev,
                    light_bus.LightCommand(on=True, hue=hue, sat=sat, brightness=brightness),
                    "kiosk.color",
                )
                _store_light_state(state)
                await manager.broadcast({"type": "lights", "lights": lights_cache})
            elif msg.get("type") == "set_light_white":
                if not hub_config.feature_enabled("lights"):
                    continue
                light_id = str(msg.get("light_id", ""))
                dev = _garden_light_dev(light_id)
                if not dev:
                    continue
                current = next((r for r in lights_cache if r.get("id") == light_id), None)
                try:
                    brightness = max(1, min(100, int(msg["brightness"])))
                except (KeyError, ValueError, TypeError):
                    brightness = max(1, int((current or {}).get("brightness") or 80))
                state = await asyncio.to_thread(
                    _light_apply,
                    dev,
                    light_bus.LightCommand(on=True, white=True, brightness=brightness),
                    "kiosk.white",
                )
                state["scene"] = "white"
                _store_light_state(state)
                await manager.broadcast({"type": "lights", "lights": lights_cache})
            elif msg.get("type") == "set_light_scene":
                if not hub_config.feature_enabled("lights"):
                    continue
                light_id = str(msg.get("light_id", ""))
                scene = str(msg.get("scene") or "").strip().lower()
                dev = _garden_light_dev(light_id)
                if not dev:
                    continue
                if scene == "fest":
                    async def _fest_apply(device, command):
                        return await asyncio.to_thread(
                            _light_apply, device, command, "kiosk.fest", False
                        )

                    async def _fest_state(state):
                        _store_light_state(state)
                        await manager.broadcast({"type": "lights", "lights": lights_cache})

                    await light_scenes.start_fest(dev, _fest_apply, _fest_state)
                    continue
                command = light_scenes.command_for(scene)
                if command is None:
                    continue
                state = await asyncio.to_thread(_light_apply, dev, command, f"kiosk.scene.{scene}")
                state["scene"] = scene
                _store_light_state(state)
                await manager.broadcast({"type": "lights", "lights": lights_cache})
            elif msg.get("type") == "set_light_fade":
                if not hub_config.feature_enabled("lights"):
                    continue
                light_id = str(msg.get("light_id", ""))
                dev = _garden_light_dev(light_id)
                if not dev:
                    continue
                try:
                    brightness = max(0, min(100, int(msg["brightness"])))
                except (KeyError, ValueError, TypeError):
                    continue
                try:
                    transition_s = max(0.0, min(12.0, float(msg.get("transition_s") or 4)))
                except (TypeError, ValueError):
                    transition_s = 4.0
                state = await asyncio.to_thread(
                    _light_apply,
                    dev,
                    light_bus.LightCommand(
                        on=brightness > 0,
                        brightness=brightness,
                        transition_s=transition_s,
                    ),
                    "kiosk.fade",
                )
                _store_light_state(state)
                await manager.broadcast({"type": "lights", "lights": lights_cache})
            elif msg.get("type") == "connect_light":
                if not hub_config.feature_enabled("lights"):
                    continue
                light_id = str(msg.get("light_id", ""))
                lights_log.log("connect", id=light_id, source="kiosk")
                state = await asyncio.to_thread(garden_lights.reconnect, light_id)
                _store_light_state(state)
                await manager.broadcast({"type": "lights", "lights": lights_cache})
    except WebSocketDisconnect:
        print(f"[WS] Client disconnected ({len(manager._connections)-1} remain)")
        manager.disconnect(ws)
    except Exception as e:
        print(f"[WS] Client error: {e}")
        manager.disconnect(ws)

# ─── REST: device management ──────────────────────────────────────────────────
def _configured_audio_targets() -> list[audio_targets.AudioTarget]:
    return audio_targets.configured_targets(
        hub_config.audio_targets(),
        hub_config.default_audio_target(),
    )


def _audio_target_by_id(target_id: str) -> audio_targets.AudioTarget | None:
    for target in _configured_audio_targets():
        if target.id == target_id:
            return target
    return None


@app.get("/api/audio/targets")
async def get_audio_targets():
    if not hub_config.feature_enabled("audio"):
        return []
    return [await audio_targets.target_status(target) for target in _configured_audio_targets()]


@app.post("/api/audio/targets/{target_id}/connect")
async def connect_audio_target(target_id: str):
    if not hub_config.feature_enabled("audio"):
        return JSONResponse({"ok": False, "error": "Audio er deaktiveret for denne profil"}, status_code=404)
    target = _audio_target_by_id(target_id)
    if not target:
        return JSONResponse({"ok": False, "error": "Audio target ikke fundet"}, status_code=404)
    return await audio_targets.connect_target(target)


@app.post("/api/audio/targets/{target_id}/volume")
async def set_audio_target_volume(target_id: str, data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("audio"):
        return JSONResponse({"ok": False, "error": "Audio er deaktiveret for denne profil"}, status_code=404)
    target = _audio_target_by_id(target_id)
    if not target:
        return JSONResponse({"ok": False, "error": "Audio target ikke fundet"}, status_code=404)
    try:
        level = int(data.get("level"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "Ugyldigt level"}, status_code=400)
    return await audio_targets.set_target_volume(target, level)


@app.get("/api/solar/status")
async def get_solar_status():
    return _solar_status()


@app.get("/api/air/status")
async def get_air_status():
    if hub_config.site() != "garden" and hub_config.garden_hub_url():
        payload = await _garden_camera_json("/api/air/status")
        if isinstance(payload, JSONResponse):
            return {"ok": True, "online": False, "remote": True, "error": "haven offline"}
        payload["remote"] = True
        return payload
    row = zigbee_air.status()
    if not row.get("online"):
        row = await zigbee_air.refresh()
    row.update(await outdoor_air.snapshot(_http))
    return row


@app.get("/api/fossibot/status")
async def get_fossibot_status():
    # Home has no battery of its own; in viewer mode it reads the garden's
    # over the same verified HTTPS hop as the camera. Read-only, like the camera.
    if fossibot_monitor is None and hub_config.camera_mode() == "viewer" and hub_config.garden_hub_url():
        payload = await _garden_camera_json("/api/fossibot/status")
        if isinstance(payload, JSONResponse):
            return {"enabled": True, "online": False, "remote": True, "error": "haven offline"}
        payload["remote"] = True
        return payload
    return _fossibot_status()


_switchbot_lock = asyncio.Lock()
_switchbot_last: dict = {"ok": False, "action": "", "error": ""}


async def _switchbot_run(action: str, *, proceed=None) -> tuple[bool, str]:
    """Send a SwitchBot command. Returns (ok, error).

    `proceed` is checked again after we hold the bot lock — a stale night/home
    press must withdraw if Simon has switched to tænd/sluk in the meantime.
    Waiters queue; they re-check instead of skipping as 'optaget'.
    """
    global _switchbot_last
    if action not in switchbot_bot.COMMANDS:
        return False, "Ukendt kommando"
    address = hub_config.switchbot_address()
    if not address:
        return False, "SwitchBot er ikke konfigureret"
    async with _switchbot_lock:
        if proceed is not None and not proceed():
            return False, "trukket"
        try:
            await switchbot_bot.send_command(address, action)
        except Exception as exc:
            _switchbot_last = {"ok": False, "action": action, "error": str(exc)}
            return False, "Kunne ikke nå SwitchBot"
    _switchbot_last = {"ok": True, "action": action, "error": ""}
    return True, ""


async def _apply_power_policy(status: dict) -> None:
    if power_ctrl is None or not hub_config.switchbot_address():
        return
    decision = power_ctrl.decide(
        status, sun_up=_sun_up(), someone_home=_someone_home()
    )
    if decision is None:
        return
    want_ac_on = decision.ac_on

    def still() -> bool:
        again = power_ctrl.decide(
            _fossibot_status(), sun_up=_sun_up(), someone_home=_someone_home()
        )
        return power.still_wants(decision, again)

    ok, error = await _switchbot_run("press", proceed=still)
    if not ok and error == "trukket":
        print(f"[power] {decision.source} press withdrawn (condition changed)")
        return
    if ok:
        power_ctrl.note_press(decision.source)
        print(f"[power] {decision.source} SwitchBot press → AC {'on' if want_ac_on else 'off'}")
    else:
        print(f"[power] {decision.source} press skipped: {error}")
    # Disk first, then Firestore — a floor cut kills the router before the
    # HTTP call returns. Failure to reach Firebase must not stop the policy.
    try:
        await fossibot_log.persist_policy_event(
            status,
            want_ac_on=want_ac_on,
            source=decision.source,
            threshold_percent=decision.threshold,
            pressed=ok,
            error=error,
            firebase_config=_load_firebase_config(),
            http_client=_http,
            outbox_path=FOSSIBOT_OUTBOX_FILE,
        )
    except Exception as exc:
        print(f"[power] event log failed: {exc}")
    await manager.broadcast({"type": "power_status", **_power_status()})


@app.get("/api/switchbot/status")
async def get_switchbot_status():
    address = hub_config.switchbot_address()
    return {
        "configured": bool(address),
        **_switchbot_last,
    }


@app.post("/api/switchbot/{action}")
async def set_switchbot_action(action: str):
    ok, error = await _switchbot_run(action)
    if not ok:
        code = 400 if error == "Ukendt kommando" else 409 if error == "SwitchBot er optaget" else 503 if "ikke konfigureret" in error else 502
        return JSONResponse({"ok": False, "error": error}, status_code=code)
    return {"ok": True, "action": action}


@app.get("/api/power/status")
async def get_power_status():
    return _power_status()


@app.post("/api/power/hold")
async def set_power_hold(data: dict = Body(default_factory=dict)):
    """Body {acOn: bool, duration: '1h'|'2h'|'5h'|'tomorrow'} sets a hold;
    {clear: true} drops it and lets the rules take over again."""
    if power_ctrl is None:
        return JSONResponse({"ok": False, "error": "Kun på haven-hubben"}, status_code=404)
    if data.get("clear") is True:
        await _clear_power_hold()
        return {"ok": True, **_power_status()}
    ac_on = data.get("acOn")
    if not isinstance(ac_on, bool):
        return JSONResponse({"ok": False, "error": "acOn skal være true eller false"}, status_code=400)
    ok, error = await _set_power_hold(ac_on, str(data.get("duration") or ""))
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    return {"ok": True, **_power_status()}


@app.post("/api/power/mode")
async def set_power_mode(data: dict = Body(default_factory=dict)):
    if power_ctrl is None:
        return JSONResponse({"ok": False, "error": "Kun på haven-hubben"}, status_code=404)
    ok, error = await _set_power_mode(str(data.get("mode") or ""))
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    return {"ok": True, **_power_status()}


@app.post("/api/solar/mode")
async def set_solar_mode(data: dict = Body(default_factory=dict)):
    global solar_status_cache
    if solar_ctrl is None:
        return JSONResponse({"ok": False, "error": "Solar er deaktiveret for denne profil"}, status_code=404)
    mode = str(data.get("mode", ""))
    if mode not in solar.VALID_MODES:
        return JSONResponse({"ok": False, "error": "Ugyldig mode"}, status_code=400)
    solar_ctrl.set_mode(mode)
    status = solar_ctrl.status()
    solar_status_cache = {k: v for k, v in status.items() if k != "now"}
    await manager.broadcast({"type": "solar_status", **status})
    return {"ok": True, **status}


@app.get("/api/devices")
async def get_devices():
    if not hub_config.feature_enabled("audio"):
        return []
    async with devices_lock:
        return list(devices.values())

@app.post("/api/devices")
async def add_device(data: dict):
    if not hub_config.feature_enabled("audio"):
        return JSONResponse({"error": "Audio er deaktiveret for denne profil"}, status_code=404)
    host = (data.get("ip") or "").strip()
    name = (data.get("name") or "").strip()
    if not host:
        return JSONResponse({"error": "ip er påkrævet"}, status_code=400)
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        return JSONResponse({"error": "Ugyldigt IP eller hostname"}, status_code=400)

    dev_id = _device_id(ip)
    device = {
        "id": dev_id,
        "name": name or f"Enhed ({ip})",
        "ip": ip,
        "auto_discovered": False,
    }
    async with devices_lock:
        devices[dev_id] = device
        save_devices(devices)
    await manager.broadcast({"type": "device_added", "device": device})
    return JSONResponse(device, status_code=201)

@app.delete("/api/devices/{device_id}")
async def delete_device(device_id: str):
    if not hub_config.feature_enabled("audio"):
        return JSONResponse({"error": "Audio er deaktiveret for denne profil"}, status_code=404)
    async with devices_lock:
        if device_id not in devices:
            return JSONResponse({"error": "Enhed ikke fundet"}, status_code=404)
        del devices[device_id]
        save_devices(devices)
    _forget_runtime_state(device_id)
    await manager.broadcast({"type": "device_removed", "device_id": device_id})
    return {"success": True}

# ─── REST: Hue bridge ────────────────────────────────────────────────────────
@app.get("/api/hue/status")
async def hue_status():
    if not hub_config.feature_enabled("hue"):
        return {"ip": None, "paired": False, "disabled": True}
    return hue_bridge.status()

@app.post("/api/hue/pair")
async def hue_pair(data: dict = {}):
    if not hub_config.feature_enabled("hue"):
        return {"ok": False, "error": "Hue er deaktiveret for denne profil"}
    # Tillad manuel IP-override
    if ip := (data.get("ip") or "").strip():
        hue_bridge.set_ip(ip)
    result = await hue_bridge.pair()
    if result["ok"]:
        rooms = await hue_bridge.get_rooms()
        global hue_rooms_cache
        hue_rooms_cache = rooms
        await manager.broadcast({"type": "hue_status", **hue_bridge.status()})
        await manager.broadcast({"type": "hue_rooms", "rooms": rooms})
    return result


def _gate_snapshot() -> dict:
    if gate_ctrl is None:
        return {
            "scene": 0,
            "scenes": gate_light.SCENES,
            "mode": "auto",
            "on": False,
            "online": False,
            "status": "",
            "ip": gate_light.GATE_IP,
        }
    return gate_ctrl.snapshot()


def _gate_persist(fields: dict) -> None:
    async def write() -> None:
        await gate_light.persist_fields(
            fields,
            firebase_config=_load_firebase_config(),
            http_client=_http,
        )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = _gate_loop
        if loop is None:
            return
        asyncio.run_coroutine_threadsafe(write(), loop)
        return
    loop.create_task(write())


def _on_gate_status(payload: bytes) -> None:
    if gate_ctrl is None:
        return
    online = gate_ctrl.note_status(payload)
    if online is True:
        gate_ctrl.apply(force=True)
    loop = _gate_loop
    if loop is not None:
        asyncio.run_coroutine_threadsafe(_broadcast_gate(), loop)


async def _broadcast_gate() -> None:
    await manager.broadcast({"type": "gate_scene", **_gate_snapshot()})


async def _start_gate() -> None:
    global gate_ctrl, _gate_loop
    _gate_loop = asyncio.get_running_loop()
    _gate_stop.clear()
    cfg = hub_config.solar_config()
    gate_ctrl = gate_light.GateController(
        lat=float(cfg.get("lat", 55.6761)),
        lon=float(cfg.get("lon", 12.5683)),
        tz=str(cfg.get("tz", "Europe/Copenhagen")),
        persist=_gate_persist,
    )
    doc = await gate_light.fetch_doc(
        firebase_config=_load_firebase_config(),
        http_client=_http,
    )
    gate_ctrl.hydrate(doc)
    print(
        f"[gate] hydrated mode={gate_ctrl.mode} cycle={gate_ctrl.cycle}",
        flush=True,
    )
    gate_light.start_status_watch(_on_gate_status, stop=_gate_stop)
    await asyncio.to_thread(gate_ctrl.apply)


async def _gate_tick() -> None:
    if gate_ctrl is None:
        return
    before = gate_ctrl.snapshot()
    await asyncio.to_thread(gate_ctrl.apply)
    stale = gate_ctrl.mark_stale_if_needed()
    after = gate_ctrl.snapshot()
    if stale or before != after:
        await _broadcast_gate()


async def _set_gate_mode(mode: str) -> dict | JSONResponse:
    if gate_ctrl is None:
        return JSONResponse({"ok": False, "status": "gate"}, status_code=404)
    try:
        payload = await asyncio.to_thread(gate_ctrl.set_mode, mode)
    except ValueError:
        return JSONResponse({"ok": False, "status": "mode"}, status_code=400)
    await _broadcast_gate()
    return {"ok": True, **payload}


async def _set_gate_cycle(scene: int) -> dict | JSONResponse:
    if gate_ctrl is None:
        return JSONResponse({"ok": False, "status": "gate"}, status_code=404)
    try:
        payload = await asyncio.to_thread(gate_ctrl.set_cycle, scene)
    except ValueError:
        return JSONResponse({"ok": False, "status": "scene"}, status_code=400)
    await _broadcast_gate()
    return {"ok": True, **payload}


@app.get("/api/gate/scene")
async def gate_scene_get():
    return {"ok": True, **_gate_snapshot()}


@app.post("/api/gate/mode")
async def gate_mode_post(request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    return await _set_gate_mode(str((body or {}).get("mode") or ""))


@app.post("/api/gate/reconnect")
async def gate_reconnect():
    if gate_ctrl is None:
        return JSONResponse({"ok": False, "status": "gate"}, status_code=404)
    payload = await asyncio.to_thread(gate_ctrl.reconnect)
    await _broadcast_gate()
    return {"ok": True, **payload}


@app.post("/api/gate/scene")
async def gate_scene_post(request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    raw = (body or {}).get("scene")
    if raw is None and gate_ctrl is not None:
        return await _set_gate_cycle(gate_light.next_scene(gate_ctrl.cycle or 0))
    try:
        scene = int(raw)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "status": "scene"}, status_code=400)
    return await _set_gate_cycle(scene)


# --- Vitrine (display-cabinet M5 at Ejderstedgade) ---------------------------

_vitrine_stop = threading.Event()
_vitrine_state: dict = {"online": False, "mode": None, "level": None}


def _on_vitrine_status(status: dict) -> None:
    if not status:
        return
    # The last will carries only {"online": false}: keep the last known mode.
    for key in ("mode", "level"):
        if status.get(key) is not None:
            _vitrine_state[key] = status[key]
    _vitrine_state["online"] = bool(status.get("online"))


@app.get("/api/vitrine")
async def vitrine_get():
    if hub_config.site() == "garden":
        return JSONResponse({"ok": False, "status": "vitrine"}, status_code=404)
    return {"ok": True, "modes": list(vitrine.MODES), **_vitrine_state}


@app.post("/api/vitrine")
async def vitrine_post(request: Request):
    if hub_config.site() == "garden":
        return JSONResponse({"ok": False, "status": "vitrine"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    try:
        payload = vitrine.command_payload(str(body.get("cmd") or ""), body.get("value"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "status": "cmd"}, status_code=400)
    try:
        await asyncio.to_thread(vitrine.publish, payload)
    except OSError as exc:
        print(f"[vitrine] publish failed: {exc}", flush=True)
        return JSONResponse({"ok": False, "status": "mqtt"}, status_code=502)
    cmd = str(body.get("cmd")).strip().lower()
    cmd = vitrine.ALIASES.get(cmd, cmd)
    if cmd == "styrke":
        _vitrine_state["level"] = int(body.get("value"))
    else:
        _vitrine_state["mode"] = cmd
    lights_log.log("vitrine", cmd=cmd, value=body.get("value"))
    return {"ok": True, "modes": list(vitrine.MODES), **_vitrine_state}


@app.get("/api/lights")
async def get_lights():
    if not hub_config.feature_enabled("lights"):
        return JSONResponse({"error": "Lys er deaktiveret for denne profil"}, status_code=404)
    return {"ok": True, "lights": lights_cache}


@app.get("/api/lights/log")
async def lights_event_log(limit: int = 80):
    return {"ok": True, "site": hub_config.site(), "events": lights_log.recent(limit)}


@app.post("/api/lights/scan")
async def scan_lights():
    if not hub_config.feature_enabled("lights"):
        return JSONResponse({"error": "Lys er deaktiveret for denne profil"}, status_code=404)
    global lights_cache
    found = await asyncio.to_thread(garden_lights.scan_lan)
    garden_lights.adopt_scan(found)
    lights_cache = await asyncio.to_thread(garden_lights.snapshot)
    await manager.broadcast({"type": "lights", "lights": lights_cache})
    return {"ok": True, "found": found, "lights": lights_cache}


@app.post("/api/lights/connect")
async def connect_lights(request: Request):
    if not hub_config.feature_enabled("lights"):
        return JSONResponse({"error": "Lys er deaktiveret for denne profil"}, status_code=404)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    light_id = str((body or {}).get("light_id") or "")
    state = await asyncio.to_thread(garden_lights.reconnect, light_id)
    _store_light_state(state)
    await manager.broadcast({"type": "lights", "lights": lights_cache})
    return {"ok": True, "light": state, "lights": lights_cache}


@app.post("/api/zigbee/permit")
async def zigbee_permit(request: Request):
    if not hub_config.feature_enabled("lights"):
        return JSONResponse({"error": "Lys er deaktiveret for denne profil"}, status_code=404)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    try:
        seconds = max(30, min(300, int((body or {}).get("seconds") or 180)))
    except (TypeError, ValueError):
        seconds = 180
    try:
        await zigbee_lights.permit(seconds)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
    return {"ok": True, "seconds": seconds}


@app.get("/api/zigbee/joins")
async def zigbee_joins():
    if not hub_config.feature_enabled("lights"):
        return JSONResponse({"error": "Lys er deaktiveret for denne profil"}, status_code=404)
    return {"ok": True, "joins": zigbee_lights.recent_joins()}

# ─── ADB constants (kiosk: Samsung Galaxy A12, se KIOSK.md) ───────────────────
KIOSK_PHONE_IP = hub_config.kiosk_phone_ip()
ADB_SERIAL = hub_config.adb_serial()

# ─── REST: Screen brightness (ADB) ───────────────────────────────────────────

async def _get_adb_serial() -> str | None:
    """Return ADB serial for the kiosk phone (Galaxy A12), auto-reconnecting if needed."""
    if not hub_config.feature_enabled("adbKiosk") or not ADB_SERIAL:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "adb", "devices",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        for line in out.decode().splitlines():
            if KIOSK_PHONE_IP in line and "device" in line:
                return line.split()[0]
        proc = await asyncio.create_subprocess_exec(
            "adb", "connect", ADB_SERIAL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        if b"connected" in out:
            return ADB_SERIAL
    except Exception:
        pass
    return None


async def _kiosk_status_loop() -> None:
    if not hub_config.feature_enabled("adbKiosk"):
        return
    serial = ADB_SERIAL or ""
    watchdog = kiosk_status.Watchdog()
    while True:
        try:
            was_up = bool(kiosk_status.cached().get("adb"))
            row = await asyncio.to_thread(kiosk_status.probe, serial)
            row["site"] = hub_config.site()
            kiosk_status.remember(row)
            if row.get("adb") and not was_up:
                # Back after a reboot or a flat battery: rotation and kiosk settings are gone.
                print(f"[kiosk] adb back on {row.get('serial')}, re-applying kiosk setup")
                await trigger_kiosk()
            if row.get("adb"):
                await asyncio.to_thread(watchdog.check, row["serial"])
            await kiosk_status.persist(
                row,
                site=hub_config.site(),
                firebase_config=_load_firebase_config(),
                http_client=_http,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[kiosk] heartbeat failed: {exc}")
        await asyncio.sleep(kiosk_status.INTERVAL_S)


@app.get("/api/kiosk/status")
async def get_kiosk_status():
    return {"ok": True, "site": hub_config.site(), **kiosk_status.cached()}


@app.put("/api/brightness/{level}")
async def set_brightness(level: int):
    if not hub_config.feature_enabled("adbKiosk"):
        return {"ok": False, "error": "adbKiosk disabled"}
    level = max(0, min(255, level))
    serial = await _get_adb_serial()
    if not serial:
        return {"ok": False, "error": "no ADB device"}
    proc = await asyncio.create_subprocess_exec(
        "adb", "-s", serial, "shell",
        f"settings put system screen_brightness {level}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    return {"ok": True, "brightness": level}


@app.post("/api/kiosk/wake")
async def wake_kiosk():
    """Re-hide Chrome/SystemUI after the idle clock. Keep this short — the full
    /api/kiosk script takes too long and can fight a just-granted fullscreen."""
    if not hub_config.feature_enabled("adbKiosk"):
        return {"ok": False, "error": "adbKiosk disabled"}
    serial = await _get_adb_serial()
    if not serial:
        return {"ok": False, "error": "no ADB device"}
    cmds = [
        f"adb -s {serial} shell settings put global policy_control immersive.full=com.android.chrome,{MULTIAPP_PACKAGE}",
        f"adb -s {serial} shell cmd statusbar collapse",
        f"adb -s {serial} shell settings put system screen_brightness 255",
    ]
    for cmd in cmds:
        proc = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
    return {"ok": True}


@app.post("/api/kiosk")
async def trigger_kiosk():
    if not hub_config.feature_enabled("adbKiosk"):
        return {"ok": False, "error": "adbKiosk disabled"}
    serial = await _get_adb_serial()
    if not serial:
        return {"ok": False, "error": "no ADB device"}
    cmds = [
        # Display & orientation
        f"adb -s {serial} shell settings put system accelerometer_rotation 0",
        f"adb -s {serial} shell settings put system user_rotation 1",
        f"adb -s {serial} shell cmd window set-user-rotation lock 1",
        # Pages are laid out for ~800×360 CSS px (DPR 2). Samsung's screen zoom can raise
        # the density to 360 (711×320) and crowd every card; pin it to 320.
        f"adb -s {serial} shell wm density 320",
        f"adb -s {serial} shell settings put system screen_brightness_mode 0",
        f"adb -s {serial} shell settings put system screen_brightness 255",
        # Never turn the screen off (int32 max ms ≈ 24.8 days; Android wraps internally)
        f"adb -s {serial} shell settings put system screen_off_timeout 2147483647",
        f"adb -s {serial} shell settings put global policy_control immersive.full=com.android.chrome,{MULTIAPP_PACKAGE}",
        # Skjul toast/overlay fra SystemUI (volume-HUD m.m. — se KIOSK.md §5/§11)
        f"adb -s {serial} shell cmd appops set com.android.systemui SYSTEM_ALERT_WINDOW deny",
        f"adb -s {serial} shell cmd appops set com.android.systemui TOAST_WINDOW deny",
        f"adb -s {serial} shell cmd statusbar collapse",
        # Keep doorphone calls audible, while media stays muted.
        f"adb -s {serial} shell media volume --stream 1 --set 0",
        f"adb -s {serial} shell media volume --stream 2 --set 7",
        f"adb -s {serial} shell media volume --stream 3 --set 0",
        f"adb -s {serial} shell media volume --stream 4 --set 0",
        f"adb -s {serial} shell media volume --stream 5 --set 7",
        f"adb -s {serial} shell settings put global zen_mode 0",
        f"adb -s {serial} shell cmd notification set_dnd off",
        # Prevent updates & restarts
        f"adb -s {serial} shell settings put global stay_on_while_plugged_in 3",
        f"adb -s {serial} shell settings put global heads_up_notifications_enabled 1",
        # Exempt Chrome and MultiApp from Doze / App Standby optimizations.
        f"adb -s {serial} shell dumpsys deviceidle whitelist +com.android.chrome",
        f"adb -s {serial} shell dumpsys deviceidle whitelist +{MULTIAPP_PACKAGE}",
        f"adb -s {serial} shell cmd appops set com.android.chrome RUN_IN_BACKGROUND allow",
        f"adb -s {serial} shell cmd appops set com.android.chrome RUN_ANY_IN_BACKGROUND allow",
        f"adb -s {serial} shell cmd appops set {MULTIAPP_PACKAGE} RUN_IN_BACKGROUND allow",
        f"adb -s {serial} shell cmd appops set {MULTIAPP_PACKAGE} RUN_ANY_IN_BACKGROUND allow",
        f"adb -s {serial} shell cmd appops set {MULTIAPP_PACKAGE} SYSTEM_ALERT_WINDOW allow",
        f"adb -s {serial} shell cmd appops set {MULTIAPP_PACKAGE} WAKE_LOCK allow",
        f"adb -s {serial} shell cmd appops set {MULTIAPP_PACKAGE} RECORD_AUDIO allow",
        f"adb -s {serial} shell cmd appops set {MULTIAPP_PACKAGE} CAMERA allow",
    ]
    for cmd in cmds:
        proc = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
    return {"ok": True}

# ─── Hub globals (Firebase m.m. — hub_globals.json, ikke i git) ───────────────
@app.get("/api/config")
async def app_config():
    return hub_config.public_config()


def _sha_file(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text if len(text) == 40 and all(c in "0123456789abcdef" for c in text) else ""


def page_dir() -> Path:
    """Prefer the directory hubctl static writes. backend/static is the old place."""
    if (SERVED_DIR / "index.html").is_file():
        return SERVED_DIR
    return STATIC_DIR


def _static_id() -> str:
    """Stamp written after a checked static upload. Not proof of the files on disk."""
    return _sha_file(Path(__file__).resolve().parents[1] / "static-id")


def _build_id() -> str:
    """Commit baked into the page directory. This is the page the process can serve."""
    return _sha_file(page_dir() / "build-id")


@app.get("/api/health")
async def health():
    static_id = _static_id()
    build_id = _build_id()
    return {
        "ok": True,
        "site": hub_config.site(),
        "cameraMode": hub_config.camera_mode(),
        "gardenUpstreamConfigured": bool(hub_config.garden_hub_url()),
        "release": os.environ.get("HUB_RELEASE", "development"),
        "staticId": static_id,
        "buildId": build_id,
        "staticMismatch": bool(static_id and build_id and static_id != build_id),
    }


def _load_firebase_config() -> dict:
    if not HUB_GLOBALS_FILE.is_file():
        return {}
    try:
        blob = json.loads(HUB_GLOBALS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    fb = blob.get("firebase")
    return fb if isinstance(fb, dict) else {}


def _audio(event: str, **fields):
    row = audio_log.log(event, **fields)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return row

    async def _mirror() -> None:
        await audio_log.persist_remote(
            row,
            firebase_config=_load_firebase_config(),
            http_client=_http,
            site=hub_config.site(),
        )

    loop.create_task(_mirror())
    return row


@app.get("/api/config/firebase")
async def hub_firebase_config():
    """Returnerer Firebase web client config til frontend (tom objekt hvis fil mangler)."""
    return _load_firebase_config()


# ─── REST: Spotify ────────────────────────────────────────────────────────────
@app.get("/api/spotify/status")
async def spotify_status():
    if not hub_config.feature_enabled("spotify"):
        return {"configured": False, "authenticated": False, "disabled": True}
    return {
        "configured": spotify.configured,
        "authenticated": spotify.authenticated,
        "connected": spotify.connected,
        "error": spotify.auth_message(),
    }

@app.get("/api/spotify/login")
async def spotify_login():
    if not hub_config.feature_enabled("spotify"):
        return JSONResponse({"error": "Spotify disabled"}, status_code=404)
    if not spotify.configured:
        return JSONResponse({"error": "Spotify not configured"}, status_code=500)
    return RedirectResponse(spotify.login_url())

@app.get("/api/spotify/callback")
async def spotify_callback(code: str = ""):
    if not hub_config.feature_enabled("spotify"):
        return JSONResponse({"error": "Spotify disabled"}, status_code=404)
    if not code:
        return JSONResponse({"error": "No code"}, status_code=400)
    ok = await spotify.handle_callback(code)
    if ok:
        return RedirectResponse("/")
    return JSONResponse({"error": "Auth failed"}, status_code=401)

@app.post("/api/spotify/voice")
async def spotify_voice(data: dict):
    if not hub_config.feature_enabled("spotify"):
        return JSONResponse({"error": "Spotify disabled"}, status_code=404)
    transcript = (data.get("transcript") or "").strip()
    if not transcript:
        return JSONResponse({"error": "No transcript"}, status_code=400)
    result = await spotify.voice_command(transcript)
    return result

@app.post("/api/spotify/voice/transcribe")
async def spotify_voice_transcribe(request: Request):
    if not hub_config.feature_enabled("spotify"):
        return JSONResponse({"error": "Spotify disabled"}, status_code=404)
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in {"audio/webm", "audio/ogg", "audio/mp4", "audio/wav", "audio/x-wav"}:
        return JSONResponse({"error": "Unsupported audio format"}, status_code=415)
    audio = await request.body()
    if not audio:
        return JSONResponse({"error": "Tom lydoptagelse"}, status_code=400)
    if len(audio) > 2_000_000:
        return JSONResponse({"error": "Lydoptagelsen er for stor"}, status_code=413)
    language = request.headers.get("x-voice-language", "en-US")
    ok, transcript = await spotify.transcribe_audio(audio, content_type, language)
    if not ok:
        return JSONResponse({"error": transcript}, status_code=502)
    return {"ok": True, "transcript": transcript}

@app.get("/api/spotify/now-playing")
async def spotify_now_playing():
    if not hub_config.feature_enabled("spotify"):
        return {}
    return await spotify.now_playing() or {}

@app.get("/api/spotify/devices")
async def spotify_devices():
    if not hub_config.feature_enabled("spotify"):
        return []
    return await spotify.devices()

@app.post("/api/spotify/pause")
async def spotify_pause():
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    ok = await spotify.pause()
    _audio("spotify.pause", ok=ok)
    if ok:
        _allow_garden_idle_keepalive_pulses()
        _mark_garden_audio_active()
    return {"ok": ok}

@app.post("/api/spotify/resume")
async def spotify_resume():
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    detail = await _prepare_garden_spotify_audio()
    if detail:
        return {"ok": False, "detail": detail}
    ok = await spotify.resume()
    _audio("spotify.resume", ok=ok)
    if ok:
        _mark_garden_audio_active()
    return {"ok": ok}

@app.post("/api/spotify/play-uris")
async def spotify_play_uris(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    uris = data.get("uris") or []
    offset = int(data.get("offset") or 0)
    position_ms = int(data.get("position_ms") or 0)
    detail = await _prepare_garden_spotify_audio()
    if detail:
        _audio("spotify.play-uris", ok=False, n=len(uris), offset=offset, detail=detail)
        return {"ok": False, "detail": detail}
    if hub_config.site() != "garden":
        dlna_ok, dlna_detail = await bo_dlna.stop()
        _audio("dlna.stop", ok=dlna_ok, reason="spotify.play-uris", detail=dlna_detail)
    ok, detail, duration_ms = await spotify.play_uris_queue(uris, offset, position_ms)
    first = next((u for u in uris if isinstance(u, str) and u.startswith("spotify:track:")), "")
    _audio(
        "spotify.play-uris",
        ok=ok,
        n=len(uris),
        offset=offset,
        uri=first,
        detail=detail,
    )
    resp: dict = {"ok": ok}
    if ok and duration_ms:
        remaining_ms = max(0, duration_ms - position_ms)
        resp["duration_ms"] = remaining_ms
        _mark_garden_audio_active((remaining_ms // 1000) + GARDEN_KEEPALIVE_SECONDS)
    elif ok:
        _mark_garden_audio_active()
    if not ok and detail:
        resp["detail"] = detail
    return resp

@app.post("/api/spotify/skip")
async def spotify_skip():
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    ok = await spotify.skip()
    if ok:
        _mark_garden_audio_active()
    return {"ok": ok}


@app.post("/api/spotify/previous")
async def spotify_previous():
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    ok = await spotify.previous()
    if ok:
        _mark_garden_audio_active()
    return {"ok": ok}

@app.post("/api/spotify/radio/build")
async def spotify_radio_build(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.build_radio_queue(
        (data.get("seed_uri") or "").strip(),
        (data.get("seed_name") or "").strip(),
        (data.get("seed_artist") or "").strip(),
    )

@app.post("/api/spotify/radio")
async def spotify_radio(data: dict = Body(default_factory=dict)):
    """Byg radio-kø (kræver JSON-body med seed_uri)."""
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.build_radio_queue(
        (data.get("seed_uri") or "").strip(),
        (data.get("seed_name") or "").strip(),
        (data.get("seed_artist") or "").strip(),
    )

@app.delete("/api/spotify/radio")
async def spotify_radio_stop():
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.stop_radio()

@app.post("/api/spotify/radio/save")
async def spotify_radio_save(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    tracks = data.get("tracks") or []
    if not isinstance(tracks, list):
        tracks = []
    import logging
    logging.warning(f"[radio/save] seed_name={data.get('seed_name')!r} tracks_len={len(tracks)} sample={tracks[:2]!r}")
    return await spotify.save_radio_playlist(
        (data.get("seed_name") or "").strip(),
        (data.get("seed_artist") or "").strip(),
        tracks,
    )

@app.delete("/api/spotify/playlist/{playlist_id}")
async def spotify_delete_playlist(playlist_id: str):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.unfollow_playlist(playlist_id)

@app.delete("/api/spotify/playlist/{playlist_id}/track")
async def spotify_delete_playlist_track(playlist_id: str, data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    position = data.get("position")
    if not isinstance(position, int):
        position = None
    return await spotify.remove_playlist_track(
        playlist_id,
        (data.get("track_uri") or "").strip(),
        position,
    )

@app.post("/api/spotify/album/build")
async def spotify_album_build(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.build_album_queue_from_track_uri((data.get("track_uri") or "").strip())

@app.post("/api/spotify/album")
async def spotify_album(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.build_album_queue_from_track_uri((data.get("track_uri") or "").strip())

@app.post("/api/spotify/save")
async def spotify_save(data: dict | None = Body(default=None)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    uri = (data or {}).get("uri") if data else None
    if isinstance(uri, str):
        uri = uri.strip() or None
    return await spotify.save_track(uri)

@app.get("/api/spotify/is-saved")
async def spotify_is_saved(uri: str | None = None):
    if not hub_config.feature_enabled("spotify"):
        return {"saved": False}
    u = (uri or "").strip() or None
    return {"saved": await spotify.is_track_saved(u)}

@app.get("/api/spotify/playlists")
async def spotify_playlists(limit: int = 50, offset: int = 0):
    if not hub_config.feature_enabled("spotify"):
        return {"items": []}
    return await spotify.list_playlists(limit=limit, offset=offset)

@app.post("/api/spotify/playlist/build")
async def spotify_playlist_build(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("spotify"):
        return {"ok": False, "error": "Spotify disabled"}
    return await spotify.build_playlist_queue((data.get("playlist_uri") or "").strip())

# ─── REST: Podcasts ───────────────────────────────────────────────────────────
# Live-kataloget sidder i Firestore `ejdersted/podcasts`. DEFAULT_SHOWS seeder
# dokumentet og er fallback hvis Firebase er nede. Kiosken henter GET /api/podcasts.
# Hvert show har en direkte media-URL (RSS enclosure eller SR-stream).
# Home spiller den via DLNA på B&O; garden via lokal decoder. Spotify Connect bruges
# ikke til podcasts — M5 er ikke et Connect-target, og Connect-Computer giver falsk play.
# Valgfri `spotify_id` er kun alias for gamle kiosk-klienter, ikke en afspilningsvej.
PODCAST_SHOWS = podcast_catalog.DEFAULT_SHOWS
PODCAST_CACHE_TTL = 30 * 60  # 30 min — afsnit udkommer typisk én gang om ugen
_podcast_cache: list[dict] = []
_podcast_cache_at: float = 0.0

# Track senest startet podcast-engine så vi kan dispatche pause/resume korrekt.
_active_podcast_engine: str = ""  # "spotify" | "dlna" | ""


def _show_key(sh: dict) -> str:
    """Stabil show-id ud mod frontend (entydig på tværs af kilder)."""
    if sh["source"] == "sr":
        return f"sr:{sh['id']}"
    if sh["source"] == "rss":
        return f"rss:{sh['id']}"
    return sh["id"]


def _find_show(show_id: str) -> dict | None:
    shows = podcast_catalog.current()
    for sh in shows:
        if _show_key(sh) == show_id:
            return sh
    # Tolerant fallback: rå ID uden prefix, or a retired Spotify show id.
    for sh in shows:
        if sh["id"] == show_id or sh.get("spotify_id") == show_id or sh.get("legacy_spotify_id") == show_id:
            return sh
    return None


def _rss_text(el: ET.Element | None, path: str) -> str:
    found = el.find(path) if el is not None else None
    return (found.text or "").strip() if found is not None else ""


def _rss_duration_ms(raw: str) -> int | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        if raw.isdigit():
            return int(raw) * 1000
        parts = [int(p) for p in raw.split(":")]
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + part
        return seconds * 1000
    except ValueError:
        return None


def _rss_date(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        return email.utils.parsedate_to_datetime(raw).astimezone(timezone.utc).date().isoformat()
    except Exception:
        return raw[:10]


async def _rss_feed(sh: dict) -> tuple[dict, list[dict]]:
    feed = sh.get("feed") or ""
    if not feed:
        return {}, []
    r = await _http.get(feed, timeout=20)
    r.raise_for_status()
    root = ET.fromstring(r.content.decode("utf-8-sig", errors="replace"))
    channel = root.find("channel")
    ns_itunes = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
    meta = {
        "title": _rss_text(channel, "title") or sh["fallback_name"],
        "image": "",
    }
    img = channel.find(f"{ns_itunes}image") if channel is not None else None
    if img is not None:
        meta["image"] = img.attrib.get("href", "")
    if not meta["image"]:
        meta["image"] = _rss_text(channel, "image/url")

    items: list[dict] = []
    for idx, item in enumerate(channel.findall("item") if channel is not None else []):
        guid = _rss_text(item, "guid") or _rss_text(item, "link") or _rss_text(item, "title")
        enclosure = item.find("enclosure")
        media_url = enclosure.attrib.get("url", "") if enclosure is not None else ""
        if not media_url:
            continue
        items.append({
            "id": guid,
            "uri": f"rss:{sh['id']}:{idx}",
            "name": _rss_text(item, "title") or sh["fallback_name"],
            "release_date": _rss_date(_rss_text(item, "pubDate")),
            "duration_ms": _rss_duration_ms(_rss_text(item, f"{ns_itunes}duration")),
            "media_url": media_url,
        })
    return meta, items


def _public_podcast_state() -> dict:
    state = dict(podcast_player_state)
    state["engine"] = _active_podcast_engine
    duration = max(0, int(state.get("durationMs") or 0))
    position = max(0, int(state.get("positionMs") or 0))
    if state.get("active") and state.get("playing"):
        elapsed = int((time.time() - float(state.get("updatedAt") or time.time())) * 1000)
        state["positionMs"] = min(
            position + elapsed,
            duration or 24 * 60 * 60 * 1000,
        )
    elif state.get("active") and duration > 0 and position >= duration - 1500:
        state["positionMs"] = 0
        if int(podcast_player_state.get("positionMs") or 0) != 0:
            podcast_player_state["positionMs"] = 0
            _schedule_podcast_firestore_sync()
    return state


def _schedule_podcast_firestore_sync() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_persist_podcast_to_firestore())


async def _persist_podcast_to_firestore() -> None:
    await player_state.persist_player_patch(
        player_state.player_patch(podcast_player_state, _active_podcast_engine),
        firebase_config=_load_firebase_config(),
        http_client=_http,
        site=hub_config.site(),
    )


async def _hydrate_podcast_from_firestore() -> None:
    global _active_podcast_engine
    doc = await player_state.fetch_player_doc(
        firebase_config=_load_firebase_config(),
        http_client=_http,
        site=hub_config.site(),
    )
    restored = player_state.state_from_doc(doc, hub_config.site())
    if not restored:
        return
    state, engine = restored
    podcast_player_state.update(state)
    _fill_podcast_identity_from_catalog()
    if engine:
        _active_podcast_engine = engine
    if not _active_podcast_engine:
        _active_podcast_engine = _podcast_transport()
    title = podcast_player_state.get("episodeTitle") or ""
    print(f"[player] restored podcast from firestore ({title})", flush=True)
    if (
        podcast_player_state.get("playing")
        and _podcast_transport() == "garden_sr"
        and not _garden_sr_alive()
    ):
        # ffmpeg died with the old process; the card should show play, not pause.
        podcast_player_state["playing"] = False
    _schedule_podcast_firestore_sync()


def _set_podcast_engine(name: str) -> None:
    global _active_podcast_engine
    _active_podcast_engine = name
    _schedule_podcast_firestore_sync()


def _set_podcast_state(**updates) -> dict:
    podcast_player_state.update(updates)
    podcast_player_state["updatedAt"] = time.time()
    _schedule_podcast_firestore_sync()
    return _public_podcast_state()


def _fill_podcast_identity_from_catalog() -> None:
    title = str(podcast_player_state.get("showTitle") or "").strip().lower()
    if not title:
        return
    for sh in podcast_catalog.current():
        if str(sh.get("fallback_name") or "").strip().lower() != title:
            continue
        if not podcast_player_state.get("source"):
            podcast_player_state["source"] = sh["source"]
        if not podcast_player_state.get("showId"):
            podcast_player_state["showId"] = _show_key(sh)
        return


def _podcast_transport() -> str:
    engine = _active_podcast_engine or str(podcast_player_state.get("engine") or "")
    if engine in ("rss", "dlna", "garden_sr", "spotify"):
        return engine
    source = str(podcast_player_state.get("source") or "")
    if source == "rss":
        return "rss" if hub_config.site() == "garden" else "dlna"
    if source == "sr":
        return "garden_sr" if hub_config.site() == "garden" else "dlna"
    if source == "spotify":
        return "spotify"
    return "dlna" if hub_config.site() != "garden" else ""


def _episode_public(ep: dict) -> dict:
    return {
        "id": ep.get("id") or "",
        "uri": ep.get("uri") or "",
        "name": ep.get("name") or "",
        "release_date": ep.get("release_date") or "",
        "duration_ms": ep.get("duration_ms") or 0,
    }


def _chronological_queue(episodes: list[dict]) -> list[dict]:
    # RSS/Omny feeds are normally newest-first; playback should follow the story
    # order, so we keep a canonical oldest->newest queue internally.
    return list(reversed(episodes))


async def _rss_meta_and_queue(sh: dict) -> tuple[dict, list[dict]]:
    meta, episodes = await _rss_feed(sh)
    queue = list(episodes) if sh.get("order") == "latest" else _chronological_queue(episodes)
    return meta, [
        {**ep, "uri": f"rss:{sh['id']}:{idx}"}
        for idx, ep in enumerate(queue)
    ]


async def _garden_bluealsa_device() -> str:
    """Return the garden speaker PCM with a precise operator-facing error."""
    if hub_config.site() != "garden":
        raise RuntimeError("Garden audio is unavailable on this kiosk")
    targets = _configured_audio_targets()
    target = next((t for t in targets if t.default), targets[0] if targets else None)
    if not target or target.type != "bluealsa" or not target.mac:
        raise RuntimeError("Havehøjttaleren er ikke konfigureret")
    status = await audio_targets.target_status(target)
    if not status.get("online"):
        status = await audio_targets.connect_target(target)
    if not status.get("online"):
        detail = str(status.get("error") or "").strip()
        if detail:
            raise RuntimeError(detail)
        if status.get("connected") and not status.get("playback"):
            raise RuntimeError("Højttaleren er forbundet, men A2DP-lydprofilen mangler")
        raise RuntimeError("Gå hen og tænd højttaleren")
    return f"bluealsa:DEV={target.mac},PROFILE=a2dp"


async def _prepare_garden_spotify_audio() -> str:
    if hub_config.site() != "garden":
        return ""
    await _stop_rss_player()
    await _stop_garden_sr_player()
    targets = _configured_audio_targets()
    target = next((t for t in targets if t.default), targets[0] if targets else None)
    before = await audio_targets.target_status(target) if target else {"online": False}
    try:
        snap = await spotify.now_playing()
    except Exception:
        snap = None
    try:
        await _garden_bluealsa_device()
    except RuntimeError as exc:
        _audio("spotify.prepare", ok=False, detail=str(exc))
        return str(exc)
    if garden_player_is_stale(snap, bool(before.get("online"))):
        if not await spotify.rebind_garden_player():
            detail = "Afspilleren startede ikke efter højttaleren kom tilbage"
            _audio("spotify.prepare", ok=False, detail=detail)
            return detail
    return ""


async def _stop_rss_player() -> None:
    global garden_rss_player, garden_rss_player_task
    proc = garden_rss_player
    garden_rss_player = None
    if proc and proc.returncode is None:
        with contextlib.suppress(Exception):
            if proc.stdin:
                proc.stdin.write(b"STOP\nQUIT\n")
                await proc.stdin.drain()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    if garden_rss_player_task:
        garden_rss_player_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await garden_rss_player_task
        garden_rss_player_task = None


async def _ensure_rss_player() -> asyncio.subprocess.Process:
    global garden_rss_player, garden_rss_player_task
    if garden_rss_player and garden_rss_player.returncode is None:
        return garden_rss_player

    device = await _garden_bluealsa_device()
    # Keep remote-control chatter on stdout, which is discarded below. Sending
    # it to an unread stderr pipe eventually fills the pipe and stalls audio.
    garden_rss_player = await asyncio.create_subprocess_exec(
        "mpg123",
        "-R",
        "--stereo",
        "--timeout",
        "0",
        "-a",
        device,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    garden_rss_player_task = asyncio.create_task(_watch_rss_player(garden_rss_player))
    return garden_rss_player


async def _send_rss_command(command: str) -> None:
    proc = await _ensure_rss_player()
    if not proc.stdin:
        raise RuntimeError("rss player stdin unavailable")
    proc.stdin.write((command.rstrip() + "\n").encode())
    await proc.stdin.drain()


async def _watch_rss_player(proc: asyncio.subprocess.Process) -> None:
    global garden_rss_player
    try:
        code = await proc.wait()
    except asyncio.CancelledError:
        return
    err = ""
    with contextlib.suppress(Exception):
        if proc.stderr:
            err = (await proc.stderr.read()).decode(errors="ignore").strip()
    if garden_rss_player is proc:
        garden_rss_player = None
    state = _public_podcast_state()
    if state.get("active") and state.get("source") == "rss" and state.get("playing"):
        duration = int(state.get("durationMs") or 0)
        position = int(state.get("positionMs") or 0)
        if duration <= 0 or position < duration - 10_000:
            show_id = str(state.get("showId") or "")
            sh = _find_show(show_id)
            if sh:
                print(f"[Podcast] mpg123 stopped early ({code}); restarting at {position}ms. {err}")
                ok, detail, _ = await _play_rss_index(sh, int(state.get("episodeIndex") or 0), position)
                if ok:
                    return
                _set_podcast_state(playing=False, positionMs=position, error=f"mpg123 restart fejlede: {detail}")
                return
        _set_podcast_state(playing=False, positionMs=0, error="")


async def _stop_garden_sr_player() -> None:
    global garden_sr_player, garden_sr_player_task
    proc = garden_sr_player
    garden_sr_player = None
    if proc and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(signal.SIGCONT)
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    if garden_sr_player_task and garden_sr_player_task is not asyncio.current_task():
        garden_sr_player_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await garden_sr_player_task
    garden_sr_player_task = None


async def _watch_garden_sr_player(proc: asyncio.subprocess.Process) -> None:
    global garden_sr_player
    try:
        code = await proc.wait()
    except asyncio.CancelledError:
        return
    err = ""
    with contextlib.suppress(Exception):
        if proc.stderr:
            err = (await proc.stderr.read()).decode(errors="ignore").strip()
    if garden_sr_player is not proc:
        return
    garden_sr_player = None
    state = _public_podcast_state()
    if state.get("active") and state.get("source") == "sr" and state.get("playing"):
        duration = int(state.get("durationMs") or 0)
        position = int(state.get("positionMs") or 0)
        finished = duration > 0 and position >= duration - 10_000
        _set_podcast_state(
            playing=False,
            positionMs=0 if finished else position,
            error="" if finished else f"SR-afspilleren stoppede ({code}) {err}".strip(),
        )


def _garden_sr_alive() -> bool:
    return bool(garden_sr_player and garden_sr_player.returncode is None)


def _sr_episode_id_from_state(state: dict) -> str:
    raw_id = str(state.get("episodeId") or "").strip()
    uri = str(state.get("episodeUri") or "")
    if uri.startswith("sr:episode:"):
        raw_id = uri.split(":", 2)[2].strip() or raw_id
    return raw_id


async def _sr_media_for_state(state: dict) -> tuple[str, str]:
    """URL + title for the current SR episode. Memory first, then SR API."""
    url = garden_sr_stream_url
    title = garden_sr_stream_title or str(state.get("episodeTitle") or "Sveriges Radio")
    if url:
        return url, title
    episode_id = _sr_episode_id_from_state(state)
    if not episode_id:
        raise RuntimeError("SR-afsnit mangler")
    ep_raw = await sr.get_episode(episode_id)
    if not ep_raw:
        raise RuntimeError(f"sr episode {episode_id} not found")
    url = sr.episode_media_url(ep_raw)
    if not url:
        raise RuntimeError("no media url")
    return url, str(ep_raw.get("title") or title)


async def _play_garden_sr_url(
    url: str, title: str, position_ms: int = 0
) -> tuple[bool, str]:
    global garden_sr_player, garden_sr_player_task
    global garden_sr_stream_url, garden_sr_stream_title
    if hub_config.site() != "garden":
        return False, "Garden audio is unavailable on this kiosk"
    if not shutil.which("ffmpeg"):
        return False, "Garden Pi mangler ffmpeg"
    try:
        device = await _garden_bluealsa_device()
    except RuntimeError as exc:
        return False, str(exc)
    await _stop_rss_player()
    await _stop_garden_sr_player()
    garden_sr_player = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0, position_ms) / 1000:.3f}",
        "-i",
        url,
        "-vn",
        "-ac",
        "2",
        "-ar",
        "44100",
        "-f",
        "alsa",
        device,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    await asyncio.sleep(1.2)
    if garden_sr_player.returncode is not None:
        err = ""
        if garden_sr_player.stderr:
            err = (await garden_sr_player.stderr.read()).decode(errors="ignore").strip()
        garden_sr_player = None
        return False, err or "SR-afspilleren kunne ikke starte"
    garden_sr_stream_url = url
    garden_sr_stream_title = title
    garden_sr_player_task = asyncio.create_task(_watch_garden_sr_player(garden_sr_player))
    _mark_garden_audio_active()
    return True, f"spiller {title}"


async def _play_rss_index(sh: dict, index: int, position_ms: int = 0) -> tuple[bool, str, dict]:
    global garden_rss_player, garden_rss_player_task
    meta, queue = await _rss_meta_and_queue(sh)
    if not queue:
        return False, "no episodes", {}
    index = max(0, min(index, len(queue) - 1))
    ep = queue[index]
    if hub_config.site() != "garden":
        ok, detail = await bo_dlna.play_url(ep.get("media_url") or "", title=ep.get("name") or sh["fallback_name"])
        if ok:
            await bo_link.expand_to_a9("dlna")
            public_queue = [_episode_public(e) for e in queue]
            _set_podcast_state(
                active=True,
                source="rss",
                showId=_show_key(sh),
                showTitle=meta.get("title") or sh["fallback_name"],
                episodeId=ep.get("id") or "",
                episodeUri=ep.get("uri") or "",
                episodeTitle=ep.get("name") or sh["fallback_name"],
                episodeIndex=index,
                queue=public_queue,
                playing=True,
                positionMs=0,
                durationMs=ep.get("duration_ms") or 0,
                error="",
            )
        return ok, detail, _episode_public(ep)
    await _stop_garden_sr_player()
    if garden_rss_player and garden_rss_player.returncode is None:
        proc = garden_rss_player
        garden_rss_player = None
        with contextlib.suppress(Exception):
            if proc.stdin:
                proc.stdin.write(b"STOP\nQUIT\n")
                await proc.stdin.drain()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        if garden_rss_player_task and garden_rss_player_task is not asyncio.current_task():
            garden_rss_player_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await garden_rss_player_task
        garden_rss_player_task = None
    try:
        await _send_rss_command(f"LOAD {ep['media_url']}")
        if position_ms > 0:
            await asyncio.sleep(0.3)
            await _send_rss_command(f"JUMP {max(0, position_ms // 1000)}s")
    except Exception as exc:
        return False, str(exc), {}

    public_queue = [_episode_public(e) for e in queue]
    _set_podcast_state(
        active=True,
        source="rss",
        showId=_show_key(sh),
        showTitle=meta.get("title") or sh["fallback_name"],
        episodeId=ep.get("id") or "",
        episodeUri=ep.get("uri") or "",
        episodeTitle=ep.get("name") or sh["fallback_name"],
        episodeIndex=index,
        queue=public_queue,
        playing=True,
        positionMs=max(0, position_ms),
        durationMs=ep.get("duration_ms") or 0,
        error="",
    )
    _mark_garden_audio_active(((ep.get("duration_ms") or 0) // 1000) + GARDEN_KEEPALIVE_SECONDS)
    return True, f"spiller {ep.get('name') or sh['fallback_name']}", _episode_public(ep)


async def _play_rss_url(url: str, title: str = "Podcast") -> tuple[bool, str]:
    """Play an RSS MP3 episode on the garden Pi's default BlueALSA target."""
    global garden_rss_player
    if garden_rss_player and garden_rss_player.returncode is None:
        garden_rss_player.terminate()
        try:
            await asyncio.wait_for(garden_rss_player.wait(), timeout=2)
        except asyncio.TimeoutError:
            garden_rss_player.kill()
            await garden_rss_player.wait()

    try:
        device = await _garden_bluealsa_device()
    except RuntimeError as exc:
        return False, str(exc)
    garden_rss_player = await asyncio.create_subprocess_exec(
        "mpg123", "-q", "-a", device, url,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    await asyncio.sleep(1.0)
    if garden_rss_player.returncode is not None:
        err = ""
        if garden_rss_player.stderr:
            err = (await garden_rss_player.stderr.read()).decode(errors="ignore")
        return False, (err or "mpg123 stoppede").strip()
    _mark_garden_audio_active()
    return True, f"spiller {title}"


def _catalog_prev() -> dict[str, dict]:
    return {
        str(row.get("show_id")): row
        for row in _podcast_cache
        if isinstance(row, dict) and row.get("show_id")
    }


async def _build_podcast_list() -> list[dict]:
    out: list[dict] = []
    prev_rows = _catalog_prev()
    for sh in podcast_catalog.current():
        key = _show_key(sh)
        prev = prev_rows.get(key)
        if sh["source"] == "spotify":
            ep = await spotify.get_show_latest_episode(sh["id"])
            if not ep:
                if prev:
                    out.append(prev)
                else:
                    print(f"[Podcast] skip spotify {sh['id']} — no episode")
                continue
            name = (prev or {}).get("show_name") or sh["fallback_name"]
            cover = (prev or {}).get("show_image") or ""
            if not cover:
                meta = await spotify.get_show(sh["id"])
                if not meta:
                    if prev:
                        out.append(prev)
                    else:
                        print(f"[Podcast] skip spotify {sh['id']} — no show")
                    continue
                name = meta.get("name") or name
                images = meta.get("images") or []
                cover = images[0].get("url", "") if images else ""
            out.append({
                "show_id": key,
                "source": "spotify",
                "show_name": name,
                "show_image": cover,
                "episode_id": ep.get("id"),
                "episode_uri": ep.get("uri"),
                "episode_name": ep.get("name"),
                "episode_release_date": ep.get("release_date"),
                "episode_duration_ms": ep.get("duration_ms"),
            })
        elif sh["source"] == "sr":
            try:
                pid = int(sh["id"])
            except ValueError:
                continue
            ep_raw = await sr.get_latest_episode(pid)
            if not ep_raw:
                if prev:
                    out.append(prev)
                else:
                    print(f"[Podcast] skip sr {sh['id']} — no episode")
                continue
            ep = sr.normalize_episode(ep_raw)
            name = (prev or {}).get("show_name") or sh["fallback_name"]
            image = (prev or {}).get("show_image") or ""
            if not image or not (prev or {}).get("show_name"):
                prog = await sr.get_program(pid)
                if prog:
                    name = prog.get("name") or name
                    image = prog.get("programimage") or image
                elif not prev:
                    print(f"[Podcast] skip sr {sh['id']} — no program")
                    continue
            out.append({
                "show_id": key,
                "source": "sr",
                "show_name": name,
                "show_image": image,
                "episode_id": ep["id"],
                "episode_uri": ep["uri"],
                "episode_name": ep["name"],
                "episode_release_date": ep["release_date"],
                "episode_duration_ms": ep["duration_ms"],
            })
        elif sh["source"] == "rss":
            try:
                meta, episodes = await _rss_feed(sh)
            except Exception as exc:
                print(f"[Podcast] rss {sh['id']} feed error — {exc}")
                if prev:
                    out.append(prev)
                    continue
                meta, episodes = {"title": sh["fallback_name"], "image": ""}, []
            if not episodes:
                print(f"[Podcast] rss {sh['id']} has no episodes yet")
                out.append({
                    "show_id": key,
                    "source": "rss",
                    "show_name": (meta.get("title") if meta else None) or (prev or {}).get("show_name") or sh["fallback_name"],
                    "show_image": (meta.get("image") if meta else None) or (prev or {}).get("show_image") or "",
                    "episode_id": "",
                    "episode_uri": "",
                    "episode_name": "",
                    "episode_release_date": "",
                    "episode_duration_ms": 0,
                })
                continue
            ep = episodes[0]
            out.append({
                "show_id": key,
                "source": "rss",
                "show_name": meta.get("title") or (prev or {}).get("show_name") or sh["fallback_name"],
                "show_image": meta.get("image") or (prev or {}).get("show_image") or "",
                "episode_id": ep["id"],
                "episode_uri": ep["uri"],
                "episode_name": ep["name"],
                "episode_release_date": ep["release_date"],
                "episode_duration_ms": ep["duration_ms"],
            })
    return out


@app.get("/api/podcasts")
async def list_podcasts(refresh: int = 0):
    """Katalog fra Firestore, beriget med cover + seneste afsnit. Cache 30 min."""
    if not hub_config.feature_enabled("podcasts"):
        return []
    global _podcast_cache, _podcast_cache_at
    before = podcast_catalog.fingerprint()
    await podcast_catalog.hydrate(
        firebase_config=_load_firebase_config(),
        http_client=_http,
        force=bool(refresh),
    )
    now = time.time()
    catalog_changed = podcast_catalog.fingerprint() != before
    if refresh or catalog_changed or not _podcast_cache or (now - _podcast_cache_at) >= PODCAST_CACHE_TTL:
        try:
            _podcast_cache = await _build_podcast_list()
            _podcast_cache_at = now
        except Exception as e:
            print(f"[Podcast] list error: {e}")
            if not _podcast_cache:
                return JSONResponse({"error": str(e)}, status_code=502)
    return _podcast_cache


async def _play_latest_spotify(sh: dict) -> tuple[bool, str, dict]:
    ep = await spotify.get_show_latest_episode(sh["id"])
    if not ep:
        return False, "no latest episode", {}
    uri = ep.get("uri") or ""
    if hub_config.site() == "garden":
        detail = await _prepare_garden_spotify_audio()
        if detail:
            return False, detail, _episode_public(ep)
    ok, detail = await spotify.play_episode(uri)
    ep_public = {
        "id": ep.get("id"),
        "name": ep.get("name"),
        "uri": uri,
        "release_date": ep.get("release_date"),
        "duration_ms": ep.get("duration_ms"),
    }
    if ok:
        _set_podcast_state(
            active=True,
            source="spotify",
            showId=_show_key(sh),
            showTitle=sh["fallback_name"],
            episodeId=ep_public["id"] or "",
            episodeUri=uri,
            episodeTitle=ep_public["name"] or sh["fallback_name"],
            episodeIndex=0,
            queue=[ep_public],
            playing=True,
            positionMs=0,
            durationMs=ep_public["duration_ms"] or 0,
            error="",
        )
    return ok, detail, ep_public


async def _play_latest_sr(sh: dict) -> tuple[bool, str, dict]:
    try:
        pid = int(sh["id"])
    except ValueError:
        return False, "bad sr id", {}
    ep_raw = await sr.get_latest_episode(pid)
    if not ep_raw:
        return False, "no latest episode", {}
    url = sr.episode_media_url(ep_raw)
    if not url:
        return False, "no media url", {}
    ep = sr.normalize_episode(ep_raw)
    title = ep.get("name") or sh["fallback_name"]
    if hub_config.site() == "garden":
        ok, detail = await _play_garden_sr_url(url, title)
    else:
        ok, detail = await bo_dlna.play_url(url, title=title)
        if ok:
            await bo_link.expand_to_a9("dlna")
    if ok:
        _set_podcast_state(
            active=True,
            source="sr",
            showId=_show_key(sh),
            showTitle=sh["fallback_name"],
            episodeId=ep.get("id") or "",
            episodeUri=ep.get("uri") or "",
            episodeTitle=title,
            episodeIndex=0,
            queue=[ep],
            playing=True,
            positionMs=0,
            durationMs=ep.get("duration_ms") or 0,
            error="",
        )
    return ok, detail, ep


async def _play_latest_rss(sh: dict) -> tuple[bool, str, dict]:
    _, queue = await _rss_meta_and_queue(sh)
    if not queue:
        return False, "no latest episode", {}
    index = 0 if sh.get("order") == "latest" else len(queue) - 1
    return await _play_rss_index(sh, index)


@app.post("/api/podcasts/play-latest")
async def play_latest_podcast(data: dict = Body(default_factory=dict)):
    """Spil seneste afsnit af et show på B&O M5. Dispatcher per source."""
    if not hub_config.feature_enabled("podcasts"):
        return JSONResponse({"ok": False, "error": "Podcasts disabled"}, status_code=404)
    show_id = (data.get("show_id") or "").strip()
    if not show_id:
        return JSONResponse({"ok": False, "error": "no show_id"}, status_code=400)
    sh = _find_show(show_id)
    if not sh:
        return JSONResponse({"ok": False, "error": f"unknown show: {show_id}"}, status_code=404)

    if sh["source"] == "spotify":
        ok, detail, ep = await _play_latest_spotify(sh)
        if ok:
            _set_podcast_engine("spotify")
        return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}

    if sh["source"] == "sr":
        ok, detail, ep = await _play_latest_sr(sh)
        if ok:
            _set_podcast_engine("garden_sr" if hub_config.site() == "garden" else "dlna")
        _audio("podcast.play", source="sr", ok=ok, title=(ep or {}).get("name"), detail=detail)
        return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}

    if sh["source"] == "rss":
        ok, detail, ep = await _play_latest_rss(sh)
        if ok:
            _set_podcast_engine("rss")
        _audio("podcast.play", source="rss", ok=ok, title=(ep or {}).get("name"), detail=detail)
        return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}

    return JSONResponse(
        {"ok": False, "error": f"unknown source: {sh['source']}"}, status_code=500
    )


@app.get("/api/podcasts/{show_id}/episodes")
async def list_show_episodes(show_id: str, limit: int = 20, offset: int = 0):
    """Hent en side af afsnit (drill-in). Dispatcher per source."""
    if not hub_config.feature_enabled("podcasts"):
        return {"episodes": [], "has_more": False, "offset": offset}
    sh = _find_show(show_id)
    if not sh:
        return {"episodes": [], "has_more": False, "offset": offset}
    src = sh["source"]
    real_id = sh["id"]

    if src == "spotify":
        items, has_more = await spotify.get_show_episodes(real_id, limit=limit, offset=offset)
        return {
            "episodes": [
                {
                    "id": ep.get("id"),
                    "uri": ep.get("uri"),
                    "name": ep.get("name"),
                    "release_date": ep.get("release_date"),
                    "duration_ms": ep.get("duration_ms"),
                }
                for ep in items
                if isinstance(ep, dict)
            ],
            "has_more": has_more,
            "offset": offset,
        }

    if src == "sr":
        try:
            pid = int(real_id)
        except ValueError:
            return {"episodes": [], "has_more": False, "offset": offset}
        # SR API er 1-indexed pages; oversæt offset/limit til (page, size)
        size = max(1, min(50, int(limit)))
        page = (max(0, int(offset)) // size) + 1
        raw, has_more = await sr.get_episodes(pid, page=page, size=size)
        return {
            "episodes": [sr.normalize_episode(ep) for ep in raw],
            "has_more": has_more,
            "offset": offset,
        }

    if src == "rss":
        try:
            _, episodes = await _rss_meta_and_queue(sh)
        except Exception:
            return {"episodes": [], "has_more": False, "offset": offset}
        start = max(0, int(offset))
        end = start + max(1, min(50, int(limit)))
        public = [
            {k: ep.get(k) for k in ("id", "uri", "name", "release_date", "duration_ms")}
            for ep in episodes[start:end]
        ]
        return {
            "episodes": public,
            "has_more": end < len(episodes),
            "offset": offset,
        }

    return {"episodes": [], "has_more": False, "offset": offset}


def _rss_show_keys(sh: dict) -> set[str]:
    return {
        str(sh.get("fallback_name") or "").strip().lower(),
        str(_show_key(sh)).lower(),
        str(sh.get("id") or "").strip().lower(),
        str(sh.get("spotify_id") or sh.get("legacy_spotify_id") or "").strip().lower(),
    }


async def _play_rss_matching_title(title: str, show_hint: str = "") -> tuple[bool, str, dict] | None:
    """Play an RSS episode whose title matches, optionally scoped to one show."""
    title_key = (title or "").strip().lower()
    hint_key = (show_hint or "").strip().lower()
    if not title_key:
        return None
    for sh in podcast_catalog.current():
        if sh.get("source") != "rss":
            continue
        keys = _rss_show_keys(sh)
        if hint_key and hint_key not in keys and not any(hint_key in k for k in keys if k):
            continue
        try:
            _, queue = await _rss_meta_and_queue(sh)
        except Exception:
            continue
        idx = next((i for i, ep in enumerate(queue) if str(ep.get("name") or "").strip().lower() == title_key), None)
        if idx is None:
            continue
        return await _play_rss_index(sh, idx)
    return None


async def _play_spotify_episode_as_rss(uri: str, title_hint: str = "", show_hint: str = "") -> tuple[bool, str, dict] | None:
    """Map a leftover Spotify episode URI onto a catalog RSS stream."""
    title = (title_hint or "").strip()
    sh = _find_show(show_hint) if show_hint else None
    if sh and sh.get("source") == "rss" and title:
        matched = await _play_rss_matching_title(title, show_hint)
        if matched is not None:
            return matched
    ep_id = uri.rsplit(":", 1)[-1]
    ep_meta = await spotify.get_episode(ep_id)
    show_sid = ""
    show_title = ""
    if isinstance(ep_meta, dict):
        title = title or str(ep_meta.get("name") or "").strip()
        show = ep_meta.get("show") if isinstance(ep_meta.get("show"), dict) else {}
        show_sid = str(show.get("id") or "").strip()
        show_title = str(show.get("name") or "").strip()
    sh = _find_show(show_sid) if show_sid else sh
    if sh and sh.get("source") == "rss" and title:
        matched = await _play_rss_matching_title(title, _show_key(sh))
        if matched is not None:
            return matched
    if title:
        return await _play_rss_matching_title(title, show_title or show_hint)
    return None


@app.post("/api/podcasts/play")
async def play_specific_episode(data: dict = Body(default_factory=dict)):
    """Spil et specifikt afsnit. Dispatcher per URI-prefix."""
    if not hub_config.feature_enabled("podcasts"):
        return JSONResponse({"ok": False, "error": "Podcasts disabled"}, status_code=404)
    uri = (data.get("episode_uri") or "").strip()
    if not uri:
        return JSONResponse({"ok": False, "error": "no episode_uri"}, status_code=400)

    if uri.startswith("spotify:episode:"):
        remapped = await _play_spotify_episode_as_rss(
            uri,
            title_hint=str(data.get("episode_title") or ""),
            show_hint=str(data.get("show_id") or ""),
        )
        if remapped is not None:
            ok, detail, ep = remapped
            if ok:
                _set_podcast_engine("rss")
            _audio("podcast.play", source="rss", ok=ok, title=(ep or {}).get("name"), detail=detail)
            return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}
        _audio("podcast.play", source="rss", ok=False, detail="ingen RSS-match for spotify:episode URI")
        return {"ok": False, "detail": "ingen RSS-match for spotify:episode URI", "player": _public_podcast_state()}

    if uri.startswith("sr:episode:"):
        sr_id = uri.split(":", 2)[2]
        ep_raw = await sr.get_episode(sr_id)
        if not ep_raw:
            return JSONResponse(
                {"ok": False, "error": f"sr episode {sr_id} not found"}, status_code=404
            )
        url = sr.episode_media_url(ep_raw)
        if not url:
            return JSONResponse({"ok": False, "error": "no media url"}, status_code=502)
        title = ep_raw.get("title") or "Sveriges Radio"
        sh = _find_show(str(data.get("show_id") or ""))
        if hub_config.site() == "garden":
            ok, detail = await _play_garden_sr_url(url, title)
        else:
            ok, detail = await bo_dlna.play_url(url, title=title)
        if ok:
            _set_podcast_engine("garden_sr" if hub_config.site() == "garden" else "dlna")
            if hub_config.site() != "garden":
                await bo_link.expand_to_a9("dlna")
            ep = sr.normalize_episode(ep_raw)
            _set_podcast_state(
                active=True,
                source="sr",
                showId=_show_key(sh) if sh else "",
                showTitle=(sh["fallback_name"] if sh else "Sveriges Radio"),
                episodeId=ep.get("id") or "",
                episodeUri=ep.get("uri") or uri,
                episodeTitle=title,
                episodeIndex=0,
                queue=[ep],
                playing=True,
                positionMs=0,
                durationMs=ep.get("duration_ms") or 0,
                error="",
            )
        _audio("podcast.play", source="sr", ok=ok, title=title, detail=detail)
        return {"ok": ok, "detail": detail, "player": _public_podcast_state()}

    if uri.startswith("rss:"):
        try:
            _, show_id, idx_raw = uri.split(":", 2)
            idx = int(idx_raw)
        except ValueError:
            return JSONResponse({"ok": False, "error": "bad rss episode uri"}, status_code=400)
        sh = _find_show(f"rss:{show_id}") or _find_show(show_id)
        if not sh or sh.get("source") != "rss":
            return JSONResponse({"ok": False, "error": f"rss show {show_id} not found"}, status_code=404)
        _, queue = await _rss_meta_and_queue(sh)
        queue_idx = next((i for i, ep in enumerate(queue) if ep.get("uri") == uri), -1)
        if queue_idx < 0:
            return JSONResponse({"ok": False, "error": f"rss episode {idx} not found"}, status_code=404)
        ok, detail, ep = await _play_rss_index(sh, queue_idx)
        if ok:
            _set_podcast_engine("rss")
        _audio("podcast.play", source="rss", ok=ok, title=(ep or {}).get("name"), detail=detail)
        return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}

    return JSONResponse(
        {"ok": False, "error": f"unknown uri scheme: {uri[:32]}"}, status_code=400
    )


@app.post("/api/podcasts/pause")
async def pause_podcast():
    """Pauser den senest startede podcast — dispatcher efter aktiv engine."""
    if not hub_config.feature_enabled("podcasts"):
        return {"ok": False, "error": "Podcasts disabled"}
    if _active_podcast_engine == "rss":
        return await podcast_player_pause()
    if _active_podcast_engine == "garden_sr":
        return await podcast_player_pause()
    if _active_podcast_engine == "dlna":
        ok, detail = await bo_dlna.pause()
        if ok:
            _allow_garden_idle_keepalive_pulses()
            _set_podcast_state(playing=False, positionMs=_public_podcast_state().get("positionMs") or 0)
        return {"ok": ok, "detail": detail, "engine": "dlna"}
    ok = await spotify.pause()
    if ok:
        _allow_garden_idle_keepalive_pulses()
        _set_podcast_state(playing=False, positionMs=_public_podcast_state().get("positionMs") or 0)
    return {"ok": ok, "engine": "spotify"}


@app.get("/api/podcasts/player")
async def get_podcast_player():
    if not hub_config.feature_enabled("podcasts"):
        return JSONResponse({"ok": False, "error": "Podcasts disabled"}, status_code=404)
    return {"ok": True, "player": _public_podcast_state()}


@app.post("/api/podcasts/player/pause")
async def podcast_player_pause():
    state = _public_podcast_state()
    if not state.get("active"):
        return {"ok": True, "player": state}
    kind = _podcast_transport()
    if kind == "rss":
        if hub_config.site() == "garden":
            await _send_rss_command("PAUSE")
        else:
            ok, detail = await bo_dlna.pause()
            if not ok:
                return {"ok": False, "error": detail or "pause fejlede", "player": state}
    elif kind == "spotify":
        if not await spotify.pause():
            return {"ok": False, "error": "spotify pause fejlede", "player": state}
    elif kind == "garden_sr":
        if _garden_sr_alive():
            garden_sr_player.send_signal(signal.SIGSTOP)
    elif kind == "dlna":
        ok, detail = await bo_dlna.pause()
        if not ok:
            return {"ok": False, "error": detail or "pause fejlede", "player": state}
    else:
        return {"ok": False, "error": "ingen aktiv podcast-engine", "player": state}
    _allow_garden_idle_keepalive_pulses()
    updated = _set_podcast_state(playing=False, positionMs=state.get("positionMs") or 0)
    _mark_garden_audio_active()
    return {"ok": True, "player": updated}


@app.post("/api/podcasts/player/resume")
async def podcast_player_resume():
    state = _public_podcast_state()
    if not state.get("active"):
        return {"ok": False, "error": "no active podcast", "player": state}
    kind = _podcast_transport()
    if kind == "rss":
        if hub_config.site() == "garden":
            if not garden_rss_player or garden_rss_player.returncode is not None:
                sh = _find_show(str(state.get("showId") or ""))
                if not sh:
                    return {"ok": False, "error": "unknown RSS show", "player": state}
                ok, detail, _ = await _play_rss_index(
                    sh,
                    int(state.get("episodeIndex") or 0),
                    int(state.get("positionMs") or 0),
                )
                if not ok:
                    return {"ok": False, "error": detail, "player": state}
            else:
                await _send_rss_command("PAUSE")
        else:
            ok, detail = await bo_dlna.resume()
            if not ok:
                return {"ok": False, "error": detail or "resume fejlede", "player": state}
    elif kind == "spotify":
        if not await spotify.resume():
            return {"ok": False, "error": "spotify resume fejlede", "player": state}
    elif kind == "garden_sr":
        if _garden_sr_alive():
            garden_sr_player.send_signal(signal.SIGCONT)
        else:
            try:
                url, title = await _sr_media_for_state(state)
            except RuntimeError as exc:
                return {"ok": False, "error": str(exc), "player": state}
            ok, detail = await _play_garden_sr_url(
                url, title, int(state.get("positionMs") or 0)
            )
            if not ok:
                return {"ok": False, "error": detail, "player": state}
    elif kind == "dlna":
        ok, detail = await bo_dlna.resume()
        if not ok:
            return {"ok": False, "error": detail or "resume fejlede", "player": state}
    else:
        return {"ok": False, "error": "ingen aktiv podcast-engine", "player": state}
    updated = _set_podcast_state(playing=True, positionMs=state.get("positionMs") or 0)
    _mark_garden_audio_active()
    return {"ok": True, "player": updated}


@app.post("/api/podcasts/player/seek")
async def podcast_player_seek(data: dict = Body(default_factory=dict)):
    state = _public_podcast_state()
    if not state.get("active"):
        return {"ok": False, "error": "no active podcast", "player": state}
    duration = int(state.get("durationMs") or 0)
    current = int(state.get("positionMs") or 0)
    if "positionSeconds" in data:
        target_ms = max(0, int(float(data.get("positionSeconds") or 0) * 1000))
    else:
        target_ms = current + int(float(data.get("offsetSeconds") or 0) * 1000)
    if duration > 0:
        target_ms = min(duration, target_ms)
    target_ms = max(0, target_ms)
    kind = _podcast_transport()
    if kind == "rss":
        if hub_config.site() == "garden":
            await _send_rss_command(f"JUMP {target_ms // 1000}s")
        else:
            ok, detail = await bo_dlna.seek(target_ms)
            if not ok:
                return {"ok": False, "error": detail or "spoling fejlede", "player": state}
    elif kind == "garden_sr":
        try:
            url, title = await _sr_media_for_state(state)
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc), "player": state}
        ok, detail = await _play_garden_sr_url(url, title, target_ms)
        if not ok:
            return {"ok": False, "error": detail, "player": state}
    elif kind == "dlna":
        ok, detail = await bo_dlna.seek(target_ms)
        if not ok:
            return {"ok": False, "error": detail or "spoling fejlede", "player": state}
    updated = _set_podcast_state(positionMs=target_ms)
    _mark_garden_audio_active()
    return {"ok": True, "player": updated}


@app.post("/api/podcasts/player/next")
async def podcast_player_next():
    state = _public_podcast_state()
    if state.get("source") != "rss":
        return {"ok": False, "error": "next only supported for RSS podcasts", "player": state}
    sh = _find_show(str(state.get("showId") or ""))
    queue = state.get("queue") if isinstance(state.get("queue"), list) else []
    idx = int(state.get("episodeIndex") or 0) + 1
    if not sh or idx >= len(queue):
        return {"ok": False, "error": "ingen næste episode", "player": state}
    ok, detail, ep = await _play_rss_index(sh, idx)
    return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}


@app.post("/api/podcasts/player/previous")
async def podcast_player_previous():
    state = _public_podcast_state()
    if state.get("source") != "rss":
        return {"ok": False, "error": "previous only supported for RSS podcasts", "player": state}
    sh = _find_show(str(state.get("showId") or ""))
    idx = max(0, int(state.get("episodeIndex") or 0) - 1)
    if not sh:
        return {"ok": False, "error": "unknown show", "player": state}
    ok, detail, ep = await _play_rss_index(sh, idx)
    return {"ok": ok, "detail": detail, "episode": ep, "player": _public_podcast_state()}


@app.post("/api/podcasts/player/clear")
async def podcast_player_clear():
    state = _public_podcast_state()
    _audio(
        "podcast.clear",
        source=state.get("source"),
        title=state.get("episodeTitle"),
        playing=state.get("playing"),
    )
    await _stop_rss_player()
    await _stop_garden_sr_player()
    if hub_config.site() != "garden" and state.get("source") in ("rss", "sr"):
        dlna_ok, dlna_detail = await bo_dlna.stop()
        _audio("dlna.stop", ok=dlna_ok, detail=dlna_detail)
    elif state.get("source") == "spotify":
        await spotify.pause()
        _audio("spotify.pause", reason="podcast.clear")
    _allow_garden_idle_keepalive_pulses()
    _set_podcast_state(
        active=False,
        source="",
        showId="",
        showTitle="",
        episodeId="",
        episodeUri="",
        episodeTitle="",
        episodeIndex=0,
        queue=[],
        playing=False,
        positionMs=0,
        durationMs=0,
        error="",
    )
    return {"ok": True, "player": _public_podcast_state()}


@app.get("/api/audio/log")
async def audio_event_log(limit: int = 40):
    return {"ok": True, "site": hub_config.site(), "events": audio_log.recent(limit)}


@app.get("/api/spotify/token")
async def spotify_token():
    """Return access token for Web Playback SDK (kræver `streaming` i seneste OAuth-scope)."""
    if not hub_config.feature_enabled("spotify"):
        return JSONResponse({"error": "Spotify disabled"}, status_code=404)
    token = await spotify.access_token_for_web_playback()
    if not token:
        return JSONResponse({"error": "Not authenticated"}, status_code=401)
    gs = spotify.granted_scope
    if gs and "streaming" not in gs.split():
        return JSONResponse(
            {
                "error": "missing_streaming_scope",
                "granted_scope": gs,
                "fix": "Åbn /api/spotify/login på denne hub og godkend igen (alle scopes).",
            },
            status_code=403,
        )
    return {"token": token, "scope": gs or None}


# ─── REST: Garden camera snapshot POC ─────────────────────────────────────────
def _request_client_host(request: Request) -> str:
    return request.client.host if request.client else ""


def _camera_publisher_allowed(request: Request) -> bool:
    """Only the configured garden Android kiosk may publish camera snapshots."""
    if hub_config.camera_mode() != "publisher" or hub_config.site() != "garden":
        return False
    return _request_client_host(request) in hub_config.camera_publisher_hosts()


async def _garden_camera_get(path: str) -> httpx.Response | JSONResponse:
    """Fetch a read-only camera resource from the garden over verified HTTPS."""
    upstream = hub_config.garden_hub_url()
    if not upstream:
        return JSONResponse(
            {
                "ok": False,
                "available": False,
                "error": "Garden camera upstream is not configured",
                "source": "garden-proxy",
            },
            status_code=503,
        )
    try:
        response = await _camera_http.get(f"{upstream}{path}")
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        return JSONResponse(
            {
                "ok": False,
                "available": False,
                "error": f"Garden camera unavailable: {type(exc).__name__}",
                "source": "garden-proxy",
            },
            status_code=502,
        )
    if response.status_code != 200:
        return JSONResponse(
            {
                "ok": False,
                "available": False,
                "error": f"Garden camera returned HTTP {response.status_code}",
                "source": "garden-proxy",
            },
            status_code=502,
        )
    return response


async def _garden_camera_delete(path: str) -> dict | JSONResponse:
    upstream = hub_config.garden_hub_url()
    if not upstream:
        return JSONResponse({"ok": False, "error": "Garden camera upstream is not configured"}, status_code=503)
    try:
        response = await _camera_http.delete(f"{upstream}{path}")
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        return JSONResponse({"ok": False, "error": f"Garden camera unavailable: {type(exc).__name__}"}, status_code=502)
    try:
        payload = response.json()
    except ValueError:
        payload = {"ok": response.status_code < 300}
    if response.status_code >= 400:
        detail = payload.get("error") if isinstance(payload, dict) else None
        return JSONResponse({"ok": False, "error": detail or f"HTTP {response.status_code}"}, status_code=response.status_code)
    return payload if isinstance(payload, dict) else {"ok": True}


async def _garden_camera_json(path: str) -> dict | JSONResponse:
    response = await _garden_camera_get(path)
    if isinstance(response, JSONResponse):
        return response
    try:
        payload = response.json()
    except ValueError:
        return JSONResponse(
            {
                "ok": False,
                "available": False,
                "error": "Garden camera returned invalid JSON",
                "source": "garden-proxy",
            },
            status_code=502,
        )
    if not isinstance(payload, dict):
        return JSONResponse(
            {
                "ok": False,
                "available": False,
                "error": "Garden camera returned an invalid payload",
                "source": "garden-proxy",
            },
            status_code=502,
        )
    payload["source"] = "garden-proxy"
    return payload


@app.get("/api/camera/publisher")
async def camera_publisher_status(request: Request):
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    return {
        "ok": True,
        "canPublish": _camera_publisher_allowed(request),
        "client": _request_client_host(request),
    }


@app.post("/api/camera/snapshot")
async def upload_camera_snapshot(request: Request):
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if not _camera_publisher_allowed(request):
        return JSONResponse({"ok": False, "error": "Only the garden kiosk may publish snapshots"}, status_code=403)

    content_type = request.headers.get("content-type", "")
    if "image/jpeg" not in content_type:
        return JSONResponse({"ok": False, "error": "Expected image/jpeg"}, status_code=415)

    body = await request.body()
    if not body:
        return JSONResponse({"ok": False, "error": "Empty snapshot"}, status_code=400)
    if len(body) > MAX_CAMERA_SNAPSHOT_BYTES:
        return JSONResponse({"ok": False, "error": "Snapshot too large"}, status_code=413)

    CAMERA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_file = CAMERA_SNAPSHOT_FILE.with_suffix(".tmp")
    tmp_file.write_bytes(body)
    tmp_file.replace(CAMERA_SNAPSHOT_FILE)
    presence = await camera_security.process_snapshot(
        dict(request.headers),
        body,
        firebase_config=_load_firebase_config(),
        http_client=_http,
    )
    await manager.broadcast({"type": "security_status", **presence})
    return {"ok": True, "bytes": len(body), "ts": CAMERA_SNAPSHOT_FILE.stat().st_mtime, "presence": presence}


@app.get("/api/camera/latest.jpg")
async def latest_camera_snapshot():
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() == "viewer":
        response = await _garden_camera_get("/api/camera/latest.jpg")
        if isinstance(response, JSONResponse):
            return response
        return Response(
            content=response.content,
            media_type=response.headers.get("content-type", "image/jpeg"),
            headers={"Cache-Control": "no-store, max-age=0", "X-Camera-Source": "garden-proxy"},
        )
    if not CAMERA_SNAPSHOT_FILE.is_file():
        return JSONResponse({"ok": False, "error": "No snapshot yet"}, status_code=404)
    return FileResponse(
        CAMERA_SNAPSHOT_FILE,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/api/camera/status")
async def camera_snapshot_status():
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() == "viewer":
        return await _garden_camera_json("/api/camera/status")
    if not CAMERA_SNAPSHOT_FILE.is_file():
        return {"ok": True, "available": False, "ts": None, "age": None, "bytes": 0, "presence": camera_security.public_state()}
    stat = CAMERA_SNAPSHOT_FILE.stat()
    return {
        "ok": True,
        "available": True,
        "ts": stat.st_mtime,
        "age": max(0, time.time() - stat.st_mtime),
        "bytes": stat.st_size,
        "presence": camera_security.public_state(),
    }


@app.get("/api/security/garden")
async def garden_security_status():
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() == "viewer":
        return await _garden_camera_json("/api/security/garden")
    return {"ok": True, "security": camera_security.public_state()}


@app.post("/api/security/garden/armed")
async def set_garden_security_armed(data: dict = Body(default_factory=dict)):
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() != "publisher":
        return JSONResponse(
            {"ok": False, "error": "Camera viewers cannot change garden security state"},
            status_code=403,
        )
    armed = bool(data.get("armed"))
    security = await camera_security.set_armed(
        armed,
        firebase_config=_load_firebase_config(),
        http_client=_http,
    )
    await manager.broadcast({"type": "security_status", **security})
    return {"ok": True, "security": security}


@app.get("/api/security/evidence")
async def garden_security_evidence_list():
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() == "viewer":
        return await _garden_camera_json("/api/security/evidence")
    return {"ok": True, "items": camera_security.list_evidence()}


@app.delete("/api/security/evidence/{event_id}")
async def garden_security_evidence_delete(event_id: str):
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() == "viewer":
        return await _garden_camera_delete(f"/api/security/evidence/{event_id}")
    if not camera_security.delete_evidence(event_id):
        return JSONResponse({"ok": False, "error": "Evidence not found"}, status_code=404)
    return {"ok": True, "id": event_id}


@app.get("/api/security/evidence/{event_id}.jpg")
async def garden_security_evidence(event_id: str):
    if not hub_config.feature_enabled("camera"):
        return JSONResponse({"ok": False, "error": "Camera disabled"}, status_code=404)
    if hub_config.camera_mode() == "viewer":
        response = await _garden_camera_get(f"/api/security/evidence/{event_id}.jpg")
        if isinstance(response, JSONResponse):
            return response
        return Response(
            content=response.content,
            media_type=response.headers.get("content-type", "image/jpeg"),
            headers={"Cache-Control": "no-store, max-age=0", "X-Camera-Source": "garden-proxy"},
        )
    evidence = camera_security.evidence_file(event_id)
    if evidence is None:
        return JSONResponse({"ok": False, "error": "Evidence not found"}, status_code=404)
    body = camera_presence.strip_evidence_stamp(evidence.read_bytes())
    return Response(
        content=body,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@app.get("/dashboard")
async def dashboard_page():
    dashboard_file = page_dir() / "dashboard.html"
    if dashboard_file.is_file():
        return FileResponse(dashboard_file, media_type="text/html")
    return JSONResponse({"ok": False, "error": "Dashboard not built"}, status_code=404)


_ICON_NO_CACHE = {"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"}
# iOS Safari caches /apple-touch-icon.png by origin. 404 those names so it
# has to follow the uniquely named <link rel="apple-touch-icon">.
_STALE_ICON_PATHS = {
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
    "/apple-touch-icon-180x180.png",
    "/apple-touch-icon-v3.png",
}
_ICON_FILES = (
    ("favicon.ico", "image/x-icon"),
    ("favicon-32x32.png", "image/png"),
    ("favicon-96x96.png", "image/png"),
    ("haven-icon-v4.png", "image/png"),
    ("haven-icon-v5.png", "image/png"),
    ("haven-manifest-192.png", "image/png"),
    ("haven-manifest-512.png", "image/png"),
    ("ejdersted-icon-v4.png", "image/png"),
    ("ejdersted-icon-v5.png", "image/png"),
    ("ejdersted-icon-v6.png", "image/png"),
    ("ejdersted-manifest-192.png", "image/png"),
    ("ejdersted-manifest-512.png", "image/png"),
    ("ejdersted-favicon-32.png", "image/png"),
    ("ejdersted-favicon-96.png", "image/png"),
    ("ejdersted-favicon.ico", "image/x-icon"),
    ("web-app-manifest-192x192.png", "image/png"),
    ("web-app-manifest-512x512.png", "image/png"),
)


def _register_icon_routes() -> None:
    def _make(filename: str, media: str):
        async def handler():
            target = page_dir() / filename
            if not target.is_file():
                return JSONResponse({"ok": False}, status_code=404)
            return FileResponse(target, media_type=media, headers=_ICON_NO_CACHE)

        handler.__name__ = f"icon_{filename.replace('.', '_')}"
        return handler

    for filename, media in _ICON_FILES:
        app.add_api_route(f"/{filename}", _make(filename, media), methods=["GET"])


_register_icon_routes()


class _IconCacheMiddleware:
    """Touch icon headers only. Do not read the body.

    The old HTTP middleware buffered every file, and uvicorn then aborted
    when that buffer disagreed with Content-Length. The browser was left
    with a script that ends in the middle.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if path in _STALE_ICON_PATHS:
            await Response(status_code=404, headers=_ICON_NO_CACHE)(scope, receive, send)
            return
        if not (
            path.startswith("/favicon")
            or path.startswith("/haven-icon")
            or path.startswith("/ejdersted-")
            or "apple-touch-icon" in path
        ):
            await self.app(scope, receive, send)
            return

        async def send_cached(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["cache-control"] = "no-store, max-age=0"
                headers["pragma"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_cached)


app.add_middleware(_IconCacheMiddleware)


# ─── Airbnb mode (home) ───────────────────────────────────────────────────────
# personal-assistant writes the stays to Firestore; the hub decides by its own
# clock. While a stay runs: no sound from our account or the hub, no garden
# camera, kiosk shows only the clock. There is deliberately no LAN endpoint to
# turn it off: guests are on this LAN.
AIRBNB_GUARD_S = 30
AIRBNB_REFRESH_S = 120
airbnb = airbnb_mode.AirbnbMode(BASE_DIR / "var" / "airbnb.json")


def _airbnb_enabled() -> bool:
    return hub_config.site() == "home"


async def _airbnb_silence(reason: str) -> None:
    state = _public_podcast_state()
    if state.get("active"):
        await podcast_player_clear()
    await spotify.pause()
    dlna_ok, dlna_detail = await bo_dlna.stop()
    _audio("airbnb.silence", reason=reason, dlna=dlna_ok, detail=dlna_detail)


async def _airbnb_enter() -> None:
    status = airbnb.status()
    _audio("airbnb.on", stay=status.get("current"), override=status.get("override"))
    await _airbnb_silence("enter")
    quiet = await bo_link.quiet_house()
    # Guests may use Bluetooth, on the M5 only. The A9 stays closed.
    quiet["m5BluetoothOpen"] = await bo_link.set_bluetooth_open(BEO_M5_IP, True)
    quiet["a9BluetoothClosed"] = await bo_link.set_bluetooth_open(BEO_A9_IP, False)
    _audio("airbnb.quiet", **quiet)
    await manager.broadcast({"type": "airbnb", **airbnb.status()})


async def _airbnb_exit() -> None:
    # Bluetooth is closed outside stays. Forget every pairing a guest made.
    forgotten: list[str] = []
    for ip in (BEO_M5_IP, BEO_A9_IP):
        await bo_link.set_bluetooth_open(ip, False)
        forgotten += await bo_link.forget_all_bluetooth(ip)
    _audio("airbnb.off", forgotten=forgotten)
    await manager.broadcast({"type": "airbnb", **airbnb.status()})


async def _airbnb_guard() -> None:
    """Backstop: our account or the hub must not be making sound."""
    playing = await spotify.now_playing()
    if isinstance(playing, dict) and playing.get("is_playing"):
        await _airbnb_silence("guard.spotify")
    elif _public_podcast_state().get("playing"):
        await _airbnb_silence("guard.podcast")


async def _airbnb_loop() -> None:
    last_refresh = 0.0
    while True:
        try:
            if time.monotonic() - last_refresh >= AIRBNB_REFRESH_S:
                await airbnb.refresh(firebase_config=_load_firebase_config(), http_client=_http)
                last_refresh = time.monotonic()
            if airbnb.evaluate():
                await (_airbnb_enter() if airbnb.active else _airbnb_exit())
            elif airbnb.active:
                await _airbnb_guard()
        except Exception as exc:
            print(f"[airbnb] loop error: {exc!r}", flush=True)
        await asyncio.sleep(AIRBNB_GUARD_S)


@app.get("/api/airbnb")
async def airbnb_status():
    if not _airbnb_enabled():
        return {"active": False, "enabled": False}
    return {"enabled": True, **airbnb.status()}


class _AirbnbGateMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and airbnb.active
            and airbnb_mode.blocks(scope.get("path") or "")
        ):
            response = JSONResponse(
                {"ok": False, "error": "Lejligheden er udlejet (Airbnb-tilstand)"},
                status_code=423,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(_AirbnbGateMiddleware)

# ─── Static files (SvelteKit build) — mount last ──────────────────────────────
_PAGE = page_dir()
if _PAGE.exists():
    app.mount("/", StaticFiles(directory=str(_PAGE), html=True), name="static")

def _tls_cert_paths() -> tuple[Path, Path]:
    """Resolve hub TLS material. Prefer env overrides, then repo certs/."""
    cert = Path(os.environ.get("HUB_TLS_CERT", BASE_DIR.parent / "certs" / "cert.pem"))
    key = Path(os.environ.get("HUB_TLS_KEY", BASE_DIR.parent / "certs" / "key.pem"))
    return cert, key


def _describe_tls_cert(cert: Path) -> str:
    """Best-effort subject/issuer summary so operators can spot self-signed leftovers."""
    if not shutil.which("openssl") or not cert.is_file():
        return cert.name
    try:
        proc = subprocess.run(
            ["openssl", "x509", "-in", str(cert), "-noout", "-subject", "-issuer", "-enddate"],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        text = (proc.stdout or "").strip().replace("\n", " | ")
        return text or cert.name
    except Exception:
        return cert.name


if __name__ == "__main__":
    import uvicorn

    cert, key = _tls_cert_paths()
    use_tls = cert.exists() and key.exists()
    port = 8443 if use_tls else 8000

    try:
        if use_tls:
            print(f"{hub_config.CONFIG.get('site', 'home')} Hub → https://0.0.0.0:8443")
            print(f"TLS: {_describe_tls_cert(cert)}")
            hint = BASE_DIR.parent / "certs" / "public-url.txt"
            if hint.is_file():
                print(f"Public URL hint: {hint.read_text(encoding='utf-8').strip()}")
            uvicorn.run(
                app,
                host="0.0.0.0",
                port=8443,
                log_level="warning",
                ssl_certfile=str(cert),
                ssl_keyfile=str(key),
            )
        else:
            print(f"{hub_config.CONFIG.get('site', 'home')} Hub → http://localhost:8000")
            uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            print(
                f"\nPort {port} is already in use — another Home Hub (or process) holds it.\n"
                f"Free the port, then start again:\n"
                f"  lsof -ti tcp:{port} | xargs kill -9\n"
            )
            raise SystemExit(1) from e
        raise
