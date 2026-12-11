#!/usr/bin/env python3
"""TTS -> laptop speakers -> DualSense mic (Bluetooth) -> STT -> word error rate.

Run with the venv python from this folder:
  .venv/bin/python pipeline.py selftest            # TTS -> STT only, no sound played
  .venv/bin/python pipeline.py loop --modes asr,chat --volumes 60,120 --sentences 2
Recordings are deleted after each run unless --keep is given.
"""
import argparse, os, re, subprocess, sys, time, wave
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
RECORDER = os.path.join(os.path.dirname(HERE), "bt_mic_record.py")
VOICE = os.path.join(HERE, "models", "piper", "en_US-lessac-medium.onnx")
SENTENCES = [
    "The quick brown fox jumps over the lazy dog near the old stone bridge.",
    "Please call Stella and ask her to bring these things with her from the store.",
    "Several thousand people attended the concert on Friday evening despite the rain.",
    "My brother plays the guitar every evening after he finishes his homework.",
    "The train to the city leaves from the far platform in a few minutes.",
    "Remember to water the plants and lock the door before you go to bed.",
]

_voice = _stt = None


def tts(text, path):
    global _voice
    from piper import PiperVoice
    if _voice is None:
        _voice = PiperVoice.load(VOICE)
    with wave.open(path, "wb") as w:
        _voice.synthesize_wav(text, w)
    with wave.open(path) as w:
        return w.getnframes() / w.getframerate()


def stt(path):
    with wave.open(path) as w:
        rate, ch = w.getframerate(), w.getnchannels()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return stt_samples(x, rate)


def stt_samples(x, rate):
    global _stt
    from faster_whisper import WhisperModel
    if _stt is None:
        _stt = WhisperModel("base.en", device="cpu", compute_type="int8",
                            download_root=os.path.join(HERE, "models", "whisper"))
    from math import gcd
    from scipy.signal import resample_poly
    g = gcd(16000, rate)
    x = resample_poly(x, 16000 // g, rate // g).astype(np.float32)
    segs, _ = _stt.transcribe(x, language="en", beam_size=5, vad_filter=False)
    return " ".join(s.text.strip() for s in segs).strip()


def read_wav(path):
    with wave.open(path) as w:
        rate = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64) / 32768
    return x, rate


def process(x, rate, hpf, norm):
    from scipy.signal import butter, sosfiltfilt
    if hpf:
        x = sosfiltfilt(butter(2, hpf, "high", fs=rate, output="sos"), x)
    if norm and np.abs(x).max() > 0:
        x = x / np.abs(x).max() * 0.9
    return x.astype(np.float32)


def words(s):
    return re.sub(r"[^a-z0-9 ]", " ", s.lower().replace("-", " ")).split()


def wer(ref, hyp):
    r, h = words(ref), words(hyp)
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev = cur
    return d[len(h)] / max(1, len(r))


def wav_stats(path):
    with wave.open(path) as w:
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(float) / 32768
    return (np.abs(x).max(), int((np.abs(x) > 0.99).sum()), 100 * float((x == 0).mean()),
            20 * np.log10(np.sqrt((x ** 2).mean()) + 1e-9))


def selftest():
    os.makedirs(OUT, exist_ok=True)
    for s in SENTENCES:
        p = os.path.join(OUT, "tts.wav")
        dur = tts(s, p)
        hyp = stt(p)
        print(f"[{dur:4.1f}s] WER {100 * wer(s, hyp):3.0f}%  | {hyp}")
    os.remove(p)


def run_round(sentence, mode, vol, play_volume, keep):
    ref = os.path.join(OUT, "ref.wav")
    rec = os.path.join(OUT, f"rec_{mode}_{vol}.wav")
    dur = tts(sentence, ref)
    secs = dur + 3.0
    cmd = [sys.executable, "-I", RECORDER, "--out", rec, "--seconds", f"{secs:.1f}",
           "--mode", mode, "--volume", str(vol)]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    time.sleep(1.5)                                    # recorder's mic start-up + drain
    subprocess.run(["pw-cat", "--playback", "--volume", str(play_volume), ref])
    log = p.communicate()[0].strip().splitlines()[-1]
    hyp = stt(rec)
    peak, clipped, zero, rms = wav_stats(rec)
    result = (wer(sentence, hyp), hyp, peak, clipped, zero, rms, log)
    if not keep:
        os.remove(rec)
    os.remove(ref)
    return result


def loop(a):
    os.makedirs(OUT, exist_ok=True)
    rows = []
    for mode in a.modes.split(","):
        for vol in [int(v) for v in a.volumes.split(",")]:
            ws = []
            # Warm-up: apply the settings and let the controller's mic settle (the first round after
            # a mode/volume change came out as silence).
            subprocess.run([sys.executable, "-I", RECORDER, "--out", os.path.join(OUT, "warm.wav"),
                            "--seconds", str(a.warmup), "--mode", mode, "--volume", str(vol)],
                           stdout=subprocess.DEVNULL)
            os.remove(os.path.join(OUT, "warm.wav"))
            for s in SENTENCES[: a.sentences]:
                w, hyp, peak, clipped, zero, rms, log = run_round(s, mode, vol, a.play_volume, a.keep)
                ws.append(w)
                print(f"  mode={mode:4s} vol={vol:3d} WER {100*w:3.0f}% peak={peak:.2f} clipped={clipped} "
                      f"zeros={zero:3.0f}% rms={rms:5.1f}dB | {hyp}", flush=True)
            rows.append((mode, vol, 100 * float(np.mean(ws))))
    print("\nsummary (mean WER, lower is better):")
    for mode, vol, w in rows:
        print(f"  mode={mode:4s} vol={vol:3d}  WER {w:3.0f}%")


def run_compare(sentence, mode, vol, play_volume, laptop_gain=None):
    import signal
    ref = os.path.join(OUT, "ref.wav")
    bt = os.path.join(OUT, "bt.wav")
    lap = os.path.join(OUT, "lap.wav")
    dur = tts(sentence, ref)
    secs = dur + 3.5
    pb = subprocess.Popen([sys.executable, "-I", RECORDER, "--out", bt, "--seconds", f"{secs:.1f}",
                           "--mode", mode, "--volume", str(vol)], stdout=subprocess.DEVNULL)
    pl = subprocess.Popen(["pw-record", "--rate", "16000", "--channels", "1", lap],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    subprocess.run(["pw-cat", "--playback", "--volume", str(play_volume), ref])
    pb.wait()
    pl.send_signal(signal.SIGINT)
    pl.wait(timeout=10)
    out = {"lap": wer(sentence, stt(lap))}
    x, rate = read_wav(bt)
    peak, clipped, zero, rms = wav_stats(bt)
    for name, hpf, norm in (("raw", 0, False), ("norm", 0, True), ("hpf+norm", 100, True)):
        out[name] = wer(sentence, stt_samples(process(x, rate, hpf, norm), rate))
    for p in (ref, bt, lap):
        os.remove(p)
    return out, (peak, clipped, zero, rms)


def compare(a):
    os.makedirs(OUT, exist_ok=True)
    table = []
    for spec in a.settings.split(","):
        mode, vol = spec.split(":")
        subprocess.run([sys.executable, "-I", RECORDER, "--out", os.path.join(OUT, "warm.wav"), "--seconds", "4",
                        "--mode", mode, "--volume", vol], stdout=subprocess.DEVNULL)
        os.remove(os.path.join(OUT, "warm.wav"))
        acc = {k: [] for k in ("lap", "raw", "norm", "hpf+norm")}
        for s in SENTENCES[: a.sentences]:
            o, st = run_compare(s, mode, int(vol), a.play_volume)
            for k in acc:
                acc[k].append(o[k])
            print(f"  {mode}:{vol:>3s} laptop {100*o['lap']:3.0f}% | controller raw {100*o['raw']:3.0f}% "
                  f"norm {100*o['norm']:3.0f}% hpf+norm {100*o['hpf+norm']:3.0f}% | peak={st[0]:.2f} "
                  f"clip={st[1]} zeros={st[2]:.0f}% rms={st[3]:.1f}dB", flush=True)
        table.append((spec, {k: 100 * float(np.mean(v)) for k, v in acc.items()}))
    print("\nmean WER %  (laptop mic is the control; same sentences, same sound)")
    print("  setting      laptop   raw   norm   hpf+norm")
    for spec, m in table:
        print(f"  {spec:10s}  {m['lap']:5.0f}  {m['raw']:5.0f}  {m['norm']:5.0f}  {m['hpf+norm']:7.0f}")


PLAYER = os.path.join(os.path.dirname(HERE), "bt_speaker_play.py")


def run_speaker_round(sentence, speed, interval, amp, keep, route):
    """TTS -> DualSense speaker over Bluetooth -> laptop mic -> STT."""
    import signal
    ref = os.path.join(OUT, "ref.wav")
    rec = os.path.join(OUT, f"spk_{speed}_{interval}.wav")
    dur = tts(sentence, ref)
    r = subprocess.Popen(["pw-record", "--rate", "16000", "--channels", "1", rec],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.0)
    cmd = ["/usr/bin/python3", "-I", PLAYER, ref, "--speed", str(speed), "--interval", str(interval),
           "--amp", str(amp)] + (["--headphone"] if route == "headphone" else [])
    sent = subprocess.run(cmd, capture_output=True, text=True)
    time.sleep(1.5)
    r.send_signal(signal.SIGINT)
    r.wait(timeout=10)
    if sent.returncode:
        print("  sender failed:", sent.stderr.strip()[-200:])
    hyp = stt(rec)
    peak, clipped, zero, rms = wav_stats(rec)
    result = (wer(sentence, hyp), hyp, peak, rms)
    if not keep:
        os.remove(rec)
    os.remove(ref)
    return result


def speakerloop(a):
    os.makedirs(OUT, exist_ok=True)
    route = a.route
    subprocess.run(["dualsensectl", "speaker", "internal" if route == "speaker" else "headphone"])
    subprocess.run(["dualsensectl", "volume", str(a.volume)])
    subprocess.run(["dualsensectl", "microphone", "off"])
    rows = []
    for v in a.variants.split(","):
        speed, interval = (float(p) for p in v.split("@"))
        ws = []
        for s in SENTENCES[: a.sentences]:
            w, hyp, peak, rms = run_speaker_round(s, speed, interval, a.amp, a.keep, route)
            ws.append(w)
            print(f"  speed={speed} interval={interval} WER {100*w:3.0f}% mic_peak={peak:.2f} rms={rms:5.1f}dB | {hyp}",
                  flush=True)
        rows.append((speed, interval, 100 * float(np.mean(ws))))
    print("\nsummary (mean WER, lower is better):")
    for speed, interval, w in rows:
        print(f"  speed={speed} interval={interval}  WER {w:3.0f}%")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("selftest")
    cp = sub.add_parser("compare")
    cp.add_argument("--settings", default="chat:160")
    cp.add_argument("--sentences", type=int, default=6)
    cp.add_argument("--play-volume", type=float, default=0.8)
    sp = sub.add_parser("speakerloop")
    sp.add_argument("--variants", default="1.0@21.333,1.0667@21.333")
    sp.add_argument("--sentences", type=int, default=3)
    sp.add_argument("--amp", type=float, default=0.6)
    sp.add_argument("--volume", type=int, default=200)
    sp.add_argument("--route", choices=["speaker", "headphone"], default="speaker")
    sp.add_argument("--keep", action="store_true")
    lp = sub.add_parser("loop")
    lp.add_argument("--modes", default="asr")
    lp.add_argument("--volumes", default="60")
    lp.add_argument("--sentences", type=int, default=2)
    lp.add_argument("--play-volume", type=float, default=0.8)
    lp.add_argument("--warmup", type=float, default=5.0, help="seconds of mic warm-up per setting")
    lp.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    {"selftest": lambda: selftest(), "loop": lambda: loop(a), "speakerloop": lambda: speakerloop(a), "compare": lambda: compare(a)}[a.cmd]()
