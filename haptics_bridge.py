#!/usr/bin/env python3
"""Turn system audio into DualSense haptics over Bluetooth (output report 0x32).

Captures the monitor of a PipeWire sink (default sink unless --target given),
low-passes it, decimates 48 kHz -> 3 kHz, shapes it (gain + clip, which feels
much stronger than a plain sine) and streams 142-byte 0x32 reports to the
Bluetooth hidraw node. Left audio -> left actuator, right -> right.

Default is a dry run that only prints levels. Use --send to drive the controller.
Stop with Ctrl-C; it sends silence before exiting.
"""
import argparse, glob, os, select, signal, subprocess, sys, time, zlib
import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi

IN_RATE, OUT_RATE, DECIM = 48000, 3000, 16
FRAMES = 32                       # output frames per report
BLOCK = FRAMES * DECIM            # 512 input frames per report
DEPTH = 0x20


def build(counter, pcm):
    r = bytearray(142)
    r[0:3] = bytes((0x32, 0x00, 0x91))
    r[3], r[4], r[9] = 0x07, 0xFE, DEPTH
    r[10] = counter & 0xFF
    r[11], r[12] = 0x92, 64
    r[13:77] = pcm
    r[138:142] = (zlib.crc32(b"\xa2" + bytes(r[:138])) & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(r)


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
    ap.add_argument("--send", action="store_true", help="actually drive the controller")
    ap.add_argument("--target", help="PipeWire sink name to capture (default: default sink)")
    ap.add_argument("--gain", type=float, default=6.0, help="gain before clipping")
    ap.add_argument("--max", type=int, default=100, help="max amplitude, 1..127")
    ap.add_argument("--cutoff", type=float, default=250.0, help="low-pass Hz")
    ap.add_argument("--gate", type=float, default=0.01, help="ignore signals below this level")
    ap.add_argument("--linear", action="store_true", help="no hard clip (gentler)")
    a = ap.parse_args()
    peak = max(1, min(127, a.max))

    dev = find_bt_hidraw()
    if a.send and not dev:
        sys.exit("No Bluetooth DualSense hidraw node found (USB-only or disconnected).")
    fd = os.open(dev, os.O_WRONLY) if a.send else None
    print(f"hidraw: {dev}  mode: {'SEND' if a.send else 'dry run'}  gain={a.gain} max={peak}")

    cmd = ["pw-cat", "--record", "--raw", "--format", "s16", "--rate", str(IN_RATE),
           "--channels", "2", "--latency", "20ms", "-P", "stream.capture.sink=true"]
    if a.target:
        cmd += ["--target", a.target]
    cmd += ["-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    sos = butter(4, a.cutoff, btype="low", fs=IN_RATE, output="sos")
    zi = np.stack([sosfilt_zi(sos)] * 2, axis=-1) * 0.0
    counter, silent_since, last_stats = 0, None, time.monotonic()
    stat_peak, stat_n = 0, 0
    running = True
    signal.signal(signal.SIGINT, lambda *_: globals().__setitem__("_stop", True))
    globals()["_stop"] = False
    nbytes, buf = BLOCK * 4, b""

    def emit(pcm):
        nonlocal counter
        if fd is not None:
            os.write(fd, build(counter, pcm))
        counter += 1

    try:
        while not globals()["_stop"]:
            ready, _, _ = select.select([proc.stdout], [], [], 0.1)
            if not ready:
                # no audio flowing: send ~250 ms of silence once, then idle
                if silent_since is None:
                    silent_since = time.monotonic()
                if time.monotonic() - silent_since < 0.25:
                    emit(bytes(64))
                    time.sleep(FRAMES / OUT_RATE)
                continue
            chunk = os.read(proc.stdout.fileno(), nbytes - len(buf))
            if not chunk:
                break
            buf += chunk
            if len(buf) < nbytes:
                continue
            silent_since = None
            x = np.frombuffer(buf, dtype="<i2").reshape(-1, 2).astype(np.float64) / 32768.0
            buf = b""
            y, zi = sosfilt(sos, x, axis=0, zi=zi)
            y = y.reshape(FRAMES, DECIM, 2).mean(axis=1)          # decimate to 3 kHz
            y = np.where(np.abs(y) < a.gate, 0.0, y)
            y = y * a.gain
            y = y if a.linear else np.clip(y, -1.0, 1.0)
            y = np.clip(y, -1.0, 1.0)
            pcm8 = np.round(y * peak).astype(np.int8)
            emit(pcm8.tobytes())                                   # interleaved L,R
            stat_peak = max(stat_peak, int(np.abs(pcm8).max()))
            stat_n += 1
            if time.monotonic() - last_stats > 1.0:
                print(f"reports={stat_n:3d}/s  peak={stat_peak:3d}/{peak}")
                stat_peak, stat_n, last_stats = 0, 0, time.monotonic()
    finally:
        for _ in range(8):                                         # drain with silence
            emit(bytes(64))
            time.sleep(FRAMES / OUT_RATE)
        proc.terminate()
        if fd is not None:
            os.close(fd)
        print("stopped")


if __name__ == "__main__":
    main()
