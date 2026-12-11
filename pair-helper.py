#!/usr/bin/python3 -I
"""Root helper: install the BlueZ pairing file for a DualSense, then restart bluetoothd.

Run through pkexec (see local.dualsense.pair.policy). Usage: dualsense-pair-helper ADAPTER_MAC PAD_MAC < info
Deliberately narrow: only writes <adapter>/<pad>/info under /var/lib/bluetooth, and only content that matches
exactly what pair.py generates for a DualSense (no other sections or keys).
"""
import os, re, subprocess, sys

MAC = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){5}")
BASE = "/var/lib/bluetooth"
EXPECTED = re.compile(
    r"\[General\]\nName=DualSense Wireless Controller\nClass=0x002508\nSupportedTechnologies=BR/EDR;\n"
    r"Trusted=true\nBlocked=false\nServices=00001124-0000-1000-8000-00805f9b34fb;00001200-0000-1000-8000-00805f9b34fb;\n\n"
    r"\[LinkKey\]\nKey=[0-9A-F]{32}\nType=4\nPINLength=0\n\n"
    r"\[DeviceID\]\nSource=2\nVendor=1356\nProduct=3302\nVersion=256\n")


def main():
    if len(sys.argv) != 3 or not all(MAC.fullmatch(x) for x in sys.argv[1:]):
        sys.exit("usage: dualsense-pair-helper ADAPTER_MAC PAD_MAC < info (MACs upper case)")
    adapter, pad = sys.argv[1:]
    data = sys.stdin.buffer.read(2048).decode("ascii", "strict")
    if not EXPECTED.fullmatch(data):
        sys.exit("refusing: content is not a DualSense pairing file")
    adir = os.path.join(BASE, adapter)
    if not os.path.isdir(adir) or os.path.islink(adir):
        sys.exit("unknown Bluetooth adapter")
    pdir = os.path.join(adir, pad)
    os.makedirs(pdir, mode=0o700, exist_ok=True)
    if os.path.islink(pdir):
        sys.exit("refusing: symlink")
    tmp = os.path.join(pdir, ".info.new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.replace(tmp, os.path.join(pdir, "info"))
    subprocess.run(["/usr/bin/systemctl", "restart", "bluetooth"], check=True)
    print("installed")


main()
