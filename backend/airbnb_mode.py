"""Airbnb mode for the home hub.

While Ejderstedgade is let out, the flat must stay quiet: no music from the
kiosk, the garden or Simon's phone, no garden camera, and the kiosk shows only a
clock.

personal-assistant reads the Airbnb calendar feed every morning and writes the
stays to Firestore ``ejdersted/airbnb_home``::

    stays:    [{start: ISO-8601 with offset, end: ISO-8601 with offset}, ...]
    override: "on" | "off" | ""     (manual; wins over stays)
    syncedAt: ISO-8601

The hub decides by its own clock, so a morning without a sync does not leave
guests unprotected. The last good document is cached on disk for restarts
without Firestore.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import player_state

DOC_ID = "airbnb_home"


def _parse(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt


def current_stay(stays: Any, now: datetime) -> dict[str, str] | None:
    if not isinstance(stays, list):
        return None
    for stay in stays:
        if not isinstance(stay, dict):
            continue
        start, end = _parse(stay.get("start")), _parse(stay.get("end"))
        if start and end and start <= now < end:
            return {"start": stay["start"], "end": stay["end"]}
    return None


def next_stay(stays: Any, now: datetime) -> dict[str, str] | None:
    best: tuple[datetime, dict[str, str]] | None = None
    if not isinstance(stays, list):
        return None
    for stay in stays:
        if not isinstance(stay, dict):
            continue
        start, end = _parse(stay.get("start")), _parse(stay.get("end"))
        if start and end and start > now and (best is None or start < best[0]):
            best = (start, {"start": stay["start"], "end": stay["end"]})
    return best[1] if best else None


def is_active(doc: dict[str, Any], now: datetime) -> bool:
    override = str(doc.get("override") or "").strip().lower()
    if override == "on":
        return True
    if override == "off":
        return False
    return current_stay(doc.get("stays"), now) is not None


class AirbnbMode:
    def __init__(self, cache_path: Path):
        self._cache_path = cache_path
        self.doc: dict[str, Any] = self._load_cache()
        # Remember the last decision across restarts, so a stay that ended
        # while the hub was down still runs its exit (close Bluetooth etc.).
        self._active_path = cache_path.with_name(cache_path.stem + "_active.json")
        self.active = self._load_active()
        self.last_fetch_ok = False

    def _load_active(self) -> bool:
        try:
            return json.loads(self._active_path.read_text(encoding="utf-8")) is True
        except Exception:
            return False

    def _load_cache(self) -> dict[str, Any]:
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_cache(self) -> None:
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(json.dumps(self.doc), encoding="utf-8")
        except Exception as exc:
            print(f"[airbnb] cache write failed: {exc}", flush=True)

    async def refresh(self, *, firebase_config: dict[str, Any], http_client: Any) -> None:
        """Read Firestore. On any failure keep the last known document."""
        project_id = str(firebase_config.get("projectId") or os.getenv("FIREBASE_PROJECT_ID") or "")
        if not project_id or http_client is None:
            self.last_fetch_ok = False
            return
        params = []
        api_key = str(firebase_config.get("apiKey") or os.getenv("FIREBASE_API_KEY") or "")
        if api_key:
            params.append(("key", api_key))
        url = (
            f"https://firestore.googleapis.com/v1/projects/{project_id}/databases/(default)"
            f"/documents/ejdersted/{DOC_ID}"
        )
        try:
            response = await http_client.get(url, params=params, timeout=8)
        except Exception as exc:
            print(f"[airbnb] firestore read failed: {exc}", flush=True)
            self.last_fetch_ok = False
            return
        if response.status_code == 404:
            self.last_fetch_ok = True
            if self.doc:
                self.doc = {}
                self._save_cache()
            return
        if response.status_code >= 400:
            print(f"[airbnb] firestore read HTTP {response.status_code}", flush=True)
            self.last_fetch_ok = False
            return
        try:
            doc = player_state.decode_document(response.json())
        except Exception:
            self.last_fetch_ok = False
            return
        self.last_fetch_ok = True
        if doc != self.doc:
            self.doc = doc
            self._save_cache()

    def evaluate(self, now: datetime | None = None) -> bool:
        """Recompute ``active``. Returns True when it changed."""
        now = now or datetime.now(timezone.utc)
        was = self.active
        self.active = is_active(self.doc, now)
        if was != self.active:
            try:
                self._active_path.parent.mkdir(parents=True, exist_ok=True)
                self._active_path.write_text(json.dumps(self.active), encoding="utf-8")
            except Exception as exc:
                print(f"[airbnb] state write failed: {exc}", flush=True)
        return was != self.active

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        stays = self.doc.get("stays")
        return {
            "active": self.active,
            "override": str(self.doc.get("override") or ""),
            "current": current_stay(stays, now),
            "next": next_stay(stays, now),
            "syncedAt": str(self.doc.get("syncedAt") or ""),
            "firestoreOk": self.last_fetch_ok,
        }


# Paths the kiosk, the garden or anyone on the LAN could use to make sound or
# see the garden while guests are in. Pause/stop paths stay open.
_BLOCKED_EXACT = frozenset(
    {
        "/api/spotify/play-uris",
        "/api/spotify/resume",
        "/api/spotify/skip",
        "/api/spotify/previous",
        "/api/spotify/radio",
        "/api/spotify/radio/build",
        "/api/spotify/album",
        "/api/spotify/album/build",
        "/api/spotify/playlist/build",
        "/api/spotify/login",
        "/api/spotify/callback",
        "/api/spotify/token",
        "/api/podcasts/play",
        "/api/podcasts/play-latest",
        "/api/podcasts/player/resume",
        "/api/podcasts/player/next",
        "/api/podcasts/player/previous",
        "/api/podcasts/player/seek",
    }
)
_BLOCKED_PREFIXES = (
    "/api/spotify/voice",
    "/api/camera",
    "/api/security",
)


def blocks(path: str) -> bool:
    path = path.rstrip("/") or "/"
    return path in _BLOCKED_EXACT or any(path.startswith(p) for p in _BLOCKED_PREFIXES)
