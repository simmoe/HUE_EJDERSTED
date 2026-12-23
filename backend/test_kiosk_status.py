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


class WatchdogTests(unittest.TestCase):
    LAUNCHER = "com.sec.android.app.launcher"
    WEBAPK = "org.chromium.webapk.abc_v2"

    def run_checks(self, screens, packages=None):
        """One foreground package per probe; am start brings Chrome up."""
        calls = []
        state = {"pkg": ""}

        def fake_run(cmd, timeout):
            calls.append(cmd[-1])
            if "dumpsys" in cmd[-1]:
                pkg = state["pkg"]
                return {"out": f"  mResumedActivity: ActivityRecord{{1a u0 {pkg}/.Main t5}}\n" if pkg else "", "err": ""}
            if "pm list" in cmd[-1]:
                return {"out": "".join(f"package:{p}\n" for p in (packages or [self.WEBAPK])), "err": ""}
            if "am start" in cmd[-1]:
                state["pkg"] = "com.android.chrome"
            return {"out": "", "err": ""}

        dog = kiosk_status.Watchdog()
        results = []
        with patch.object(kiosk_status, "_run", side_effect=fake_run), patch.object(kiosk_status.time, "sleep"):
            for screen in screens:
                state["pkg"] = screen
                results.append(dog.check("p:5555"))
        return results, calls

    def test_reopens_on_second_probe_and_taps_the_start_screen(self):
        results, calls = self.run_checks([self.LAUNCHER, self.LAUNCHER])
        self.assertEqual(results, [False, True])
        self.assertTrue(any(c.startswith(f"am start -n {self.WEBAPK}/") for c in calls))
        self.assertEqual(calls[-1], "input tap 40 40")

    def test_leaves_other_screens_alone(self):
        for other in ("com.android.chrome", "com.android.settings", "com.velis.apartmentterminal", ""):
            results, calls = self.run_checks([other, other, self.LAUNCHER, other, self.LAUNCHER])
            self.assertEqual(results, [False] * 5)
            self.assertFalse(any("am start" in c for c in calls))

    def test_does_not_guess_between_two_web_apps(self):
        results, calls = self.run_checks([self.LAUNCHER] * 2, ["org.chromium.webapk.a", "org.chromium.webapk.b"])
        self.assertEqual(results, [False, False])
        self.assertFalse(any("am start" in c for c in calls))
