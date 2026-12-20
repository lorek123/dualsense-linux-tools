"""`dualsense-linux-tools firmware`: which firmware each connected pad runs, and whether Sony has a newer one for it.

Read only: one GET of feature report 0x20 per pad (the same read the kernel does at connect) and Sony's public version
list. Nothing is written to a pad. To update, use a PS5 or Sony's "Firmware updater for DualSense wireless controller".

Report 0x20 (64 bytes, report ID included): build date (bytes 1-11, ASCII) and time (12-19), update type (22-23, LE16:
0x0004, 0x000B, 0x000E, 0x0044 Edge, the same value Sony's image headers carry at 0x74 next to the firmware version),
hardware version (24-27), firmware version (28-31), update version (44-45, what Sony's list compares).
"""
import argparse, fcntl, json, os, sys, urllib.request

from . import ds_power as DP
from .pair import ioc

INFO_URL = "https://fwupdater.dl.playstation.net/fwupdater/info.json"
TYPES = {0x0004: "DualSense", 0x000B: "DualSense", 0x000E: "DualSense", 0x0044: "DualSense Edge"}


def parse_info(buf):
    """Fields of a report 0x20 read (bytes, report ID first)."""
    if len(buf) < 46 or buf[0] != 0x20:
        raise ValueError("not a firmware info report")

    def text(b):
        return bytes(b).split(b"\0")[0].decode("ascii", "replace").strip()

    def le(a, b):
        return int.from_bytes(buf[a:b], "little")

    return {"build": f"{text(buf[1:12])} {text(buf[12:20])}", "type": le(22, 24), "hardware": le(24, 28),
            "firmware": le(28, 32), "update": le(44, 46)}


def read_info(node):
    """GET feature report 0x20 from a pad's hidraw node (USB or Bluetooth)."""
    buf = bytearray(64)
    buf[0] = 0x20
    fd = os.open(node, os.O_RDWR)
    try:
        fcntl.ioctl(fd, ioc(64, 0x07), buf)                   # HIDIOCGFEATURE: a read
    finally:
        os.close(fd)
    return parse_info(buf)


def fetch_latest(url=INFO_URL, timeout=10):
    """Sony's list: {type: latest update version}, e.g. {0x0004: 0x0630}."""
    req = urllib.request.Request(url, headers={"User-Agent": "dualsense-linux-tools"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read(65536).decode())
    return parse_latest(data)


def parse_latest(data):
    out = {}
    if not isinstance(data, dict):                           # not the format we know: no list rather than a crash
        return out
    for k, v in data.items():
        if k.startswith("FwUpdate") and k.endswith("LatestVersion"):
            try:
                out[int(k[len("FwUpdate"):-len("LatestVersion")], 16)] = int(str(v), 16)
            except ValueError:
                continue
    return out


def verdict(info, latest):
    """One line about one pad: up to date, update available, or why it cannot tell."""
    t, have = info["type"], info["update"]
    if latest is None:
        return "Sony's version list could not be fetched"
    if t not in latest:
        return f"type 0x{t:04X} is not in Sony's list: cannot tell"
    want = latest[t]
    if have >= want:
        return "up to date"
    return (f"update available: 0x{want:04X} (update with a PS5, or Sony's \"Firmware updater for DualSense wireless "
            "controller\" on Windows)")


def pads():
    """{address: hidraw node} of the connected pads, a cable winning over Bluetooth."""
    out = dict(DP.bt_pads())
    for mac, d in DP.usb_pads().items():
        node = DP.usb_hidraw_of(d)
        if node:
            out[mac] = node
    return out


def main():
    ap = argparse.ArgumentParser(prog="dualsense-linux-tools firmware", description=__doc__.split("\n\n")[0])
    ap.add_argument("--offline", action="store_true", help="only read the pads; do not fetch Sony's version list")
    a = ap.parse_args()
    found = pads()
    if not found:
        print("no DualSense connected")
        return 1
    latest = None
    if not a.offline:
        try:
            latest = fetch_latest()
        except (OSError, ValueError) as e:
            print(f"Sony's version list: {e}", file=sys.stderr)
    for mac, node in sorted(found.items()):
        try:
            info = read_info(node)
        except (OSError, ValueError) as e:
            print(f"{mac}: firmware info unreadable ({e})")
            continue
        name = TYPES.get(info["type"], "unknown model")
        print(f"{mac}: {name}, type 0x{info['type']:04X}, firmware 0x{info['update']:04X} (built {info['build']}; "
              f"hardware 0x{info['hardware']:08x}, firmware 0x{info['firmware']:08x})")
        if not a.offline:
            print(f"  {verdict(info, latest)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
