#!/usr/bin/env python3
"""Send a short tone to the DualSense speaker over Bluetooth as output report 0x36.

Layout (DS5Dongle source, unverified on this firmware), 398 bytes:
  [0]=0x36 [1]=seq<<4 [2]=0x91 [3]=7 [4]=0xFE (bit0 = mic) [5..9]=buffer depth
  [10]=counter [11]=0x92 [12]=64 [13..76]=haptics int8 stereo 3 kHz
  [77]=0x93 speaker (0x96 headphone) [78]=200 [79..278]=Opus frame (200 B)
  [279..393]=0 [394..397]=CRC32 LE over bytes 0..393 with 0xA2 prepended.
Opus: 48 kHz stereo, restricted CELT, 10 ms frames, CBR 160 kbit/s.

Default is a dry run. --send writes to the Bluetooth hidraw node.
Route/volume are set separately with dualsensectl (speaker internal, volume N).
"""
import argparse, ctypes, glob, math, os, struct, sys, time, zlib

DEPTH = 0x20
OPUS_RESTRICTED_CELT = 2052
SET_BITRATE, SET_VBR, SET_COMPLEXITY, SET_FRAME_DUR = 4002, 4006, 4010, 4040
FRAMESIZE_10_MS = 5003
FRAME = 480  # samples per channel per 10 ms


def make_encoder():
    lib = ctypes.CDLL("libopus.so.0")
    lib.opus_encoder_create.restype = ctypes.c_void_p
    lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.opus_encode_float.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_int,
                                      ctypes.c_char_p, ctypes.c_int32]
    err = ctypes.c_int(0)
    enc = lib.opus_encoder_create(48000, 2, OPUS_RESTRICTED_CELT, ctypes.byref(err))
    if not enc or err.value != 0:
        sys.exit(f"opus_encoder_create failed: err={err.value}")
    for req, val in ((SET_FRAME_DUR, FRAMESIZE_10_MS), (SET_BITRATE, 160000), (SET_VBR, 0), (SET_COMPLEXITY, 0)):
        lib.opus_encoder_ctl(ctypes.c_void_p(enc), ctypes.c_int(req), ctypes.c_int32(val))
    return lib, enc


def encode(lib, enc, pcm):  # pcm: list of 960 floats (interleaved L,R)
    arr = (ctypes.c_float * (FRAME * 2))(*pcm)
    out = ctypes.create_string_buffer(400)
    n = lib.opus_encode_float(ctypes.c_void_p(enc), arr, FRAME, out, 400)
    if n < 0:
        sys.exit(f"opus_encode_float failed: {n}")
    return out.raw[:n]


def build(seq, counter, opus, headphone=False):
    r = bytearray(398)
    r[0] = 0x36
    r[1] = (seq & 0x0F) << 4
    r[2] = 0x91
    r[3] = 7
    r[4] = 0xFE
    r[5:10] = bytes([DEPTH]) * 5
    r[10] = counter & 0xFF
    r[11], r[12] = 0x92, 64               # haptics block left silent
    r[77] = 0x96 if headphone else 0x93
    r[78] = 200
    r[79:79 + 200] = opus[:200].ljust(200, b"\x00")
    r[394:398] = (zlib.crc32(b"\xa2" + bytes(r[:394])) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(r)


def build_double(seq, counter, opus_a, opus_b, headphone=False):
    """Report 0x39, 547 bytes: two haptics frames + two Opus frames (DS5Dongle layout)."""
    r = bytearray(547)
    r[0] = 0x39
    r[1] = (seq & 0x0F) << 4
    r[2] = 0x91
    r[3] = 6
    r[4] = 0x7E
    r[5:9] = bytes([DEPTH]) * 4
    r[9] = counter & 0xFF
    r[10] = 0xD2
    r[11] = 64
    r[140] = 0xD6 if headphone else 0xD3
    r[141] = 200
    r[142:342] = opus_a[:200].ljust(200, b"\x00")
    r[342:542] = opus_b[:200].ljust(200, b"\x00")
    r[543:547] = (zlib.crc32(b"\xa2" + bytes(r[:543])) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(r)


def wait_until(t):
    while True:
        d = t - time.monotonic()
        if d <= 0:
            return
        time.sleep(d - 0.0015 if d > 0.003 else 0)


def find_bt_hidraw():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            if "HID_ID=0005:0000054C:00000CE6" in open(p + "/device/uevent").read():
                return "/dev/" + os.path.basename(p)
        except OSError:
            pass
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--freq", type=float, default=1000)
    ap.add_argument("--amp", type=float, default=0.3)
    ap.add_argument("--seconds", type=float, default=1.5)
    ap.add_argument("--headphone", action="store_true")
    ap.add_argument("--mode", choices=["single", "double"], default="double")
    ap.add_argument("--preroll", type=int, default=2, help="reports sent immediately to prime the buffer")
    ap.add_argument("--interval", type=float, default=20.0,
                    help="ms between 0x39 reports; 21.333 matches the 3 kHz haptics rate")
    ap.add_argument("--depth", type=int, default=48, help="buffer-length byte, DS5Dongle default 48 (range 16..128)")
    a = ap.parse_args()
    global DEPTH
    DEPTH = max(16, min(128, a.depth))

    lib, enc = make_encoder()
    dev = find_bt_hidraw()
    n = int(a.seconds * 100)
    frames = []
    for k in range(n):
        pcm = []
        for i in range(FRAME):
            v = a.amp * math.sin(2 * math.pi * a.freq * (k * FRAME + i) / 48000)
            fade = min(1.0, k / 5, (n - 1 - k) / 5)
            pcm += [v * fade, v * fade]
        frames.append(encode(lib, enc, pcm))
    sizes = sorted({len(f) for f in frames})
    rep = build(0, 0, frames[0], a.headphone)
    print(f"bluetooth hidraw: {dev}  opus frame sizes: {sizes}")
    print(f"report 0x36: {len(rep)} bytes, head={rep[:14].hex(' ')} crc={rep[394:].hex()}")
    if not a.send:
        print("Dry run only. Use --send to write.")
        return
    if not dev:
        sys.exit("No Bluetooth DualSense hidraw node found.")
    fd = os.open(dev, os.O_WRONLY)
    if a.mode == "double":
        if len(frames) % 2:
            frames.append(frames[-1])
        pairs = list(zip(frames[0::2], frames[1::2]))
        t0 = time.monotonic()
        for k, (x, y) in enumerate(pairs):
            os.write(fd, build_double(k, 2 * (k + 1), x, y, a.headphone))
            if k >= a.preroll:               # first N reports go out back to back
                wait_until(t0 + (k + 1 - a.preroll) * a.interval / 1000.0)
        os.close(fd)
        print(f"sent {len(pairs)} double reports (0x39), preroll={a.preroll}")
        return
    t0 = time.monotonic()
    for k, f in enumerate(frames):
        os.write(fd, build(k, k, f, a.headphone))
        if k >= a.preroll:
            wait_until(t0 + (k + 1 - a.preroll) * 0.010)
    os.close(fd)
    print(f"sent {len(frames)} reports, preroll={a.preroll}")


if __name__ == "__main__":
    main()
