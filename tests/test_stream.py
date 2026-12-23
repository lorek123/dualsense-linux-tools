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


MAC = "aa:bb:cc:11:22:33"


def options(**kw):
    import types
    return types.SimpleNamespace(**{**dict(amp=1.0, no_audio=False, no_haptics=False, headphone=False, gain=3.0, max=25,
                                           direct_gain=1.0, direct_max=50), **kw})


class ReportLayoutTests(unittest.TestCase):
    """Output report 0x39 as documented in docs/PROTOCOL.md section 6."""

    def build(self, seq=0, counter=0, headphone=False, depth=128):
        return S.build_report(seq, counter, [b"\xaa" * 200, b"\xbb" * 200], bytes(range(128)), headphone, depth)

    def test_every_field_is_where_the_pad_expects_it(self):
        import zlib
        r = self.build(seq=5, counter=0x42)
        self.assertEqual(len(r), 547)
        self.assertEqual(r[:10], bytes([0x39, 0x50, 0x91, 0x06, 0x7E, 128, 128, 128, 128, 0x42]))
        self.assertEqual(r[10:12], b"\xd2\x40")
        self.assertEqual(r[12:140], bytes(range(128)))
        self.assertEqual(r[140:142], b"\xd3\xc8")
        self.assertEqual((r[142:342], r[342:542], r[542]), (b"\xaa" * 200, b"\xbb" * 200, 0))
        self.assertEqual(int.from_bytes(r[543:], "little"), zlib.crc32(b"\xa2" + r[:543]))

    def test_headphone_depth_and_sequence(self):
        self.assertEqual(self.build(headphone=True)[140], 0xD6)
        self.assertEqual(self.build(depth=64)[5:9], bytes([64] * 4))
        self.assertEqual(self.build(seq=15)[1], 0xF0)


class UsbBlockTests(unittest.TestCase):
    """The 4-channel block for the pad's own sound card: speaker on channel 2, headphone on 1/2, motors on 3/4."""

    def setUp(self):
        self.sos = S.butter(4, 130, btype="low", fs=48000, output="sos")
        self.sosd = S.butter(4, 1200, btype="low", fs=48000, output="sos")
        self.z = np.zeros((2, 2, 2))
        t = np.arange(4 * S.BLOCK) / 48000
        self.low = np.stack([0.4 * np.sin(2 * np.pi * 60 * t), 0.2 * np.sin(2 * np.pi * 60 * t)], axis=1)

    def block(self, cur, cur_d=None, **kw):
        pcm, zi, zid = S.usb_block(cur, cur_d, options(**kw), self.sos, self.z, self.sosd, self.z)
        return np.frombuffer(pcm, dtype="<i2").reshape(-1, 4) / 32767, zi, zid

    def test_the_speaker_gets_a_mono_mix_on_channel_2_only(self):
        out = self.block(self.low, amp=0.5)[0]
        self.assertFalse(out[:, 0].any())
        np.testing.assert_allclose(out[:, 1], self.low.mean(axis=1) * 0.5, atol=1e-4)

    def test_the_headphone_gets_stereo(self):
        np.testing.assert_allclose(self.block(self.low, headphone=True)[0][:, :2], self.low, atol=1e-4)

    def test_derived_haptics_stay_below_the_limit(self):
        out = self.block(self.low * 2, gain=100.0, max=25)[0]
        self.assertAlmostEqual(np.abs(out[:, 2:]).max(), 25 / 127, places=3)

    def test_real_haptics_replace_the_derived_ones(self):
        rear = self.low[:, ::-1] * [1, 0]                      # left motor only, from another signal than the audio
        out = self.block(self.low, rear, direct_max=127)[0]
        self.assertGreater(np.abs(out[:, 2]).max(), 0.15)
        self.assertFalse(out[:, 3].any())
        self.assertTrue(self.block(self.low, rear * 0)[0][:, 3].any())      # silent channels 3/4: derived again

    def test_switches(self):
        self.assertFalse(self.block(self.low, no_haptics=True)[0][:, 2:].any())
        out = self.block(self.low, no_audio=True)[0]
        self.assertFalse(out[:, :2].any())
        self.assertTrue(out[:, 2:].any())

    def test_the_filter_runs_on_across_blocks(self):
        whole = self.block(self.low)[0]
        parts, zi, zid = [], self.z, self.z
        for i in range(0, len(self.low), S.BLOCK):
            pcm, zi, zid = S.usb_block(self.low[i:i + S.BLOCK], None, options(), self.sos, zi, self.sosd, zid)
            parts.append(np.frombuffer(pcm, dtype="<i2").reshape(-1, 4) / 32767)
        np.testing.assert_allclose(np.concatenate(parts), whole, atol=1e-4)


def have_opus():
    import ctypes.util
    return bool(ctypes.util.find_library("opus"))


@unittest.skipUnless(have_opus(), "libopus not installed")
class StreamLoopTests(unittest.TestCase):
    """main() against a fake pad: a socket pair stands in for the hidraw node, a thread for the PipeWire capture."""

    def run_main(self, blocks, open_pad, usb_present=lambda mac: False, popen=None):
        import signal
        import tempfile
        import time
        import unittest.mock as m
        tone = (8000 * np.sin(2 * np.pi * 440 * np.arange(S.BLOCK) / 48000)).astype(np.int16)

        def reader(q, target, stop, nch=2):
            for _ in range(blocks):
                if stop.is_set():
                    break
                q.append(np.stack([tone, tone], axis=1))
                S.WAKE.set()
                time.sleep(S.INTERVAL)
            stop.set()
        old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        with tempfile.TemporaryDirectory() as d, m.patch.object(S, "BUSY", os.path.join(d, "busy")), \
                m.patch.object(sys, "argv", ["ds-stream", "--send", "--wait", "--pad", MAC, "--no-auto-route"]), \
                m.patch.object(S, "load_config", return_value={}), m.patch.object(S, "pad_label", return_value="x"), \
                m.patch.object(S, "reader_pw", reader), m.patch.object(S, "open_pad", side_effect=open_pad), \
                m.patch.object(S.DP, "bt_pads", return_value={MAC: "/dev/fake"}), \
                m.patch.object(S, "usb_present", side_effect=usb_present), m.patch.object(S, "pad_card", return_value=2), \
                m.patch.object(S, "usb_pcm_full"), m.patch.object(S, "usb_audio_node", return_value="node"), \
                m.patch.object(S, "apply_speaker_volume"), m.patch.object(S, "apply_speaker_gain"), \
                m.patch.object(S, "apply_attenuation"), m.patch.object(S, "reassert_mute_led"), \
                m.patch.object(S.subprocess, "Popen", side_effect=popen or AssertionError("no process expected")):
            try:
                S.main()
            finally:
                for s, h in old.items():
                    signal.signal(s, h)

    def pad(self):
        """(fd for the stream, socket that receives its reports)"""
        import socket
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        b.settimeout(2)
        self.addCleanup(b.close)
        return a.detach(), b

    def drain(self, sock):
        out = []
        while True:
            r = sock.recv(1024)
            if not r:                                          # the stream closed its end
                return out
            out.append(r)

    def test_reports_are_primed_numbered_and_end_in_silence(self):
        fd, sock = self.pad()
        opens = [None, fd]                                     # the first try fails, as right after a connect
        self.run_main(20, lambda node: opens.pop(0))
        reports = self.drain(sock)
        self.assertEqual({len(r) for r in reports}, {547})
        seqs = [r[1] >> 4 for r in reports]
        self.assertEqual(seqs, [(seqs[0] + i) % 16 for i in range(len(reports))])
        self.assertEqual({(b[9] - a[9]) % 256 for a, b in zip(reports, reports[1:])}, {2})
        silent = reports[0][142:542]
        loud = [r[142:542] != silent for r in reports]
        self.assertEqual((loud[:6], loud[-4:]), ([False] * 6, [False] * 4))
        self.assertGreater(sum(loud), 12)

    def test_a_lost_link_is_reopened(self):
        (fd1, first), (fd2, second) = self.pad(), self.pad()
        first.close()                                          # the pad went away: every write fails
        opens = [fd1, fd2]
        self.run_main(12, lambda node: opens.pop(0))
        self.assertGreater(len(self.drain(second)), 8)

    def test_a_cable_takes_over_and_a_dead_player_is_replaced(self):
        import subprocess
        import tempfile
        import time
        fd, sock = self.pad()
        real, started, t0 = subprocess.Popen, [], time.monotonic()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pcm")

            def popen(cmd, **kw):
                started.append(cmd)
                return real(["true"] if len(started) == 1 else ["sh", "-c", 'cat > "$0"', path], **kw)
            self.run_main(75, lambda node: fd, lambda mac: time.monotonic() - t0 > 0.5, popen)
            with open(path, "rb") as f:
                pcm = f.read()
        self.assertGreater(len(self.drain(sock)), 20)          # Bluetooth first; its node is closed by the switch
        self.assertEqual(len(started), 2)
        self.assertEqual((started[0][0], started[0][-3:]), ("pw-cat", ["--target", "node", "-"]))
        self.assertEqual(len(pcm) % (S.BLOCK * 8), 0)
        out = np.frombuffer(pcm, dtype="<i2").reshape(-1, 4)
        self.assertTrue(out[:, 1].any())
        self.assertFalse(out[:, 0].any())


class SupervisorTests(unittest.TestCase):
    """run_all(): one stream process per pad. Time is simulated: every pass of the loop takes 2 s."""

    def run_all(self, script):
        """`script(n, children)` runs after pass n; it returns the pads connected from then on, or None to stop."""
        import unittest.mock as m
        now, pads, children, log = [1000.0], [set()], [], []

        class Child:
            def __init__(self, cmd, env):
                self.cmd, self.mac, self.born, self.rc, self.stubborn = cmd, cmd[cmd.index("--pad") + 1], now[0], None, False
                children.append(self)

            def poll(self):
                return self.rc

            def terminate(self):
                log.append(("term", self.mac))
                if not self.stubborn:
                    self.rc = 0

            def kill(self):
                log.append(("kill", self.mac))
                self.rc = -9

            def wait(self, timeout=None):
                if self.rc is None:
                    raise S.subprocess.TimeoutExpired("x", timeout)

        class Stop:
            n, done = 0, False

            def is_set(self):
                return self.done

            def wait(self, timeout):
                self.n += 1
                now[0] += timeout
                r = script(self.n, children)
                self.done = r is None
                pads[0] = r or set()
        pads[0] = script(0, children)
        with m.patch.object(S.threading, "Event", Stop), m.patch.object(S, "set_on_stop_signal"), \
                m.patch.object(S.time, "monotonic", lambda: now[0]), m.patch.object(S.subprocess, "Popen", Child), \
                m.patch.object(S.DP, "connected_pads", lambda: sorted(pads[0])), \
                m.patch.object(S, "remove_sinks", side_effect=lambda keep=(): log.append(("sinks", sorted(keep)))):
            S.run_all(["--send", "--sink"])
        return children, log

    A, B = "aa:bb:cc:11:22:33", "aa:bb:cc:44:55:66"

    def test_one_child_per_pad_and_all_are_stopped(self):
        def script(n, children):
            if n == 2:
                children[1].stubborn = True
            return {self.A, self.B} if n < 3 else None
        children, log = self.run_all(script)
        self.assertEqual([c.mac for c in children], [self.A, self.B])
        self.assertEqual(children[0].cmd[-5:], ["--send", "--sink", "--pad", self.A, "--exit-when-gone"])
        self.assertEqual(log[1:], [("term", self.A), ("term", self.B), ("kill", self.B)])

    def test_a_child_that_keeps_dying_is_restarted_ever_more_slowly(self):
        def script(n, children):
            for c in children:
                c.rc = 1
            return {self.A} if n < 20 else None
        born = [c.born for c in self.run_all(script)[0]]
        self.assertEqual([b - a for a, b in zip(born, born[1:])], [4.0, 6.0, 10.0, 18.0])    # 2 s alive, then 2, 4, 8, 16 s

    def test_a_pad_that_left_loses_its_outputs_and_is_not_restarted(self):
        def script(n, children):
            if n == 3:
                children[0].rc = 0                             # ended by itself after the pad was gone (--exit-when-gone)
            return {self.A, self.B} if n < 2 else {self.B} if n < 8 else None
        children, log = self.run_all(script)
        self.assertEqual(len(children), 2)
        self.assertEqual([e for e in log if e[0] == "sinks"], [("sinks", sorted(map(S.DP.pad_tag, (self.A, self.B)))),
                                                               ("sinks", [S.DP.pad_tag(self.B)])])


if __name__ == "__main__":
    unittest.main()
