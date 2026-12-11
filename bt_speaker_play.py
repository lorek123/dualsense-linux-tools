#!/usr/bin/env python3
"""Play a WAV file on the DualSense speaker (or headphone jack) over Bluetooth.

Encodes to Opus (48 kHz stereo, restricted CELT, 10 ms, 200 B frames) and sends output report
0x39 (two Opus frames + two silent haptic frames) via the Bluetooth hidraw node. Reuses the
packet code in bt_speaker_test.py. Set the route/volume first, e.g.:
    dualsensectl speaker internal; dualsensectl volume 200

--speed S time-compresses the audio by S before encoding (DS5Dongle uses 512/480 = 1.0667 to
match the 21.333 ms report cadence). 1.0 keeps natural pitch/length.
"""
import argparse, importlib.util, os, sys, time, wave
from fractions import Fraction
import numpy as np
from scipy.signal import resample_poly

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("bt_speaker_test", os.path.join(HERE, "bt_speaker_test.py"))
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)


def touch_busy():
    """Tell ds_power.py the controller is in use (it treats this as activity)."""
    p = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "ds-busy")
    open(p, "a").close()
    os.utime(p)


def load_wav(path, speed, amp):
    with wave.open(path) as w:
        rate, ch = w.getframerate(), w.getnchannels()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    ratio = Fraction(48000, 1) / (Fraction(rate) * Fraction(speed).limit_denominator(1000))
    ratio = ratio.limit_denominator(2000)
    x = resample_poly(x, ratio.numerator, ratio.denominator)
    peak = np.abs(x).max() or 1.0
    x = x / peak * amp
    x = np.concatenate([x, np.zeros(int(0.4 * 48000))])          # tail of silence
    pad = (-len(x)) % 960                                        # whole pairs of 10 ms frames
    return np.concatenate([x, np.zeros(pad)])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("wav")
    ap.add_argument("--amp", type=float, default=0.5, help="peak level 0..1")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--interval", type=float, default=21.333, help="ms between 0x39 reports")
    ap.add_argument("--depth", type=int, default=128)
    ap.add_argument("--preroll", type=int, default=6)
    ap.add_argument("--headphone", action="store_true")
    a = ap.parse_args()
    T.DEPTH = max(16, min(128, a.depth))

    dev = T.find_bt_hidraw()
    if not dev:
        sys.exit("No Bluetooth DualSense hidraw node found.")
    x = load_wav(a.wav, a.speed, a.amp)
    lib, enc = T.make_encoder()
    frames = []
    for k in range(0, len(x), 480):
        pcm = np.repeat(x[k:k + 480], 2).tolist()
        frames.append(T.encode(lib, enc, pcm))
    pairs = list(zip(frames[0::2], frames[1::2]))
    fd = os.open(dev, os.O_WRONLY)
    t0 = time.monotonic()
    for k, (p, q) in enumerate(pairs):
        os.write(fd, T.build_double(k, 2 * (k + 1), p, q, a.headphone))
        if k % 47 == 0:
            touch_busy()
        if k >= a.preroll:
            T.wait_until(t0 + (k + 1 - a.preroll) * a.interval / 1000.0)
    os.close(fd)
    print(f"sent {len(pairs)} reports, {len(x)/48000:.2f}s audio, speed={a.speed}, interval={a.interval}ms")


if __name__ == "__main__":
    main()
