#!/usr/bin/env python3
"""Idle power saving for a Bluetooth DualSense (what a PS5 does: dim, then power off).

Watches the 0x31 input reports on the BT hidraw node. Stick drift is ignored (dead zone);
buttons, triggers and sticks moved past the threshold count as activity.
  mute button            : toggles the mute LED and writes 1/0 to $XDG_RUNTIME_DIR/ds-muted. It does NOT
                           start the mic stream: with the mic on, hid-playstation reports phantom stick/button input
  idle > --dim-after     : lightbar off, player LEDs off, mic off (restored on activity)
  idle > --off-after     : dualsensectl power-off (press PS to wake)
Dry-run by default; pass --run to act. --off-after 0 disables power-off.
"""
import argparse, glob, os, select, subprocess, sys, time

STICK = (2, 3, 4, 5)       # LX LY RX RY in the 0x31 report (byte 1 is a rolling counter)
BUTTONS = (9, 10, 11)      # dpad/face, shoulders/sticks, PS/touchpad/mute
TRIG = (6, 7)
MUTE_STATE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "ds-muted")   # "1" when the mute LED is lit
BUSY = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "ds-busy")


def load_config():
    """GUI-edited settings: ~/.config/dualsense-linux-tools/config.json (command-line flags still override)."""
    import json
    try:
        with open(os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                               "dualsense-linux-tools", "config.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def find_bt_hidraw():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            if "0005:0000054C:00000CE6" in open(p + "/device/uevent").read():
                return "/dev/" + os.path.basename(p)
        except OSError:
            pass


def usb_device():
    """sysfs dir of the USB DualSense if the cable is attached."""
    for d in glob.glob("/sys/bus/usb/devices/*"):
        try:
            if open(d + "/idVendor").read().strip() == "054c" and open(d + "/idProduct").read().strip() == "0ce6":
                return d
        except OSError:
            pass


def usb_hidraw():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            if "0003:0000054C:00000CE6" in open(p + "/device/uevent").read():
                return "/dev/" + os.path.basename(p)
        except OSError:
            pass


def bt_mac():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            u = open(p + "/device/uevent").read()
            if "0005:0000054C:00000CE6" in u:
                return next(l.split("=", 1)[1].strip().upper() for l in u.splitlines() if l.startswith("HID_UNIQ="))
        except (OSError, StopIteration):
            pass


def rebind_usb_hid(usb):
    """Detach/attach the USB HID interface so hid-playstation probes it again (needs the uaccess udev rule)."""
    import fcntl, struct
    try:
        iface = next(i for i in sorted(glob.glob(usb + "/*:*"))
                     if open(i + "/bInterfaceClass").read().strip() == "03")
        ifno = int(open(iface + "/bInterfaceNumber").read(), 16)
        fd = os.open("/dev/bus/usb/%03d/%03d" % (int(open(usb + "/busnum").read()), int(open(usb + "/devnum").read())), os.O_WRONLY)
    except (OSError, StopIteration, ValueError) as e:
        print("  cannot rebind USB interface:", e, flush=True)
        return False
    try:
        for code in (0x5516, 0x5517):                     # USBDEVFS_DISCONNECT, USBDEVFS_CONNECT
            fcntl.ioctl(fd, 0xC0105512, bytearray(struct.pack("iiP", ifno, code, 0)))
            time.sleep(1.0)
        return True
    except OSError as e:
        print("  USB rebind failed:", e, flush=True)
        return False
    finally:
        os.close(fd)


_usb_checked = [0.0]


def prefer_usb(a):
    """Cable attached: drop Bluetooth and let the kernel take the pad over USB. Returns True if it acted."""
    if not a.prefer_usb or time.monotonic() - _usb_checked[0] < 3:
        return False
    _usb_checked[0] = time.monotonic()
    usb = usb_device()
    if not usb or usb_hidraw() and not find_bt_hidraw():
        return False                                         # no cable, or USB already works alone
    time.sleep(1.0)                                          # let a fresh plug settle
    mac, acted = bt_mac(), False
    if find_bt_hidraw() and mac:
        print(f"USB cable detected: dropping Bluetooth ({mac}) so the pad runs over USB", flush=True)
        if a.run:
            subprocess.run(["bluetoothctl", "disconnect", mac], capture_output=True)
            for _ in range(20):
                if not find_bt_hidraw():
                    break
                time.sleep(0.25)
        acted = True
    if not usb_hidraw():
        print("USB cable detected: re-probing the USB input interface", flush=True)
        if a.run:
            acted = rebind_usb_hid(usb) or acted
    return acted


_pair_tried = [False]
_usb_mic_done = [False]


def usb_mic_node():
    """PipeWire id of the pad's USB microphone source, or None."""
    import json
    try:
        objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    for o in objs:
        name = o.get("info", {}).get("props", {}).get("node.name", "") if o.get("type") == "PipeWire:Interface:Node" else ""
        if name.startswith("alsa_input.usb-Sony") and "DualSense" in name:
            return o["id"]
    return None


def mute_mic(a, usb=False):
    """Mic off by default: stream disabled, mute LED lit, and over USB the PipeWire source muted."""
    print("microphone: disabled by default (press the pad's mute button only changes the LED; apps can enable the mic)", flush=True)
    for args in (("microphone", "off"), ("microphone-led", "on")):
        for _ in range(4 if usb else 1):                 # right after the cable goes in the HID interface may still be re-probing
            if ctl(*args, run=a.run) == 0:
                break
            time.sleep(1.0)
    if a.run:
        open(MUTE_STATE, "w").write("1")
    if usb and a.run:
        node = usb_mic_node()
        if node is not None:
            ctl_cmd = ["wpctl", "set-mute", str(node), "1"]
            print("  $", *ctl_cmd, flush=True)
            subprocess.run(ctl_cmd, check=False)


def auto_pair(a):
    """Cable attached and the pad is not paired to this PC yet: pair it over USB, like a PS5 does. Once per plug-in."""
    if not a.auto_pair or _pair_tried[0] or not usb_hidraw():
        return
    _pair_tried[0] = True
    cmd = [sys.executable, "-m", "dualsense_linux_tools.pair"]
    print("auto-pair: checking which host the pad is paired to" + ("" if a.run else " (dry run)"), flush=True)
    r = subprocess.run(cmd + (["--install"] if a.run else []), capture_output=True, text=True, timeout=180,
                       env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    for line in r.stdout.splitlines():
        if line.split()[:1] and line.split()[0] in ("controller", "current", "this", "Already", "written.", "Installed.", "pkexec", "Dry"):
            print("auto-pair: " + line, flush=True)
    if r.returncode:
        print(f"auto-pair: failed (exit {r.returncode}); will retry after the cable is replugged", flush=True)


def active(prev, cur, dead):
    if prev is None:
        return False
    if any(abs(cur[i] - prev[i]) > dead for i in STICK + TRIG):
        return True
    return any(cur[i] != prev[i] for i in BUTTONS)


def ctl(*args, run=True):
    print("  $ dualsensectl", *args, flush=True)
    if run:
        return subprocess.run(["dualsensectl", *args], check=False).returncode
    return 0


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
    while True:
        if a.max_seconds and time.monotonic() > a.max_seconds_deadline:
            return
        if not usb_device():
            _pair_tried[0] = False
            _usb_mic_done[0] = False
        elif a.mic_muted and not _usb_mic_done[0] and usb_hidraw():
            _usb_mic_done[0] = True
            mute_mic(a, usb=True)
        elif a.auto_pair:
            auto_pair(a)
        if a.prefer_usb and usb_device():                    # cable attached: use USB, idle saving does not apply
            prefer_usb(a)
            time.sleep(2)
            continue
        dev = find_bt_hidraw()
        if not dev:                                          # wait for the controller to (re)connect
            time.sleep(2)
            continue
        session(a, dev)
        time.sleep(3)


def busy(max_age=5.0):
    """Streaming/recording tools touch this file while they are using the controller."""
    try:
        return time.time() - os.stat(BUSY).st_mtime < max_age
    except OSError:
        return False


def restore(a):
    """Undo the idle dimming; returns the new value of `dimmed`."""
    print("activity: restoring lightbar and LEDs", flush=True)
    lb = load_config().get("lightbar")                 # colour chosen in the GUI, else the pad's default
    if lb and len(lb) == 4:
        ctl("lightbar", *[str(int(v)) for v in lb], run=a.run)
    else:
        ctl("lightbar", "on", run=a.run)
    ctl("player-leds", "1", "instant", run=a.run)
    return False


def session(a, dev):
    fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    prev, last, dimmed, muted = None, time.monotonic(), False, False
    if a.mic_muted:
        mute_mic(a)
        muted = True
    last_usb = 0.0
    t0 = last
    print(f"watching {dev}: dim after {a.dim_after:.0f}s, power off after {a.off_after:.0f}s"
          f"{'' if a.run else ' (dry run)'}", flush=True)
    while True:
        now = time.monotonic()
        if a.max_seconds and now - t0 > a.max_seconds:
            break
        if a.prefer_usb and now - last_usb > 2:
            last_usb = now
            if usb_device():
                break                                        # main loop switches to USB
        if busy():
            last = now
            if dimmed:                                   # GUI / streaming / recording is using the pad
                dimmed = restore(a)
        if select.select([fd], [], [], 0.5)[0]:
            try:
                d = os.read(fd, 1024)
            except OSError:
                break
            if d[0] == 0x31 and len(d) == 78 and d[3] != 0xD4:
                if prev is not None and (d[11] & 4) and not (prev[11] & 4):     # mute button pressed
                    muted = not muted
                    print(f"mute button: {'muted' if muted else 'unmuted'}", flush=True)
                    ctl("microphone-led", "on" if muted else "off", run=a.run)       # LED lit = muted
                    open(MUTE_STATE, "w").write("1" if muted else "0")
                if active(prev, d, a.dead):
                    last = now
                    if dimmed:
                        dimmed = restore(a)
                prev = d
        idle = now - last
        if not dimmed and idle > a.dim_after:
            print(f"idle {idle:.0f}s: dimming", flush=True)
            ctl("lightbar", "off", run=a.run)
            ctl("player-leds", "0", "instant", run=a.run)
            ctl("microphone", "off", run=a.run)
            dimmed = True
        if a.off_after and idle > a.off_after:
            print(f"idle {idle:.0f}s: power off", flush=True)
            ctl("power-off", run=a.run)
            break
    os.close(fd)


if __name__ == "__main__":
    main()
