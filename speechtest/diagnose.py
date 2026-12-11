"""Compare timing, pitch and spectrum of the controller mic against the laptop mic (and the TTS reference).

Run: .venv/bin/python -W ignore diagnose.py [--sentences N] [--mode chat] [--volume 160]
"""
import argparse, os, signal, subprocess, sys, time
import numpy as np
from scipy.signal import resample_poly, butter, sosfiltfilt
import pipeline as P


def to16k(x, rate):
    from math import gcd
    g = gcd(16000, rate)
    return resample_poly(x, 16000 // g, rate // g)


def envelope(x16, hop=160):
    e = np.abs(sosfiltfilt(butter(2, 300, "high", fs=16000, output="sos"), x16))
    e = np.array([e[i:i + hop * 2].mean() for i in range(0, len(e) - hop * 2, hop)])   # 100 Hz
    k = np.ones(5) / 5
    return np.convolve(e, k, mode="same")


def active_span(env):
    thr = 0.2 * np.percentile(env, 95)
    idx = np.where(env > thr)[0]
    return (idx[0], idx[-1]) if len(idx) else (0, 0)


def f0_median(x16):
    fr, hop = 640, 320
    vals = []
    for i in range(0, len(x16) - fr, hop):
        s = x16[i:i + fr] - x16[i:i + fr].mean()
        if np.sqrt((s ** 2).mean()) < 0.02:
            continue
        ac = np.correlate(s, s, "full")[fr - 1:]
        lo, hi = 16000 // 400, 16000 // 70
        k = lo + int(np.argmax(ac[lo:hi]))
        if ac[k] / (ac[0] + 1e-12) > 0.5:
            vals.append(16000 / k)
    return float(np.median(vals)) if vals else float("nan"), len(vals)


def bands(x16):
    X = np.abs(np.fft.rfft(x16)) ** 2
    f = np.fft.rfftfreq(len(x16), 1 / 16000)
    edges = [0, 150, 300, 1000, 3000, 5000, 8001]
    tot = X.sum() + 1e-12
    return [100 * X[(f >= a) & (f < b)].sum() / tot for a, b in zip(edges, edges[1:])]


def best_scale(env_ref, env_x):
    best = (-1, 1.0)
    for s in np.linspace(0.85, 1.15, 61):
        n = int(len(env_x) * s)
        y = np.interp(np.linspace(0, len(env_x) - 1, n), np.arange(len(env_x)), env_x)
        a = (env_ref - env_ref.mean()) / (env_ref.std() + 1e-12)
        b = (y - y.mean()) / (y.std() + 1e-12)
        c = np.correlate(a, b, "full") / min(len(a), len(b))
        if c.max() > best[0]:
            best = (float(c.max()), float(s))
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sentences", type=int, default=2)
    ap.add_argument("--mode", default="chat")
    ap.add_argument("--volume", default="160")
    ap.add_argument("--play-volume", type=float, default=0.8)
    a = ap.parse_args()
    os.makedirs(P.OUT, exist_ok=True)
    subprocess.run([sys.executable, "-I", P.RECORDER, "--out", os.path.join(P.OUT, "warm.wav"), "--seconds", "4",
                    "--mode", a.mode, "--volume", a.volume], stdout=subprocess.DEVNULL)
    os.remove(os.path.join(P.OUT, "warm.wav"))
    for sentence in P.SENTENCES[: a.sentences]:
        ref, bt, lap = (os.path.join(P.OUT, n) for n in ("ref.wav", "bt.wav", "lap.wav"))
        dur = P.tts(sentence, ref)
        pb = subprocess.Popen([sys.executable, "-I", P.RECORDER, "--out", bt, "--seconds", f"{dur + 3.5:.1f}",
                               "--mode", a.mode, "--volume", a.volume], stdout=subprocess.DEVNULL)
        pl = subprocess.Popen(["pw-record", "--rate", "16000", "--channels", "1", lap],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)
        subprocess.run(["pw-cat", "--playback", "--volume", str(a.play_volume), ref])
        pb.wait()
        pl.send_signal(signal.SIGINT)
        pl.wait(timeout=10)
        sigs = {}
        for name, path in (("TTS ref", ref), ("laptop mic", lap), ("controller mic", bt)):
            x, rate = P.read_wav(path)
            sigs[name] = to16k(x, rate)
        for p in (ref, bt, lap):
            os.remove(p)
        print(f"\n{sentence}")
        envs = {k: envelope(v) for k, v in sigs.items()}
        for name, x in sigs.items():
            s0, s1 = active_span(envs[name])
            f0, nv = f0_median(x)
            b = bands(x)
            print(f"  {name:15s} speech span {(s1 - s0) / 100:5.2f}s  median f0 {f0:6.1f} Hz ({nv} voiced frames)  "
                  f"energy %% <150:{b[0]:.0f} 150-300:{b[1]:.0f} 300-1k:{b[2]:.0f} 1-3k:{b[3]:.0f} 3-5k:{b[4]:.0f} 5-8k:{b[5]:.1f}")
        for name in ("laptop mic", "controller mic"):
            c, s = best_scale(envs["TTS ref"], envs[name])
            print(f"  envelope best time-scale vs TTS ref: {name:15s} scale {s:.3f} (corr {c:.2f})")


if __name__ == "__main__":
    main()
