import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import spotify


def _client() -> spotify.Spotify:
    client = spotify.Spotify.__new__(spotify.Spotify)
    client._http = AsyncMock()
    client._last_connect_restart = 0.0
    client._m5_device_id = ""
    client._m5_device_at = 0.0
    client._spotify_user_id_cache = ""
    return client


HOME_DEVICES = [
    {"id": "phone", "name": "iPhone", "type": "Smartphone", "is_active": True},
    {"id": "kiosk", "name": "Ejdersted", "type": "Computer", "is_active": False},
    {"id": "m5", "name": "Beoplay M5", "type": "Speaker", "is_active": False},
]


class LibrespotStatusTests(unittest.TestCase):
    def test_maps_the_local_track_the_kiosk_should_follow(self):
        row = spotify.librespot_status_to_now_playing(
            {
                "paused": False,
                "stopped": False,
                "track": {
                    "name": "Deeper Dark",
                    "artist_names": ["Pip Millett"],
                    "album_name": "Deeper Dark",
                    "album_cover_url": "https://i.scdn.co/image/x",
                    "uri": "spotify:track:3cvKUJL7vSRgV5cWh7czXW",
                    "position": 2510,
                    "duration": 189546,
                },
            }
        )
        self.assertEqual(row["name"], "Deeper Dark")
        self.assertEqual(row["artist"], "Pip Millett")
        self.assertTrue(row["is_playing"])
        self.assertEqual(row["progress_ms"], 2510)

    def test_paused_local_player_is_not_playing(self):
        row = spotify.librespot_status_to_now_playing(
            {"paused": True, "stopped": False, "track": {"uri": "spotify:track:abc", "name": "Cuidado"}}
        )
        self.assertFalse(row["is_playing"])

    def test_clock_past_the_track_is_not_playing(self):
        row = spotify.librespot_status_to_now_playing(
            {
                "paused": False,
                "stopped": False,
                "track": {
                    "uri": "spotify:track:abc",
                    "name": "Glory",
                    "position": 374826,
                    "duration": 231205,
                },
            }
        )
        self.assertFalse(row["is_playing"])
        self.assertEqual(row["progress_ms"], 374826)


class GardenPlayerStaleTests(unittest.TestCase):
    def test_dead_a2dp_is_stale(self):
        self.assertTrue(spotify.garden_player_is_stale({"is_playing": True}, False))

    def test_live_idle_player_is_not_stale(self):
        self.assertFalse(spotify.garden_player_is_stale(None, True))

    def test_progress_past_the_end_is_stale(self):
        self.assertTrue(
            spotify.garden_player_is_stale(
                {"progress_ms": 374826, "duration_ms": 231205, "is_playing": True},
                True,
            )
        )


class FindSpeakerTests(unittest.IsolatedAsyncioTestCase):
    async def test_home_picks_m5_never_phone_or_kiosk(self):
        client = _client()
        with (
            patch.object(client, "devices", AsyncMock(return_value=HOME_DEVICES)),
            patch.object(spotify.hub_config, "site", return_value="home"),
            patch.object(spotify.hub_config, "spotify_connect_device", return_value=""),
        ):
            self.assertEqual(await client._find_speaker_device_id(), "m5")

    async def test_home_without_m5_is_none_if_wake_fails(self):
        client = _client()
        only_phone = [d for d in HOME_DEVICES if d["id"] != "m5"]
        with (
            patch.object(client, "devices", AsyncMock(return_value=only_phone)),
            patch.object(spotify.hub_config, "site", return_value="home"),
            patch.object(spotify.hub_config, "spotify_connect_device", return_value=""),
            patch.object(spotify.hub_config, "bo_speakers_enabled", return_value=True),
            patch.object(client, "_bind_m5", AsyncMock(return_value=None)),
        ):
            self.assertIsNone(await client._find_speaker_device_id())

    async def test_home_wakes_m5_when_web_api_hides_it(self):
        client = _client()
        only_phone = [d for d in HOME_DEVICES if d["id"] != "m5"]
        with (
            patch.object(client, "devices", AsyncMock(return_value=only_phone)),
            patch.object(spotify.hub_config, "site", return_value="home"),
            patch.object(spotify.hub_config, "spotify_connect_device", return_value=""),
            patch.object(spotify.hub_config, "bo_speakers_enabled", return_value=True),
            patch.object(client, "_bind_m5", AsyncMock(return_value="m5-zeroconf")),
        ):
            self.assertEqual(await client._find_speaker_device_id(), "m5-zeroconf")

    async def test_home_uses_cached_m5_without_waking(self):
        client = _client()
        client._remember_m5("cached-m5")
        bind = AsyncMock(return_value="should-not-run")
        with (
            patch.object(client, "devices", AsyncMock(return_value=[])),
            patch.object(client, "_bind_m5", bind),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            self.assertEqual(await client._find_speaker_device_id(), "cached-m5")
        bind.assert_not_called()

    async def test_target_is_house_speaker_not_active_phone(self):
        client = _client()
        with patch.object(client, "_find_speaker_device_id", AsyncMock(return_value="m5")):
            self.assertEqual(await client._target_device_id(), "m5")


class PlayUrisQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_home_without_speaker_does_not_call_spotify(self):
        client = _client()
        client._http.put = AsyncMock()
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_find_speaker_device_id", AsyncMock(return_value=None)),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            ok, detail, duration = await client.play_uris_queue(["spotify:track:abc"])
        self.assertFalse(ok)
        self.assertEqual(detail, "Højttaleren er ikke på Spotify")
        self.assertEqual(duration, 0)
        client._http.put.assert_not_called()

    async def test_home_ok_only_when_m5_plays_that_uri(self):
        client = _client()
        put = MagicMock()
        put.status_code = 204
        put.text = ""
        client._http.put = AsyncMock(return_value=put)
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_find_speaker_device_id", AsyncMock(return_value="m5")),
            patch.object(client, "_playback_matches", AsyncMock(return_value=True)),
            patch.object(client, "_beolink_expand", AsyncMock()),
            patch.object(client, "_track_duration", AsyncMock(return_value=180000)),
            patch.object(spotify.asyncio, "sleep", AsyncMock()),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            ok, detail, duration = await client.play_uris_queue(["spotify:track:abc"])
        self.assertTrue(ok)
        self.assertEqual(detail, "")
        self.assertEqual(duration, 180000)
        params = client._http.put.call_args.kwargs["params"]
        self.assertEqual(params, {"device_id": "m5"})
        body = client._http.put.call_args.kwargs["json"]
        self.assertEqual(body["uris"], ["spotify:track:abc"])

    async def test_home_sends_remaining_queue_not_one_track(self):
        client = _client()
        put = MagicMock()
        put.status_code = 204
        put.text = ""
        client._http.put = AsyncMock(return_value=put)
        uris = ["spotify:track:aaa", "spotify:track:bbb", "spotify:track:ccc"]
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_find_speaker_device_id", AsyncMock(return_value="m5")),
            patch.object(client, "_playback_matches", AsyncMock(return_value=True)),
            patch.object(client, "_beolink_expand", AsyncMock()),
            patch.object(client, "_track_duration", AsyncMock(return_value=1000)),
            patch.object(spotify.asyncio, "sleep", AsyncMock()),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            ok, detail, _ = await client.play_uris_queue(uris)
        self.assertTrue(ok)
        self.assertEqual(detail, "")
        body = client._http.put.call_args.kwargs["json"]
        self.assertEqual(body["uris"], uris)
        self.assertEqual(body["offset"], {"position": 0})
        queued = getattr(client, "_queue_task", None)
        if queued:
            await queued
        posts = [c.kwargs for c in client._http.post.await_args_list]
        self.assertEqual(
            [p["params"]["uri"] for p in posts],
            ["spotify:track:bbb", "spotify:track:ccc"],
        )
        self.assertTrue(all(p["params"]["device_id"] == "m5" for p in posts))

    async def test_home_rebinds_after_device_not_found(self):
        client = _client()
        missing = MagicMock()
        missing.status_code = 404
        missing.text = '{"error":{"message":"Device not found"}}'
        ok = MagicMock()
        ok.status_code = 204
        ok.text = ""
        client._http.put = AsyncMock(side_effect=[missing, ok])
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_find_speaker_device_id", AsyncMock(side_effect=["stale", "fresh"])),
            patch.object(client, "_playback_matches", AsyncMock(return_value=True)),
            patch.object(client, "_beolink_expand", AsyncMock()),
            patch.object(client, "_track_duration", AsyncMock(return_value=1000)),
            patch.object(spotify.asyncio, "sleep", AsyncMock()),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            success, detail, _ = await client.play_uris_queue(["spotify:track:abc"])
        self.assertTrue(success)
        self.assertEqual(detail, "")
        self.assertEqual(client._http.put.call_args.kwargs["params"], {"device_id": "fresh"})
        self.assertEqual(client._m5_device_id, "fresh")

    async def test_home_rejects_play_on_wrong_device_or_track(self):
        client = _client()
        put = MagicMock()
        put.status_code = 204
        put.text = ""
        client._http.put = AsyncMock(return_value=put)
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_find_speaker_device_id", AsyncMock(return_value="m5")),
            patch.object(client, "_playback_matches", AsyncMock(return_value=False)),
            patch.object(client, "_beolink_expand", AsyncMock()),
            patch.object(spotify.asyncio, "sleep", AsyncMock()),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            ok, detail, duration = await client.play_uris_queue(["spotify:track:abc"])
        self.assertFalse(ok)
        self.assertEqual(detail, "Højttaleren startede ikke sangen")
        self.assertEqual(duration, 0)


class GardenLocalPlayerTests(unittest.IsolatedAsyncioTestCase):
    async def test_garden_play_uses_local_player(self):
        client = _client()
        local = AsyncMock(return_value=(True, "", 1000))
        client._http.put = AsyncMock()
        with (
            patch.object(spotify.hub_config, "site", return_value="garden"),
            patch.object(client, "_play_garden_uris", local),
        ):
            ok, detail, duration = await client.play_uris_queue(["spotify:track:abc"])
        local.assert_awaited_once()
        self.assertTrue(ok)
        self.assertEqual(detail, "")
        self.assertEqual(duration, 1000)
        client._http.put.assert_not_called()

    async def test_garden_player_down_is_silent(self):
        client = _client()
        client._http.put = AsyncMock()
        with (
            patch.object(spotify.hub_config, "site", return_value="garden"),
            patch.object(client, "_play_garden_uris", AsyncMock(return_value=(False, "", 0))),
        ):
            ok, detail, _ = await client.play_uris_queue(["spotify:track:abc"])
        self.assertFalse(ok)
        self.assertEqual(detail, "")
        self.assertNotIn("offline", detail.lower())
        client._http.put.assert_not_called()

    async def test_garden_pause_hits_local_player(self):
        client = _client()
        post = AsyncMock(return_value=True)
        with (
            patch.object(spotify.hub_config, "site", return_value="garden"),
            patch.object(client, "_garden_player_post", post),
        ):
            self.assertTrue(await client.pause())
        post.assert_awaited_with("/player/pause")


class PauseTargetsHouseTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_without_house_speaker_touches_nothing(self):
        # The account is shared with the garden. With no house speaker, a home
        # pause must not pause whatever is active elsewhere.
        client = _client()
        client._http.put = AsyncMock()
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_target_device_id", AsyncMock(return_value=None)),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            self.assertTrue(await client.pause())
        client._http.put.assert_not_called()

    async def test_pause_only_targets_house_speaker(self):
        client = _client()
        put = MagicMock()
        put.status_code = 204
        client._http.put = AsyncMock(return_value=put)
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_target_device_id", AsyncMock(return_value="m5")),
            patch.object(spotify.hub_config, "site", return_value="home"),
        ):
            self.assertTrue(await client.pause())
        self.assertEqual(client._http.put.call_count, 1)
        self.assertEqual(client._http.put.call_args.kwargs["params"], {"device_id": "m5"})


def _player(device: dict, uri: str = "spotify:track:garden", playing: bool = True) -> MagicMock:
    r = MagicMock()
    r.status_code = 200
    r.content = b"x"
    r.json.return_value = {
        "device": device,
        "is_playing": playing,
        "progress_ms": 1000,
        "item": {"uri": uri, "name": "Song", "duration_ms": 200000, "artists": [{"name": "A"}], "album": {"name": "Al", "images": []}},
    }
    return r


class NowPlayingOwnDeviceTests(unittest.IsolatedAsyncioTestCase):
    """Home must only see the house speaker, garden only its own player."""

    async def _now_playing(self, site: str, device: dict, connect_name: str = "") -> dict | None:
        client = _client()
        empty_queue = MagicMock()
        empty_queue.status_code = 200
        empty_queue.json.return_value = {"queue": []}
        client._http.get = AsyncMock(side_effect=[_player(device), empty_queue])
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_garden_now_playing", AsyncMock(return_value=None)),
            patch.object(spotify.hub_config, "site", return_value=site),
            patch.object(spotify.hub_config, "spotify_connect_device", return_value=connect_name),
        ):
            return await client.now_playing()

    async def test_home_ignores_garden_playback(self):
        garden = {"id": "g", "name": "Ejdersted Garden", "type": "Speaker"}
        self.assertIsNone(await self._now_playing("home", garden))

    async def test_home_ignores_a_phone_playing_on_itself(self):
        phone = {"id": "phone", "name": "iPhone", "type": "Smartphone"}
        self.assertIsNone(await self._now_playing("home", phone))

    async def test_home_sees_the_m5(self):
        m5 = {"id": "m5", "name": "Beoplay M5", "type": "Speaker"}
        row = await self._now_playing("home", m5)
        self.assertEqual(row["uri"], "spotify:track:garden")
        self.assertTrue(row["is_playing"])

    async def test_garden_fallback_ignores_the_m5_at_home(self):
        m5 = {"id": "m5", "name": "Beoplay M5", "type": "Speaker"}
        self.assertIsNone(await self._now_playing("garden", m5, connect_name="Ejdersted Garden"))

    async def test_garden_fallback_sees_its_own_player(self):
        garden = {"id": "g", "name": "Ejdersted Garden", "type": "Speaker"}
        row = await self._now_playing("garden", garden, connect_name="Ejdersted Garden")
        self.assertEqual(row["uri"], "spotify:track:garden")


class PickBestTrackTests(unittest.TestCase):
    def test_prefers_title_and_artist_in_the_spoken_query(self):
        tracks = [
            {"uri": "spotify:track:wrong", "name": "Keep Going", "artists": [{"name": "Someone Else"}]},
            {"uri": "spotify:track:right", "name": "Keep Going", "artists": [{"name": "This Is The Kit"}]},
        ]
        picked = spotify.pick_best_track("keep going this is the kit", tracks)
        self.assertEqual(picked["uri"], "spotify:track:right")

    def test_falls_back_to_first_track_when_nothing_matches(self):
        tracks = [
            {"uri": "spotify:track:a", "name": "Alpha", "artists": [{"name": "A"}]},
            {"uri": "spotify:track:b", "name": "Beta", "artists": [{"name": "B"}]},
        ]
        self.assertEqual(spotify.pick_best_track("xyz", tracks)["uri"], "spotify:track:a")


class AlbumCardTests(unittest.TestCase):
    def test_picks_the_mid_image_and_joins_artists(self):
        card = spotify.album_card({
            "name": "Grace",
            "artists": [{"name": "Jeff Buckley"}],
            "images": [
                {"url": "https://big"},
                {"url": "https://mid"},
                {"url": "https://small"},
            ],
        })
        self.assertEqual(card["album"], "Grace")
        self.assertEqual(card["artist"], "Jeff Buckley")
        self.assertEqual(card["image"], "https://mid")

    def test_empty_album_is_blank_card(self):
        self.assertEqual(spotify.album_card(None), {"album": "", "artist": "", "image": ""})


class RadioPlanningTests(unittest.IsolatedAsyncioTestCase):
    async def test_plans_from_context_then_runs_an_editor(self):
        client = _client()
        client._gemini_http = AsyncMock()
        draft = {
            "intent": "Christmas listening",
            "arc": "Gospel into winter folk",
            "tracks": [
                {"artist": "Whitney Houston", "track": "Joy to the World", "reason": "Gospel bridge"},
                {"artist": "", "track": "Broken row"},
            ],
        }
        edited = {
            "verdict": "Keep the Christmas anchor",
            "tracks": [
                {"artist": "Mahalia Jackson", "track": "Silent Night", "reason": "Devotional gospel"},
            ],
        }

        def response(payload):
            row = MagicMock()
            row.status_code = 200
            row.text = ""
            row.json.return_value = {
                "candidates": [{"content": {"parts": [{"text": json.dumps(payload)}]}}]
            }
            return row

        client._gemini_http.post = AsyncMock(side_effect=[response(draft), response(edited)])
        with patch.object(client, "_gemini_api_key", return_value="key"):
            rows = await client._ask_gemini(
                "Mariah Carey",
                "O Holy Night",
                album="Merry Christmas",
                release_date="1994-10-28",
                local_date="2026-11-23",
            )

        self.assertEqual(rows, [{"artist": "Mahalia Jackson", "track": "Silent Night"}])
        self.assertEqual(client._gemini_http.post.await_count, 2)
        first_prompt = client._gemini_http.post.await_args_list[0].kwargs["json"]["contents"][0]["parts"][0]["text"]
        second_prompt = client._gemini_http.post.await_args_list[1].kwargs["json"]["contents"][0]["parts"][0]["text"]
        self.assertIn("Merry Christmas", first_prompt)
        self.assertIn("2026-11-23", first_prompt)
        self.assertIn("semantic and cultural function", first_prompt)
        self.assertIn("anchor is binding for every recommendation", first_prompt)
        self.assertNotIn("Jeff Buckley", first_prompt)
        self.assertIn("Do not repeat the seed composition", second_prompt)
        self.assertIn("Whitney Houston", second_prompt)
        generation = client._gemini_http.post.await_args_list[0].kwargs["json"]["generationConfig"]
        self.assertEqual(generation["responseMimeType"], "application/json")
        self.assertEqual(generation["responseSchema"]["required"], ["tracks"])

    async def test_invalid_json_gets_one_strict_retry(self):
        client = _client()
        client._gemini_http = AsyncMock()
        malformed = MagicMock()
        malformed.status_code = 200
        malformed.text = ""
        malformed.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"tracks": ['}]}}]
        }
        repaired = MagicMock()
        repaired.status_code = 200
        repaired.text = ""
        repaired.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": '{"tracks": []}'}]}}]
        }
        client._gemini_http.post = AsyncMock(side_effect=[malformed, repaired])

        with patch.object(client, "_gemini_api_key", return_value="key"):
            result = await client._ask_gemini_json("Return tracks", 0.7)

        self.assertEqual(result, {"tracks": []})
        self.assertEqual(client._gemini_http.post.await_count, 2)
        retry = client._gemini_http.post.await_args_list[1].kwargs["json"]
        self.assertEqual(retry["generationConfig"]["temperature"], 0.1)
        self.assertIn("previous response was not valid JSON", retry["contents"][0]["parts"][0]["text"])

    async def test_build_uses_album_context_and_rejects_seed_composition_and_artist_repeat(self):
        client = _client()
        seed_response = MagicMock()
        seed_response.status_code = 200
        seed_response.json.return_value = {
            "name": "O Holy Night",
            "artists": [{"name": "Mariah Carey"}],
            "album": {"name": "Merry Christmas", "release_date": "1994-10-28"},
        }
        client._http.get = AsyncMock(return_value=seed_response)
        suggestions = [
            {"artist": "Aretha Franklin", "track": "O Holy Night"},
            {"artist": "Whitney Houston", "track": "Joy to the World"},
            {"artist": "Mahalia Jackson", "track": "Silent Night"},
            {"artist": "Whitney Houston", "track": "The First Noel"},
        ]
        found = {
            ("Aretha Franklin", "O Holy Night"): {
                "uri": "spotify:track:aretha",
                "name": "O Holy Night",
                "artist": "Aretha Franklin",
            },
            ("Whitney Houston", "Joy to the World"): {
                "uri": "spotify:track:whitney-joy",
                "name": "Joy to the World",
                "artist": "Whitney Houston",
            },
            ("Mahalia Jackson", "Silent Night"): {
                "uri": "spotify:track:mahalia",
                "name": "Silent Night",
                "artist": "Mahalia Jackson",
            },
            ("Whitney Houston", "The First Noel"): {
                "uri": "spotify:track:whitney-noel",
                "name": "The First Noel",
                "artist": "Whitney Houston",
            },
        }
        planner = AsyncMock(return_value=suggestions)
        finder = AsyncMock(side_effect=lambda artist, track: found[(artist, track)])
        with (
            patch.object(client, "_headers", AsyncMock(return_value={"Authorization": "Bearer x"})),
            patch.object(client, "_gemini_api_key", return_value="key"),
            patch.object(client, "_ask_gemini", planner),
            patch.object(client, "_find_track_meta", finder),
        ):
            result = await client.build_radio_queue(
                "spotify:track:seed",
                "O Holy Night",
                "Mariah Carey",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(
            [row["uri"] for row in result["queue"]],
            ["spotify:track:seed", "spotify:track:whitney-joy", "spotify:track:mahalia"],
        )
        kwargs = planner.await_args.kwargs
        self.assertEqual(kwargs["album"], "Merry Christmas")
        self.assertEqual(kwargs["release_date"], "1994-10-28")
        self.assertRegex(kwargs["local_date"], r"^\d{4}-\d{2}-\d{2}$")


class RadioTitleTests(unittest.TestCase):
    def test_version_suffix_does_not_hide_a_repeated_composition(self):
        self.assertEqual(
            spotify._radio_title_key("O Holy Night - Remastered 2019"),
            spotify._radio_title_key("O Holy Night"),
        )


if __name__ == "__main__":
    unittest.main()
