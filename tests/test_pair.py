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


class MarkerRobustnessTest(unittest.TestCase):
    def test_a_marker_file_of_the_wrong_shape_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["XDG_STATE_HOME"] = d
            os.environ.pop("SUDO_USER", None)
            os.environ.pop("SUDO_UID", None)
            pair = load("pair", "pair.py")
            for text in ("5", "null", '"x"', "[1, 2]"):
                os.makedirs(os.path.dirname(pair.marker_path()), exist_ok=True)
                with open(pair.marker_path(), "w") as f:
                    f.write(text)
                self.assertFalse(pair.marker_get("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"), text)
                pair.marker_set("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB")           # replaces it, no TypeError
                self.assertTrue(pair.marker_get("AA:AA:AA:AA:AA:AA", "BB:BB:BB:BB:BB:BB"), text)

    def test_bluetoothctl_that_hangs_or_is_missing_gives_no_output(self):
        pair = load("pair", "pair.py")
        orig = pair.subprocess.run
        try:
            for exc in (subprocess.TimeoutExpired("bluetoothctl", 20), FileNotFoundError()):
                pair.subprocess.run = lambda *a, e=exc, **k: (_ for _ in ()).throw(e)
                self.assertEqual(pair.btctl("list"), "")
                self.assertFalse(pair.bluez_paired("AA:AA:AA:AA:AA:AA"))
                with self.assertRaises(SystemExit):
                    pair.adapter_addr()
        finally:
            pair.subprocess.run = orig


class PairFilesTest(unittest.TestCase):
    def setUp(self):
        self.pair = load("pair_mod", "pair.py")
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_private_sets_the_mode_even_for_an_existing_file(self):
        path = os.path.join(self.tmp.name, "info")
        with open(path, "w") as f:
            f.write("old")
        os.chmod(path, 0o644)
        self.pair.write_private(path, "secret")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            self.assertEqual(f.read(), "secret")

    def test_write_private_does_not_follow_a_symlink(self):
        target = os.path.join(self.tmp.name, "victim")
        with open(target, "w") as f:
            f.write("keep me")
        link = os.path.join(self.tmp.name, "paired.json")
        os.symlink(target, link)
        with self.assertRaises(OSError):
            self.pair.write_private(link, "overwritten")
        with open(target) as f:
            self.assertEqual(f.read(), "keep me")

    def test_adapter_address_must_look_like_an_address(self):
        real = self.pair.subprocess.run
        for line, ok in (("Controller AA:BB:CC:DD:EE:FF host [default]", True), ("Controller x; evil host", False)):
            self.pair.subprocess.run = lambda *a, _l=line, **k: type("R", (), {"stdout": _l})()
            try:
                if ok:
                    self.assertEqual(self.pair.adapter_addr(), "AA:BB:CC:DD:EE:FF")
                else:
                    with self.assertRaises(SystemExit):
                        self.pair.adapter_addr()
            finally:
                self.pair.subprocess.run = real

    def test_root_step_check_reports_why_it_would_fail(self):
        real = self.pair.subprocess.run
        calls = []

        def fake(out="", err="", rc=0):
            def run(cmd, **kw):
                calls.append(cmd)
                return type("R", (), {"stdout": out, "stderr": err, "returncode": rc})()
            return run
        h, adapter, pad = "/usr/libexec/dualsense-pair-helper", "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"
        try:
            self.pair.subprocess.run = fake(out="ok\n")
            self.assertEqual(self.pair.check_root_step(h, adapter, pad), (True, ""))
            self.assertEqual(calls[0], ["pkexec", "--disable-internal-agent", h, "--check", adapter, pad])   # no agent: never waits
            self.pair.subprocess.run = fake(err="refusing: no DualSense with that address is attached by USB\n", rc=1)
            ok, why = self.pair.check_root_step(h, adapter, pad)
            self.assertFalse(ok)
            self.assertIn("attached by USB", why)                                                          # the helper's own refusal
            self.pair.subprocess.run = fake(err="Error executing command as another user: No authentication agent found.\n", rc=127)
            ok, why = self.pair.check_root_step(h, adapter, pad)
            self.assertFalse(ok)
            self.assertIn("authentication agent", why)                                                     # not approved by polkit
            self.pair.subprocess.run = fake(err="usage: dualsense-pair-helper ADAPTER_MAC PAD_MAC < info\n", rc=1)
            self.assertFalse(self.pair.check_root_step(h, adapter, pad)[0])                                 # an older helper without --check

            def hang(cmd, **kw):
                raise self.pair.subprocess.TimeoutExpired(cmd, 15)
            self.pair.subprocess.run = hang
            self.assertFalse(self.pair.check_root_step(h, adapter, pad)[0])
        finally:
            self.pair.subprocess.run = real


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

    GOOD_USB = {"idVendor": "054c", "idProduct": "0ce6", "manufacturer": "Sony Interactive Entertainment",
                "product": "DualSense Wireless Controller"}

    @classmethod
    def fake_pad(cls, root, n, hid_id="0003:0000054C:00000CE6", hid_name="Sony Interactive Entertainment DualSense Wireless Controller", usb=GOOD_USB):
        """hidrawN -> HID device -> USB interface -> USB device, as sysfs lays them out (usb=None: no USB parent, like uhid)."""
        top = os.path.join(root, "devices", "usb1" if usb else "virtual")
        dev = os.path.join(top, f"1-{n}") if usb else top
        hid = os.path.join(dev, f"1-{n}:1.3" if usb else "uhid", f"0003:054C:0CE6.000{n}")
        os.makedirs(hid)
        for k, v in (usb or {}).items():
            with open(os.path.join(dev, k), "w") as f:
                f.write(v + "\n")
        with open(os.path.join(hid, "uevent"), "w") as f:
            f.write(f"DRIVER=playstation\nHID_ID={hid_id}\nHID_NAME={hid_name}\n")
        os.makedirs(os.path.join(root, "class", "hidraw", f"hidraw{n}"))
        os.symlink(hid, os.path.join(root, "class", "hidraw", f"hidraw{n}", "device"))

    def test_usb_pad_macs_counts_only_a_dualsense_on_a_cable(self):
        h = self.load_helper()
        with tempfile.TemporaryDirectory() as d:
            self.fake_pad(d, 0)                                                                         # the real thing
            self.fake_pad(d, 1, hid_id="0003:0000054C:00000DF2")                                        # Edge: not accepted yet
            self.fake_pad(d, 2, hid_id="0005:0000054C:00000CE6")                                        # same pad over Bluetooth
            self.fake_pad(d, 3, hid_id="0003:0000046D:0000C31C", hid_name="Keyboard")                   # other vendor
            self.fake_pad(d, 4, usb=None)                                                               # made through uhid: no USB device
            self.fake_pad(d, 5, hid_name="Gamepad")                                                     # wrong HID name
            self.fake_pad(d, 6, usb={**self.GOOD_USB, "manufacturer": "Evil Corp"})                     # wrong USB strings
            self.fake_pad(d, 7, usb={**self.GOOD_USB, "product": "Controller"})
            self.fake_pad(d, 8, usb={**self.GOOD_USB, "idProduct": "0df2"})
            self.fake_pad(d, 9, usb={k: v for k, v in self.GOOD_USB.items() if k != "product"})         # string missing
            os.makedirs(os.path.join(d, "class", "hidraw", "hidraw10"))                                 # no device at all
            sysfs = os.path.join(d, "class", "hidraw")
            macs = {f"/dev/hidraw{i}": f"AA:00:00:00:00:{i:02d}" for i in range(11)}
            self.assertEqual(h.usb_pad_macs(sysfs, "/dev", macs.__getitem__), {"AA:00:00:00:00:00"})
            self.assertEqual(h.usb_pad_macs(os.path.join(d, "missing"), "/dev", macs.__getitem__), set())

    def test_both_product_strings_seen_in_the_field_are_accepted_but_not_mixed(self):
        h = self.load_helper()
        short = {**self.GOOD_USB, "product": "Wireless Controller"}
        with tempfile.TemporaryDirectory() as d:
            self.fake_pad(d, 0, hid_name="Sony Interactive Entertainment Wireless Controller", usb=short)    # as in public dumps
            self.fake_pad(d, 1)                                                                              # as measured on our pads
            self.fake_pad(d, 2, usb=short)                                  # HID name does not belong to the product string
            self.fake_pad(d, 3, hid_name="Sony Interactive Entertainment Wireless Controller")
            self.fake_pad(d, 4, hid_name="Other Maker Wireless Controller", usb={**short, "manufacturer": "Other Maker"})
            sysfs = os.path.join(d, "class", "hidraw")
            macs = {f"/dev/hidraw{i}": f"AA:00:00:00:00:{i:02d}" for i in range(5)}
            self.assertEqual(h.usb_pad_macs(sysfs, "/dev", macs.__getitem__), {"AA:00:00:00:00:00", "AA:00:00:00:00:01"})

    def test_what_counts_as_an_existing_dualsense_pairing(self):
        h = self.load_helper()
        by_id = "[General]\nName=Something\n\n[DeviceID]\nSource=2\nVendor=1356\nProduct=3302\nVersion=256\n"
        by_class = "[General]\nName=Wireless Controller\nClass=0x002508\n"
        by_class_long = "[General]\nName=DualSense Wireless Controller\nClass=0x002508\n"
        self.assertTrue(h.is_dualsense_pairing(by_id))
        self.assertTrue(h.is_dualsense_pairing(by_class))
        self.assertTrue(h.is_dualsense_pairing(by_class_long))
        self.assertFalse(h.is_dualsense_pairing("[General]\nName=Some Keyboard\nClass=0x000540\n"))
        self.assertFalse(h.is_dualsense_pairing("[General]\nName=Wireless Controller\nClass=0x000540\n"))   # right name, other class
        self.assertFalse(h.is_dualsense_pairing("[DeviceID]\nVendor=1356\nProduct=9999\n"))                  # Sony, other product

    def test_check_mode_writes_nothing_and_refuses_what_the_real_run_refuses(self):
        r = self.run_helper(["--check", "AA:BB:CC:DD:EE:FF", "02:00:00:00:00:01"])        # no such pad on a cable
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(b"attached by USB", r.stderr)
        self.assertNotEqual(self.run_helper(["--check", "x", "y"]).returncode, 0)
        self.assertNotEqual(self.run_helper(["--check", "AA:BB:CC:DD:EE:FF"]).returncode, 0)
        h = self.load_helper()
        adapter, pad = "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"
        with tempfile.TemporaryDirectory() as base:
            with self.assertRaises(SystemExit):                                           # unknown adapter
                h.existing_pairing(base, adapter, pad)
            os.mkdir(os.path.join(base, adapter))
            self.assertIsNone(h.existing_pairing(base, adapter, pad))                     # nothing paired yet: fine, and still nothing created
            self.assertFalse(os.path.exists(os.path.join(base, adapter, pad)))

    def test_usb_pad_macs_skips_a_node_that_cannot_be_read(self):
        h = self.load_helper()
        with tempfile.TemporaryDirectory() as d:
            self.fake_pad(d, 0)

            def broken(_):
                raise OSError(13, "Permission denied")
            self.assertEqual(h.usb_pad_macs(os.path.join(d, "class", "hidraw"), "/dev", broken), set())

    def test_an_existing_pairing_that_is_not_a_dualsense_is_never_replaced(self):
        h = self.load_helper()
        adapter, pad = "AA:BB:CC:DD:EE:FF", "11:22:33:44:55:66"
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, adapter))
            info = os.path.join(base, adapter, pad, "info")
            os.makedirs(os.path.dirname(info))
            keyboard = "[General]\nName=Some Keyboard\n\n[LinkKey]\nKey=" + "A" * 32 + "\nType=4\n"
            with open(info, "w") as f:
                f.write(keyboard)
            calls = []
            with self.assertRaises(SystemExit) as cm:
                h.install(base, adapter, pad, self.pairing("F" * 32), lambda: calls.append(1))
            self.assertIn("something other than a DualSense", str(cm.exception))
            with open(info) as f:
                self.assertEqual(f.read(), keyboard)                 # untouched
            self.assertEqual(calls, [])                              # bluetoothd not restarted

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


class PairSlotTest(unittest.TestCase):
    """pair --slot: BlueZ pairing into one PS + button slot, against a fake BlueZ that keeps state."""
    PAD = "AA:BB:CC:00:00:01"

    def setUp(self):
        import unittest.mock as m
        self.m, self.P = m, load("pair_slot", "pair.py")
        self.calls, self.sent = [], []
        # BlueZ state: known (in `devices`), paired, bonded; `outcome` is what a `pair` sent over stdin leads to
        self.bz = {"known": True, "paired": True, "bonded": True}
        self.remove_works, self.seen_in_scan, self.outcome = True, True, ("yes", "yes")
        test = self

        class FakeProc:
            class stdin:
                @staticmethod
                def write(c):
                    c = c.strip()
                    test.sent.append(c)
                    if c == "scan on" and test.seen_in_scan:
                        test.bz["known"] = True
                    if c.startswith("pair "):
                        test.bz["paired"], test.bz["bonded"] = (v == "yes" for v in test.outcome)

                @staticmethod
                def flush():
                    pass

            def wait(self, t=None):
                return 0

            def kill(self):
                pass

        def btctl(*args):
            self.calls.append(args)
            if args[0] == "remove" and self.remove_works:
                self.bz.update(known=False, paired=False, bonded=False)
            if args[0] == "devices":
                return f"Device {self.PAD} My DS\n" if self.bz["known"] else ""
            if args[0] == "info":
                p, b = ("yes" if self.bz[k] else "no" for k in ("paired", "bonded"))
                return f"Paired: {p}\nBonded: {b}\n" if self.bz["known"] else ""
            return ""
        for t in (m.patch.object(self.P.time, "sleep", lambda s: None),
                  m.patch.object(self.P.subprocess, "Popen", lambda *a, **k: FakeProc())):
            t.start()
            self.addCleanup(t.stop)
        self.P.btctl = btctl
        self.P.adapter_addr = lambda: "AA:BB:CC:00:00:02"
        self.P.marker_clear = lambda pad, ad: self.calls.append(("marker_clear", pad))
        self.P.marker_set = lambda pad, ad: self.calls.append(("marker_set", pad))

    def test_slot_names(self):
        self.assertEqual(self.P.SLOT_NAMES["cross"], 2)
        self.assertEqual(self.P.SLOT_NAMES["✕"], 2)
        self.assertEqual(self.P.SLOT_NAMES["1"], 0)

    def test_dry_run_changes_nothing(self):
        self.assertTrue(self.P.pair_slot(self.PAD, 2, apply=False))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.sent, [])

    def test_pairs_after_the_remove_with_an_agent_and_sets_the_marker(self):
        self.assertTrue(self.P.pair_slot(self.PAD, 2, apply=True))
        self.assertIn(("remove", self.PAD), self.calls)     # the fake ends unpaired if the remove came after the pair
        self.assertEqual(self.sent[:3], ["agent NoInputNoOutput", "default-agent", "scan on"])
        self.assertLess(self.sent.index(f"pair {self.PAD}"), self.sent.index(f"trust {self.PAD}"))
        self.assertLess(self.calls.index(("marker_clear", self.PAD)), self.calls.index(("marker_set", self.PAD)))

    def test_a_failed_remove_stops_before_pairing(self):
        self.remove_works = False                           # the old bond stays: success would be the old pairing
        self.assertFalse(self.P.pair_slot(self.PAD, 2, apply=True))
        self.assertEqual(self.sent, [])
        self.assertNotIn(("marker_set", self.PAD), self.calls)

    def test_not_found_does_not_pair(self):
        self.seen_in_scan = False
        self.assertFalse(self.P.pair_slot(self.PAD, 0, apply=True, wait=0))
        self.assertNotIn(f"pair {self.PAD}", self.sent)

    def test_paired_but_not_bonded_is_a_failure(self):
        self.outcome = ("yes", "no")                        # what BlueZ does without an agent in the session
        with self.m.patch.object(self.P.time, "monotonic", iter(range(0, 10000, 40)).__next__):   # the bond wait runs out at once
            self.assertFalse(self.P.pair_slot(self.PAD, 1, apply=True))
        self.assertNotIn(("marker_set", self.PAD), self.calls)

    def test_bluez_pads_goes_by_usb_id_not_by_name(self):
        out = {"devices": "Device AA:BB:CC:00:00:01 My DS\nDevice AA:BB:CC:00:00:03 LG DSP7\nDevice AA:BB:CC:00:00:04 DualSense\n",
               "AA:BB:CC:00:00:01": "Modalias: usb:v054Cp0CE6d0100", "AA:BB:CC:00:00:03": "Modalias: usb:v1D59p0001d0001",
               "AA:BB:CC:00:00:04": ""}
        self.P.btctl = lambda *a: out[a[0]] if a[0] == "devices" else out[a[1]]
        self.assertEqual(self.P.bluez_pads(), ["AA:BB:CC:00:00:01"])

if __name__ == "__main__":
    unittest.main()


class CliTest(unittest.TestCase):
    def run_cli(self, *args, env=None):
        e = {**os.environ, "PYTHONPATH": os.path.join(ROOT, "src"), **(env or {})}
        return subprocess.run([sys.executable, "-m", "dualsense_linux_tools", *args], capture_output=True, text=True, env=e)

    def test_slot_refuses_a_bad_pad_address(self):
        r = self.run_cli("pair", "--slot", "cross", "--pad", "AA:BB", "--apply")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not a Bluetooth address", r.stderr)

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


class PairWriteConfirmTest(unittest.TestCase):
    """`pair --apply` against a fake pad: how the write is confirmed (0x09 or the 0x0B host table) and what is staged."""
    ADAPTER, PAD, OTHER = "AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02", "AA:BB:CC:00:00:03"

    def setUp(self):
        import contextlib
        import io
        import unittest.mock as mock
        if os.path.dirname(SRC) not in sys.path:
            sys.path.insert(0, os.path.dirname(SRC))
        from dualsense_linux_tools import pair
        self.P, self.mock, self.io, self.ctx = pair, mock, io, contextlib
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SUDO_USER", None)
        os.environ.pop("SUDO_UID", None)
        self.dev = os.path.join(self.tmp.name, "hidraw-fake")
        open(self.dev, "w").close()

    def le(self, m):
        return bytes(reversed(bytes.fromhex(m.replace(":", ""))))

    def run_pair(self, promote09=True, table_after=None, table_error=False):
        """table_after: hosts the 0x0B table lists after the write (before it: OTHER only)."""
        P, state = self.P, {"host": self.OTHER, "table": [self.OTHER], "writes": []}

        def ioctl(fd, req, buf):
            if req == P.ioc(20, 0x07):
                buf[1:7], buf[10:16] = self.le(self.PAD), self.le(state["host"])
            elif req == P.ioc(64, 0x07):
                if table_error and state["writes"]:
                    raise OSError(32, "Broken pipe")
                for i, m in enumerate(state["table"]):
                    buf[10 + i * 7], buf[11 + i * 7:17 + i * 7] = i, self.le(m)
            elif req == P.ioc(27, 0x06):
                state["writes"].append(bytes(buf))
                if promote09:
                    state["host"] = self.ADAPTER
                state["table"] = list(table_after) if table_after is not None else [self.ADAPTER, self.OTHER]
            else:
                raise AssertionError(hex(req))
        out = self.io.StringIO()
        m = self.mock
        with m.patch.object(P, "find_usb_hidraw", return_value=self.dev), m.patch("fcntl.ioctl", side_effect=ioctl), \
                m.patch.object(P, "adapter_addr", return_value=self.ADAPTER), m.patch.object(P, "btctl", return_value=""), \
                m.patch.object(sys, "argv", ["pair", "--apply"]), self.ctx.redirect_stdout(out):
            try:
                P.main()
            finally:
                self.out = out.getvalue()
        return state

    def staged(self):
        return os.path.join(self.P.state_dir(), "staged", "info")

    def test_0x09_confirms(self):
        st = self.run_pair()
        self.assertEqual(len(st["writes"]), 1)
        self.assertTrue(os.path.exists(self.staged()))
        self.assertNotIn("taking the write as done", self.out)              # 0x09 confirmed it: no fallback note

    def test_stale_0x09_but_host_table_lists_this_adapter(self):
        """Seen on the black pad: 0x09 kept naming the previous host after a write that worked."""
        self.run_pair(promote09=False, table_after=[self.OTHER, self.ADAPTER])
        self.assertTrue(os.path.exists(self.staged()))
        self.assertIn("note:", self.out)

    def test_unconfirmed_write_stages_nothing_and_drops_the_marker(self):
        self.P.marker_set(self.PAD, self.ADAPTER)            # an older pairing made by this tool
        with self.assertRaises(SystemExit):
            self.run_pair(promote09=False, table_after=[self.OTHER])
        self.assertFalse(os.path.exists(self.staged()))
        self.assertFalse(self.P.marker_get(self.PAD, self.ADAPTER))   # next run must re-key, not say "nothing to do"

    def test_unreadable_table_after_the_write_falls_back_to_0x09(self):
        self.run_pair(table_error=True)
        self.assertTrue(os.path.exists(self.staged()))
        self.assertIn("host table unreadable", self.out)

    def test_marker_clear_keeps_other_entries(self):
        P = self.P
        P.marker_set(self.PAD, self.ADAPTER)
        P.marker_set(self.OTHER, self.ADAPTER)
        P.marker_clear(self.PAD, self.ADAPTER)
        self.assertFalse(P.marker_get(self.PAD, self.ADAPTER))
        self.assertTrue(P.marker_get(self.OTHER, self.ADAPTER))
        P.marker_clear(self.PAD, self.ADAPTER)                # absent: no error
