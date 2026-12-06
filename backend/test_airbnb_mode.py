from __future__ import annotations
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import airbnb_mode

STAY = {"start": "2026-12-27T12:00:00+01:00", "end": "2027-01-02T12:00:00+01:00"}


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


class IsActiveTests(unittest.TestCase):
    def test_inside_a_stay(self):
        self.assertTrue(airbnb_mode.is_active({"stays": [STAY]}, _at("2026-12-30T03:00:00+01:00")))

    def test_before_check_in_noon(self):
        self.assertFalse(airbnb_mode.is_active({"stays": [STAY]}, _at("2026-12-27T11:59:00+01:00")))

    def test_ends_at_departure_noon(self):
        self.assertFalse(airbnb_mode.is_active({"stays": [STAY]}, _at("2027-01-02T12:00:00+01:00")))

    def test_override_on_without_stays(self):
        self.assertTrue(airbnb_mode.is_active({"override": "on"}, _at("2026-12-06T12:00:00+01:00")))

    def test_override_off_wins_over_a_stay(self):
        doc = {"stays": [STAY], "override": "off"}
        self.assertFalse(airbnb_mode.is_active(doc, _at("2026-12-30T03:00:00+01:00")))

    def test_ignores_naive_or_broken_times(self):
        doc = {"stays": [{"start": "2026-12-27T12:00:00", "end": "x"}]}
        self.assertFalse(airbnb_mode.is_active(doc, _at("2026-12-30T03:00:00+01:00")))

    def test_next_stay(self):
        later = {"start": "2027-05-30T12:00:00+02:00", "end": "2027-06-03T12:00:00+02:00"}
        nxt = airbnb_mode.next_stay([later, STAY], _at("2026-12-06T12:00:00+01:00"))
        self.assertEqual(nxt, STAY)


class BlocksTests(unittest.TestCase):
    def test_blocks_play_paths(self):
        for path in (
            "/api/spotify/play-uris",
            "/api/spotify/resume",
            "/api/podcasts/play",
            "/api/podcasts/play-latest",
            "/api/spotify/voice/transcribe",
            "/api/camera/latest.jpg",
        ):
            self.assertTrue(airbnb_mode.blocks(path), path)

    def test_leaves_stop_paths_open(self):
        for path in (
            "/api/spotify/pause",
            "/api/podcasts/pause",
            "/api/podcasts/player/pause",
            "/api/podcasts/player/clear",
            "/api/podcasts/player",
            "/api/airbnb",
            "/",
        ):
            self.assertFalse(airbnb_mode.blocks(path), path)


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    def _response(self, status: int, body: dict | None = None) -> MagicMock:
        r = MagicMock()
        r.status_code = status
        r.json.return_value = body or {}
        return r

    async def test_keeps_last_doc_when_firestore_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "airbnb.json"
            cache.write_text(json.dumps({"stays": [STAY]}), encoding="utf-8")
            mode = airbnb_mode.AirbnbMode(cache)
            http = MagicMock()
            http.get = AsyncMock(return_value=self._response(500))
            await mode.refresh(firebase_config={"projectId": "p"}, http_client=http)
            self.assertFalse(mode.last_fetch_ok)
            self.assertTrue(mode.evaluate(_at("2026-12-30T03:00:00+01:00")))

    async def test_reads_stays_from_firestore_and_caches_them(self):
        body = {
            "fields": {
                "stays": {
                    "arrayValue": {
                        "values": [
                            {
                                "mapValue": {
                                    "fields": {
                                        "start": {"stringValue": STAY["start"]},
                                        "end": {"stringValue": STAY["end"]},
                                    }
                                }
                            }
                        ]
                    }
                }
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "airbnb.json"
            mode = airbnb_mode.AirbnbMode(cache)
            http = MagicMock()
            http.get = AsyncMock(return_value=self._response(200, body))
            await mode.refresh(firebase_config={"projectId": "p"}, http_client=http)
            self.assertEqual(mode.doc["stays"], [STAY])
            self.assertEqual(json.loads(cache.read_text())["stays"], [STAY])
            self.assertTrue(mode.evaluate(_at("2026-12-30T03:00:00+01:00")))
            self.assertTrue(mode.status(_at("2026-12-30T03:00:00+01:00"))["active"])


class RestartTests(unittest.TestCase):
    def test_a_stay_that_ended_while_down_still_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "airbnb.json"
            cache.write_text(json.dumps({"stays": [STAY]}), encoding="utf-8")
            first = airbnb_mode.AirbnbMode(cache)
            self.assertTrue(first.evaluate(_at("2026-12-30T03:00:00+01:00")))
            again = airbnb_mode.AirbnbMode(cache)
            self.assertTrue(again.active)
            self.assertTrue(again.evaluate(_at("2027-01-05T09:00:00+01:00")))
            self.assertFalse(again.active)


if __name__ == "__main__":
    unittest.main()
