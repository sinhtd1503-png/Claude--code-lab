"""Giọng mẫu: read topic-3 texts in the voice of a sample recording (voice cloning), locally on the CPU.

Engine: VieNeu-TTS v3 Turbo (`pip install vieneu`; code and weights Apache-2.0, generated audio usable commercially;
torch-free ONNX on CPU, ~2× real time). The model is downloaded on first use into HF_HOME (data/hf_cache in Docker).

Rules (enforced by the worker): a sample is only used after the owner confirms that the speaker is themself or has
agreed to the channel using their voice; the confirmation is stored with the sample. Never clone a voice without
that consent (VieNeu's own terms say the same).

From the sample we keep:
  • a clean reference clip of ≤ 8 s of speech (what the model copies the timbre from),
  • the speaker's own pauses (short = between phrases, long = between sentences), used instead of the template's,
  • median pitch and loudness, for the report.
"""
from __future__ import annotations

import importlib.util
import logging
import subprocess
import threading
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

SR = 24000            # analysis rate
REF_MAX, REF_MIN = 8.0, 3.0
_LOCK = threading.Lock()
_MODEL: dict = {}     # {"tts": Vieneu, "voices": {id: ref path}}


def available() -> bool:
    return importlib.util.find_spec("vieneu") is not None


# ---------------------------------------------------------------- analysing the sample

def _pcm(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le",
                          "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def segments(x: np.ndarray, below_peak_db: float = 40.0, min_gap: float = 0.12) -> list[tuple[float, float]]:
    """Speech segments (start, end) in seconds: 10 ms RMS above peak − `below_peak_db`, gaps < `min_gap` bridged."""
    hop = int(0.01 * SR)
    if x.size < hop * 5:
        return []
    n = x.size // hop
    rms = np.sqrt(np.mean(x[:n * hop].astype(np.float64).reshape(n, hop) ** 2, axis=1))
    thr = max(1e-4, float(np.percentile(rms, 99)) * 10 ** (-below_peak_db / 20))
    loud = rms > thr
    segs: list[list[float]] = []
    for i, on in enumerate(loud):
        if not on:
            continue
        t = i * hop / SR
        if segs and t - segs[-1][1] < min_gap:
            segs[-1][1] = t + hop / SR
        else:
            segs.append([t, t + hop / SR])
    return [(round(a, 3), round(b, 3)) for a, b in segs if b - a >= 0.06]


def measure_pauses(segs: list[tuple[float, float]]) -> dict | None:
    """The speaker's own pauses: short ones (between phrases) and long ones (between sentences). None when the
    sample has too few pauses to tell."""
    gaps = sorted(b[0] - a[1] for a, b in zip(segs, segs[1:]) if 0.12 <= b[0] - a[1] <= 2.5)
    if len(gaps) < 3:
        return None
    phrase = float(np.percentile(gaps, 30))
    sentence = float(np.percentile(gaps, 85))
    phrase = max(0.12, min(0.6, phrase))
    sentence = max(phrase + 0.08, min(1.5, sentence))
    return {"phrase": round(phrase, 3), "sentence": round(sentence, 3), "count": len(gaps)}


def best_window(segs: list[tuple[float, float]]) -> tuple[float, float] | None:
    """The stretch with the most speech that fits REF_MAX seconds, starting and ending at a pause."""
    best, score = None, 0.0
    for i in range(len(segs)):
        speech, j = 0.0, i
        while j < len(segs) and segs[j][1] - segs[i][0] <= REF_MAX:
            speech += segs[j][1] - segs[j][0]
            j += 1
        if j > i and speech > score:
            best, score = (segs[i][0], segs[j - 1][1]), speech
    if best is None and segs:  # one long breathless segment: take its first REF_MAX seconds
        best, score = (segs[0][0], min(segs[0][1], segs[0][0] + REF_MAX)), min(segs[0][1] - segs[0][0], REF_MAX)
    return best if score >= REF_MIN else None


def analyse(src: Path, outdir: Path) -> dict:
    """Sample file → reference clip + measurements. Raises ValueError (Vietnamese message) when unusable."""
    from . import voicematch
    outdir.mkdir(parents=True, exist_ok=True)
    try:
        x = _pcm(src)
    except subprocess.CalledProcessError:
        raise ValueError("Không đọc được file âm thanh này. Hãy gửi mp3, m4a, wav hoặc tin nhắn thoại.")
    dur = x.size / SR
    segs = segments(x)
    speech = sum(b - a for a, b in segs)
    if speech < REF_MIN:
        raise ValueError(f"File mẫu có quá ít tiếng nói ({speech:.1f} giây). Cần ít nhất {REF_MIN:.0f} giây nói rõ, "
                         "tốt nhất 10–30 giây đọc chậm rãi, phòng yên tĩnh.")
    win = best_window(segs)
    if not win:
        raise ValueError("Không tìm được đoạn nói liền mạch đủ dài trong file mẫu.")
    a, b = max(0.0, win[0] - 0.05), min(dur, win[1] + 0.12)
    ref = outdir / "ref.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(src), "-vn",
                    "-ac", "1", "-ar", "24000", "-af", "afade=t=in:d=0.02,areverse,afade=t=in:d=0.05,areverse",
                    str(ref)], check=True)
    m = voicematch.measure(ref, 0.0, b - a) or {}
    clip = (sum(min(e, b) - max(s, a) for s, e in segs if e > a and s < b))
    return {"ref": ref.name, "duration": round(dur, 2), "speech": round(speech, 2), "ref_sec": round(b - a, 2),
            "ref_speech": round(clip, 2), "pauses": measure_pauses(segs),
            "f0": round(m["f0"], 1) if m.get("f0") else None, "db": round(m["db"], 1) if m.get("db") else None}


# ---------------------------------------------------------------- synthesis

def _model(precision: str = "fp32"):
    if "tts" not in _MODEL:
        if not available():
            raise RuntimeError("Chưa cài VieNeu-TTS (pip install vieneu) — cập nhật VPS bằng lệnh đầu TIEN_DO.md.")
        from vieneu import Vieneu
        log.info("Giọng mẫu: nạp VieNeu-TTS (%s)…", precision)
        _MODEL["tts"] = Vieneu(precision=precision) if precision != "fp32" else Vieneu()
        _MODEL["voices"] = {}
    return _MODEL["tts"]


def _write_wav(path: Path, audio, sr: int) -> None:
    y = np.asarray(audio, dtype=np.float32).reshape(-1)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((np.clip(y, -1, 1) * 32767).astype("<i2").tobytes())


def synth(text: str, voice_id: str, ref: Path, out: Path, precision: str = "fp32") -> Path:
    """One phrase in the sample's voice → WAV (the model's own silences are trimmed by the caller)."""
    with _LOCK:  # one model, one synthesis at a time
        tts = _model(precision)
        key = f"giongmau_{voice_id}"
        if _MODEL["voices"].get(key) != str(ref):
            try:
                tts.add_voice(key, str(ref))          # denoise + speaker profile, once per process
                _MODEL["voices"][key] = str(ref)
            except Exception as e:  # older/newer SDK without add_voice: pass the clip on every call
                log.warning("VieNeu add_voice lỗi (%s) — dùng ref_audio trực tiếp", e)
                _MODEL["voices"][key] = None
        if _MODEL["voices"].get(key):
            audio = tts.infer(text, voice=key)
        else:
            audio = tts.infer(text, ref_audio=str(ref))
        out = out.with_suffix(".wav")
        if hasattr(tts, "save"):
            tts.save(audio, str(out))
        else:
            _write_wav(out, audio, int(getattr(tts, "sample_rate", 48000)))
    if not out.is_file() or out.stat().st_size < 1000:
        raise RuntimeError("VieNeu-TTS không trả về âm thanh")
    return out


def unload(voice_id: str | None = None) -> None:
    """Forget a deleted voice (or everything)."""
    if voice_id is None:
        _MODEL.clear()
        return
    key = f"giongmau_{voice_id}"
    tts = _MODEL.get("tts")
    if tts is not None and key in _MODEL.get("voices", {}):
        try:
            tts.remove_voice(key)
        except Exception:
            pass
        _MODEL["voices"].pop(key, None)
