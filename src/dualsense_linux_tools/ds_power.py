#!/usr/bin/env python3
"""Idle power saving for a Bluetooth DualSense (what a PS5 does: dim, then power off).

Watches the 0x31 input reports on the BT hidraw node. Stick drift is ignored (dead zone);
buttons, triggers and sticks moved past the threshold count as activity, and so does holding a stick or trigger.
  mute button            : toggles the mute LED and writes 1/0 to $XDG_RUNTIME_DIR/ds-muted. It does NOT
                           start the mic stream: with the mic on, hid-playstation reports phantom stick/button input.
                           On a cable it also switches the pad's sound card capture off/on (what really silences
                           the USB mic) and re-sends the pad's own mic-mute bit after the kernel has flipped it
  idle > --dim-after     : lightbar off, player LEDs off (restored on activity)
  idle > --off-after     : dualsensectl power-off (press PS to wake)
Dry-run by default; pass --run to act. --off-after 0 disables power-off.
"""
import argparse, ctypes, glob, os, select, signal, socket, subprocess, sys, threading, time, zlib

from .paths import runtime_dir

STICK = (2, 3, 4, 5)       # LX LY RX RY in the 0x31 report (byte 1 is a rolling counter)
BUTTONS = (9, 10, 11)      # dpad/face, shoulders/sticks, PS/touchpad/mute
TRIG = (6, 7)
MUTE_STATE = os.path.join(runtime_dir(), "ds-muted")   # per pad: ds-muted-<tag>, "1" when the mute LED is lit
BUSY = os.path.join(runtime_dir(), "ds-busy")


NUMERIC_SETTINGS = ("dim_after", "off_after", "direct_max", "amp", "haptics_gain", "haptics_max", "speaker_volume")


def load_config():
    """GUI-edited settings: ~/.config/dualsense-linux-tools/config.json (command-line flags still override)."""
    import json
    try:
        with open(os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                               "dualsense-linux-tools", "config.json")) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(cfg, dict):
        return {}
    for key in NUMERIC_SETTINGS:                              # a hand-edited value of the wrong type must not stop the service
        v = cfg.get(key)
        if key in cfg and (isinstance(v, bool) or not isinstance(v, (int, float))):
            del cfg[key]
    return cfg


def bt_pads():
    """{address (lower case): hidraw node} of every connected Bluetooth DualSense."""
    pads = {}
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            u = open(p + "/device/uevent").read()
        except OSError:
            continue
        if "0005:0000054C:00000CE6" in u:
            mac = next((l.split("=", 1)[1].strip().lower() for l in u.splitlines() if l.startswith("HID_UNIQ=")), "")
            if mac:
                pads[mac] = "/dev/" + os.path.basename(p)
    return pads


def find_bt_hidraw():
    return next(iter(bt_pads().values()), None)


def pad_tag(mac):
    """Short stable id of a pad for file and PipeWire node names: the last 3 address bytes, 'aa:bb:cc:11:22:33' -> '112233'."""
    return mac.replace(":", "").lower()[-6:]


def pad_label(mac):
    """Display name of a pad: the config `pad_names` entry (address matched case-insensitively), else 'DualSense AA:BB:CC'."""
    names = load_config().get("pad_names")
    if isinstance(names, dict):
        for k, v in names.items():
            if isinstance(k, str) and k.lower() == mac.lower() and isinstance(v, str) and v:
                return v
    return "DualSense " + mac.upper()[-8:]


def connected_pads():
    """Addresses (lower case) of every connected pad, Bluetooth or cable, sorted."""
    return sorted(set(bt_pads()) | set(usb_pads()))


# ------------------------------------------------------------------ USB cables (any number of pads)
USB_PAD_ID = "0003:0000054C:00000CE6"
USBDEVFS_CONTROL = 0xC0185500          # _IOWR('U', 0, struct usbdevfs_ctrltransfer): 24 bytes on 64-bit
USBDEVFS_CLAIMINTERFACE = 0x8004550F   # _IOR('U', 15, unsigned int)
USBDEVFS_RELEASEINTERFACE = 0x80045510
USBDEVFS_IOCTL = 0xC0105512            # _IOWR('U', 18, struct usbdevfs_ioctl)
USBDEVFS_DISCONNECT, USBDEVFS_CONNECT = 0x5516, 0x5517


class UsbCtrl(ctypes.Structure):                         # struct usbdevfs_ctrltransfer
    _fields_ = [("bRequestType", ctypes.c_uint8), ("bRequest", ctypes.c_uint8), ("wValue", ctypes.c_uint16),
                ("wIndex", ctypes.c_uint16), ("wLength", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
                ("data", ctypes.c_void_p)]


_usb_ids = {}                          # (bus, device number) -> pad address; the number changes on every plug-in
_usb_try = {}                          # (bus, device number) -> [attempts, earliest next attempt]
_usb_unknown = {}                      # (bus, device number) -> when a cable pad was first seen without a known address
_usb_lock = threading.Lock()           # guards all three: the main loop, every watcher and the GUI's workers call cable_pads()


def usb_devices():
    """sysfs dirs of every attached USB DualSense."""
    out = []
    for d in sorted(glob.glob("/sys/bus/usb/devices/*")):
        try:
            if open(d + "/idVendor").read().strip() == "054c" and open(d + "/idProduct").read().strip() == "0ce6":
                out.append(d)
        except OSError:
            pass
    return out


def usb_key(d):
    try:
        return int(open(d + "/busnum").read()), int(open(d + "/devnum").read())
    except (OSError, ValueError):
        return None


def usb_hidraw_of(d):
    """hidraw node of the USB device `d`, or None while the kernel has not bound its HID interface."""
    real = os.path.realpath(d) + "/"
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            if USB_PAD_ID in open(p + "/device/uevent").read() and (os.path.realpath(p + "/device") + "/").startswith(real):
                return "/dev/" + os.path.basename(p)
        except OSError:
            pass


def addr_from_report(data):
    """Pad address (lower case) from feature report 0x09 (id, pad address little endian, ...), with or without the id byte."""
    data = bytes(data)
    if len(data) >= 20 and data[0] == 0x09:
        data = data[1:]
    return ":".join(f"{x:02x}" for x in reversed(data[:6])) if len(data) >= 19 else None


def hidraw_addr(node):
    """Address of the pad behind a hidraw node: HID_UNIQ, else feature report 0x09."""
    try:
        u = open("/sys/class/hidraw/" + os.path.basename(node) + "/device/uevent").read()
    except OSError:
        return None
    mac = next((l.split("=", 1)[1].strip().lower() for l in u.splitlines() if l.startswith("HID_UNIQ=")), "")
    if mac:
        return mac
    try:
        import fcntl
        fd = os.open(node, os.O_RDWR)
        try:
            b = bytearray(20)
            b[0] = 0x09
            fcntl.ioctl(fd, (3 << 30) | (20 << 16) | (ord("H") << 8) | 0x07, b)
        finally:
            os.close(fd)
        return addr_from_report(b)
    except OSError:
        return None


def cable_pads():
    """({address: usb sysfs dir} of the pads on a cable, [usb dirs whose pad is not known]).
    The address comes from the kernel's HID device, or from what this process read off the cable (see prefer_usb)."""
    pads, unknown, live = {}, [], set()
    for d in usb_devices():
        key = usb_key(d)
        live.add(key)
        with _usb_lock:
            mac = _usb_ids.get(key)
        if mac is None:
            node = usb_hidraw_of(d)
            mac = hidraw_addr(node) if node else None
            if mac and key:
                with _usb_lock:
                    _usb_ids[key] = mac
        if mac:
            pads[mac] = d
        else:
            unknown.append(d)
            with _usb_lock:
                _usb_unknown.setdefault(key, time.monotonic())
    with _usb_lock:
        for known in (_usb_ids, _usb_try, _usb_unknown):
            for k in [k for k in known if k not in live]:
                del known[k]
    return pads, unknown


UNKNOWN_GRACE = 15.0       # s: long enough for two attempts of prefer_usb to read the address


def undecided(unknown):
    """Of the cable pads with an unknown address, those still being identified. While there is one, any Bluetooth pad may be
    it; one that stays unreadable must not suspend the other pads' Bluetooth sessions until it is unplugged."""
    now = time.monotonic()
    with _usb_lock:
        return [d for d in unknown if now - _usb_unknown.get(usb_key(d), now) < UNKNOWN_GRACE]


def usb_pads():
    """{address: usb sysfs dir} of the pads on a cable."""
    return cable_pads()[0]


def usb_alsa_card(d, proc="/proc/asound"):
    """Number of the ALSA card (the pad's USB sound card) of the USB device `d`, or None."""
    key = usb_key(d)
    if key is None:
        return None
    for p in glob.glob(proc + "/card*/usbbus"):
        try:
            if open(p).read().strip() == "%03d/%03d" % key:
                return int(p.rsplit("/", 2)[-2][4:])
        except (OSError, ValueError):
            pass


class HidDetached:
    """Context manager: detach the USB HID interface from the kernel, so the pad can be read over usbfs even when
    hid-playstation refused it; leaving re-attaches it, which makes the kernel probe it again."""

    def __init__(self, d):
        import fcntl
        self.fcntl, self.fd, self.ifno, self.claimed = fcntl, None, None, False
        iface = next(i for i in sorted(glob.glob(d + "/*:*")) if open(i + "/bInterfaceClass").read().strip() == "03")
        self.ifno = int(open(iface + "/bInterfaceNumber").read(), 16)
        self.node = "/dev/bus/usb/%03d/%03d" % usb_key(d)

    def _ioctl(self, code):
        import struct
        self.fcntl.ioctl(self.fd, USBDEVFS_IOCTL, bytearray(struct.pack("iiP", self.ifno, code, 0)))

    def __enter__(self):
        import struct
        self.fd = os.open(self.node, os.O_RDWR)
        try:
            self._ioctl(USBDEVFS_DISCONNECT)
        except OSError as e:
            if e.errno != 61:                                    # ENODATA: nothing was bound
                os.close(self.fd)
                raise
        try:
            self.fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, bytearray(struct.pack("I", self.ifno)))
        except OSError:                                          # __exit__ never runs: give the interface back and close here
            try:
                self._ioctl(USBDEVFS_CONNECT)
            except OSError:
                pass
            os.close(self.fd)
            raise
        self.claimed = True
        return self

    def __exit__(self, *exc):
        import struct
        try:
            if self.claimed:
                self.fcntl.ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, bytearray(struct.pack("I", self.ifno)))
            self._ioctl(USBDEVFS_CONNECT)
        except OSError as e:
            print("  USB re-attach failed:", e, flush=True)
        finally:
            os.close(self.fd)

    def pad_addr(self):
        """Pad address from feature report 0x09 (GET_REPORT over the control pipe; read only)."""
        buf = ctypes.create_string_buffer(20)
        req = UsbCtrl(0xA1, 0x01, (3 << 8) | 0x09, self.ifno, 20, 2000, ctypes.addressof(buf))
        try:
            n = self.fcntl.ioctl(self.fd, USBDEVFS_CONTROL, bytearray(memoryview(req).cast("B")))
        except OSError as e:
            print("  cannot read the pad address over USB:", e, flush=True)
            return None
        return addr_from_report(buf.raw[:n])


def prefer_usb(a):
    """Cables attached: for every cable pad the kernel has not taken over (it refuses a USB pad whose Bluetooth link is
    still up), find out which pad it is, drop that pad's Bluetooth link and have the kernel probe the cable again.
    Retries back off instead of looping. Returns True if it acted."""
    if not a.prefer_usb:
        return False
    acted = False
    for d in usb_devices():
        key = usb_key(d)
        if key is None or usb_hidraw_of(d):
            continue                                             # USB already works
        with _usb_lock:
            st = _usb_try.setdefault(key, [0, 0.0])
        if st[0] >= 6 or time.monotonic() < st[1]:
            continue
        st[0] += 1
        st[1] = time.monotonic() + min(60.0, 5.0 * 2 ** st[0])
        if not a.run:
            print(f"USB cable {os.path.basename(d)}: would read the pad address, drop its Bluetooth link and re-probe (dry run)", flush=True)
            continue
        if st[0] == 1:
            time.sleep(1.0)                                      # let a fresh plug settle
        pads = bt_pads()
        try:
            with HidDetached(d) as h:
                mac = h.pad_addr()
                if mac is None and len(pads) == 1 and len(usb_devices()) == 1:
                    mac = next(iter(pads))                       # one cable, one Bluetooth pad: no doubt who is who
                if mac:
                    with _usb_lock:
                        _usb_ids[key] = mac
                    print(f"USB cable {os.path.basename(d)}: pad {mac.upper()}", flush=True)
                if mac in pads:
                    print(f"USB cable: dropping Bluetooth ({mac.upper()}) so the pad runs over USB", flush=True)
                    subprocess.run(["bluetoothctl", "disconnect", mac.upper()], capture_output=True)
                    for _ in range(20):
                        if mac not in bt_pads():
                            break
                        time.sleep(0.25)
                acted = True
        except (OSError, StopIteration, TypeError) as e:
            print(f"USB cable {os.path.basename(d)}: cannot re-probe ({e})", flush=True)
            continue
        time.sleep(1.0)                                          # the kernel probes the interface after the re-attach
        if usb_hidraw_of(d):
            print(f"USB cable {os.path.basename(d)}: the pad now runs over USB", flush=True)
        elif st[0] >= 6:
            print(f"USB cable {os.path.basename(d)}: giving up after {st[0]} attempts (replug the cable)", flush=True)
    return acted


def usb_mic_node(card=None):
    """PipeWire id of the USB microphone source (of ALSA card `card`, else the first one), or None."""
    import json
    try:
        objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    for o in objs:
        name = o.get("info", {}).get("props", {}).get("node.name", "") if o.get("type") == "PipeWire:Interface:Node" else ""
        if name.startswith("alsa_input.usb-Sony") and "DualSense" in name:
            if card is None or o["info"]["props"].get("alsa.card") == card:
                return o["id"]
    return None


MUTE_BIT = 0x04
BT_MUTE_BYTE, USB_MUTE_BYTE = 11, 10   # ButtonMute is bit 2 of byte 9 of the state: after 2 header bytes in 0x31 (BT), after 1 in 0x01 (USB)


READ_BATCH = 0.04   # s: let reports queue before reading them (hidraw keeps 64 per reader: about 80 ms over Bluetooth)


def read_batch(fd, timeout):
    """Wait up to `timeout` for input, then READ_BATCH more, and return (every queued report, gone). One wakeup per batch
    instead of one per report: the pad sends about 770 a second over Bluetooth, and reading them one by one cost a watcher
    about 2.5 % of a core while the pad sat idle. `fd` must be non-blocking."""
    if not select.select([fd], [], [], timeout)[0]:
        return [], False
    time.sleep(READ_BATCH)
    out = []
    while True:
        try:
            d = os.read(fd, 1024)
        except BlockingIOError:
            return out, False
        except OSError:
            return out, True
        if not d:                                            # end of file (a pipe in tests; hidraw never returns this)
            return out, True
        out.append(d)


def mute_pressed(prev, d, byte):
    """The mute button went down between two input reports."""
    return prev is not None and bool(d[byte] & MUTE_BIT) and not (prev[byte] & MUTE_BIT)


def read_mute_state(mac=None):
    try:
        with open(mute_state_file(mac)) as f:
            return f.read().strip() == "1"
    except OSError:
        return None


def mute_state_file(mac=None):
    return f"{MUTE_STATE}-{pad_tag(mac)}" if mac else MUTE_STATE


def write_mute_state(mac, muted):
    with open(mute_state_file(mac), "w") as f:
        f.write("1" if muted else "0")


def mute_mic(a, usb=False, mac=None, card=None):
    """Mic off by default: stream disabled, mute LED lit, and over USB the PipeWire source muted."""
    print("microphone: disabled by default (the mute button turns it on; over Bluetooth apps can enable the mic stream)", flush=True)
    if usb:
        usb_capture(card, True, run=a.run)               # first: on a cable this is what actually silences the mic
    for args in (("microphone", "off"), ("microphone-led", "on")):
        for _ in range(4 if usb else 1):                 # right after the cable goes in the HID interface may still be re-probing
            if ctl(*args, run=a.run, mac=mac) == 0:
                break
            time.sleep(1.0)
    if a.run:
        write_mute_state(mac, True)
    if usb and a.run:
        node = usb_mic_node(card)
        if node is not None:
            ctl_cmd = ["wpctl", "set-mute", str(node), "1"]
            print("  $", *ctl_cmd, flush=True)
            subprocess.run(ctl_cmd, check=False)


SPEAKER_GAIN_DEFAULT = 2   # the speaker preamp gain hid-playstation sets on USB (+6 dB); nothing sets it over Bluetooth


def speaker_gain_report(gain, bluetooth):
    """An output report that sets only the speaker preamp gain (audio_control2 bits 0-2, enabled by valid_flag1 bit 7) and
    leaves everything else as it is. Bluetooth: 0x31, 78 bytes with CRC; USB: 0x02, 63 bytes."""
    g = max(0, min(7, int(gain)))
    if bluetooth:
        r, c = bytearray(78), 3
        r[0], r[2] = 0x31, 0x10                              # report id, fixed tag (as the kernel sends it)
    else:
        r, c = bytearray(63), 1
        r[0] = 0x02
    r[c + 1] = 0x80                                          # valid_flag1: audio_control2
    r[c + 37] = g                                            # audio_control2, after reduce_motor_power (36)
    if bluetooth:
        r[74:78] = zlib.crc32(b"\xa2" + bytes(r[:74])).to_bytes(4, "little")
    return bytes(r)


def send_speaker_gain(mac, gain):
    """Send the preamp gain to one pad (Bluetooth or cable). True when it was written."""
    mac = mac.lower()                                        # both lookups key on the lower-case address
    node, bluetooth = bt_pads().get(mac), True
    if not node:
        d = usb_pads().get(mac)
        node, bluetooth = (usb_hidraw_of(d) if d else None), False
    if not node:
        return False
    try:
        fd = os.open(node, os.O_WRONLY)
        try:
            os.write(fd, speaker_gain_report(gain, bluetooth))
        finally:
            os.close(fd)
    except OSError:
        return False
    return True


REASSERT_DELAY = 0.3     # s after a press: hid-playstation sends its own mic-mute bit and LED at once, ours must come later


def usb_capture(card, muted, run=True):
    """Switch the capture of the pad's USB sound card off (muted) or on. The card has one switch, 'Headset', and off silences
    the built-in mic too (measured: exact zeros). It sits below PipeWire and the kernel never touches it, so it is what makes
    "muted" true on a cable: `wpctl set-mute` alone did not silence the Pro Audio source, and the pad's own mute bit is
    flipped by the kernel on every press."""
    if card is None:
        return
    cmd = ["amixer", "-q", "-c", str(card), "sset", "Headset", "nocap" if muted else "cap"]
    print("  $", *cmd, flush=True)
    if run:
        try:
            subprocess.run(cmd, check=False, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            print(f"  amixer failed: {e}", flush=True)


def reassert_pad_mute(a, mac, muted):
    """hid-playstation keeps a mic-mute state of its own (it starts unmuted at every connect, flips on every press and is
    never reported) and writes the pad's mute bit and LED from it. Re-send ours after it, so bit, LED and state file agree."""
    ctl("microphone", "off" if muted else "on", run=a.run, mac=mac)
    ctl("microphone-led", "on" if muted else "off", run=a.run, mac=mac)


def set_usb_mute(a, mac, card, muted):
    """Mute or unmute a pad on a cable: the sound card switch at once, then the state file and PipeWire's flag (what apps
    show), then the pad's own bit and LED once the kernel has had its turn."""
    usb_capture(card, muted, run=a.run)
    if a.run:
        write_mute_state(mac, muted)
        src = usb_mic_node(card)
        if src is not None:
            subprocess.run(["wpctl", "set-mute", str(src), "1" if muted else "0"], check=False)
    threading.Timer(REASSERT_DELAY, reassert_pad_mute, args=(a, mac, muted)).start()


MIC_STREAM_GAP = 1.0     # s without a Bluetooth mic frame after which the stream counts as ended


class MicStream:
    """Notices the end of a Bluetooth microphone stream. While it runs, hid-playstation reads the mic frames as button
    presses and flips the pad's mute bit and LED about 50 times a second (measured), so afterwards they are left wherever
    the last flip put them."""

    def __init__(self):
        self.last = None

    def frame(self, d, now):
        """Feed every report; True once, when a stream that was running has ended."""
        if len(d) == 78 and d[0] == 0x31 and d[1] & 0x0F == 2:
            self.last = now
            return False
        if self.last is not None and now - self.last > MIC_STREAM_GAP:
            self.last = None
            return True
        return False


def bt_mute_pressed(a, mac, muted):
    """A real press of the mute button over Bluetooth: LED and state file now, the pad's own bit and LED again after the
    kernel has flipped them."""
    print(f"mute button: {'muted' if muted else 'unmuted'}", flush=True)
    ctl("microphone-led", "on" if muted else "off", run=a.run, mac=mac)       # LED lit = muted
    write_mute_state(mac, muted)
    threading.Timer(REASSERT_DELAY, reassert_pad_mute, args=(a, mac, muted)).start()


def cable_mute_watch(a, mac, usbdir):
    """Mute button of a pad on a cable (the Bluetooth session is not running then): toggles the sound card's capture switch, the
    state file, PipeWire's mute flag, the pad's mute bit and its LED, so the LED says what the mic is doing. Ends when the pad
    leaves the cable."""
    node, card = usb_hidraw_of(usbdir), usb_alsa_card(usbdir)
    if not node:
        return
    muted = read_mute_state(mac)
    muted = a.mic_muted if muted is None else muted
    try:
        fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return
    prev = None
    try:
        while True:
            reports, gone = read_batch(fd, 1.0)
            for d in reports:
                if d[0] == 0x01 and len(d) == 64:
                    if mute_pressed(prev, d, USB_MUTE_BYTE):
                        muted = not muted
                        print(f"mute button (cable, {mac}): {'muted' if muted else 'unmuted'}", flush=True)
                        card = card if card is not None else usb_alsa_card(usbdir)
                        set_usb_mute(a, mac, card, muted)
                    prev = d
            if gone or (not reports and not os.path.exists(node)):
                break
    finally:
        os.close(fd)


AUTO_PAIR_TIMEOUT = 90
_pair_lock = threading.Lock()                               # one pairing at a time: each may restart bluetoothd


def kill_group(p, grace=10.0):
    """Kill a child's whole process group and reap it without waiting for output that may never end: pkexec dies, but the
    root helper it started ignores a user's signal and keeps the pipe open until it finishes on its own (up to ~60 s)."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        p.communicate(timeout=grace)
    except subprocess.TimeoutExpired:
        if p.stdout:
            p.stdout.close()                                  # let go of the pipe; the helper ends by itself
        try:
            p.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
CTL_TIMEOUT = 30.0                                          # seconds one dualsensectl call may take


def auto_pair(a, mac, node):
    """Cable attached and the pad is not paired to this PC yet: pair it over USB, like a PS5 does. Once per plug-in."""
    cmd = [sys.executable, "-m", "dualsense_linux_tools.pair", "--device", node]
    print(f"auto-pair: checking which host pad {mac.upper()} is paired to" + ("" if a.run else " (dry run)"), flush=True)
    # own process group: on a timeout the whole group (pair.py and the pkexec under it) is killed, not only the child
    p = subprocess.Popen(cmd + (["--install", "--no-prompt"] if a.run else []), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         start_new_session=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(q for q in sys.path if q)})
    try:
        out, _ = p.communicate(timeout=AUTO_PAIR_TIMEOUT)
    except subprocess.TimeoutExpired:
        kill_group(p)
        print(f"auto-pair: no answer after {AUTO_PAIR_TIMEOUT} s (a password prompt nobody can answer?); giving up until the cable is "
              "replugged. The pad may already hold the new key: check the host order and run pair --install by hand.", flush=True)
        return
    r = subprocess.CompletedProcess(cmd, p.returncode, out)
    for line in r.stdout.splitlines():
        if line.split()[:1] and line.split()[0] in ("controller", "current", "this", "Already", "written.", "Installed.", "pkexec", "Dry", "note:"):
            print("auto-pair: " + line, flush=True)
    if r.returncode:
        print(f"auto-pair: failed (exit {r.returncode}); will retry after the cable is replugged", flush=True)


HELD = 40                  # stick distance from the centre (0x80) or trigger pull that counts as held; far above stick drift


def active(base, cur, dead):
    """Is somebody using the pad? `base` is the report of the last activity, not the previous one: at about 770 reports a
    second a normal stick movement changes less than `dead` from one report to the next."""
    if any(abs(cur[i] - 0x80) > HELD for i in STICK) or any(cur[i] > HELD for i in TRIG):
        return True
    if base is None:
        return False
    if any(abs(cur[i] - base[i]) > dead for i in STICK + TRIG):
        return True
    return any(cur[i] != base[i] for i in BUTTONS)


def ctl(*args, run=True, mac=None):
    dev = ["-d", mac] if mac else []                 # with several pads dualsensectl would otherwise pick the first
    print("  $ dualsensectl", *dev, *args, flush=True)
    if run:
        try:
            p = subprocess.Popen(["dualsensectl", *dev, *args], start_new_session=True)
        except OSError as e:                         # not installed / not in this service's PATH: never kill the watcher
            print(f"  dualsensectl failed: {e}", flush=True)
            return 127
        try:
            return p.wait(CTL_TIMEOUT)
        except subprocess.TimeoutExpired:            # e.g. a container wrapper stuck starting: do not freeze the watcher
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            print(f"  dualsensectl did not answer within {CTL_TIMEOUT:.0f}s: killed", flush=True)
            return 124
    return 0


def cable_connect(a, mac, d, node, ready):
    """Everything a pad on a cable gets once per plug-in. Runs in a thread per pad: a stuck dualsensectl or an unanswered
    password prompt may take minutes, and the main loop has other pads to serve."""
    apply_saved_colour(a, mac)
    apply_led_brightness(a, mac)
    apply_attenuation(a, mac)
    apply_player_leds(a, mac)
    if a.mic_muted:
        mute_mic(a, usb=True, mac=mac, card=usb_alsa_card(d))
    else:                                                    # a switch left off (e.g. restored by alsactl) must not mute it
        usb_capture(usb_alsa_card(d), False, run=a.run)
    ready.add(mac)                                           # the mute state is settled: cable_mute_watch may start from it
    if a.auto_pair:
        with _pair_lock:
            auto_pair(a, mac, node)


def main():
    cfg = load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dim-after", type=float, default=cfg.get("dim_after", 60), help="seconds idle before lightbar/LEDs go off")
    ap.add_argument("--off-after", type=float, default=cfg.get("off_after", 600), help="seconds idle before power-off (0 = never)")
    ap.add_argument("--dead", type=int, default=6, help="stick/trigger change that counts as activity")
    ap.add_argument("--no-prefer-usb", dest="prefer_usb", action="store_false", default=bool(cfg.get("prefer_usb", True)),
                    help="do not switch to USB when the cable is attached")
    ap.add_argument("--auto-pair", dest="auto_pair", action="store_true", default=bool(cfg.get("auto_pair_usb", False)),
                    help="pair the pad to this PC over USB when it is not paired yet (needs pkexec)")
    ap.add_argument("--mic-on", dest="mic_muted", action="store_false", default=bool(cfg.get("mic_muted_default", True)),
                    help="do not disable the microphone when the controller connects")
    ap.add_argument("--run", action="store_true", help="actually send commands (default: print only)")
    ap.add_argument("--max-seconds", type=float, default=0, help="exit after this long (testing)")
    a = ap.parse_args()
    a.max_seconds_deadline = time.monotonic() + a.max_seconds
    sessions = {}
    uev = Uevents()
    cable_watchers = {}
    cable_done, cable_ready, cable_workers = set(), set(), {}                  # cable pads handled during this plug-in
    while True:
        if a.max_seconds and time.monotonic() > a.max_seconds_deadline:
            return
        cable, unknown = cable_pads()
        cable_done &= set(cable)
        cable_ready &= set(cable)
        for mac, d in cable.items():                         # per cable pad, once its USB input interface is up
            node = usb_hidraw_of(d)
            if node and mac not in cable_done and not cable_workers.get(mac, threading.Thread()).is_alive():
                cable_done.add(mac)
                cable_ready.discard(mac)                     # a worker of the previous plug-in may have added it late
                cable_workers[mac] = threading.Thread(target=cable_connect, args=(a, mac, d, node, cable_ready), daemon=True)
                cable_workers[mac].start()
            if node and mac in cable_ready and not cable_watchers.get(mac, threading.Thread()).is_alive():
                cable_watchers[mac] = threading.Thread(target=cable_mute_watch, args=(a, mac, d), daemon=True)
                cable_watchers[mac].start()
        if cable or unknown:
            prefer_usb(a)
            cable, unknown = cable_pads()
        for mac, dev in bt_pads().items():                   # one watcher per connected Bluetooth pad
            if a.prefer_usb and (mac in cable or undecided(unknown)):
                continue                                     # that pad uses USB (idle saving does not apply); with a cable pad of unknown address do not guess
            t = sessions.get(mac)
            if t is None or not t.is_alive():
                t = sessions[mac] = threading.Thread(target=run_session, args=(a, dev, mac), daemon=True)
                t.start()
        uev.wait(2)


def run_session(a, dev, mac):
    try:
        session(a, dev, mac)
    except OSError as e:                                     # e.g. the node's ACL is not set yet right after the pad connects
        print(f"cannot open {dev} yet ({e.strerror}), retrying", flush=True)
    time.sleep(3)                                            # do not restart the watcher in a tight loop


def busy(max_age=5.0, mac=None):
    """Streaming/recording tools touch ds-busy (all pads) or ds-busy-<tag> (one pad) while they are using the controller."""
    for path in (BUSY, f"{BUSY}-{pad_tag(mac)}") if mac else (BUSY,):
        try:
            if time.time() - os.stat(path).st_mtime < max_age:
                return True
        except OSError:
            pass
    return False


def saved_colour(mac=None):
    """[r, g, b, brightness] chosen in the GUI for this pad (else the old single colour), or None for the pad's own default."""
    cfg = load_config()
    boxes = cfg.get("lightbars")
    lb = (boxes.get((mac or "").lower()) if isinstance(boxes, dict) else None) or cfg.get("lightbar")
    if isinstance(lb, (list, tuple)) and len(lb) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in lb):
        return list(lb)
    return None                                               # a hand-edited config must not crash the service


def lightbar_args(mac=None):
    """dualsensectl arguments for what the GUI saved for this pad: off, or a colour; None when nothing is saved."""
    off = load_config().get("lightbars_off")
    if mac and isinstance(off, list) and mac.lower() in off:
        return ("lightbar", "off")
    lb = saved_colour(mac)
    return ("lightbar", *[str(int(v)) for v in lb]) if lb else None


PLAYER_PATTERNS = {0x00: 0, 0x04: 1, 0x0A: 2, 0x15: 3, 0x1B: 4, 0x1F: 5}    # lit LEDs (bit 0 = LED 1) -> dualsensectl number


def saved_player_leds(mac=None):
    """Player LED pattern (0-7) chosen in the GUI for this pad, or None."""
    boxes = load_config().get("player_leds")
    v = boxes.get((mac or "").lower()) if isinstance(boxes, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 7 else None


def kernel_player_leds(mac, sysfs="/sys/class/hidraw"):
    """Player LED pattern hid-playstation gave this pad at connect, or None. Its LED nodes keep that value: what is written
    through hidraw (dualsensectl) does not change them."""
    for p in sorted(glob.glob(sysfs + "/hidraw*/device")):
        try:
            if f"HID_UNIQ={mac}".lower() not in open(p + "/uevent").read().lower().splitlines():
                continue
            mask = 0
            for n in range(1, 6):
                with open(glob.glob(f"{p}/leds/*:player-{n}/brightness")[0]) as f:
                    mask |= (int(f.read()) > 0) << (n - 1)
        except (OSError, ValueError, IndexError):
            continue
        return PLAYER_PATTERNS.get(mask)
    return None


def player_leds(mac=None):
    """The pattern this pad should show: the GUI's choice, else the kernel's, else player 1."""
    for v in (saved_player_leds(mac), kernel_player_leds(mac) if mac else None):
        if v is not None:
            return v
    return 1


def apply_player_leds(a, mac=None):
    """At connect: only a choice made in the GUI, the kernel has already set its own pattern."""
    v = saved_player_leds(mac)
    if v is not None:
        ctl("player-leds", str(v), "instant", run=a.run, mac=mac)


def apply_saved_colour(a, mac=None):
    """Give a pad that just connected (Bluetooth or cable) its saved colour instead of the blue it starts with.
    Sent at once (retried while the pad is not ready to take output yet) and once more shortly after, in case the
    driver or the pad sets its own colour a moment later."""
    args = lightbar_args(mac)
    if not args:
        return
    for _ in range(5):
        if ctl(*args, run=a.run, mac=mac) == 0:
            break
        time.sleep(0.3)
    threading.Timer(0.8, ctl, args=args, kwargs={"run": a.run, "mac": mac}).start()


def apply_led_brightness(a, mac=None):
    """Player and mute LED brightness saved in the config, `led_brightness`: 0 = bright (the pad's default), 1 = medium,
    2 = dim. The pad forgets it when it powers off; the kernel never sets it. The lightbar has its own brightness."""
    v = load_config().get("led_brightness", 0)
    if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 2:
        ctl("led-brightness", str(v), run=a.run, mac=mac)


def apply_attenuation(a, mac=None):
    """Vibration strength saved in the config (`rumble_attenuation`, `trigger_attenuation`, 0-7), sent at connect like the
    LED brightness, so it holds without ds-stream too (ds-stream also sends it when the link changes)."""
    c = load_config()
    r, t = c.get("rumble_attenuation", 0), c.get("trigger_attenuation", 0)
    if all(isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 7 for v in (r, t)) and (r or t):
        ctl("attenuation", str(r), str(t), run=a.run, mac=mac)


class Uevents:
    """Wakes the main loop when a DualSense appears or goes (kernel uevent for hidraw or USB), so a new pad is seen within
    milliseconds instead of at the next 2 s poll. Without the netlink socket it degrades to plain waiting."""
    def __init__(self):
        self.event = threading.Event()
        try:
            self.sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC, 15)   # NETLINK_KOBJECT_UEVENT
            self.sock.bind((0, 1))                                                                    # group 1: kernel events
        except OSError:
            self.sock = None
            return
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                msg = self.sock.recv(8192)
            except OSError:
                return
            if b"054C:0CE6" in msg or b"PRODUCT=54c/ce6/" in msg:
                self.event.set()

    def wait(self, timeout):
        self.event.wait(timeout)
        self.event.clear()


def restore(a, mac=None):
    """Undo the idle dimming; returns the new value of `dimmed`."""
    print("activity: restoring lightbar and LEDs", flush=True)
    ctl(*(lightbar_args(mac) or ("lightbar", "on")), run=a.run, mac=mac)     # as chosen in the GUI, else the pad's default
    ctl("player-leds", str(player_leds(mac)), "instant", run=a.run, mac=mac)
    return False


def open_when_ready(dev, wait=3.0, step=0.2):
    """Open a pad's node for reading. udev sets its ACL a moment after the pad connects; until then it is EACCES, and
    trying again soon is what brings the saved colour without a visible delay."""
    end = time.monotonic() + wait
    while True:
        try:
            return os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
        except PermissionError:
            if time.monotonic() >= end:
                raise
        time.sleep(step)


def session(a, dev, mac=None):
    fd = open_when_ready(dev)
    try:
        watch(a, dev, fd, mac)
    finally:
        os.close(fd)                                         # also when watch() raises: a leak here ends in EMFILE


def watch(a, dev, fd, mac=None):
    prev, base, last, dimmed, muted, mic = None, None, time.monotonic(), False, False, MicStream()
    apply_saved_colour(a, mac)                           # first: it is the part you see
    apply_led_brightness(a, mac)
    apply_attenuation(a, mac)
    apply_player_leds(a, mac)
    if a.mic_muted:
        mute_mic(a, mac=mac)
        muted = True
    elif a.run:
        write_mute_state(mac, False)
    last_usb = 0.0
    t0 = last
    print(f"watching {dev} ({mac or 'unknown address'}): dim after {a.dim_after:.0f}s, power off after {a.off_after:.0f}s"
          f"{'' if a.run else ' (dry run)'}", flush=True)
    while True:
        now = time.monotonic()
        if a.max_seconds and now - t0 > a.max_seconds:
            break
        if a.prefer_usb and now - last_usb > 2:
            last_usb = now
            cable, unknown = cable_pads()
            if mac in cable or undecided(unknown):
                break                                        # main loop switches this pad to USB
        if busy(mac=mac):
            last = now
            if dimmed:                                   # GUI / streaming / recording is using the pad
                dimmed = restore(a, mac)
        reports, gone = read_batch(fd, 0.5)
        for d in reports:
            if mic.frame(d, now):
                print("microphone stream ended: re-sending the mute state", flush=True)
                reassert_pad_mute(a, mac, muted)
            if d[0] == 0x31 and len(d) == 78 and d[1] & 0x0F == 1:          # a state report, not a mic frame
                if mute_pressed(prev, d, BT_MUTE_BYTE):
                    muted = not muted
                    bt_mute_pressed(a, mac, muted)
                used = active(base, d, a.dead)
                if used or base is None:
                    base = d
                if used:
                    last = now
                    if dimmed:
                        dimmed = restore(a, mac)
                prev = d
        if gone:
            break
        idle = now - last
        if not dimmed and idle > a.dim_after:
            print(f"idle {idle:.0f}s: dimming", flush=True)
            ctl("lightbar", "off", run=a.run, mac=mac)
            ctl("player-leds", "0", "instant", run=a.run, mac=mac)
            dimmed = True
        if a.off_after and idle > a.off_after:
            print(f"idle {idle:.0f}s: power off", flush=True)
            ctl("power-off", run=a.run, mac=mac)
            break
    if mac not in cable_pads()[0]:                           # on a cable the USB path owns the state
        try:
            os.remove(mute_state_file(mac))                  # the pad is gone: its mute state is no longer known
        except OSError:
            pass


if __name__ == "__main__":
    main()
