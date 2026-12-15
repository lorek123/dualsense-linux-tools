"""Hardware-free tests: pairing marker logic and the root helper's refusal paths."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src", "dualsense_linux_tools")


def load(name, fname):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SRC, fname))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MarkerTest(unittest.TestCase):
    def test_marker_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_STATE_HOME"] = d
            os.environ.pop("SUDO_USER", None)
            os.environ.pop("SUDO_UID", None)
            pair = load("pair", "pair.py")
            self.assertFalse(pair.marker_get("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"))
            pair.marker_set("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB")
            self.assertTrue(pair.marker_get("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"))
            self.assertFalse(pair.marker_get("CC:CC:CC:CC:CC:CC", "BB:BB:BB:BB:BB:BB"))


class HelperTest(unittest.TestCase):
    def run_helper(self, args, stdin=b""):
        return subprocess.run([sys.executable, "-I", os.path.join(SRC, "data", "dualsense-pair-helper"), *args],
                              input=stdin, capture_output=True)

    def test_rejects_bad_macs(self):
        self.assertNotEqual(self.run_helper(["x", "y"]).returncode, 0)
        self.assertNotEqual(self.run_helper(["aa:bb:cc:dd:ee:ff", "AA:BB:CC:DD:EE:FF"]).returncode, 0)  # lower case

    def test_rejects_foreign_content(self):
        r = self.run_helper(["AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"], b"[General]\nName=Evil\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"not a DualSense pairing file", r.stderr)

    def test_refuses_a_pad_that_is_not_attached_by_usb(self):
        pairing = ("[General]\nName=DualSense Wireless Controller\nClass=0x002508\nSupportedTechnologies=BR/EDR;\n"
                   "Trusted=true\nBlocked=false\nServices=00001124-0000-1000-8000-00805f9b34fb;00001200-0000-1000-8000-00805f9b34fb;\n\n"
                   "[LinkKey]\nKey=" + "AB" * 16 + "\nType=4\nPINLength=0\n\n[DeviceID]\nSource=2\nVendor=1356\nProduct=3302\nVersion=256\n")
        r = self.run_helper(["AA:BB:CC:DD:EE:FF", "02:00:00:00:00:01"], pairing.encode())
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"attached by USB", r.stderr)

    def test_usb_pad_macs_counts_only_usb_dualsense(self):
        h = self.load_helper()
        with tempfile.TemporaryDirectory() as d:
            for name, hid in (("hidraw0", "0003:0000054C:00000CE6"),      # DualSense on a cable
                              ("hidraw1", "0003:0000054C:00000DF2"),      # Edge on a cable
                              ("hidraw2", "0005:0000054C:00000CE6"),      # same pad over Bluetooth: not "attached"
                              ("hidraw3", "0003:0000046D:0000C31C")):     # a keyboard
                os.makedirs(os.path.join(d, name, "device"))
                with open(os.path.join(d, name, "device", "uevent"), "w") as f:
                    f.write(f"DRIVER=hid-generic\nHID_ID={hid}\nHID_NAME=x\n")
            os.makedirs(os.path.join(d, "hidraw4"))                       # no device/uevent at all
            macs = {"/dev/hidraw0": "AA:00:00:00:00:01", "/dev/hidraw1": "AA:00:00:00:00:02"}
            self.assertEqual(h.usb_pad_macs(d, "/dev", macs.__getitem__), set(macs.values()))
            self.assertEqual(h.usb_pad_macs(os.path.join(d, "missing"), "/dev", macs.__getitem__), set())

    def test_usb_pad_macs_skips_a_node_that_cannot_be_read(self):
        h = self.load_helper()
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "hidraw0", "device"))
            with open(os.path.join(d, "hidraw0", "device", "uevent"), "w") as f:
                f.write("HID_ID=0003:0000054C:00000CE6\n")

            def broken(_):
                raise OSError(13, "Permission denied")
            self.assertEqual(h.usb_pad_macs(d, "/dev", broken), set())

    @staticmethod
    def load_helper():
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("pair_helper", os.path.join(SRC, "data", "dualsense-pair-helper"))
        spec = importlib.util.spec_from_loader("pair_helper", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def pairing(self, key):
        return ("[General]\nName=DualSense Wireless Controller\nClass=0x002508\nSupportedTechnologies=BR/EDR;\n"
                "Trusted=true\nBlocked=false\nServices=00001124-0000-1000-8000-00805f9b34fb;00001200-0000-1000-8000-00805f9b34fb;\n\n"
                f"[LinkKey]\nKey={key}\nType=4\nPINLength=0\n\n[DeviceID]\nSource=2\nVendor=1356\nProduct=3302\nVersion=256\n")

    def test_install_skips_restart_when_unchanged_and_rolls_back_on_failure(self):
        h = self.load_helper()
        adapter, pad = "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"
        a, b = self.pairing("0" * 32), self.pairing("F" * 32)
        self.assertTrue(h.EXPECTED.fullmatch(a))
        calls = []
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, adapter))
            info = os.path.join(base, adapter, pad, "info")
            self.assertEqual(h.install(base, adapter, pad, a, lambda: calls.append(1)), "installed")
            self.assertEqual(h.install(base, adapter, pad, a, lambda: calls.append(1)), "unchanged")
            self.assertEqual(len(calls), 1)                          # the second call did not restart bluetoothd
            with open(info, "a") as f:                               # bluetoothd adds its own fields: still the same pairing
                f.write("[ConnectionParameters]\nMinInterval=6\n")
            self.assertEqual(h.install(base, adapter, pad, a, lambda: calls.append(1)), "unchanged")
            self.assertEqual(h.install(base, adapter, pad, b, lambda: calls.append(1)), "installed")   # new key
            self.assertEqual(len(calls), 2)

            def failing():
                raise OSError("restart failed")
            with self.assertRaises(OSError):
                h.install(base, adapter, pad, a, failing)
            with open(info) as f:
                self.assertIn("Key=" + "F" * 32, f.read())           # the previous file is back
            os.remove(info)
            with self.assertRaises(OSError):
                h.install(base, adapter, pad, a, failing)
            self.assertFalse(os.path.exists(info))                   # a first-time failure leaves nothing behind

    def test_install_keeps_the_users_alias(self):
        h = self.load_helper()
        adapter, pad = "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, adapter))
            info = os.path.join(base, adapter, pad, "info")
            os.makedirs(os.path.dirname(info))
            with open(info, "w", encoding="utf-8") as f:       # an older pairing that carries the user's name for the pad
                f.write(self.pairing("0" * 32).replace("Class=", "Alias=Black pad\nClass=", 1))
            self.assertEqual(h.install(base, adapter, pad, self.pairing("F" * 32), lambda: None), "installed")
            with open(info, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("Alias=Black pad\n", text)
            self.assertIn("Key=" + "F" * 32, text)
            self.assertEqual(text.count("Alias="), 1)
            self.assertLess(text.index("Alias="), text.index("[LinkKey]"))   # inside [General]

    def test_alias_with_control_characters_is_not_copied(self):
        h = self.load_helper()
        self.assertEqual(h.with_alias("[General]\nAlias=bad\x01name\n", "[General]\nName=X\n"), "[General]\nName=X\n")


class HostTableBackupTest(unittest.TestCase):
    def setUp(self):
        if os.path.dirname(SRC) not in sys.path:
            sys.path.insert(0, os.path.dirname(SRC))
        from dualsense_linux_tools import pair
        self.P = pair

    def test_saves_the_table_with_private_permissions(self):
        P = self.P
        with tempfile.TemporaryDirectory() as d:
            old_ioctl, old_env = P.fcntl.ioctl, os.environ.get("XDG_STATE_HOME")
            os.environ["XDG_STATE_HOME"] = d

            def fake(fd, req, buf):
                buf[1:7] = bytes.fromhex("aabbccddeeff")
            P.fcntl.ioctl = fake
            try:
                path = P.backup_host_table(0, "FF:EE:DD:CC:BB:AA")
            finally:
                P.fcntl.ioctl = old_ioctl
                if old_env is None:
                    os.environ.pop("XDG_STATE_HOME")
                else:
                    os.environ["XDG_STATE_HOME"] = old_env
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            with open(path) as f:
                data = json.load(f)
            self.assertEqual(data["controller"], "FF:EE:DD:CC:BB:AA")
            self.assertEqual(data["report_0b"][:2], "0b")

    def test_unreadable_table_is_reported_not_fatal(self):
        P = self.P
        old = P.fcntl.ioctl

        def broken(*_):
            raise OSError(32, "Broken pipe")
        P.fcntl.ioctl = broken
        try:
            self.assertIsNone(P.backup_host_table(0, "FF:EE:DD:CC:BB:AA"))
        finally:
            P.fcntl.ioctl = old


if __name__ == "__main__":
    unittest.main()


class CliTest(unittest.TestCase):
    def run_cli(self, *args, env=None):
        e = {**os.environ, "PYTHONPATH": os.path.join(ROOT, "src"), **(env or {})}
        return subprocess.run([sys.executable, "-m", "dualsense_linux_tools", *args], capture_output=True, text=True, env=e)

    def test_help_lists_commands(self):
        r = self.run_cli("--help")
        self.assertEqual(r.returncode, 0)
        for cmd in ("gui", "power", "stream", "pair", "setup"):
            self.assertIn(cmd, r.stdout)

    def test_setup_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_cli("setup", env={"XDG_CONFIG_HOME": d + "/c", "XDG_DATA_HOME": d + "/d"})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("DRY RUN", r.stdout)
            self.assertFalse(os.path.exists(d + "/c"))
