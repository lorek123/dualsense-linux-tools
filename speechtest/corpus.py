"""Capture a fixed corpus (controller + laptop mic recordings of TTS sentences), then experiment offline.

  .venv/bin/python -W ignore corpus.py capture --settings chat:160,chat:100,asr:100 --sentences 6
  .venv/bin/python -W ignore corpus.py offline
"""
import argparse, json, os, signal, subprocess, sys, time
import numpy as np
import pipeline as P

CORPUS = os.path.join(P.HERE, "corpus")


def capture(a):
    os.makedirs(CORPUS, exist_ok=True)
    manifest = []
    for spec in a.settings.split(","):
        mode, vol = spec.split(":")
        subprocess.run([sys.executable, "-I", P.RECORDER, "--out", os.path.join(CORPUS, "warm.wav"), "--seconds", "4",
                        "--mode", mode, "--volume", vol], stdout=subprocess.DEVNULL)
        os.remove(os.path.join(CORPUS, "warm.wav"))
        for i, s in enumerate(P.SENTENCES[: a.sentences]):
            tag = f"{mode}{vol}_{i}"
            ref, bt, lap = (os.path.join(CORPUS, f"{tag}_{n}.wav") for n in ("ref", "bt", "lap"))
            dur = P.tts(s, ref)
            pb = subprocess.Popen([sys.executable, "-I", P.RECORDER, "--out", bt, "--seconds", f"{dur + 3.5:.1f}",
                                   "--mode", mode, "--volume", vol], stdout=subprocess.DEVNULL)
            pl = subprocess.Popen(["pw-record", "--rate", "16000", "--channels", "1", lap],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1.5)
            subprocess.run(["pw-cat", "--playback", "--volume", str(a.play_volume), ref])
            pb.wait()
            pl.send_signal(signal.SIGINT)
            pl.wait(timeout=10)
            manifest.append({"tag": tag, "setting": spec, "text": s})
            print("captured", tag, flush=True)
    json.dump(manifest, open(os.path.join(CORPUS, "manifest.json"), "w"), indent=1)


def eq(x, rate, gain_db, lo=1000, hi=4000):
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / rate)
    bump = np.zeros_like(f)
    m = (f >= lo) & (f <= hi)
    bump[m] = 0.5 - 0.5 * np.cos(2 * np.pi * (f[m] - lo) / (hi - lo))      # raised cosine, 0 at the edges
    g = 10 ** (gain_db * bump / 20)
    return np.fft.irfft(X * g, len(x))


def preemph(x, a=0.95):
    return np.append(x[0], x[1:] - a * x[:-1])


def offline(a):
    manifest = json.load(open(os.path.join(CORPUS, "manifest.json")))
    variants = {
        "raw": lambda x, r: x,
        "hpf100": lambda x, r: P.process(x, r, 100, False),
        "presence+6dB": lambda x, r: eq(x, r, 6),
        "presence+12dB": lambda x, r: eq(x, r, 12),
        "preemph0.95": lambda x, r: preemph(x),
        "hpf+presence+9dB": lambda x, r: eq(P.process(x, r, 100, False), r, 9),
    }
    res = {}
    for item in manifest:
        text, tag = item["text"], item["tag"]
        x, rate = P.read_wav(os.path.join(CORPUS, f"{tag}_bt.wav"))
        for name, fn in variants.items():
            y = fn(x, rate)
            y = y / (np.abs(y).max() + 1e-9) * 0.9
            res.setdefault((item["setting"], name), []).append(P.wer(text, P.stt_samples(y.astype(np.float32), rate)))
        xl, rl = P.read_wav(os.path.join(CORPUS, f"{tag}_lap.wav"))
        res.setdefault((item["setting"], "LAPTOP"), []).append(P.wer(text, P.stt_samples(xl.astype(np.float32), rl)))
    names = ["LAPTOP"] + list(variants)
    settings = sorted({k[0] for k in res})
    print("mean WER % over the stored corpus (STT model:", a.model, ")")
    print("  " + "setting".ljust(10) + "".join(n.rjust(18) for n in names))
    for s in settings:
        print("  " + s.ljust(10) + "".join(f"{100 * np.mean(res[(s, n)]):18.0f}" for n in names))
    print("  " + "ALL".ljust(10) + "".join(f"{100 * np.mean([w for k, v in res.items() if k[1] == n for w in v]):18.0f}" for n in names))


def rawcapture(a):
    os.makedirs(CORPUS, exist_ok=True)
    man = []
    mode, vol = a.setting.split(":")
    subprocess.run([sys.executable, "-I", P.RECORDER, "--out", os.path.join(CORPUS, "warm.wav"), "--seconds", "4",
                    "--mode", mode, "--volume", vol], stdout=subprocess.DEVNULL)
    os.remove(os.path.join(CORPUS, "warm.wav"))
    for i, s in enumerate(P.SENTENCES[: a.sentences]):
        ref, bt = os.path.join(CORPUS, "ref.wav"), os.path.join(CORPUS, f"raw_{i}.wav")
        rawf = os.path.join(CORPUS, f"raw_{i}.bin")
        dur = P.tts(s, ref)
        pb = subprocess.Popen([sys.executable, "-I", P.RECORDER, "--out", bt, "--seconds", f"{dur + 3.5:.1f}",
                               "--mode", mode, "--volume", vol, "--raw-out", rawf], stdout=subprocess.DEVNULL)
        time.sleep(1.5)
        subprocess.run(["pw-cat", "--playback", "--volume", str(a.play_volume), ref])
        pb.wait()
        os.remove(ref)
        man.append({"i": i, "text": s})
        print("captured raw", i, flush=True)
    json.dump(man, open(os.path.join(CORPUS, "raw_manifest.json"), "w"), indent=1)


def decode_frames(frames, length, channels=1, offset=3):
    import ctypes
    lib = ctypes.CDLL("libopus.so.0")
    lib.opus_decoder_create.restype = ctypes.c_void_p
    lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32, ctypes.POINTER(ctypes.c_int16),
                                ctypes.c_int, ctypes.c_int]
    err = ctypes.c_int(0)
    dec = lib.opus_decoder_create(48000, channels, ctypes.byref(err))
    pcm = (ctypes.c_int16 * (960 * channels))()
    out = []
    for d in frames:
        n = lib.opus_decode(ctypes.c_void_p(dec), bytes(d[offset:offset + length]), length, pcm, 960, 0)
        if n > 0:
            a = np.frombuffer(bytes(pcm), dtype="<i2")[: n * channels].astype(np.float64)
            out.append(a.reshape(-1, channels).mean(axis=1))
    return np.concatenate(out) / 32768.0 if out else np.zeros(480)


def decodevars(a):
    man = json.load(open(os.path.join(CORPUS, "raw_manifest.json")))
    raws = []
    for it in man:
        b = open(os.path.join(CORPUS, f"raw_{it['i']}.bin"), "rb").read()
        raws.append([b[k:k + 78] for k in range(0, len(b), 78)])
    variants = [("L=71 (current)", dict(length=71)), ("L=70", dict(length=70)), ("L=69", dict(length=69)),
                ("L=68", dict(length=68)), ("L=66", dict(length=66)), ("L=64", dict(length=64)),
                ("L=60", dict(length=60)), ("stereo L=71", dict(length=71, channels=2))]
    print("frames per sentence:", [len(r) for r in raws])
    print("mean WER over", len(man), "sentences by decode variant (STT:", a.model, ")")
    for name, kw in variants:
        ws = []
        for it, fr in zip(man, raws):
            x = decode_frames(fr, **kw)
            y = (x / (np.abs(x).max() + 1e-9) * 0.9).astype(np.float32)
            ws.append(P.wer(it["text"], P.stt_samples(y, 48000)))
        print(f"  {name:16s} {100 * np.mean(ws):4.0f}%   per-sentence: " + " ".join(f"{100*w:3.0f}" for w in ws), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture")
    c.add_argument("--settings", default="chat:160,chat:100,asr:100")
    c.add_argument("--sentences", type=int, default=6)
    c.add_argument("--play-volume", type=float, default=0.8)
    r = sub.add_parser("rawcapture")
    r.add_argument("--setting", default="chat:160")
    r.add_argument("--sentences", type=int, default=6)
    r.add_argument("--play-volume", type=float, default=0.8)
    dv = sub.add_parser("decodevars")
    dv.add_argument("--model", default="base.en")
    o = sub.add_parser("offline")
    o.add_argument("--model", default="base.en")
    a = ap.parse_args()
    if a.cmd in ("offline", "decodevars") and a.model != "base.en":
        import faster_whisper
        P._stt = faster_whisper.WhisperModel(a.model, device="cpu", compute_type="int8",
                                             download_root=os.path.join(P.HERE, "models", "whisper"))
    {"capture": capture, "offline": offline, "rawcapture": rawcapture, "decodevars": decodevars}[a.cmd](a)
