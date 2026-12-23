#!/usr/bin/env python3
"""Record the DualSense microphone over Bluetooth to a WAV file.

Mic frames arrive inside the controller's 78-byte 0x31 input reports where
(byte 2 & 7) != 6: a 71-byte Opus packet at offsets 3..73 (CRC at 74..77).
Enables the mic with dualsensectl plus a 0x32 mic-status packet and switches
it off again on exit. Writes only to the --out path you give.

  python3 -I bt_mic_record.py --out /path/to/mic.wav --seconds 5
"""
import argparse, ctypes, glob, os, select, subprocess, sys, time, wave, zlib

from .paths import runtime_dir


def touch_busy():
    """Tell ds_power.py the controller is in use (it treats this as activity)."""
    p = os.path.join(runtime_dir(), "ds-busy")
    open(p, "a").close()
    os.utime(p)


def find_bt_hidraw():
    for p in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            if "HID_ID=0005:0000054C:00000CE6" in open(p + "/device/uevent").read():
                return "/dev/" + os.path.basename(p)
        except OSError:
            pass
    return None


def mic_status(on):
    r = bytearray(142)
    r[0], r[2], r[3], r[4] = 0x32, 0x91, 0x01, 0b11 if on else 0b10
    r[138:142] = (zlib.crc32(b"\xa2" + bytes(r[:138])) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="WAV file to write")
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--keepalive", type=float, default=2.0, help="re-send the mic-enable packet every N seconds (0 = off); without it the controller stops the mic stream after ~7-15 s")
    ap.add_argument("--raw-out", help="also save the accepted 78-byte reports (for offline decode experiments)")
    ap.add_argument("--volume", type=int, default=160,
                    help="controller mic volume: 0-64 (higher acts as 64; below ~40 the pad gates quiet input to silence); "
                         "default 160 = the maximum")
    ap.add_argument("--channels", type=int, choices=[1, 2], default=1, help="decoder channels")
    ap.add_argument("--mode", choices=["chat", "asr", "both"], default="chat",
                    help="dualsensectl microphone-mode; measured with TTS->speaker->mic->STT: chat/120 "
                         "~19%% WER, asr clips at 120 and is silent at 60")
    a = ap.parse_args()

    dev = find_bt_hidraw()
    if not dev:
        sys.exit("No Bluetooth DualSense hidraw node found.")
    lib = ctypes.CDLL("libopus.so.0")
    lib.opus_decoder_create.restype = ctypes.c_void_p
    lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                ctypes.POINTER(ctypes.c_int16), ctypes.c_int, ctypes.c_int]
    err = ctypes.c_int(0)
    dec = lib.opus_decoder_create(48000, a.channels, ctypes.byref(err))
    if err.value:
        sys.exit(f"opus_decoder_create failed: {err.value}")
    pcm = (ctypes.c_int16 * (960 * a.channels))()

    fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    subprocess.run(["dualsensectl", "microphone", "on"], check=False)
    subprocess.run(["dualsensectl", "microphone-volume", str(a.volume)], check=False)
    subprocess.run(["dualsensectl", "microphone-mode", a.mode], check=False)
    os.write(fd, mic_status(True))
    touch_busy()
    time.sleep(0.5)
    while select.select([fd], [], [], 0)[0]:
        os.read(fd, 1024)

    out = bytearray()
    frames = bad = jumps = 0
    raw = []
    last = None
    t_end = time.monotonic() + a.seconds
    next_ka = time.monotonic() + a.keepalive
    try:
        while time.monotonic() < t_end:
            if a.keepalive and time.monotonic() >= next_ka:
                os.write(fd, mic_status(True))
                touch_busy()
                next_ka += a.keepalive
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            d = os.read(fd, 1024)
            if d[0] != 0x31 or len(d) != 78:
                continue
            # Mic frames have type 2 in the low nibble of byte 1 and the Opus TOC byte 0xD4 at offset 3 (alone not
            # enough: in state reports that byte is the left stick's Y). Do NOT use byte 2:
            # in plain state reports it is a stick axis, and a value like 0x87 looks like a mic
            # counter. Decoding such a report as Opus yields a full-scale pop that also corrupts
            # the following frames.
            if d[1] & 0x0F != 2 or d[3] != 0xD4:
                continue
            raw.append(bytes(d))
            ctr = d[2] & 7
            # Statistics only: concealing "lost" frames or skipping repeats made it sound worse,
            # so the counter is not treated as a reliable sequence number.
            # (Do not require "many distinct payload bytes": quiet frames are repetitive and
            # that cut 6-11% of the audio.)
            if last is not None and ctr != (last + 1) % 8:
                jumps += 1
            last = ctr
            n = lib.opus_decode(ctypes.c_void_p(dec), bytes(d[3:74]), 71, pcm, 960, 0)
            if n <= 0:
                bad += 1
                continue
            out += bytes(pcm)[: n * a.channels * 2]
            frames += 1
    finally:
        subprocess.run(["dualsensectl", "microphone", "off"], check=False)
        os.write(fd, mic_status(False))
        os.close(fd)

    if a.raw_out:
        with open(a.raw_out, "wb") as rf:
            rf.write(b"".join(raw))
    with wave.open(a.out, "wb") as w:
        w.setnchannels(a.channels)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(bytes(out))
    secs = len(out) / (a.channels * 2 * 48000)
    print(f"wrote {a.out}: {frames} frames ({secs:.2f} s of audio in {a.seconds:.1f} s), {bad} undecodable, {jumps} counter jumps")


if __name__ == "__main__":
    main()
