import unittest
from unittest.mock import patch

import kiosk_status


class ProbeTests(unittest.TestCase):
    def test_no_serial(self):
        row = kiosk_status.probe("")
        self.assertFalse(row["adb"])
        self.assertEqual(row["error"], "no serial")

    def test_remember_is_cached(self):
        kiosk_status.remember({"adb": True, "serial": "1:5555"})
        self.assertTrue(kiosk_status.cached()["adb"])

    def test_unreachable(self):
        def fake_run(cmd, timeout):
            return {"out": "unknown", "err": "No route to host"}

        with patch.object(kiosk_status, "_run", side_effect=fake_run):
            with patch.object(kiosk_status.kiosk_battery, "read_via_adb", return_value=None):
                with patch.object(kiosk_status, "open_ports", return_value=[]):
                    row = kiosk_status.probe("192.168.8.135:5555")
        self.assertFalse(row["adb"])
        self.assertIn("No route", row["error"])


class RecoverTests(unittest.TestCase):
    def test_finds_debug_port_and_pins_5555(self):
        calls = []
        pinned = {"done": False}

        def fake_run(cmd, timeout):
            calls.append(cmd)
            if cmd[-2:] == ["tcpip", "5555"]:
                pinned["done"] = True
            if cmd[-1] == "get-state":
                serial = cmd[2]
                ok = serial.endswith(":41234") or (serial.endswith(":5555") and pinned["done"])
                return {"out": "device" if ok else "", "err": ""}
            return {"out": "", "err": ""}

        with patch.object(kiosk_status, "_run", side_effect=fake_run), \
                patch.object(kiosk_status, "open_ports", return_value=[41234]), \
                patch.object(kiosk_status.time, "sleep"), \
                patch.object(kiosk_status.kiosk_battery, "read_via_adb", return_value=None):
            row = kiosk_status.probe("192.168.8.135:5555")
        self.assertTrue(row["adb"])
        self.assertEqual(row["serial"], "192.168.8.135:5555")
        self.assertIn(["adb", "-s", "192.168.8.135:41234", "tcpip", "5555"], calls)

    def test_nothing_open(self):
        with patch.object(kiosk_status, "open_ports", return_value=[]):
            self.assertEqual(kiosk_status.recover("192.168.8.135"), "")
