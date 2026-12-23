import os
import sys
import unittest

try:
    import numpy as np
except ImportError:
    raise unittest.SkipTest("numpy/scipy not installed") from None

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
from dualsense_linux_tools import ds_stream as S  # noqa: E402

S.load_dsp()


class PeakTests(unittest.TestCase):
    def test_int16_peak_without_conversion(self):
        x = np.zeros((8, 2), dtype=np.int16)
        self.assertEqual(S.block_peak(x), 0.0)
        x[3, 1] = -32768                 # abs() of int16 -32768 overflows; peak must not
        self.assertEqual(S.block_peak(x), 1.0)
        x[3, 1], x[5, 0] = 0, 16384
        self.assertEqual(S.block_peak(x), 0.5)

    def test_float_blocks_pass_through(self):
        x = np.array([[0.25, -0.75]])
        self.assertEqual(S.block_peak(x), 0.75)
        self.assertIs(S.to_float(x), x)

    def test_to_float_scales_int16(self):
        x = np.array([[16384, -32768]], dtype=np.int16)
        self.assertEqual(S.to_float(x).tolist(), [[0.5, -1.0]])


class JackRouteTests(unittest.TestCase):
    """The pad reports its headphone jack in status[1] bit 0; the stream follows it (the kernel does so only on USB)."""

    def bt(self, tag=1, hp=False):
        d = bytearray(78)
        d[0], d[1] = 0x31, 0x50 | tag
        d[55] = 0x01 if hp else 0x00
        return bytes(d)

    def usb(self, hp=False):
        d = bytearray(64)
        d[0], d[54] = 0x01, 0x01 if hp else 0x00
        return bytes(d)

    def test_jack_state_from_both_transports(self):
        self.assertTrue(S.jack_state(self.bt(hp=True)))
        self.assertFalse(S.jack_state(self.bt(hp=False)))
        self.assertTrue(S.jack_state(self.usb(hp=True)))
        self.assertFalse(S.jack_state(self.usb(hp=False)))
        self.assertIsNone(S.jack_state(self.bt(tag=2, hp=True)))     # a microphone frame carries no status
        self.assertIsNone(S.jack_state(bytes(10)))

    def test_set_route_switches_the_pad_only_over_bluetooth(self):
        import types
        import unittest.mock as m
        a = types.SimpleNamespace(headphone=False)
        with m.patch.object(S.subprocess, "run") as run:
            S.set_route(a, "aa:bb:cc:11:22:33", True, bluetooth=True)
            self.assertTrue(a.headphone)
            self.assertEqual(run.call_args[0][0], ["dualsensectl", "-d", "aa:bb:cc:11:22:33", "speaker", "headphone"])
            run.reset_mock()
            S.set_route(a, "aa:bb:cc:11:22:33", False, bluetooth=False)
            self.assertFalse(a.headphone)
            run.assert_not_called()

    def test_watch_follows_changes_only(self):
        self.run_watch([(False, 0.05), (False, 0.05), (True, 0.05, 2), (True, 0.05), (True, 0.05), (False, 0.05)], settle=0,
                       expect=[(False, True), (True, True), (False, True)])

    def test_a_bouncing_plug_switches_once(self):
        self.run_watch([(False, 0.05), (True, 0.02), (False, 0.02), (True, 0.02), (True, 0.2), (True, 0.2), (True, 0.05)],
                       settle=0.3, expect=[(False, True), (True, True)])

    def run_watch(self, steps, settle, expect):
        import tempfile
        import threading
        import time
        import types
        import unittest.mock as m
        with tempfile.TemporaryDirectory() as d:
            fifo = os.path.join(d, "hidraw")
            os.mkfifo(fifo)
            a, stop, seen = types.SimpleNamespace(headphone=False), threading.Event(), []
            orig = S.DP.read_batch

            def per_report(fd, timeout):                     # a pipe joins queued reports; hidraw returns one per read
                reports, gone = orig(fd, timeout)
                return [r[i:i + 78] for r in reports for i in range(0, len(r), 78)], gone
            with m.patch.object(S, "set_route", side_effect=lambda a, mac, hp, bt: seen.append((hp, bt))), \
                    m.patch.object(S, "JACK_SETTLE", settle), m.patch.object(S.DP, "read_batch", per_report):
                t = threading.Thread(target=S.jack_watch, args=(a, None, lambda: (fifo, True), stop), daemon=True)
                t.start()
                w = os.open(fifo, os.O_WRONLY)
                try:
                    for step in steps:
                        os.write(w, self.bt(tag=step[2] if len(step) > 2 else 1, hp=step[0]))
                        time.sleep(step[1])
                finally:
                    stop.set()
                    os.close(w)
                t.join(3)
            self.assertEqual(seen, expect)


class AttenuationTests(unittest.TestCase):
    def run_with(self, conf):
        import unittest.mock as m
        with m.patch.object(S, "load_config", return_value=conf), m.patch.object(S.subprocess, "run") as run:
            run.return_value.returncode = 0
            S.apply_attenuation("aa:bb:cc:11:22:33")
        return run

    def test_sends_the_saved_values(self):
        run = self.run_with({"rumble_attenuation": 3, "trigger_attenuation": 5})
        self.assertEqual(run.call_args[0][0], ["dualsensectl", "-d", "aa:bb:cc:11:22:33", "attenuation", "3", "5"])

    def test_defaults_to_full_strength_and_ignores_bad_values(self):
        self.assertEqual(self.run_with({}).call_args[0][0][-3:], ["attenuation", "0", "0"])
        self.run_with({"rumble_attenuation": 9}).assert_not_called()
        self.run_with({"trigger_attenuation": "2"}).assert_not_called()


class PwTimeoutTests(unittest.TestCase):
    def test_a_hung_pw_cli_returns_empty_instead_of_blocking(self):
        import unittest.mock as m
        with m.patch.object(S.subprocess, "run", side_effect=S.subprocess.TimeoutExpired("pw-cli", S.PW_TIMEOUT)):
            self.assertIsNone(S.pw_ls_nodes())
            self.assertIsNone(S.pw_nodes())                    # unknown, not "no nodes"
            S.remove_sinks()                                   # nothing to remove, and no exception

    def test_no_sink_is_created_when_the_listing_failed(self):
        import unittest.mock as m
        with m.patch.object(S, "pw_ls_nodes", return_value=None), m.patch.object(S, "pw_run") as run:
            S.ensure_sink("dualsense_bt_test", "x")
        run.assert_not_called()
        with m.patch.object(S, "pw_ls_nodes", return_value=""), m.patch.object(S, "pw_run") as run:
            S.ensure_sink("dualsense_bt_test", "x")            # listed and absent: create it
        self.assertEqual(run.call_args[0][:2], ("pw-cli", "create-node"))



class LightImportTests(unittest.TestCase):
    def test_the_supervisor_does_not_load_numpy_or_scipy(self):
        import subprocess
        code = ("import sys; from dualsense_linux_tools import ds_stream; "
                "print('numpy' in sys.modules or 'scipy' in sys.modules)")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")})
        self.assertEqual(r.stdout.strip(), "False", r.stderr)


class StopTests(unittest.TestCase):
    def test_a_node_that_cannot_be_opened_is_none(self):
        self.assertIsNone(S.open_pad(None))
        self.assertIsNone(S.open_pad("/dev/does-not-exist"))

    def test_end_proc_reaps_a_child_even_when_its_pipe_is_broken(self):
        import subprocess
        p = subprocess.Popen(["sh", "-c", "exec 0<&-; exec sleep 30"], stdin=subprocess.PIPE)
        q = subprocess.Popen(["true"], stdin=subprocess.PIPE)
        q.wait()
        q.stdin.write(b"x")                                      # buffered: close() raises BrokenPipeError
        for child in (p, q):
            S.end_proc(child)
            self.assertIsNotNone(child.returncode)

    def test_sigterm_ends_an_idle_stream_through_its_cleanup(self):
        """The supervisor and systemd send SIGTERM; a paused stream still holds one silent block."""
        import signal
        import subprocess
        import ctypes.util
        if not ctypes.util.find_library("opus"):
            self.skipTest("libopus not installed")
        code = """if True:
            import sys, time, numpy as np
            from dualsense_linux_tools import ds_stream as S
            def reader(q, target, stop, nch=2):
                while not stop.is_set():
                    q.append(np.zeros((S.BLOCK, nch), dtype=np.int16)); S.WAKE.set(); time.sleep(0.02)
                    if not stop.is_set() and len(q) < 3: print("fed", flush=True)
            S.reader_pw = reader
            sys.argv = ["ds-stream", "--no-usb"]
            S.main()"""
        with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True,
                              env={**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")}) as p:
            for _ in range(20):                              # running and consuming
                p.stdout.readline()
            p.send_signal(signal.SIGTERM)
            try:
                out, _ = p.communicate(timeout=5)
            finally:
                p.kill()
        self.assertIn("stopped after", out)
        self.assertEqual(p.returncode, 0)

if __name__ == "__main__":
    unittest.main()
