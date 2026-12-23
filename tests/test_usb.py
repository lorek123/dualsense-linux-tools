"""Hardware-free tests for the multi-cable helpers in ds_power."""
import ctypes
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
from dualsense_linux_tools import ds_power as DP  # noqa: E402


def has_gtk():
    """The settings app's bindings: `gi` alone is not enough, GTK 4 and libadwaita need their typelibs."""
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
    except (ImportError, ValueError):
        return False
    return True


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


class MuteStateTest(unittest.TestCase):
    def test_one_file_per_pad(self):
        a, b = "aa:bb:cc:11:22:33", "aa:bb:cc:44:55:66"
        self.assertNotEqual(DP.mute_state_file(a), DP.mute_state_file(b))
        self.assertTrue(DP.mute_state_file(a).endswith("-112233"))
        self.assertEqual(DP.mute_state_file(None), DP.MUTE_STATE)

    def test_write_and_read_back_per_pad(self):
        with tempfile.TemporaryDirectory() as d:
            old, DP.MUTE_STATE = DP.MUTE_STATE, os.path.join(d, "ds-muted")
            try:
                DP.write_mute_state("aa:bb:cc:11:22:33", True)
                DP.write_mute_state("aa:bb:cc:44:55:66", False)
                with open(DP.mute_state_file("aa:bb:cc:11:22:33")) as f:
                    self.assertEqual(f.read(), "1")
                with open(DP.mute_state_file("aa:bb:cc:44:55:66")) as f:
                    self.assertEqual(f.read(), "0")
            finally:
                DP.MUTE_STATE = old


class SavedColourTest(unittest.TestCase):
    def test_per_pad_then_legacy_then_none(self):
        old = DP.load_config
        try:
            DP.load_config = lambda: {"lightbars": {"aa:bb:cc:11:22:33": [26, 95, 180, 255]}, "lightbar": [1, 2, 3, 4]}
            self.assertEqual(DP.saved_colour("AA:BB:CC:11:22:33"), [26, 95, 180, 255])    # per pad, any letter case
            self.assertEqual(DP.saved_colour("aa:bb:cc:44:55:66"), [1, 2, 3, 4])           # no own colour: the old single one
            DP.load_config = lambda: {}
            self.assertIsNone(DP.saved_colour("aa:bb:cc:44:55:66"))                        # nothing saved: leave the pad alone
            DP.load_config = lambda: {"lightbar": [1, 2]}
            self.assertIsNone(DP.saved_colour(None))                                       # malformed value is ignored
        finally:
            DP.load_config = old


class HostTableTest(unittest.TestCase):
    @staticmethod
    def report(*slots):                      # slots: (rank, "AA:BB:...") ; unused slots stay zero
        b = bytearray(64)
        b[0] = 0x0B
        for i, (rank, m) in enumerate(slots):
            b[10 + i * 7] = rank
            b[11 + i * 7:17 + i * 7] = bytes(reversed(bytes.fromhex(m.replace(":", ""))))
        return b

    def test_orders_by_rank_and_drops_empty_and_duplicate_slots(self):
        from dualsense_linux_tools import pair as P
        b = self.report((2, "AA:00:00:00:00:02"), (1, "AA:00:00:00:00:01"), (3, "AA:00:00:00:00:02"), (0, "AA:00:00:00:00:03"))
        self.assertEqual(P.parse_host_table(b), ["AA:00:00:00:00:03", "AA:00:00:00:00:01", "AA:00:00:00:00:02"])
        self.assertEqual(P.parse_host_table(self.report((0, "AA:00:00:00:00:01"))), ["AA:00:00:00:00:01"])
        self.assertEqual(P.parse_host_table(self.report()), [])


class HostSlotsTest(unittest.TestCase):
    """Report 0x0B entry position = the PS + △/○/✕/□ slot; the rank only says which host was used last."""
    PC, OTHER, CONSOLE = "AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02", "AA:BB:CC:00:00:03"

    def setUp(self):
        global P
        from dualsense_linux_tools import pair as P

    def report(self, entries):
        b = bytearray(64)
        b[0] = 0x0B
        for i, e in enumerate(entries):
            if e:
                b[10 + i * 7] = e[0]
                b[11 + i * 7:17 + i * 7] = bytes(reversed(bytes.fromhex(e[1].replace(":", ""))))
        return b

    def table(self):                      # the shape seen on a pad: another PC twice, this PC last used, a console
        return self.report([(1, self.OTHER), (0, self.PC), (3, self.OTHER), (2, self.CONSOLE)])

    def test_slots_keep_position_order(self):
        slots = P.parse_slots(self.table())
        self.assertEqual(slots, [(1, self.OTHER), (0, self.PC), (3, self.OTHER), (2, self.CONSOLE)])
        self.assertEqual(P.order_of(slots), P.parse_host_table(self.table()))
        self.assertEqual(P.slots_of(slots, self.OTHER), ["△", "✕"])

    def test_description_and_hint(self):
        slots = P.parse_slots(self.table())
        self.assertEqual(P.describe_slots(slots, self.PC, {self.CONSOLE.lower(): "PS5"}),
                         f"△ {self.OTHER} · ○ this PC (last used) · ✕ {self.OTHER} · □ PS5")
        self.assertIn("PS + ○ connects here", P.slot_hint(slots, self.PC))
        self.assertIsNone(P.slot_hint(slots, "AA:BB:CC:00:00:09"))

    def test_write_warnings(self):
        full = P.parse_slots(self.report([(3, self.OTHER), (0, self.CONSOLE), (1, self.CONSOLE), (2, "AA:BB:CC:00:00:04")]))
        w = P.write_warnings(full, self.PC, self.CONSOLE)
        self.assertIn(f"replaces △ ({self.OTHER}, used longest ago)", w[0])
        self.assertIn(f"current host is {self.CONSOLE}", w[1])
        self.assertEqual(P.write_warnings(P.parse_slots(self.table()), self.PC, self.PC), [])      # already in ○
        self.assertEqual(P.write_warnings(None, self.PC, "00:00:00:00:00:00"), [])

    def test_empty_slots(self):
        slots = P.parse_slots(self.report([None, (0, self.PC)]))
        self.assertEqual(P.describe_slots(slots, self.PC), "△ empty · ○ this PC (last used) · ✕ empty · □ empty")


class DescribeHostsTest(unittest.TestCase):
    def setUp(self):
        try:
            from dualsense_linux_tools import ds_gui
        except (ImportError, ValueError):
            self.skipTest("GTK 4 / libadwaita not installed")
        self.d = ds_gui.describe_hosts

    def test_this_pc_first(self):
        text, first = self.d(["AA:00:00:00:00:01", "AA:00:00:00:00:02"], "AA:00:00:00:00:01")
        self.assertTrue(first)
        self.assertTrue(text.startswith("1. this PC"))

    def test_another_host_first_names_it(self):
        text, first = self.d(["AA:00:00:00:00:03", "AA:00:00:00:00:01"], "AA:00:00:00:00:01",
                             {"aa:00:00:00:00:03": "PS5"})
        self.assertFalse(first)
        self.assertIn("goes to PS5 first", text)

    def test_with_slots_names_the_button(self):
        pc, other = "AA:00:00:00:00:01", "AA:00:00:00:00:03"
        slots = [(0, other), (1, pc), None, None]
        text, first = self.d([other, pc], pc, {other.lower(): "PS5"}, slots)
        self.assertFalse(first)
        self.assertIn("△ PS5 (last used) · ○ this PC", text)
        self.assertIn("plain PS press goes to PS5; PS + ○ (pad off) connects here", text)

    def test_unpaired_and_unknown(self):
        self.assertIs(self.d(["AA:00:00:00:00:03"], "AA:00:00:00:00:01")[1], False)
        self.assertIsNone(self.d(None, "AA:00:00:00:00:01")[1])


class MuteButtonTest(unittest.TestCase):
    def test_edge_detection_for_both_transports(self):
        for byte in (DP.BT_MUTE_BYTE, DP.USB_MUTE_BYTE):
            up, down = bytes(78), bytearray(78)
            down[byte] = DP.MUTE_BIT
            self.assertTrue(DP.mute_pressed(up, bytes(down), byte))
            self.assertFalse(DP.mute_pressed(bytes(down), bytes(down), byte))      # held
            self.assertFalse(DP.mute_pressed(bytes(down), up, byte))               # released
            self.assertFalse(DP.mute_pressed(None, bytes(down), byte))             # first report

    def test_other_buttons_do_not_count(self):
        up, other = bytes(78), bytearray(78)
        other[DP.USB_MUTE_BYTE] = 0x03
        self.assertFalse(DP.mute_pressed(up, bytes(other), DP.USB_MUTE_BYTE))

    def test_read_state_missing_is_none(self):
        with tempfile.TemporaryDirectory() as d:
            old, DP.MUTE_STATE = DP.MUTE_STATE, os.path.join(d, "ds-muted")
            try:
                self.assertIsNone(DP.read_mute_state("aa:bb:cc:11:22:33"))
                DP.write_mute_state("aa:bb:cc:11:22:33", True)
                self.assertTrue(DP.read_mute_state("aa:bb:cc:11:22:33"))
            finally:
                DP.MUTE_STATE = old


class UdevRuleTest(unittest.TestCase):
    def test_detects_a_rule_that_grants_access(self):
        from dualsense_linux_tools import setup_cmd
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(setup_cmd.udev_rule_present((d, os.path.join(d, "missing"))))
            with open(os.path.join(d, "60-other.rules"), "w") as f:
                f.write('ATTRS{idVendor}=="054c", ATTRS{idProduct}=="09cc", TAG+="uaccess"\n')
            self.assertFalse(setup_cmd.udev_rule_present((d,)))                  # another product
            with open(os.path.join(d, "60-steam.rules"), "w") as f:
                f.write('ATTRS{idVendor}=="054c", ATTRS{idProduct}=="0CE6", TAG+="uaccess"\n')
            self.assertTrue(setup_cmd.udev_rule_present((d,)))
            with open(os.path.join(d, "60-steam.rules"), "w") as f:
                f.write('ATTRS{idProduct}=="0ce6", MODE="0666"\n')
            self.assertFalse(setup_cmd.udev_rule_present((d,)))                  # no uaccess tag


class PolkitRuleTest(unittest.TestCase):
    def test_rule_is_for_one_user_and_one_helper_and_needs_no_session(self):
        from dualsense_linux_tools import setup_cmd
        rule = setup_cmd.polkit_rule("alice", "/usr/local/libexec/dualsense-pair-helper")
        self.assertIn('subject.user != "alice"', rule)
        self.assertIn('["/usr/local/libexec/dualsense-pair-helper"].indexOf(action.lookup("program")) >= 0', rule)
        self.assertIn('action.id == "org.freedesktop.policykit.exec"', rule)
        self.assertNotIn("local.dualsense.pair", rule)               # no own action any more: nothing but the helper is matched
        self.assertIn(setup_cmd.RULE_MARK, rule.splitlines()[0])      # the marker that uninstall and postrm look for
        self.assertNotIn("subject.local", rule)                     # the service has no login session
        self.assertNotIn("subject.active", rule)

    def test_rule_names_the_real_path_too_because_pkexec_resolves_symlinks(self):
        from dualsense_linux_tools import setup_cmd
        with tempfile.TemporaryDirectory() as d:
            real = os.path.join(d, "var", "usrlocal", "libexec")
            os.makedirs(real)
            open(os.path.join(real, "dualsense-pair-helper"), "w").close()
            os.symlink(os.path.join(d, "var", "usrlocal"), os.path.join(d, "local"))      # like /usr/local on Bazzite
            via_link = os.path.join(d, "local", "libexec", "dualsense-pair-helper")
            rule = setup_cmd.polkit_rule("alice", via_link)
        self.assertIn(json.dumps(via_link), rule)
        self.assertIn(json.dumps(os.path.join(os.path.realpath(d), "var", "usrlocal", "libexec", "dualsense-pair-helper")), rule)

    def test_odd_user_names_are_refused(self):
        from dualsense_linux_tools import setup_cmd
        for bad in ('x"; evil(); "', "a b", "", "a\nb", ".dot", "x" * 40):
            with self.assertRaises(SystemExit):
                setup_cmd.polkit_rule(bad, "/h")

    def test_common_user_names_are_accepted_and_embedded_safely(self):
        from dualsense_linux_tools import setup_cmd
        for good in ("first.last", "Root", "svc_user$", "a-b_c"):
            self.assertIn(f'subject.user != {json.dumps(good)}', setup_cmd.polkit_rule(good, "/h"))

    def test_an_odd_user_name_leaves_no_temp_file_behind(self):
        import contextlib
        import io
        from dualsense_linux_tools import setup_cmd
        if not os.path.isdir("/etc/polkit-1/rules.d"):
            self.skipTest("no /etc/polkit-1/rules.d here")
        with tempfile.TemporaryDirectory() as d:
            old_dir = tempfile.tempdir
            tempfile.tempdir = d
            try:
                with unittest.mock.patch.object(setup_cmd.pwd, "getpwuid", return_value=unittest.mock.Mock(pw_name="bad user")), \
                        unittest.mock.patch.object(setup_cmd.os, "getuid", return_value=1000), \
                        contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                    setup_cmd.polkit_rule_cmds("/h", [])
            finally:
                tempfile.tempdir = old_dir
            self.assertEqual(os.listdir(d), [])

    def test_rule_is_for_the_uid_not_for_USER(self):
        import contextlib
        import io
        from dualsense_linux_tools import setup_cmd
        if not os.path.isdir("/etc/polkit-1/rules.d"):
            self.skipTest("no /etc/polkit-1/rules.d here")
        tmp = []
        try:
            with unittest.mock.patch.dict(os.environ, {"USER": "somebody-else"}), \
                    unittest.mock.patch.object(setup_cmd.pwd, "getpwuid", return_value=unittest.mock.Mock(pw_name="alice")), \
                    unittest.mock.patch.object(setup_cmd.os, "getuid", return_value=1000), \
                    contextlib.redirect_stdout(io.StringIO()):
                setup_cmd.polkit_rule_cmds("/h", tmp)
            self.assertIn('"alice"', open(tmp[0]).read())
            with unittest.mock.patch.dict(os.environ, {"SUDO_USER": "alice"}), \
                    unittest.mock.patch.object(setup_cmd.pwd, "getpwuid", return_value=unittest.mock.Mock(pw_name="root")), \
                    unittest.mock.patch.object(setup_cmd.os, "getuid", return_value=0), \
                    contextlib.redirect_stdout(io.StringIO()):
                setup_cmd.polkit_rule_cmds("/h", tmp)
            self.assertIn('"alice"', open(tmp[1]).read())     # under sudo: the person, not root
        finally:
            for t in tmp:
                os.unlink(t)


class PackagedInstallTest(unittest.TestCase):
    def test_system_step_on_a_deb_install_adds_only_the_polkit_rule(self):
        import contextlib
        import io
        from dualsense_linux_tools import setup_cmd
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "dualsense-pair-helper")
            open(fake, "w").close()
            old, setup_cmd.PACKAGED_HELPER = setup_cmd.PACKAGED_HELPER, fake
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    setup_cmd.install_system(setup_cmd.Runner(False))          # dry run: prints, changes nothing
            finally:
                setup_cmd.PACKAGED_HELPER = old
        text = out.getvalue()
        self.assertIn("packaged install found", text)
        self.assertIn("49-dualsense-pair.rules", text)
        self.assertNotIn("70-dualsense.rules", text)
        self.assertNotIn("/usr/local/libexec", text)
        self.assertNotIn(".policy", text)


class LegacyAndUninstallTest(unittest.TestCase):
    def setUp(self):
        from dualsense_linux_tools import setup_cmd
        self.S = setup_cmd
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, text):
        path = os.path.join(self.tmp.name, name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_only_the_open_action_file_counts_as_legacy(self):
        open_ = self.put("a.policy", "<defaults><allow_active>yes</allow_active></defaults>")
        strict = self.put("b.policy", "<defaults><allow_active>auth_admin_keep</allow_active></defaults>")
        self.assertTrue(self.S.legacy_action_open(open_))
        self.assertFalse(self.S.legacy_action_open(strict))                 # the old .deb's file is left to dpkg
        self.assertFalse(self.S.legacy_action_open(os.path.join(self.tmp.name, "missing")))

    def test_uninstall_system_dry_run_needs_no_root_tool(self):
        import contextlib
        import io
        ours = self.put("ours.rules", self.S.polkit_rule("alice", "/usr/local/libexec/dualsense-pair-helper"))
        old = self.S.RULE_FILE, self.S.HELPER, self.S.LEGACY_ACTION, self.S.shutil.which
        self.S.RULE_FILE, self.S.HELPER, self.S.LEGACY_ACTION = ours, os.path.join(self.tmp.name, "no-helper"), os.path.join(self.tmp.name, "no-action")
        self.S.shutil.which = lambda name: None                                      # neither pkexec nor sudo
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.S.uninstall_system(self.S.Runner(False))                          # a dry run still shows what it would remove
            self.assertIn(f"rm -f {ours}", out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                self.S.uninstall_system(self.S.Runner(True))                           # but really removing needs one of them
        finally:
            self.S.RULE_FILE, self.S.HELPER, self.S.LEGACY_ACTION, self.S.shutil.which = old

    def test_uninstall_system_removes_only_our_rule(self):
        import contextlib
        import io
        ours = self.put("ours.rules", self.S.polkit_rule("alice", "/usr/local/libexec/dualsense-pair-helper"))
        theirs = self.put("theirs.rules", "// my own rule\n")
        for path, expect_rm in ((ours, True), (theirs, False)):
            old = self.S.RULE_FILE, self.S.HELPER, self.S.LEGACY_ACTION
            self.S.RULE_FILE, self.S.HELPER, self.S.LEGACY_ACTION = path, os.path.join(self.tmp.name, "no-helper"), os.path.join(self.tmp.name, "no-action")
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    self.S.uninstall_system(self.S.Runner(False))                   # dry run
            finally:
                self.S.RULE_FILE, self.S.HELPER, self.S.LEGACY_ACTION = old
            self.assertEqual(f"rm -f {path}" in out.getvalue(), expect_rm, out.getvalue())
            self.assertEqual("not ours" in out.getvalue(), not expect_rm)


class RootBatchTest(unittest.TestCase):
    def test_all_root_steps_run_in_one_privileged_call(self):
        import contextlib
        import io
        import types
        from dualsense_linux_tools import setup_cmd
        calls = []
        real_run = setup_cmd.subprocess.run
        setup_cmd.subprocess.run = lambda cmd, **kw: (calls.append(cmd), types.SimpleNamespace(returncode=0))[1]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                setup_cmd.run_root(setup_cmd.Runner(True), "pkexec", [["install", "-m", "0644", "a b", "/x"], ["udevadm", "control", "--reload"]])
        finally:
            setup_cmd.subprocess.run = real_run
        self.assertEqual(len(calls), 1)                                      # one prompt, not one per command
        self.assertEqual(calls[0][:3], ["pkexec", "sh", "-c"])
        self.assertEqual(calls[0][3], "install -m 0644 'a b' /x && udevadm control --reload")

    def test_a_failing_step_stops_and_is_reported(self):
        import contextlib
        import io
        import types
        from dualsense_linux_tools import setup_cmd
        real_run = setup_cmd.subprocess.run
        setup_cmd.subprocess.run = lambda cmd, **kw: types.SimpleNamespace(returncode=126)
        try:
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                setup_cmd.run_root(setup_cmd.Runner(True), "pkexec", [["false"]])
        finally:
            setup_cmd.subprocess.run = real_run

    def test_dry_run_runs_nothing(self):
        import contextlib
        import io
        from dualsense_linux_tools import setup_cmd
        real_run = setup_cmd.subprocess.run
        setup_cmd.subprocess.run = lambda *a, **k: self.fail("must not run in a dry run")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                setup_cmd.run_root(setup_cmd.Runner(False), "pkexec", [["false"]])
        finally:
            setup_cmd.subprocess.run = real_run


class AutoPairTimeoutTest(unittest.TestCase):
    def test_a_hanging_pair_is_killed_with_its_children_and_does_not_raise(self):
        import types
        real_popen = DP.subprocess.Popen
        started = []

        def hanging(cmd, **kw):                                      # stands for pair.py waiting on a pkexec nobody can answer
            p = real_popen(["sh", "-c", "sleep 30 & wait"], **kw)
            started.append(p)
            return p
        old_timeout, DP.subprocess.Popen, DP.AUTO_PAIR_TIMEOUT = DP.AUTO_PAIR_TIMEOUT, hanging, 1
        try:
            t0 = time.monotonic()
            DP.auto_pair(types.SimpleNamespace(run=True), "aa:bb:cc:11:22:33", "/dev/null")
            self.assertLess(time.monotonic() - t0, 10)
        finally:
            DP.subprocess.Popen, DP.AUTO_PAIR_TIMEOUT = real_popen, old_timeout
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].poll())                       # the shell is gone
        sleepers = subprocess.run(["pgrep", "-g", str(started[0].pid)], capture_output=True, text=True).stdout.split()
        self.assertEqual(sleepers, [])                                # and so is the sleep it started


class MissingDualsensectlTest(unittest.TestCase):
    """The services run dualsensectl; when it is not in their PATH they must not die, loop or leak."""

    def test_ctl_survives_a_missing_command(self):
        old = os.environ["PATH"]
        os.environ["PATH"] = "/nonexistent"
        try:
            self.assertEqual(DP.ctl("lightbar", "on", run=True), 127)
        finally:
            os.environ["PATH"] = old

    def test_ctl_kills_a_call_that_never_returns(self):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, "dualsensectl")
            with open(exe, "w") as f:
                f.write("#!/bin/sh\nsleep 61.37 &\nwait\n")
            os.chmod(exe, 0o755)
            old, old_t = os.environ["PATH"], DP.CTL_TIMEOUT
            os.environ["PATH"], DP.CTL_TIMEOUT = d + ":" + old, 0.5
            try:
                t0 = time.monotonic()
                self.assertEqual(DP.ctl("lightbar", "on", run=True), 124)
                self.assertLess(time.monotonic() - t0, 5)
            finally:
                os.environ["PATH"], DP.CTL_TIMEOUT = old, old_t
            for _ in range(50):                                # in a container PID 1 may take seconds to reap it
                out = subprocess.run(["pgrep", "-f", "^sleep 61.37$"], capture_output=True, text=True).stdout
                if not out.strip():
                    break
                time.sleep(0.1)
            self.assertEqual(out.strip(), "")                  # the grandchild went with the group

    def test_session_closes_its_fd_when_the_watcher_raises(self):
        before = len(os.listdir("/proc/self/fd"))
        orig = DP.watch
        DP.watch = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            for _ in range(20):
                with self.assertRaises(RuntimeError):
                    DP.session(None, "/dev/null", "aa:bb:cc:dd:ee:ff")
        finally:
            DP.watch = orig
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)

    def test_a_node_without_its_acl_yet_is_retried_soon_and_not_for_ever(self):
        m = unittest.mock
        with m.patch.object(DP.os, "open", side_effect=[PermissionError(), PermissionError(), 7]) as op:
            self.assertEqual(DP.open_when_ready("/dev/x", step=0.01), 7)
        self.assertEqual(op.call_count, 3)
        with m.patch.object(DP.os, "open", side_effect=PermissionError()), self.assertRaises(PermissionError):
            DP.open_when_ready("/dev/x", wait=0.05, step=0.01)
        with m.patch.object(DP.os, "open", side_effect=FileNotFoundError()) as op, self.assertRaises(FileNotFoundError):
            DP.open_when_ready("/dev/x")                       # the pad is gone: nothing to wait for
        self.assertEqual(op.call_count, 1)

    def test_run_session_reports_an_unopenable_node_in_one_line(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), unittest.mock.patch.object(DP.time, "sleep"):
            DP.run_session(None, "/dev/does-not-exist", "aa:bb:cc:dd:ee:ff")
        self.assertEqual(buf.getvalue().count("\n"), 1)
        self.assertIn("cannot open /dev/does-not-exist yet", buf.getvalue())

    def test_restart_delay_grows_and_resets(self):
        from dualsense_linux_tools import ds_stream as DS
        d = 0
        seen = []
        for _ in range(8):
            d = DS.restart_delay(d, 1.0)
            seen.append(d)
        self.assertEqual(seen, [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0])
        self.assertEqual(DS.restart_delay(60.0, 45.0), DS.RESTART_MIN)

    def test_unit_gets_a_path_when_dualsensectl_is_in_home(self):
        from dualsense_linux_tools import setup_cmd as S
        line = S.service_path(which=lambda n: "/home/u/.local/bin/dualsensectl")
        self.assertTrue(line.startswith("Environment=PATH=/home/u/.local/bin:/usr/local/sbin"), line)
        self.assertEqual(S.service_path(which=lambda n: "/usr/bin/dualsensectl"), "")
        self.assertEqual(S.service_path(which=lambda n: None), "")


class GitleaksMacRuleTest(unittest.TestCase):
    """.gitleaks.toml fails CI on a Bluetooth address that is not a made-up example: the allowlist must stay tight."""

    def setUp(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("tomllib needs Python 3.11")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".gitleaks.toml"), "rb") as f:
            rule = next(r for r in tomllib.load(f)["rules"] if r["id"] == "unexpected-bluetooth-address")
        import re
        self.find = re.compile(rule["regex"])
        self.allowed = [re.compile(x) for x in rule["allowlist"]["regexes"]]

    def flagged(self, addr):
        return bool(self.find.search(addr)) and not any(a.search(addr) for a in self.allowed)

    def test_the_made_up_examples_pass(self):
        for a in ("AA:BB:CC:11:22:33", "aa:bb:cc:dd:ee:ff", "aa:bb:cc:44:55:66", "aa:00:00:00:00:01", "AA:00:00:00:00:03",
                  "02:00:00:00:00:01", "00:00:00:00:00:00", "aa:aa:aa:aa:aa:aa", "BB:BB:BB:BB:BB:BB", "11:22:33:44:55:66",
                  "ff:ee:dd:cc:bb:aa"):
            self.assertFalse(self.flagged(a), a)

    def test_anything_that_looks_real_is_flagged(self):
        # assembled here so that this file itself holds no address-shaped string the rule would (rightly) flag
        for parts in (("3c", "22", "fb", "12", "34", "56"), ("A4", "C1", "38", "00", "00", "01"), ("aa", "bb", "dd", "11", "22", "33"),
                      ("aa", "00", "00", "00", "01", "01"), ("11", "22", "33", "44", "55", "67"), ("02", "00", "00", "00", "01", "01")):
            a = ":".join(parts)
            self.assertTrue(self.flagged(a), a)


class KillGroupTest(unittest.TestCase):
    def test_a_survivor_that_keeps_the_pipe_open_does_not_block_us(self):
        # like the root helper under pkexec: another session, so the group kill cannot reach it, and it holds our pipe
        p = subprocess.Popen(["sh", "-c", "setsid sh -c 'echo $$; exec sleep 30' & wait"], stdout=subprocess.PIPE, text=True,
                             start_new_session=True)
        survivor = int(p.stdout.readline())
        try:
            t = time.time()
            DP.kill_group(p, grace=0.5)
            self.assertLess(time.time() - t, 5)
            self.assertIsNotNone(p.poll())
            os.kill(survivor, 0)                                         # still alive: we did not wait for it
        finally:
            try:
                os.kill(survivor, 9)
            except OSError:
                pass

    def test_a_plain_child_is_killed_and_reaped(self):
        p = subprocess.Popen(["sleep", "30"], stdout=subprocess.PIPE, start_new_session=True)
        DP.kill_group(p)
        self.assertIsNotNone(p.poll())


class RuntimeDirTest(unittest.TestCase):
    def test_without_a_runtime_dir_state_goes_to_a_private_directory(self):
        from dualsense_linux_tools import paths
        import stat
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.dict(os.environ, {}, clear=False), \
                unittest.mock.patch.object(paths.tempfile, "gettempdir", return_value=tmp):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            d = paths.runtime_dir()
            self.assertEqual(os.path.dirname(d), tmp)
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
            self.assertEqual(paths.runtime_dir(), d)                       # the same one next time
            os.environ["XDG_RUNTIME_DIR"] = "/run/user/1"
            self.assertEqual(paths.runtime_dir(), "/run/user/1")

    def test_a_directory_somebody_else_prepared_is_not_used(self):
        from dualsense_linux_tools import paths
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(paths.tempfile, "gettempdir", return_value=tmp):
            planted = os.path.join(tmp, f"dualsense-linux-tools-{os.getuid()}")
            os.mkdir(planted)
            os.chmod(planted, 0o777)                                       # group/world writable: not ours to trust
            with unittest.mock.patch.dict(os.environ):
                os.environ.pop("XDG_RUNTIME_DIR", None)
                d = paths.runtime_dir()
            self.assertNotEqual(d, planted)
            self.assertTrue(os.path.isdir(d))
            os.rmdir(d)


class HandEditedConfigTest(unittest.TestCase):
    def config(self, text):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "dualsense-linux-tools"))
        with open(os.path.join(d, "dualsense-linux-tools", "config.json"), "w") as f:
            f.write(text)
        return d

    def test_wrong_types_do_not_reach_the_service(self):
        for text in ("[1]", "5", '{"dim_after": "soon", "off_after": true, "amp": null, "lightbars": 3, "lightbar": "red"}'):
            with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.config(text)}):
                cfg = DP.load_config()
                self.assertIsInstance(cfg, dict)
                for k in ("dim_after", "off_after", "amp"):
                    self.assertNotIn(k, cfg)
                self.assertIsNone(DP.saved_colour("aa:bb:cc:11:22:33"))        # no exception, the pad keeps its own colour

    def test_a_good_value_is_kept(self):
        with unittest.mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.config(
                '{"dim_after": 30, "amp": 0.5, "lightbars": {"aa:bb:cc:11:22:33": [1, 2, 3, 4]}}')}):
            cfg = DP.load_config()
            self.assertEqual((cfg["dim_after"], cfg["amp"]), (30, 0.5))
            self.assertEqual(DP.saved_colour("aa:bb:cc:11:22:33"), [1, 2, 3, 4])


class InstallersPointAtRealFilesTest(unittest.TestCase):
    """install.sh once wrote services for scripts that had been deleted: every file and command it starts must exist."""
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_scripts_start_no_missing_python_file(self):
        import re
        for name in ("install.sh", "install-user.sh"):
            with open(os.path.join(self.ROOT, name)) as fh:
                text = fh.read()
            for f in re.findall(r"\$DIR/([\w.-]+\.py)", text):          # a file next to the installer
                self.assertTrue(os.path.exists(os.path.join(self.ROOT, f)), f"{name} starts $DIR/{f}, which does not exist")

    def test_checkout_service_commands_start(self):
        from dualsense_linux_tools import setup_cmd
        for sub in ("power", "stream", "gui"):
            if sub == "gui" and not has_gtk():
                continue                                       # the settings app needs the distribution's GTK bindings
            cmd = setup_cmd.launcher(sub).split()          # env PYTHONPATH=... python -m dualsense_linux_tools <sub>
            r = subprocess.run(cmd + ["--help"], capture_output=True, text=True, timeout=60,
                               env={**os.environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""})
            self.assertEqual(r.returncode, 0, f"{sub}: {r.stderr[-300:]}")


class UsbMuteTest(unittest.TestCase):
    """On a cable the sound card's capture switch is what silences the mic; the pad's own bit and LED are re-sent after the
    kernel has flipped them (it keeps a mute state of its own)."""
    MAC = "aa:bb:cc:11:22:33"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old, DP.MUTE_STATE = DP.MUTE_STATE, os.path.join(self.tmp.name, "ds-muted")
        self.addCleanup(setattr, DP, "MUTE_STATE", old)
        self.calls = []
        m = unittest.mock
        for target, fake in ((DP.subprocess, "run"), (DP, "ctl"), (DP, "usb_mic_node"), (DP.threading, "Timer")):
            p = m.patch.object(target, fake, side_effect=self.recorder(fake))
            p.start()
            self.addCleanup(p.stop)

    def recorder(self, name):
        def fake(*args, **kw):
            if name == "run":
                self.calls.append(("run", list(args[0])))
            elif name == "ctl":
                self.calls.append(("ctl", args))
                return 0
            elif name == "usb_mic_node":
                return 277
            elif name == "Timer":                         # run the delayed call at once, but record that it was delayed
                delay, fn = args[0], args[1]
                self.calls.append(("timer", delay))
                t = unittest.mock.Mock()
                t.start.side_effect = lambda: fn(*kw.get("args", ()), **kw.get("kwargs", {}))
                return t
        return fake

    def a(self, run=True):
        return unittest.mock.Mock(run=run)

    def test_mute_switches_the_card_first_then_resends_bit_and_led_after_the_kernel(self):
        DP.set_usb_mute(self.a(), self.MAC, 2, True)
        self.assertEqual(self.calls[0], ("run", ["amixer", "-q", "-c", "2", "sset", "Headset", "nocap"]))
        self.assertIn(("run", ["wpctl", "set-mute", "277", "1"]), self.calls)
        i = self.calls.index(("timer", DP.REASSERT_DELAY))
        self.assertGreater(DP.REASSERT_DELAY, 0)
        self.assertEqual(self.calls[i + 1:], [("ctl", ("microphone", "off")), ("ctl", ("microphone-led", "on"))])
        self.assertTrue(DP.read_mute_state(self.MAC))

    def test_unmute_opens_the_card_and_clears_the_pad_bit(self):
        DP.set_usb_mute(self.a(), self.MAC, 2, False)
        self.assertEqual(self.calls[0], ("run", ["amixer", "-q", "-c", "2", "sset", "Headset", "cap"]))
        self.assertEqual(self.calls[-2:], [("ctl", ("microphone", "on")), ("ctl", ("microphone-led", "off"))])
        self.assertFalse(DP.read_mute_state(self.MAC))

    def test_unknown_card_and_dry_run_run_nothing(self):
        DP.usb_capture(None, True)
        self.assertEqual(self.calls, [])
        DP.set_usb_mute(self.a(run=False), self.MAC, 2, True)
        self.assertFalse([c for c in self.calls if c[0] == "run"])
        self.assertIsNone(DP.read_mute_state(self.MAC))

    def test_mute_at_connect_switches_the_card_off_first(self):
        DP.mute_mic(self.a(), usb=True, mac=self.MAC, card=2)
        self.assertEqual(self.calls[0], ("run", ["amixer", "-q", "-c", "2", "sset", "Headset", "nocap"]))
        self.assertIn(("ctl", ("microphone", "off")), self.calls)

    def test_a_missing_amixer_does_not_raise(self):
        with unittest.mock.patch.object(DP.subprocess, "run", side_effect=FileNotFoundError("amixer")):
            DP.usb_capture(2, True)


class SpeakerGainTest(unittest.TestCase):
    def test_bluetooth_report_sets_only_the_preamp_and_has_a_valid_crc(self):
        import zlib
        r = DP.speaker_gain_report(2, bluetooth=True)
        self.assertEqual((len(r), r[0], r[2]), (78, 0x31, 0x10))
        self.assertEqual(r[3 + 1], 0x80)                                       # valid_flag1: audio_control2 only
        self.assertEqual(r[3 + 37], 2)
        self.assertEqual(sum(1 for i, b in enumerate(r[:74]) if b and i not in (0, 2, 4, 40)), 0)
        self.assertEqual(int.from_bytes(r[74:], "little"), zlib.crc32(b"\xa2" + r[:74]))

    def test_usb_report_and_clamping(self):
        r = DP.speaker_gain_report(9, bluetooth=False)
        self.assertEqual((len(r), r[0], r[1 + 1], r[1 + 37]), (63, 0x02, 0x80, 7))
        self.assertEqual(DP.speaker_gain_report(-1, bluetooth=False)[38], 0)

    def test_send_finds_the_pad_and_reports_failure(self):
        m = unittest.mock
        with tempfile.TemporaryDirectory() as d:
            node = os.path.join(d, "hidraw-bt")
            open(node, "wb").close()
            with m.patch.object(DP, "bt_pads", return_value={"aa:bb:cc:11:22:33": node}), m.patch.object(DP, "usb_pads", return_value={}):
                self.assertTrue(DP.send_speaker_gain("AA:BB:CC:11:22:33", 2))
                with open(node, "rb") as f:
                    self.assertEqual(f.read(), DP.speaker_gain_report(2, bluetooth=True))
                self.assertFalse(DP.send_speaker_gain("aa:bb:cc:44:55:66", 2))


class BtMicStreamEndTest(unittest.TestCase):
    """After a Bluetooth mic stream the kernel's phantom flips leave the pad's bit and LED anywhere: re-send ds-power's state."""

    def rep(self, tag):
        d = bytearray(78)
        d[0], d[1] = 0x31, 0x50 | tag
        return bytes(d)

    def test_end_is_reported_once_after_the_gap(self):
        m = DP.MicStream()
        self.assertFalse(m.frame(self.rep(1), 0.0))                  # no stream yet: nothing to end
        self.assertFalse(m.frame(self.rep(1), 50.0))
        self.assertFalse(m.frame(self.rep(2), 51.0))                 # mic frames
        self.assertFalse(m.frame(self.rep(2), 51.5))
        self.assertFalse(m.frame(self.rep(1), 52.0))                 # 0.5 s gap: still running
        self.assertTrue(m.frame(self.rep(1), 52.6))                  # over MIC_STREAM_GAP
        self.assertFalse(m.frame(self.rep(1), 60.0))                 # once only

    def test_press_sends_led_now_and_the_pad_bit_after_the_delay(self):
        import types
        m = unittest.mock
        a = types.SimpleNamespace(run=True)
        with m.patch.object(DP, "ctl") as ctl, m.patch.object(DP, "write_mute_state") as st, \
                m.patch.object(DP.threading, "Timer") as timer:
            DP.bt_mute_pressed(a, "aa:bb:cc:11:22:33", True)
        ctl.assert_called_once_with("microphone-led", "on", run=True, mac="aa:bb:cc:11:22:33")
        st.assert_called_once_with("aa:bb:cc:11:22:33", True)
        timer.assert_called_once_with(DP.REASSERT_DELAY, DP.reassert_pad_mute, args=(a, "aa:bb:cc:11:22:33", True))
        timer.return_value.start.assert_called_once()


class LedBrightnessTest(unittest.TestCase):
    def sent(self, conf):
        import types
        m = unittest.mock
        with m.patch.object(DP, "load_config", return_value=conf), m.patch.object(DP, "ctl") as ctl:
            DP.apply_led_brightness(types.SimpleNamespace(run=True), "aa:bb:cc:11:22:33")
        return ctl

    def test_sends_the_saved_level_and_defaults_to_bright(self):
        self.sent({"led_brightness": 2}).assert_called_once_with("led-brightness", "2", run=True, mac="aa:bb:cc:11:22:33")
        self.sent({}).assert_called_once_with("led-brightness", "0", run=True, mac="aa:bb:cc:11:22:33")

    def test_ignores_bad_values(self):
        for v in (3, -1, "1", True):
            self.sent({"led_brightness": v}).assert_not_called()



class PowerAttenuationTest(unittest.TestCase):
    """ds-power sends the vibration strength at connect too, so it holds without ds-stream."""
    def sent(self, conf):
        import types
        m = unittest.mock
        with m.patch.object(DP, "load_config", return_value=conf), m.patch.object(DP, "ctl") as ctl:
            DP.apply_attenuation(types.SimpleNamespace(run=True), "aa:bb:cc:11:22:33")
        return ctl

    def test_sends_the_saved_strength(self):
        self.sent({"rumble_attenuation": 3, "trigger_attenuation": 1}).assert_called_once_with(
            "attenuation", "3", "1", run=True, mac="aa:bb:cc:11:22:33")

    def test_full_strength_and_bad_values_send_nothing(self):
        for conf in ({}, {"rumble_attenuation": 0}, {"rumble_attenuation": 8}, {"rumble_attenuation": True}, {"trigger_attenuation": "2"}):
            self.sent(conf).assert_not_called()


class ReadBatchTest(unittest.TestCase):
    """read_batch: one wakeup per batch; every queued report comes back, in order (a SOCK_SEQPACKET pair keeps
    report boundaries like hidraw)."""
    def setUp(self):
        import socket
        self.a, self.b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.a.setblocking(False)
        self.addCleanup(self.a.close)

    def test_returns_all_queued_reports_in_order(self):
        for i in range(5):
            self.b.send(bytes([0x31, i]) + bytes(76))
        reports, gone = DP.read_batch(self.a.fileno(), 0.5)
        self.assertEqual([r[1] for r in reports], [0, 1, 2, 3, 4])
        self.assertFalse(gone)

    def test_nothing_to_read_is_not_gone(self):
        self.assertEqual(DP.read_batch(self.a.fileno(), 0.01), ([], False))

    def test_closed_device_is_gone(self):
        self.b.send(b"\x31" + bytes(77))
        self.b.close()
        reports, gone = DP.read_batch(self.a.fileno(), 0.5)
        self.assertEqual(len(reports), 1)
        self.assertTrue(gone)


MAC = "aa:bb:cc:11:22:33"


def state_report(lx=0x80, ly=0x80, l2=0, buttons=8, tag=1):
    d = bytearray(78)
    d[0], d[1] = 0x31, 0x50 | tag
    d[2:6], d[6], d[9] = bytes([lx, ly, 0x80, 0x80]), l2, buttons
    return bytes(d)


class ActiveTest(unittest.TestCase):
    def test_drift_is_not_activity_but_a_held_stick_or_trigger_is(self):
        rest = state_report()
        self.assertFalse(DP.active(None, rest, 6))
        self.assertFalse(DP.active(rest, state_report(lx=0x85), 6))
        for held in (state_report(lx=0xFF), state_report(ly=0), state_report(l2=200)):
            self.assertTrue(DP.active(held, held, 6))
        self.assertTrue(DP.active(rest, state_report(buttons=0x28), 6))


class WatchTest(unittest.TestCase):
    """The idle state machine on a fake pad: a SOCK_SEQPACKET pair keeps report boundaries like hidraw."""

    def run_watch(self, reports, conf=None, every=0.01):
        """Feed `reports` one by one, then hang up; returns the dualsensectl calls, in order."""
        import socket
        import threading
        import types
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        a.setblocking(False)
        self.addCleanup(a.close)
        args = types.SimpleNamespace(run=True, dead=6, dim_after=0.3, off_after=0, max_seconds=0, prefer_usb=False, mic_muted=False)
        calls = []

        def feed():
            for r in reports:
                b.send(r)
                time.sleep(every)
            b.close()
        m = unittest.mock
        with tempfile.TemporaryDirectory() as d, m.patch.object(DP, "MUTE_STATE", os.path.join(d, "ds-muted")), \
                m.patch.object(DP, "BUSY", os.path.join(d, "ds-busy")), m.patch.object(DP, "load_config", return_value=conf or {}), \
                m.patch.object(DP, "kernel_player_leds", return_value=3), m.patch.object(DP, "cable_pads", return_value=({}, [])), \
                m.patch.object(DP.threading, "Timer"), m.patch.object(DP, "ctl", side_effect=lambda *c, **k: calls.append(c) or 0):
            t = threading.Thread(target=feed)
            t.start()
            DP.watch(args, "fake", a.fileno(), MAC)
            t.join()
        return calls

    def test_idle_dims_and_activity_restores_without_touching_the_mic(self):
        calls = self.run_watch([state_report()] * 60 + [state_report(buttons=0x28)] * 10)
        self.assertEqual(calls[-4:], [("lightbar", "off"), ("player-leds", "0", "instant"),
                                      ("lightbar", "on"), ("player-leds", "3", "instant")])
        self.assertNotIn("microphone", [c[0] for c in calls])

    def test_a_held_stick_never_dims(self):
        self.assertNotIn(("lightbar", "off"), self.run_watch([state_report(lx=0xFF)] * 80))

    def test_a_slow_small_movement_never_dims(self):
        """One step per report, too little for a report-to-report comparison and inside the held zone."""
        sweep = [state_report(lx=0x80 + abs(i % 60 - 30)) for i in range(80)]
        self.assertNotIn(("lightbar", "off"), self.run_watch(sweep))

    def test_a_press_counts_while_the_stick_reads_0xd4(self):
        """0xD4 there is also the first byte of a mic frame; only the type nibble tells them apart."""
        calls = self.run_watch([state_report(ly=0xD4)] * 80)
        self.assertNotIn(("lightbar", "off"), calls)

    def test_a_lightbar_switched_off_stays_off(self):
        calls = self.run_watch([state_report()] * 60 + [state_report(buttons=0x28)] * 10,
                               {"lightbars_off": [MAC], "lightbars": {MAC: [1, 2, 3, 255]}, "player_leds": {MAC: 5}})
        self.assertEqual({c for c in calls if c[0] == "lightbar"}, {("lightbar", "off")})
        self.assertEqual(calls[-1], ("player-leds", "5", "instant"))


class PlayerLedsTest(unittest.TestCase):
    def test_pattern_is_read_from_the_pads_own_led_nodes(self):
        with tempfile.TemporaryDirectory() as root:
            for hid, mac, lit in ((3, "aa:bb:cc:44:55:66", (3,)), (4, MAC.upper(), (2, 4))):
                dev = os.path.join(root, f"hidraw{hid}", "device")
                for n in range(1, 6):
                    led = os.path.join(dev, "leds", f"input{hid}:white:player-{n}")
                    os.makedirs(led)
                    with open(os.path.join(led, "brightness"), "w") as f:
                        f.write("1\n" if n in lit else "0\n")
                with open(os.path.join(dev, "uevent"), "w") as f:
                    f.write(f"HID_NAME=x\nHID_UNIQ={mac}\n")
            self.assertEqual(DP.kernel_player_leds(MAC, root), 2)
            self.assertEqual(DP.kernel_player_leds("aa:bb:cc:44:55:66", root), 1)
            self.assertIsNone(DP.kernel_player_leds("aa:bb:cc:77:88:99", root))

    def test_saved_choice_wins_and_bad_values_do_not(self):
        m = unittest.mock
        for conf, want in (({"player_leds": {MAC: 0}}, 0), ({"player_leds": {MAC: "4"}}, 2), ({"player_leds": 7}, 2), ({}, 2)):
            with m.patch.object(DP, "load_config", return_value=conf), m.patch.object(DP, "kernel_player_leds", return_value=2):
                self.assertEqual(DP.player_leds(MAC), want)


class CablePadsThreadsTest(unittest.TestCase):
    def test_many_threads_while_cables_come_and_go(self):
        import random
        import threading
        errors, end = [], time.monotonic() + 1.5

        def work():
            try:
                while time.monotonic() < end:
                    DP.cable_pads()
            except Exception as e:
                errors.append(repr(e))
        m = unittest.mock
        old = sys.getswitchinterval()
        with m.patch.object(DP, "usb_devices", side_effect=lambda: random.sample(range(400), 200)), \
                m.patch.object(DP, "usb_key", side_effect=lambda d: (1, d)), m.patch.object(DP, "usb_hidraw_of", return_value="x"), \
                m.patch.object(DP, "hidraw_addr", return_value=MAC), m.patch.dict(DP._usb_ids, clear=True):
            sys.setswitchinterval(1e-6)
            try:
                threads = [threading.Thread(target=work) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            finally:
                sys.setswitchinterval(old)
        self.assertEqual(errors, [])


class UnknownCableTest(unittest.TestCase):
    def test_an_unreadable_cable_pad_blocks_bluetooth_only_for_a_while(self):
        m = unittest.mock
        with m.patch.object(DP, "usb_devices", return_value=["d"]), m.patch.object(DP, "usb_key", return_value=(1, 2)), \
                m.patch.object(DP, "usb_hidraw_of", return_value=None), m.patch.dict(DP._usb_unknown, clear=True), \
                m.patch.object(DP.time, "monotonic", return_value=100.0) as now:
            unknown = DP.cable_pads()[1]
            self.assertEqual(DP.undecided(unknown), ["d"])
            now.return_value = 100.0 + DP.UNKNOWN_GRACE + 1
            unknown = DP.cable_pads()[1]
            self.assertEqual((unknown, DP.undecided(unknown)), (["d"], []))
            with m.patch.object(DP, "usb_devices", return_value=[]):
                DP.cable_pads()
            self.assertEqual(DP._usb_unknown, {})               # a new plug-in starts afresh


class MainLoopTest(unittest.TestCase):
    def test_a_stuck_cable_pad_does_not_hold_up_the_others(self):
        """One pad's connect commands hang; a second cable pad and a Bluetooth pad are still served, each once."""
        import threading
        m = unittest.mock
        other, bt = "aa:bb:cc:44:55:66", "aa:bb:cc:77:88:99"
        release, lock, seen = threading.Event(), threading.Lock(), []

        def note(kind, mac):
            with lock:
                seen.append((kind, mac))

        def colour(a, mac=None):
            note("colour", mac)
            if mac == MAC:
                release.wait(10)

        class NoUevents:
            def wait(self, timeout):
                time.sleep(0.02)
        with m.patch.object(sys, "argv", ["ds-power", "--max-seconds", "0.6"]), m.patch.object(DP, "load_config", return_value={}), \
                m.patch.object(DP, "Uevents", NoUevents), m.patch.object(DP, "prefer_usb"), \
                m.patch.object(DP, "cable_pads", return_value=({MAC: "d1", other: "d2"}, [])), \
                m.patch.object(DP, "bt_pads", return_value={bt: "/dev/x"}), m.patch.object(DP, "usb_hidraw_of", return_value="n"), \
                m.patch.object(DP, "usb_alsa_card", return_value=None), m.patch.object(DP, "apply_saved_colour", side_effect=colour), \
                m.patch.object(DP, "ctl", return_value=0), m.patch.object(DP, "mute_mic", side_effect=lambda a, **k: note("mic", k["mac"])), \
                m.patch.object(DP, "cable_mute_watch", side_effect=lambda a, mac, d: (note("watch", mac), release.wait(10))), \
                m.patch.object(DP, "run_session", side_effect=lambda a, dev, mac: (note("bt", mac), release.wait(10))):
            try:
                t0 = time.monotonic()
                DP.main()
                took, now = time.monotonic() - t0, sorted(seen)
            finally:
                release.set()
                time.sleep(0.1)
        self.assertLess(took, 3)
        self.assertEqual(now, sorted([("colour", MAC), ("colour", other), ("mic", other), ("watch", other), ("bt", bt)]))


@unittest.skipUnless(has_gtk(), "GTK 4 / libadwaita bindings not installed")
class ConfigSaveTest(unittest.TestCase):
    def setUp(self):
        from dualsense_linux_tools import ds_gui
        self.G = ds_gui
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "config.json")
        for name, v in (("CONF_DIR", tmp.name), ("CONF", self.path)):
            p = unittest.mock.patch.object(ds_gui, name, v)
            p.start()
            self.addCleanup(p.stop)

    def write(self, c):
        with open(self.path, "w") as f:
            json.dump(c, f)

    def read(self):
        with open(self.path) as f:
            return json.load(f)

    def test_hand_edits_survive_a_save_from_the_app(self):
        self.write({"amp": 0.5, "lightbars": {"a": [1, 1, 1, 1], "b": [2, 2, 2, 2]}, "host_names": {"x": "PS5", "y": "TV"}})
        c = self.G.load_conf()
        self.write({"amp": 0.7, "haptics_cutoff": 90, "pad_names": {"a": "Mine"},
                    "lightbars": {"a": [1, 1, 1, 1], "b": [9, 9, 9, 9]}, "host_names": {"x": "PS5", "y": "TV"}})
        c["dim_after"] = 90
        c["lightbars"]["a"] = [3, 3, 3, 3]
        c["host_names"] = {"x": "PS5"}
        self.G.save_conf(c)
        want = {"amp": 0.7, "haptics_cutoff": 90, "pad_names": {"a": "Mine"}, "dim_after": 90,
                "lightbars": {"a": [3, 3, 3, 3], "b": [9, 9, 9, 9]}, "host_names": {"x": "PS5"}}
        self.assertEqual(self.read(), want)
        c["dim_after"] = 60                                    # back to the default is a change too
        self.G.save_conf(c)
        self.assertEqual(self.read(), {**want, "dim_after": 60})

    def test_a_broken_hand_edit_is_kept_aside(self):
        self.write({"amp": 0.5, "pad_names": {"a": "Mine"}})
        c = self.G.load_conf()
        with open(self.path, "w") as f:
            f.write('{"amp": 0.7,,}')
        c["dim_after"] = 90
        self.G.save_conf(c)
        self.assertEqual((self.read()["dim_after"], self.read()["pad_names"]), (90, {"a": "Mine"}))
        with open(self.path + ".bad") as f:
            self.assertEqual(f.read(), '{"amp": 0.7,,}')

    def test_a_symlinked_config_stays_a_symlink(self):
        real = self.path + ".real"
        self.write({"amp": 0.5})
        os.rename(self.path, real)
        os.symlink(real, self.path)
        c = self.G.load_conf()
        c["amp"] = 0.6
        self.G.save_conf(c)
        self.assertTrue(os.path.islink(self.path))
        self.assertEqual(self.read()["amp"], 0.6)


class PreferUsbTest(unittest.TestCase):
    """A cable goes into a pad that is still on Bluetooth: only that pad's link may be dropped."""
    OTHER = "aa:bb:cc:44:55:66"

    def run_it(self, times=1, addr=MAC, bt=(MAC, OTHER), run=True, works=False, step=0.0):
        """Call prefer_usb `times` times, `step` s apart; returns (addresses disconnected, number of re-probes)."""
        import types
        m = unittest.mock
        pads, dropped, probes, now = {a: "/dev/x" for a in bt}, [], [], [100.0]

        class Detached:
            def __init__(self, d):
                probes.append(d)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def pad_addr(self):
                return addr

        def command(cmd, **k):
            self.assertEqual(cmd[:2], ["bluetoothctl", "disconnect"])
            dropped.append(cmd[2])
            pads.pop(cmd[2].lower(), None)
        with m.patch.object(DP, "usb_devices", return_value=["/sys/d1"]), m.patch.object(DP, "usb_key", return_value=(1, 2)), \
                m.patch.object(DP, "usb_hidraw_of", return_value="/dev/y" if works else None), \
                m.patch.object(DP, "bt_pads", side_effect=lambda: dict(pads)), m.patch.object(DP, "HidDetached", Detached), \
                m.patch.object(DP.subprocess, "run", side_effect=command), m.patch.object(DP.time, "sleep"), \
                m.patch.object(DP.time, "monotonic", side_effect=lambda: now[0]), \
                m.patch.dict(DP._usb_ids, clear=True), m.patch.dict(DP._usb_try, clear=True):
            for _ in range(times):
                DP.prefer_usb(types.SimpleNamespace(prefer_usb=True, run=run))
                now[0] += step
            self.ids = dict(DP._usb_ids)
        return dropped, len(probes)

    def test_only_the_pad_on_the_cable_is_disconnected(self):
        self.assertEqual(self.run_it(), ([MAC.upper()], 1))
        self.assertEqual(self.ids, {(1, 2): MAC})

    def test_an_unreadable_address_is_guessed_only_when_there_is_one_pad(self):
        self.assertEqual(self.run_it(addr=None), ([], 1))
        self.assertEqual(self.run_it(addr=None, bt=(MAC,)), ([MAC.upper()], 1))

    def test_nothing_happens_in_a_dry_run_or_when_the_cable_already_works(self):
        self.assertEqual(self.run_it(run=False), ([], 0))
        self.assertEqual(self.run_it(works=True), ([], 0))

    def test_retries_back_off_and_end(self):
        self.assertEqual(self.run_it(times=5, addr=None, step=1.0)[1], 1)
        self.assertEqual(self.run_it(times=20, addr=None, step=61.0)[1], 6)


if __name__ == "__main__":
    unittest.main()
