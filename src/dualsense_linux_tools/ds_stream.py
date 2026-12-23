#!/usr/bin/env python3
"""Stream system audio to the DualSense speaker/headphones AND haptics over Bluetooth (report 0x39).

Captures a PipeWire sink monitor (default sink, or --target), and for every 21.333 ms report sends
  - two Opus frames of the audio (1024 captured frames time-compressed 1024->960, like DS5Dongle), and
  - two haptics frames (the same audio low-passed to --cutoff Hz, decimated to 3 kHz, gain+clip).
After --idle seconds of digital silence it stops sending (saves power); sending resumes on audio.
Route/volume are separate: dualsensectl speaker internal|headphone; dualsensectl volume N.

Default is a dry run (encodes, does not write). --send writes to the Bluetooth hidraw node.
--wav FILE uses a WAV file as the source instead of PipeWire (testing). Stop with Ctrl-C.
"""
import argparse, collections, os, re, signal, subprocess, sys, threading, time, wave
from math import gcd

from . import bt_speaker_test as T
from . import ds_power as DP

BLOCK, PAD, DECIM = 1024, 32, 16          # captured frames per report; resampler context; 48k -> 3k
OUT_FRAMES = 960
np = butter = sosfilt = sosfilt_zi = resample_poly = ZERO2 = None   # set by load_dsp()


def load_dsp():
    """Import numpy and scipy (about 90 MB and a thread pool) only where audio is converted: the per-pad stream, not
    the supervisor that only starts those. One BLAS thread: the filters here are small and run every 21 ms."""
    global np, butter, sosfilt, sosfilt_zi, resample_poly, ZERO2
    if np is not None:
        return
    for v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"):
        os.environ.setdefault(v, "1")
    import numpy
    from scipy import signal
    np, butter, sosfilt, sosfilt_zi, resample_poly = numpy, signal.butter, signal.sosfilt, signal.sosfilt_zi, signal.resample_poly
    ZERO2 = np.zeros((BLOCK, 2))                # stand-in for an unconverted silent block
WAKE = threading.Event()                    # set by the stereo reader for every block: the idle loop sleeps on it instead of polling
INTERVAL = BLOCK / 48000.0                # 21.333 ms
BUSY = DP.BUSY   # tells ds_power not to idle us off


def load_config():
    """GUI-edited settings: ~/.config/dualsense-linux-tools/config.json (command-line flags still override)."""
    return DP.load_config()


SINK = "dualsense_bt"


SINK4 = "dualsense_bt_4ch"


PW_TIMEOUT = 5   # s; `pw-cli ls Node` once hung for 47 min when a pad dropped, and blocked the supervisor with it


def pw_ls_nodes():
    """Output of `pw-cli ls Node`, or None when it fails or hangs (a hung call must not stop the caller's loop)."""
    try:
        return subprocess.run(["pw-cli", "ls", "Node"], capture_output=True, text=True, timeout=PW_TIMEOUT).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"pw-cli ls Node failed: {e}", flush=True)
        return None


def pw_run(*cmd):
    """A PipeWire tool call that gives up after PW_TIMEOUT instead of hanging its caller."""
    try:
        subprocess.run(cmd, capture_output=True, timeout=PW_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"{' '.join(cmd[:2])} failed: {e}", flush=True)


def pw_nodes():
    """{node.name: (object id, node.description)} of the PipeWire nodes `pw-cli ls Node` lists; None if it could not list."""
    out = pw_ls_nodes()
    if out is None:
        return None
    nodes, cur, desc = {}, None, ""
    for line in out.splitlines():
        m = re.match(r"\s*id (\d+),", line)
        if m:
            cur, desc = m.group(1), ""
            continue
        m = re.search(r'node\.description = "(.*)"', line)
        if m:
            desc = m.group(1)
        m = re.search(r'node\.name = "(.*)"', line)
        if m and cur:
            nodes[m.group(1)] = (cur, desc)
    return nodes


def ensure_sink(name=SINK, desc="DualSense (Bluetooth)", position="FL FR"):
    """Create a virtual output at runtime if the PipeWire config has not already provided it.
    An output of ours whose description is out of date (the pad was renamed) is recreated."""
    desc = desc.replace('"', "'")
    nodes = pw_nodes()
    if nodes is None:                                        # unknown, not "absent": creating now could make a second one
        print(f"could not list PipeWire nodes: {name} not checked", flush=True)
        return
    old = nodes.get(name)
    if old:
        if old[1] == desc or not name.startswith("dualsense_bt_"):
            return
        pw_run("pw-cli", "destroy", old[0])
    props = ('{ factory.name=support.null-audio-sink node.name=%s node.description="%s" media.class=Audio/Sink '
             'object.linger=true audio.position=[%s] monitor.channel-volumes=true }' % (name, desc, position))
    pw_run("pw-cli", "create-node", "adapter", props)


def usb_present(mac=None):
    """USB DualSense attached (with `mac`: that particular pad is the one on a cable)."""
    if mac:
        return mac in DP.usb_pads()
    return bool(DP.usb_devices())


def pad_card(mac):
    """ALSA card number of the pad's USB sound card (None: unknown, or no `mac`)."""
    d = DP.usb_pads().get(mac) if mac else None
    return DP.usb_alsa_card(d) if d else None


def pad_sinks(mac):
    """PipeWire output names for one pad: stereo and 4-channel (ch3/4 = haptics)."""
    return f"dualsense_bt_{DP.pad_tag(mac)}", f"dualsense_bt_4ch_{DP.pad_tag(mac)}"


def remove_sinks(keep_tags=()):
    """Destroy per-pad outputs (dualsense_bt_<tag>, dualsense_bt_4ch_<tag>) of pads not in keep_tags."""
    out = pw_ls_nodes() or ""
    cur = None
    for line in out.splitlines():
        m = re.match(r"\s*id (\d+),", line)
        if m:
            cur = m.group(1)
            continue
        m = re.search(r'node\.name = "dualsense_bt_(?:4ch_)?([0-9a-f]{6})"', line)
        if m and cur and m.group(1) not in keep_tags:
            pw_run("pw-cli", "destroy", cur)
            print(f"removed output {line.split('=')[1].strip()} (pad gone)", flush=True)


def pad_label(mac):
    return DP.pad_label(mac)


RESTART_MIN, RESTART_MAX, RESTART_STABLE = 2.0, 60.0, 30.0


def restart_delay(prev, lived):
    """Wait before starting a pad's stream child again: a child that ran RESTART_STABLE seconds starts afresh,
    one that died sooner doubles the wait (a failing child imports numpy and scipy on every start)."""
    return RESTART_MIN if lived >= RESTART_STABLE else min(max(prev, RESTART_MIN / 2) * 2, RESTART_MAX)


def set_on_stop_signal(*events):
    """Set `events` on SIGINT and SIGTERM (systemd, the --all supervisor). From a thread of its own: a handler runs inside
    the main thread, which may hold the lock of the very event it waits on, and set() would then never return."""
    def handler(*_):
        threading.Thread(target=lambda: [e.set() for e in events], daemon=True).start()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handler)


def run_all(argv):
    """Service mode: one child process (own outputs, own encoder, own link) per connected pad."""
    children, stop = {}, threading.Event()
    began, delay, not_before = {}, {}, {}
    set_on_stop_signal(stop)
    remove_sinks({DP.pad_tag(m) for m in DP.connected_pads()})   # leftovers of pads that are gone
    try:
        while not stop.is_set():
            pads = set(DP.connected_pads())
            if any(p.poll() is not None and m not in pads for m, p in children.items()):
                remove_sinks({DP.pad_tag(m) for m in pads})
                children = {m: p for m, p in children.items() if p.poll() is None or m in pads}
            for mac in sorted(pads):
                p = children.get(mac)
                if p is not None and p.poll() is not None and mac not in not_before:    # died: schedule the next start
                    lived = time.monotonic() - began[mac]
                    delay[mac] = restart_delay(delay.get(mac, 0), lived)
                    not_before[mac] = time.monotonic() + delay[mac]
                    print(f"pad {mac}: its stream ended after {lived:.0f}s, next start in {delay[mac]:.0f}s", flush=True)
                if (p is None or p.poll() is not None) and time.monotonic() >= not_before.get(mac, 0):
                    not_before.pop(mac, None)
                    print(f"pad {mac}: starting its stream", flush=True)
                    began[mac] = time.monotonic()
                    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in (pkg_parent, os.environ.get("PYTHONPATH")) if p)}
                    children[mac] = subprocess.Popen([sys.executable, "-m", "dualsense_linux_tools", "stream",
                                                      *argv, "--pad", mac, "--exit-when-gone"], env=env)
            stop.wait(2)
    finally:
        for p in children.values():
            if p.poll() is None:
                p.terminate()
        for p in children.values():
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()


def usb_audio_node(card=None):
    """PipeWire node name of the controller's 4-channel USB output (switches the card to Pro Audio if needed).
    With several pads on cables `card` (ALSA card number) selects the pad's own sound card."""
    import json
    try:
        objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    for o in objs:
        if o.get("type") == "PipeWire:Interface:Node":
            p = o.get("info", {}).get("props", {})
            if p.get("node.name", "").startswith("alsa_output.usb-Sony") and "pro-output" in p.get("node.name", "") \
                    and (card is None or p.get("alsa.card") == card):
                return p["node.name"]
    for o in objs:                                           # card present but not in Pro Audio: switch it
        if o.get("type") == "PipeWire:Interface:Device":
            p = o.get("info", {}).get("props", {})
            if "DualSense" in p.get("device.description", "") and p.get("device.api") == "alsa" \
                    and (card is None or p.get("alsa.card") == card):
                for prof in o.get("info", {}).get("params", {}).get("EnumProfile", []):
                    if prof.get("name") == "pro-audio":
                        pw_run("wpctl", "set-profile", str(o["id"]), str(prof["index"]))
                        print("switched the controller's USB audio card to Pro Audio", flush=True)
                        time.sleep(1.5)
                        return None                                  # the node appears a moment later; the caller retries
    return None


def apply_speaker_volume(mac=None):
    """Send the speaker volume saved in the config (0-255) to the pad; the pad forgets it when it powers off."""
    vol = load_config().get("speaker_volume")
    if isinstance(vol, int) and 0 <= vol <= 255:
        try:
            r = subprocess.run(["dualsensectl", *(["-d", mac] if mac else []), "volume", str(vol)],
                               capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:        # dualsensectl missing from the service's PATH, or stuck
            print(f"speaker volume {vol} failed: {e}", flush=True)
            return
        print(f"speaker volume {vol} " + ("sent" if r.returncode == 0 else f"failed (exit {r.returncode})"), flush=True)


def apply_attenuation(mac=None):
    """Send the vibration strength saved in the config: `rumble_attenuation` (rumble and haptic motors) and
    `trigger_attenuation` (adaptive-trigger vibration), 0 = full strength (the pad's default) to 7 = weakest, like the
    PS5's intensity setting. The pad forgets it when it powers off; the kernel never sets it."""
    c = load_config()
    r, t = c.get("rumble_attenuation", 0), c.get("trigger_attenuation", 0)
    if not all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 7 for v in (r, t)):
        return
    try:
        p = subprocess.run(["dualsensectl", *(["-d", mac] if mac else []), "attenuation", str(r), str(t)],
                           capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"vibration attenuation failed: {e}", flush=True)
        return
    print(f"vibration attenuation {r}/{t} " + ("sent" if p.returncode == 0 else f"failed (exit {p.returncode})"), flush=True)


def jack_state(d):
    """Headphone plugged into the pad's jack, from one input report (status[1] bit 0): True/False, or None when the report
    carries no status (a Bluetooth microphone frame, another report). Bluetooth 0x31 state reports and USB 0x01 both have it;
    hid-playstation reads it only on USB."""
    if len(d) == 78 and d[0] == 0x31 and d[1] & 0x0F == 1:
        return bool(d[55] & 0x01)
    if len(d) == 64 and d[0] == 0x01:
        return bool(d[54] & 0x01)
    return None


def set_route(a, mac, headphone, bluetooth):
    """Follow the jack: the stream's own header/channels at once; over Bluetooth also the pad's output path (on USB the kernel
    switches it itself when the jack changes)."""
    a.headphone = headphone
    print("jack: " + ("headphone plugged in, output to the jack" if headphone else "no headphone, output to the speaker"), flush=True)
    if bluetooth:
        try:
            subprocess.run(["dualsensectl", *(["-d", mac] if mac else []), "speaker", "headphone" if headphone else "internal"],
                           capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"speaker route failed: {e}", flush=True)


JACK_SETTLE = 0.3          # s the jack bit must stay the same before the route follows (a plug bounces in/out/in while it goes in)


def jack_watch(a, mac, nodes, stop):
    """Read the pad's input reports (next to ds_power and the kernel: hidraw gives every reader a copy) and call set_route when
    the headphone state changes and has stayed so for JACK_SETTLE. `nodes()` -> (hidraw node or None, is it Bluetooth)."""
    last, cand, since = None, None, 0.0
    while not stop.is_set():
        node, bluetooth = nodes()
        try:
            fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK) if node else None
        except OSError:
            fd = None
        if fd is None:
            stop.wait(1.0)
            continue
        try:
            while not stop.is_set():
                reports, gone = DP.read_batch(fd, 0.5)       # one wakeup per batch, not per report: the jack is slow
                states = [s for s in map(jack_state, reports) if s is not None]
                if gone or (not reports and not os.path.exists(node)):
                    break
                if not states:
                    continue
                hp = states[-1]
                now = time.monotonic()
                if hp != cand:
                    cand, since = hp, now
                if cand != last and (last is None or now - since >= JACK_SETTLE):   # the first reading counts at once
                    last = cand
                    set_route(a, mac, cand, bluetooth)
        finally:
            os.close(fd)
        last = cand = None                                   # another link: re-apply what the jack says


def apply_speaker_gain(mac=None):
    """Send the speaker preamp gain saved in the config (0-7, default 2 = what the kernel uses on USB). The pad starts at 0
    over Bluetooth, which is why its speaker is so quiet there; it forgets the value when it powers off."""
    g = load_config().get("speaker_gain", DP.SPEAKER_GAIN_DEFAULT)
    if not (isinstance(g, int) and 0 <= g <= 7) or not mac:
        return
    print(f"speaker preamp gain {g} " + ("sent" if DP.send_speaker_gain(mac, g) else "failed"), flush=True)


def reassert_mute_led(mac=None):
    """Set the pad's mute LED to the state ds_power recorded for it. The pad's own USB/audio set-up right after a cable
    goes in can clear the LED that ds_power lit a moment earlier."""
    try:
        with open(DP.mute_state_file(mac)) as f:
            muted = f.read().strip() == "1"
    except OSError:
        return
    try:
        subprocess.run(["dualsensectl", *(["-d", mac] if mac else []), "microphone-led", "on" if muted else "off"],
                       capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def usb_pcm_full(card=None):
    """The pad's USB audio class volume defaults to 80% (-20 dB), which makes the speaker very quiet: set it to 100%."""
    try:
        for line in open("/proc/asound/cards"):
            if "USB-Audio - DualSense" in line and (card is None or line.split()[0] == str(card)):
                card = line.split()[0]
                subprocess.run(["amixer", "-c", card, "sset", "PCM", "100%"], capture_output=True, timeout=5)
                print(f"USB audio hardware volume set to 100% (card {card})", flush=True)
                return
    except (OSError, subprocess.TimeoutExpired):
        pass


def usb_block(cur, cur_d, a, sos, zi, sosd, zid):
    """One block of 4-channel USB audio: ch1/2 headphone L/R (speaker = ch2), ch3/4 haptic actuators."""
    out = np.zeros((len(cur), 4))
    aud = cur * a.amp
    if a.no_audio:
        aud = aud * 0
    if a.headphone:
        out[:, 0], out[:, 1] = aud[:, 0], aud[:, 1]
    else:
        out[:, 1] = aud.mean(axis=1)                         # the built-in speaker is wired to ch2
    if not a.no_haptics:
        if cur_d is not None and np.abs(cur_d).max() > 1e-4:
            h, zid = sosfilt(sosd, cur_d, axis=0, zi=zid)
            out[:, 2:4] = h * a.direct_gain * (a.direct_max / 127.0)
        else:
            h, zi = sosfilt(sos, cur, axis=0, zi=zi)
            out[:, 2:4] = np.clip(h * a.gain, -1, 1) * (a.max / 127.0)
    return (np.clip(out, -1, 1) * 32767).astype("<i2").tobytes(), zi, zid


def pcm_to_opus(lib, enc, y, amp):
    """y: (960, 2) float in [-1, 1] -> two Opus frames."""
    y = np.clip(y * amp, -1.0, 1.0).astype(np.float32)
    return [T.encode(lib, enc, y[i * 480:(i + 1) * 480].reshape(-1).tolist()) for i in range(2)]


def build_report(seq, counter, opus, hap, headphone, depth):
    T.DEPTH = depth
    r = bytearray(T.build_double(seq, counter, opus[0], opus[1], headphone))
    r[12:140] = hap                        # two 64-byte haptics frames (32 stereo int8 @ 3 kHz each)
    import zlib
    r[543:547] = (zlib.crc32(b"\xa2" + bytes(r[:543])) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(r)


def block_peak(x):
    """Largest absolute sample as a fraction of full scale; int16 blocks (as read from pw-cat) stay unconverted."""
    if x.dtype == np.int16:
        return max(int(x.max()), -int(x.min())) / 32768.0
    return float(np.abs(x).max())


def to_float(x):
    return x.astype(np.float64) / 32768.0 if x.dtype == np.int16 else x


def reader_pw(q, target, stop, nch=2):
    """Capture the sink. The stereo reader ends the run when pw-cat ends; the 4-channel (direct haptics) reader is
    restarted, so one dying pw-cat does not silence the haptics until the whole stream restarts."""
    while True:
        try:
            read_pw_once(q, target, stop, nch)
        except OSError as e:
            if nch == 2:
                raise
            print(f"  4-channel reader: {e}", flush=True)
        if nch == 2 or stop.wait(2.0):
            return


def end_proc(p):
    """Stop a child and reap it."""
    if p.stdin:
        try:
            p.stdin.close()
        except OSError:                                          # it died first, with data still buffered
            pass
    p.terminate()
    try:
        p.wait(2)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def read_pw_once(q, target, stop, nch):
    cmd = ["pw-cat", "--record", "--raw", "--format", "s16", "--rate", "48000", "--channels", str(nch),
           "--latency", "20ms", "-P", "stream.capture.sink=true"] + (["--target", target] if target else []) + ["-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    need, buf = BLOCK * 2 * nch, b""
    try:
        while not stop.is_set():
            c = os.read(p.stdout.fileno(), need - len(buf))
            if not c:
                break
            buf += c
            if len(buf) == need:
                q.append(np.frombuffer(buf, dtype="<i2").reshape(-1, nch))     # converted only when needed (see main)
                buf = b""
                if nch == 2:
                    WAKE.set()
    finally:
        end_proc(p)
        p.stdout.close()
        if nch == 2:                       # only the main stereo reader ends the run
            stop.set()


def reader_wav(q, path, stop, q4=None):
    with wave.open(path) as w:
        ch, rate = w.getnchannels(), w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64) / 32768.0
    x = x.reshape(-1, ch) if ch > 1 else np.repeat(x.reshape(-1, 1), 2, axis=1)
    if rate != 48000:
        g = gcd(48000, rate)
        x = resample_poly(x, 48000 // g, rate // g, axis=0)
    rear = x[:, 2:4] if x.shape[1] >= 4 else None            # channels 3/4 = haptics (testing)
    x = x[:, :2]
    for i in range(0, len(x) - BLOCK + 1, BLOCK):
        while len(q) > 3 and not stop.is_set():
            time.sleep(0.005)
        q.append(x[i:i + BLOCK])
        WAKE.set()
        if q4 is not None and rear is not None:
            q4.append(np.concatenate([np.zeros((BLOCK, 2)), rear[i:i + BLOCK]], axis=1))
    time.sleep(0.5)
    stop.set()


def open_pad(node):
    """The pad's hidraw node opened for writing, or None: it may be gone, or its ACL not set yet right after a connect."""
    try:
        return os.open(node, os.O_WRONLY) if node else None
    except OSError:
        return None


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--target", help="PipeWire sink to capture (default: default sink)")
    ap.add_argument("--sink", action="store_true", help="capture the pad's virtual sink \"DualSense <address>\" (created if missing); apps pick it as an output")
    ap.add_argument("--sink4", action="store_true", help="also capture the pad's 4-channel output \"DualSense <address> haptics 4ch\": ch1/2 -> speaker, ch3/4 -> haptics directly (like the wired controller's USB audio)")
    ap.add_argument("--direct-cutoff", type=float, default=1200.0, help="low-pass Hz for direct haptics channels")
    ap.add_argument("--direct-max", type=int, default=cfg.get("direct_max", 50), help="max amplitude 1..127 for direct haptics channels")
    ap.add_argument("--direct-gain", type=float, default=1.0)
    ap.add_argument("--no-usb", dest="usb", action="store_false", default=bool(cfg.get("prefer_usb", True)),
                    help="do not send over the USB cable when it is attached")
    ap.add_argument("--all", action="store_true", help="service mode: run one stream per connected pad, each with its own outputs")
    ap.add_argument("--pad", metavar="ADDRESS", help="stream for this pad only, with outputs named after it (set by --all)")
    ap.add_argument("--exit-when-gone", action="store_true", help="with --pad: exit after the pad has been gone for 10 s (--all restarts it)")
    ap.add_argument("--wav", help="use this WAV as the source (testing)")
    ap.add_argument("--headphone", action="store_true", default=bool(cfg.get("headphone", False)))
    ap.add_argument("--no-auto-route", dest="auto_route", action="store_false", default=bool(cfg.get("route_auto", True)),
                    help="keep --headphone/the config route instead of following the pad's headphone jack")
    ap.add_argument("--amp", type=float, default=cfg.get("amp", 0.9), help="audio gain into the encoder")
    ap.add_argument("--no-audio", action="store_true", help="haptics only (silent speaker)")
    ap.add_argument("--no-haptics", action="store_true", help="speaker only")
    ap.add_argument("--gain", type=float, default=cfg.get("haptics_gain", 3.0), help="haptics gain before clipping (strong haptics make the speaker sound underwater)")
    ap.add_argument("--max", type=int, default=cfg.get("haptics_max", 25), help="haptics max amplitude 1..127 (>~40 muffles the speaker)")
    ap.add_argument("--cutoff", type=float, default=float(cfg.get("haptics_cutoff", 130.0)),
                    help="low-pass Hz for the haptics derived from the audio (the actuators are strongest at the low end)")
    ap.add_argument("--depth", type=int, default=128)
    ap.add_argument("--preroll", type=int, default=6)
    ap.add_argument("--idle", type=float, default=1.0, help="seconds of silence before sending stops")
    ap.add_argument("--wait", action="store_true", help="wait for the controller instead of exiting (service mode)")
    ap.add_argument("--seconds", type=float, default=0, help="stop after N seconds (testing)")
    a = ap.parse_args()
    if a.all:
        return run_all([x for x in sys.argv[1:] if x != "--all"])
    load_dsp()
    mac = a.pad.lower() if a.pad else None
    sink_name, sink4_name = pad_sinks(mac) if mac else (SINK, SINK4)
    label = pad_label(mac) if mac else "DualSense (Bluetooth)"
    busy_file = f"{BUSY}-{DP.pad_tag(mac)}" if mac else BUSY

    def pad_hidraw():
        return DP.bt_pads().get(mac) if mac else T.find_bt_hidraw()

    if a.sink:
        a.target = sink_name
        ensure_sink(sink_name, label, "FL FR")
    if a.sink4:
        ensure_sink(sink4_name, label + " haptics 4ch", "FL FR RL RR")
    dev = pad_hidraw()
    if a.send and not dev and not a.wait and not (a.usb and usb_present(mac)):
        sys.exit("No Bluetooth DualSense hidraw node found.")
    fd = open_pad(dev) if a.send else None                       # reopened later if the link comes and goes
    usb_proc, usb_mode, mode_checked, usb_retry, last_link = None, False, 0.0, 0.0, None
    lib, enc = T.make_encoder()
    sos = butter(4, a.cutoff, btype="low", fs=48000, output="sos")
    zi = np.stack([sosfilt_zi(sos)] * 2, axis=-1) * 0.0
    peak = max(1, min(127, a.max))

    sosd = butter(4, a.direct_cutoff, btype="low", fs=48000, output="sos")
    zid = np.stack([sosfilt_zi(sosd)] * 2, axis=-1) * 0.0
    dpeak = max(1, min(127, a.direct_max))
    q, q4, stop = collections.deque(maxlen=8), collections.deque(maxlen=8), threading.Event()
    if a.wav:
        threading.Thread(target=reader_wav, args=(q, a.wav, stop, q4 if a.sink4 else None), daemon=True).start()
    else:
        threading.Thread(target=reader_pw, args=(q, a.target, stop), daemon=True).start()
        if a.sink4:
            threading.Thread(target=reader_pw, args=(q4, sink4_name, stop, 4), daemon=True).start()
    pend_d = None
    if a.send and a.auto_route:
        def nodes():
            bt = pad_hidraw()
            if bt:
                return bt, True
            d = DP.usb_pads().get(mac) if mac else None
            return (DP.usb_hidraw_of(d) if d else None), False
        threading.Thread(target=jack_watch, args=(a, mac, nodes, stop), daemon=True).start()
    set_on_stop_signal(stop, WAKE)

    silent_op, silent_hap = pcm_to_opus(lib, enc, np.zeros((OUT_FRAMES, 2)), 1.0), bytes(128)
    prev_tail, pending = np.zeros((PAD, 2)), None
    seq = counter = n_sent = 0
    active, quiet_blocks, t_next = False, 0, None
    quiet_limit = int(a.idle / INTERVAL)
    t_start = last_stat = time.monotonic()
    stat = [0, 0.0]

    def send(opus, hap):
        nonlocal seq, counter, n_sent
        nonlocal fd
        if fd is None and a.send and not usb_mode:
            fd = open_pad(pad_hidraw())
        if fd is not None:
            try:
                os.write(fd, build_report(seq, counter, opus, hap, a.headphone, a.depth))
            except OSError:
                os.close(fd)
                fd = None
        seq, counter, n_sent = (seq + 1) & 0x0F, (counter + 2) & 0xFF, n_sent + 1
        stat[0] += 1
        if n_sent % 47 == 0:
            open(busy_file, "a").close()
            os.utime(busy_file)

    gone_since = None
    try:
        while not stop.is_set() or q or pending is not None:
            if a.seconds and time.monotonic() - t_start > a.seconds:
                break
            if not q and not active:
                if stop.is_set():
                    break                                            # `pending` still holds a silent block: nothing to finish
                WAKE.wait(0.25)                                      # woken per block; the timeout only serves the stop checks
                WAKE.clear()
                continue
            if a.send and time.monotonic() - mode_checked > 1.0:
                mode_checked = time.monotonic()
                want = a.usb and usb_present(mac)
                if want != usb_mode:
                    usb_mode = want
                    print("output: " + ("USB cable" if usb_mode else "Bluetooth"), flush=True)
                    if usb_mode:
                        usb_pcm_full(pad_card(mac))
                        usb_audio_node(pad_card(mac))                # switches the card to Pro Audio now, not at the first sound
                        if fd is not None:
                            os.close(fd)                             # the Bluetooth node; send() reopens it after the cable
                            fd = None
                    if not usb_mode and usb_proc:
                        end_proc(usb_proc)
                        usb_proc = None
                link = "usb" if usb_present(mac) else pad_hidraw()      # pad (re)appeared: it forgets its volume at power-off
                if link and link != last_link:
                    apply_speaker_volume(mac)
                    apply_speaker_gain(mac)
                    apply_attenuation(mac)
                    reassert_mute_led(mac)
                last_link = link
                if a.exit_when_gone:
                    gone_since = (gone_since or mode_checked) if link is None else None
                    if gone_since and mode_checked - gone_since > 10:
                        print("pad gone: stopping", flush=True)
                        stop.set()
                        break                                        # don't wait for the queue: the supervisor restarts us
            blk = q.popleft() if q else None
            blk_d = None
            if blk is not None:
                h4 = None
                if a.sink4:
                    while len(q4) > 3:
                        q4.popleft()
                    h4 = q4.popleft() if q4 else None
                loud = max(block_peak(blk), block_peak(h4) if h4 is not None else 0.0) > 0.0005
                quiet_blocks = 0 if loud else quiet_blocks + 1
                if loud or active:                                   # silence while idle stays unconverted: that is most of the time
                    blk = to_float(blk)
                    if a.sink4:
                        h4 = to_float(h4) if h4 is not None else np.zeros((BLOCK, 4))
                        blk, blk_d = blk + h4[:, :2], h4[:, 2:4]
                else:
                    blk, blk_d = ZERO2, (ZERO2 if a.sink4 else None)
                if not active and loud:
                    active, t_next = True, None
                    for _ in range(a.preroll):                       # prime the controller's buffer
                        send(silent_op, silent_hap)
            if not active:
                pending, pend_d = blk, blk_d
                continue
            if pending is None:                                      # first block: wait one for lookahead
                pending, pend_d = blk, blk_d
                continue
            # --- process `pending` (one block behind so the resampler sees its neighbours) ---
            cur, cur_d = pending, pend_d
            if usb_mode:                                             # --- USB path: 4-channel audio into the pad's sound card
                if usb_proc is None and time.monotonic() > usb_retry:
                    node = usb_audio_node(pad_card(mac))
                    if node:
                        usb_proc = subprocess.Popen(
                            ["pw-cat", "--playback", "--raw", "--format", "s16", "--rate", "48000", "--channels", "4",
                             "--channel-map", "AUX0,AUX1,AUX2,AUX3", "--latency", "80ms", "--target", node, "-"],
                            stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
                        print("USB audio -> " + node, flush=True)
                    else:
                        usb_retry = time.monotonic() + 3
                        print("USB audio output not available yet", flush=True)
                pcm, zi, zid = usb_block(cur, cur_d, a, sos, zi, sosd, zid)
                if usb_proc is not None:
                    try:
                        usb_proc.stdin.write(pcm)
                        usb_proc.stdin.flush()
                    except (BrokenPipeError, OSError):
                        end_proc(usb_proc)
                        usb_proc = None
                pending, pend_d = blk, blk_d
                n_sent += 1
                stat[0] += 1
                if n_sent % 47 == 0:
                    open(busy_file, "a").close()
                    os.utime(busy_file)
                stat[1] = max(stat[1], float(np.abs(cur).max()))
                if quiet_blocks > quiet_limit:
                    active, pending, pend_d = False, None, None
                    print("silence: paused", flush=True)
                if time.monotonic() - last_stat > 1.0 and stat[0]:
                    print(f"usb blocks/s={stat[0]:3d}  peak={stat[1]:.2f}  queue={len(q)}", flush=True)
                    stat[0], stat[1], last_stat = 0, 0.0, time.monotonic()
                continue
            ahead = blk[:PAD] if blk is not None else np.zeros((PAD, 2))
            xp = np.concatenate([prev_tail, cur, ahead])
            y = resample_poly(xp, 15, 16, axis=0)[30:30 + OUT_FRAMES]
            opus = silent_op if a.no_audio else pcm_to_opus(lib, enc, y, a.amp)
            if cur_d is not None and np.abs(cur_d).max() > 1e-4:     # a game wrote real haptics to ch3/4
                h, zid = sosfilt(sosd, cur_d, axis=0, zi=zid)
                h = np.clip(h.reshape(-1, DECIM, 2).mean(axis=1) * a.direct_gain, -1.0, 1.0)
                pk = dpeak
            else:                                                    # derive haptics from the audio
                h, zi = sosfilt(sos, cur, axis=0, zi=zi)
                h = np.clip(h.reshape(-1, DECIM, 2).mean(axis=1) * a.gain, -1.0, 1.0)
                pk = peak
            hap = silent_hap if a.no_haptics else np.round(h * pk).astype(np.int8).tobytes()
            prev_tail = cur[-PAD:]
            pending, pend_d = blk, blk_d
            now = time.monotonic()
            if t_next is None or now > t_next + 0.1:
                t_next = now
            T.wait_until(t_next)
            send(opus, hap)
            stat[1] = max(stat[1], float(np.abs(cur).max()))
            t_next += INTERVAL
            if quiet_blocks > quiet_limit:                           # idle: stop sending, save power
                active, pending, pend_d = False, None, None
                prev_tail = np.zeros((PAD, 2))
                print("silence: paused", flush=True)
            if time.monotonic() - last_stat > 1.0 and stat[0]:
                print(f"reports/s={stat[0]:3d}  peak={stat[1]:.2f}  queue={len(q)}", flush=True)
                stat[0], stat[1], last_stat = 0, 0.0, time.monotonic()
    finally:
        if usb_proc is not None:
            end_proc(usb_proc)
        if fd is not None:
            for _ in range(4):
                send(silent_op, silent_hap)
                time.sleep(INTERVAL)
            if fd is not None:                                       # send() drops fd when the pad is already gone
                os.close(fd)
        print(f"stopped after {n_sent} reports ({'SEND' if a.send else 'dry run'})")


if __name__ == "__main__":
    main()
