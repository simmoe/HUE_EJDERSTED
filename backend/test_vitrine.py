from __future__ import annotations
import json
import unittest

import vitrine


class CommandPayloadTests(unittest.TestCase):
    def test_modes_are_single_words(self):
        for mode in vitrine.MODES:
            self.assertEqual(vitrine.command_payload(mode), mode)

    def test_old_word_maps_to_fast(self):
        self.assertEqual(vitrine.command_payload("glød"), "fast")

    def test_strength_is_json(self):
        self.assertEqual(json.loads(vitrine.command_payload("styrke", 30)), {"cmd": "styrke", "value": 30})

    def test_rejects_unknown_and_out_of_range(self):
        for args in (("blink",), ("styrke", 101), ("styrke", -1), ("styrke", "x")):
            with self.assertRaises(ValueError):
                vitrine.command_payload(*args)


class ParseStatusTests(unittest.TestCase):
    def test_reads_mode_level_online(self):
        raw = b'{"online": true, "state": {"mode": "gl\\u00f8d", "level": 40}}'
        self.assertEqual(vitrine.parse_status(raw), {"online": True, "mode": "fast", "level": 40})

    def test_last_will(self):
        self.assertEqual(vitrine.parse_status(b'{"online": false}'), {"online": False, "mode": None, "level": None})

    def test_garbage(self):
        self.assertEqual(vitrine.parse_status(b"nope"), {})


if __name__ == "__main__":
    unittest.main()
