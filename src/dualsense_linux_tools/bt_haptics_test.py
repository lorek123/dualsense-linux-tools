#!/usr/bin/env python3
"""Send a short haptic burst to a Bluetooth DualSense as output report 0x32.

Layout (community reverse engineering, unverified on this firmware):
  [0]=0x32 [1]=0 [2]=0x91 [3]=7 [4]=0xFE [5..8]=0 [9]=buffer depth [10]=counter
  [11]=0x92 [12]=64 [13..76]=PCM (32 stereo frames, int8, 3 kHz) [77..137]=0
  [138..141]=CRC32 little-endian over bytes 0..137 with 0xA2 prepended.

Default is a dry run. --send writes to the Bluetooth hidraw node.
"""
import argparse, glob, os, sys, time, zlib

DEPTH = 0x20          # ~50 ms buffering; 0xFF gives ~200 ms
FRAMES = 32           # frames per report (must be 32 or the pad pulses)
RATE = 3000           # haptic sample rate per channel
PERIOD = FRAMES / RATE


def build(counter, pcm):
    r = bytearray(142)
    r[0:3] = bytes((0x32, 0x00, 0x91))
    r[3] = 0x07
    r[4] = 0xFE
    r[9] = DEPTH
    r[10] = counter & 0xFF
    r[11] = 0x92
    r[12] = 64
    r[13:77] = pcm
    crc = zlib.crc32(b"\xa2" + bytes(r[:138])) & 0xFFFFFFFF
    r[138:142] = crc.to_bytes(4, "little")
    return r


def square(start, freq, amp):
    out = bytearray()
    for i in range(FRAMES):
        v = amp if ((start + i) * freq * 2 // RATE) % 2 == 0 else -amp
        b = v & 0xFF
        out += bytes((b, b))  # L, R
    return out


def find_bt_hidraw():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            u = open(p + "/device/uevent").read()
        except OSError:
            continue
        if "HID_ID=0005:0000054C:00000CE6" in u:
            return "/dev/" + os.path.basename(p)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--freq", type=int, default=100)
    ap.add_argument("--amp", type=int, default=100, help="1..127")
    ap.add_argument("--seconds", type=float, default=1.0)
    a = ap.parse_args()
    amp = max(1, min(127, a.amp))

    dev = find_bt_hidraw()
    sample = build(0, square(0, a.freq, amp))
    print(f"bluetooth hidraw: {dev}")
    print(f"report 0x32: {len(sample)} bytes, head={sample[:14].hex(' ')} crc={sample[138:].hex()}")
    if not a.send:
        print("Dry run only. Use --send to write.")
        return
    if not dev:
        sys.exit("No Bluetooth DualSense hidraw node found. Disconnect USB and press PS.")

    fd = os.open(dev, os.O_WRONLY)
    n_burst = int(a.seconds / PERIOD)
    n_tail = int(0.25 / PERIOD)          # trailing silence
    t0 = time.monotonic()
    pos = 0
    for k in range(n_burst + n_tail):
        pcm = square(pos, a.freq, amp) if k < n_burst else bytes(64)
        pos += FRAMES
        os.write(fd, bytes(build(k, pcm)))
        time.sleep(max(0.0, t0 + (k + 1) * PERIOD - time.monotonic()))
    os.close(fd)
    print(f"sent {n_burst} burst reports + {n_tail} silence reports")


if __name__ == "__main__":
    main()
