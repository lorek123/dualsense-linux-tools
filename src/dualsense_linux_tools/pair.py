#!/usr/bin/env python3
"""Pair a USB-connected DualSense to this PC's Bluetooth adapter, PS5 style.

Default is a dry run: reads report 0x09, saves a backup of the current host,
and shows what would be written. With --apply it writes feature report 0x0A
(adapter address + random link key) to the controller and stages a BlueZ
`info` file (0600) in ./staged/. Installing it into /var/lib/bluetooth needs
root; see the printed command.

Layout (see README notes): report 0x0A = [0x0A][adapter addr, little-endian 6]
[link key 16] (27 bytes over USB incl. 4 trailing zero bytes, no CRC). Report 0x09 = [0x09][pad addr 6 LE]
[class 3][current host addr 6 LE].
"""
import argparse, fcntl, glob, json, os, subprocess, sys, time

VID, PID = "054C", "0CE6"


def ioc(n, nr):  # HIDIOCSFEATURE = 0x06, HIDIOCGFEATURE = 0x07
    return (3 << 30) | (n << 16) | (ord("H") << 8) | nr


def find_usb_hidraw(want=None):
    found = []
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            u = open(p + "/device/uevent").read()
        except OSError:
            continue
        if f"HID_ID=0003:0000{VID}:0000{PID}" in u:
            found.append("/dev/" + os.path.basename(p))
    if not found:
        sys.exit("No USB DualSense (054c:0ce6) found. Plug it in with a cable.")
    if want:
        if want not in found:
            sys.exit(f"{want} is not a USB DualSense hidraw node (found: {', '.join(found)})")
        return want
    if len(found) > 1:
        sys.exit("Several USB DualSenses are attached; pairing writes to a pad, so choose one with --device: " + ", ".join(found))
    return found[0]


def mac(b):  # little-endian wire bytes -> printable
    return ":".join(f"{x:02X}" for x in reversed(b))


def adapter_addr():
    out = subprocess.run(["bluetoothctl", "list"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.startswith("Controller"):
            return line.split()[1].upper()
    sys.exit("No Bluetooth adapter found via bluetoothctl.")


def parse_host_table(b):
    """Hosts in a feature report 0x0B buffer, most recently used first: [MAC, ...].
    Four entries of [rank][host address, little endian] follow the 10-byte header; an all-zero address is an empty slot."""
    entries = [(b[10 + i * 7], mac(b[11 + i * 7:17 + i * 7])) for i in range(4) if any(b[11 + i * 7:17 + i * 7])]
    order = []
    for _, m in sorted(entries):
        if m not in order:                                   # the same host can occupy two slots
            order.append(m)
    return order


def host_table(fd):
    """Read report 0x0B from a USB pad (read-only)."""
    b = bytearray(64)
    b[0] = 0x0B
    fcntl.ioctl(fd, ioc(len(b), 0x07), b)
    return parse_host_table(b)


def backup_host_table(fd, pad):
    """Save the pad's whole host table (report 0x0B) before anything is written to it; returns the file, or None if the pad
    does not answer. There is no report to put a table back, but the saved copy shows what was there."""
    b = bytearray(64)
    b[0] = 0x0B
    try:
        fcntl.ioctl(fd, ioc(len(b), 0x07), b)
    except OSError as e:
        print(f"host table  not readable ({e}); only the host address is backed up")
        return None
    path = os.path.join(state_dir(), f"backup-hosttable-{pad.replace(':', '')}-{int(time.time())}.json")
    fdo = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fdo, "w") as f:
        json.dump({"controller": pad, "report_0b": b.hex()}, f)
    return path


def state_dir():
    home = os.path.expanduser("~" + os.environ["SUDO_USER"]) if os.environ.get("SUDO_USER") else os.path.expanduser("~")
    d = os.path.join(os.environ.get("XDG_STATE_HOME", os.path.join(home, ".local", "state")), "dualsense-linux-tools")
    os.makedirs(d, mode=0o700, exist_ok=True)
    if os.environ.get("SUDO_UID"):                           # run through sudo: keep the folder the user's
        os.chown(d, int(os.environ["SUDO_UID"]), int(os.environ.get("SUDO_GID", os.environ["SUDO_UID"])))
    return d


def marker_path():
    """Where we record pairings that this tool made (the pad never reveals its key, so this is how we know ours is current)."""
    return os.path.join(state_dir(), "paired.json")


def marker_get(pad, adapter):
    try:
        return f"{pad}|{adapter}" in json.load(open(marker_path()))
    except (OSError, ValueError):
        return False


def marker_set(pad, adapter):
    p = marker_path()
    try:
        d = json.load(open(p))
    except (OSError, ValueError):
        d = {}
    d[f"{pad}|{adapter}"] = int(time.time())
    json.dump(d, open(p, "w"))
    sid = os.environ.get("SUDO_UID")
    if sid:
        os.chown(p, int(sid), int(os.environ.get("SUDO_GID", sid)))


def bluez_paired(pad):
    out = subprocess.run(["bluetoothctl", "info", pad], capture_output=True, text=True).stdout
    return "Paired: yes" in out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually write to the controller")
    ap.add_argument("--force", action="store_true", help="re-pair with a fresh key even if the pad already reports this adapter as host")
    ap.add_argument("--device", help="hidraw node of the USB pad to pair (needed when several pads are on cables)")
    ap.add_argument("--install", action="store_true",
                    help="with --apply: also install the BlueZ pairing file with pkexec and delete the staged copy (used by ds_power auto-pairing)")
    a = ap.parse_args()
    if a.install:
        a.apply = True

    dev = find_usb_hidraw(a.device)
    fd = os.open(dev, os.O_RDWR)
    info = bytearray(20)
    info[0] = 0x09
    fcntl.ioctl(fd, ioc(20, 0x07), info)
    pad, cur_host = mac(info[1:7]), mac(info[10:16])
    adapter = adapter_addr()
    print(f"device       {dev}")
    print(f"controller   {pad}")
    print(f"current host {cur_host}")
    print(f"this adapter {adapter}")

    # The pad reports only the host *address*, never the key. So "already paired" needs more evidence:
    # we made this pairing ourselves (marker) and BlueZ still has the bond. Otherwise the key may be stale: re-key.
    if cur_host == adapter and not a.force:
        if marker_get(pad, adapter) and bluez_paired(pad):
            print("Already paired to this adapter with a key made by this tool; nothing to do.")
            return
        print("Pad reports this adapter as host, but the key is not known to be current "
              f"({'no BlueZ bond' if not bluez_paired(pad) else 'not paired by this tool'}): re-pairing with a fresh key.")

    backup = os.path.join(state_dir(), f"backup-{pad.replace(':', '')}-{int(time.time())}.json")
    with open(backup, "w") as f:
        json.dump({"controller": pad, "previous_host": cur_host, "report_09": info.hex()}, f)
    print(f"backup       {backup}")
    if a.apply:                                              # a dry run writes nothing, so it needs no table backup
        table = backup_host_table(fd, pad)
        if table:
            print(f"host table   {table}")

    key = os.urandom(16)
    rep = bytearray(27)   # the USB descriptor declares 26 payload bytes; the last 4 are unknown, sent as zero
    rep[0] = 0x0A
    rep[1:7] = bytes(reversed(bytes.fromhex(adapter.replace(":", ""))))
    rep[7:23] = key
    print(f"report 0x0A  {len(rep)} bytes: id=0A host(LE)={rep[1:7].hex()} key=<16 random bytes, hidden>")

    if not a.apply:
        print("\nDry run only. Re-run with --apply to write to the controller.")
        return

    fcntl.ioctl(fd, ioc(len(rep), 0x06), rep)
    verify = bytearray(20)
    verify[0] = 0x09
    fcntl.ioctl(fd, ioc(20, 0x07), verify)
    print(f"written. report 0x09 now reports host {mac(verify[10:16])}")

    os.makedirs(os.path.join(state_dir(), "staged"), mode=0o700, exist_ok=True)
    staged = os.path.join(state_dir(), "staged", "info")
    fdi = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fdi, "w") as out:
        out.write(f"""[General]
Name=DualSense Wireless Controller
Class=0x002508
SupportedTechnologies=BR/EDR;
Trusted=true
Blocked=false
Services=00001124-0000-1000-8000-00805f9b34fb;00001200-0000-1000-8000-00805f9b34fb;

[LinkKey]
Key={key.hex().upper()}
Type=4
PINLength=0

[DeviceID]
Source=2
Vendor=1356
Product=3302
Version=256
""")
    dest = f"/var/lib/bluetooth/{adapter}/{pad}"
    if a.install:
        # /usr/libexec: the .deb; /usr/local/libexec: setup --system / install.sh --system
        helper = next((h for h in ("/usr/libexec/dualsense-pair-helper", "/usr/local/libexec/dualsense-pair-helper")
                       if os.access(h, os.X_OK)), None)
        if helper:
            with open(staged, "rb") as f:
                r = subprocess.run(["pkexec", helper, adapter, pad], stdin=f)
        else:
            cmd = f"mkdir -p {dest} && install -m 600 {staged} {dest}/info && systemctl restart bluetooth"
            r = subprocess.run(["pkexec", "sh", "-c", cmd])
        if r.returncode == 0:
            os.remove(staged)                                    # holds the link key: do not leave it around
            marker_set(pad, adapter)
            print("Installed. Unplug the cable and press the PS button.")
        else:
            print(f"pkexec failed ({r.returncode}); pairing NOT completed. The controller already has the new key, so re-run or install {staged} manually.")
            sys.exit(1)
        return
    print(f"\nStaged BlueZ info at {staged}. Install it and restart bluetoothd:")
    print(f"  pkexec sh -c 'mkdir -p {dest} && install -m 600 {staged} {dest}/info && systemctl restart bluetooth'")
    print("Then unplug the cable and press the PS button.")


if __name__ == "__main__":
    main()
