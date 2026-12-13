"""Hardware-free tests for the multi-cable helpers in ds_power."""
import ctypes
import importlib.util
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
from dualsense_linux_tools import ds_power as DP  # noqa: E402


class AddrTest(unittest.TestCase):
    pad = bytes([0x33, 0x22, 0x11, 0xCC, 0xBB, 0xAA])           # aa:bb:cc:11:22:33, little endian

    def test_with_and_without_report_id(self):
        body = self.pad + bytes([0x08, 0x25, 0x00]) + bytes(10)
        self.assertEqual(DP.addr_from_report(bytes([0x09]) + body), "aa:bb:cc:11:22:33")
        self.assertEqual(DP.addr_from_report(body), "aa:bb:cc:11:22:33")

    def test_short_report(self):
        self.assertIsNone(DP.addr_from_report(b"\x09\x01\x02"))


class UsbfsTest(unittest.TestCase):
    def test_control_struct_matches_ioctl_number(self):
        size = ctypes.sizeof(DP.UsbCtrl)
        self.assertEqual(DP.USBDEVFS_CONTROL, (3 << 30) | (size << 16) | (ord("U") << 8))

    def test_alsa_card_by_usb_address(self):
        with tempfile.TemporaryDirectory() as t:
            usb = os.path.join(t, "5-2.2")
            os.makedirs(usb)
            open(usb + "/busnum", "w").write("5\n")
            open(usb + "/devnum", "w").write("22\n")
            for card, bus in ((2, "005/021"), (3, "005/022"), (4, "001/003")):
                os.makedirs(f"{t}/proc/card{card}")
                open(f"{t}/proc/card{card}/usbbus", "w").write(bus + "\n")
            self.assertEqual(DP.usb_alsa_card(usb, proc=t + "/proc"), 3)
            open(usb + "/devnum", "w").write("30\n")
            self.assertIsNone(DP.usb_alsa_card(usb, proc=t + "/proc"))


class PairDeviceTest(unittest.TestCase):
    def test_refuses_unknown_device(self):
        spec = importlib.util.spec_from_file_location("pair", os.path.join(ROOT, "src", "dualsense_linux_tools", "pair.py"))
        pair = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pair)
        with self.assertRaises(SystemExit):
            pair.find_usb_hidraw("/dev/null")


class BatteryAlertTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from dualsense_linux_tools import ds_gui
        except (ImportError, ValueError):
            raise unittest.SkipTest("GTK4/libadwaita not available") from None
        cls.alerts = staticmethod(ds_gui.battery_alerts)

    def test_warns_once_per_pad_and_rearms_on_charging(self):
        low, ok = (10, "Discharging"), (80, "Discharging")
        now, w = self.alerts({"a": low, "b": ok}, set())
        self.assertEqual(now, [("a", 10)])
        now, w = self.alerts({"a": (9, "Discharging"), "b": ok}, w)
        self.assertEqual(now, [])
        now, w = self.alerts({"a": (12, "Charging"), "b": ok}, w)
        now, w = self.alerts({"a": low, "b": ok}, w)
        self.assertEqual(now, [("a", 10)])

    def test_each_pad_and_unknown_battery(self):
        now, w = self.alerts({"a": (5, "Discharging"), "b": (7, "Discharging"), "c": (None, None)}, set())
        self.assertEqual(sorted(now), [("a", 5), ("b", 7)])
        now, w = self.alerts({"b": (7, "Discharging")}, w)       # pad a went away: forgotten, b not warned twice
        self.assertEqual((now, w), ([], {"b"}))


if __name__ == "__main__":
    unittest.main()
