"""Khuôn đọc (reading template) for topic 3 – "Những lời răn dạy".

It shapes only the DELIVERY of our own TTS voice: rhythm, phrasing, pauses, intonation and tone colour. It never
clones anybody's voice. Config: `topics.loiday.style` in config.yaml (missing keys fall back to DEFAULTS).

How a reading is made:
  1. every sentence is cut into phrases ("vế") of ~6–8 syllables: the writer marks them with " | " (doc_phrases),
     otherwise they are cut at commas and then evenly;
  2. EACH phrase is read on its own (edge-tts: the first two sentences slower, the first phrase of every sentence a
     little higher so the sentence opens and then settles; Gemini TTS / ElevenLabs: the described voice `voice_en`);
  3. the phrases are trimmed to their spoken words, sped up / slowed down a little (pitch kept) so the measured pace
     matches `intro_speed_syl_per_s` / `speed_syl_per_s`, and joined with exact silences (pause_*);
  4. the voice is polished (EQ, light compression, loudness -16 LUFS / LRA 3) and every word timing is moved onto
     the new timeline, so subtitles (and karaoke word timings) follow the voice.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import re
import subprocess
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np

from .video import TTSUnavailable, _duration, _run

log = logging.getLogger(__name__)

SR = 48000          # working rate (edge-tts/Gemini speak at 24 kHz, VieNeu at 48 kHz: keep the full band)
OUT_SR = 48000
PAD = 0.04          # kept around each phrase's first/last word (breath of the consonants); counted inside the pause
FADE = 0.008
MAX_CUE_WORDS = 8
EDGE_GAP = 0.3      # seconds between two edge-tts requests (Microsoft drops bursts of requests)
CACHE_KEEP = 400    # shared cache (samples, previews): newest files kept
_sleep = time.sleep  # tests replace it

DEFAULTS: dict = {
    "enabled": True,
    "pitch_hz_median": 108,          # target median pitch of the default (male) voice
    "pitch_fit": True,               # pull the median pitch towards it (only for the default edge voice, ±2 semitones)
    "speed_syl_per_s": 4.2,          # pace while speaking (syllables per second, pauses excluded)
    "intro_speed_syl_per_s": 3.2,    # the first `intro_sentences` sentences: slower, leading the listener in
    "intro_sentences": 2,
    "speed_fit": True,               # stretch each part (pitch kept) so the measured pace matches the target
    "speed_fit_tolerance": 0.04,
    "phrase_syllables": [6, 8],
    "pause_phrase": 0.25,            # between phrases of one sentence
    "pause_sentence": 0.4,           # between sentences
    "pause_before_closing": 1.0,     # before the closing sentence
    "contour": {"head_up_semitones": 1.5, "tail": "fall"},
    # edge-tts: pitch = the chosen voice's pitch (default -10Hz); rates below are for the default voice, a voice
    # picked slower/faster than `voice_rate_ref_pct` (the default voice's own rate) moves both by the difference
    "edge": {"voice": "vi-VN-NamMinhNeural", "pitch_hz": -10, "intro_rate_pct": -25, "rate_pct": -15,
             "head_pitch_up_hz": 8, "voice_rate_ref_pct": None,
             # "sentence": one edge-tts request per sentence, cut into phrases at the word boundaries (2–3× fewer
             # requests; the opening phrase is raised afterwards); "phrase": one request per phrase
             "request": "sentence"},
    "timbre": "trầm ấm, sát micro",
    "loudness_lufs": -16.0, "lra": 3.0, "true_peak": -1.5,
    "music_below_voice_db": 15,      # music bed 14–16 dB under the voice (ducking as usual)
    "voice_en": ("Read in Vietnamese with a Northern accent. A warm, deep, close-to-the-microphone male voice of a "
                 "man who has lived a long life; calm and unhurried, short phrases, gentle pauses, each phrase "
                 "opening slightly higher and settling down at its end."),
    # giọng mẫu (engine "clone", voice copied from a sample recording): keep it as recorded
    "clone": {"keep_pace": True,           # the speaker's own pace, no stretching to the template's speeds
              "pauses_from_sample": True,  # pauses measured in the sample instead of pause_phrase/pause_sentence
              "eq": False,                 # no EQ / compression: only the loudness is set (-16 LUFS, peak-limited)
              "precision": "fp32"},        # VieNeu on CPU: fp32, or int8 (faster, needs a VNNI CPU)
    "sample_lines": ["Có những điều | ta chỉ hiểu ra | khi đã đi qua năm tháng.",
                     "Như bát cơm mẹ để phần, | vẫn còn ấm | mỗi lần ta về muộn."],
}

WORD_RE = re.compile(r"\w", re.UNICODE)

# ---------------------------------------------------------------- tone layers (phương án giọng, chosen on Telegram)
# Every level is applied where the template cannot undo it: speed moves the template's target pace, depth is a pitch
# shift AFTER the template's own pitch fit, loudness moves the voice (and keeps the music where it was), rasp is
# added to the joined voice, stress changes how much each sentence opens, pause scales every silence.
LAYERS: dict = {
    "speed": {"label": "⏩ Tốc độ", "levels": {"cham": ("Chậm", 0.85), "vua": ("Vừa", 1.0), "nhanh": ("Nhanh", 1.12)}},
    "loud": {"label": "🔊 Độ lớn", "levels": {"nho": ("Nhỏ nhẹ", -4.0), "vua": ("Vừa", 0.0), "lon": ("To rõ", 3.0)}},
    "depth": {"label": "🎚 Độ trầm", "levels": {"cao": ("Cao", 1.5), "vua": ("Vừa", 0.0), "tram": ("Trầm", -1.5),
                                               "sau": ("Rất trầm", -3.0)}},
    "rasp": {"label": "🪵 Độ khàn", "levels": {"trong": ("Trong", 0), "hoi": ("Hơi khàn", 1), "khan": ("Khàn", 2)}},
    "stress": {"label": "💥 Nhấn giọng", "levels": {"deu": ("Đều đều", 0), "vua": ("Vừa", 1), "manh": ("Nhấn mạnh", 2)}},
    "pause": {"label": "⏸ Ngắt nghỉ", "levels": {"ngan": ("Ngắn", 0.75), "vua": ("Vừa", 1.0), "dai": ("Dài", 1.4)}},
}
TONE_DEFAULT = {"speed": "vua", "loud": "vua", "depth": "vua", "rasp": "trong", "stress": "vua", "pause": "vua"}


def tone(t: dict | None) -> dict:
    """Every layer with a valid level (unknown layers / levels → the default level)."""
    t = t or {}
    return {k: (t.get(k) if t.get(k) in LAYERS[k]["levels"] else TONE_DEFAULT[k]) for k in LAYERS}


def tone_value(t: dict | None, layer: str):
    return LAYERS[layer]["levels"][tone(t)[layer]][1]


def tone_label(t: dict | None, only_changed: bool = False) -> str:
    t = tone(t)
    parts = [f"{LAYERS[k]['label'].split(' ', 1)[1]}: {LAYERS[k]['levels'][v][0].lower()}" for k, v in t.items()
             if not only_changed or v != TONE_DEFAULT[k]]
    return ", ".join(parts)


def _apply_tone(s: dict, t: dict | None) -> dict:
    t = tone(t)
    k = float(tone_value(t, "speed"))
    s["speed_syl_per_s"] = round(float(s["speed_syl_per_s"]) * k, 3)
    s["intro_speed_syl_per_s"] = round(float(s["intro_speed_syl_per_s"]) * k, 3)
    pct = int(round((k - 1) * 100))  # edge-tts reads nearer the new pace, so the fit stretches less
    if s["edge"].get("voice_rate_ref_pct") is None:  # the voice's own rate is measured against the template's rate
        s["edge"]["voice_rate_ref_pct"] = int(s["edge"]["rate_pct"])
    s["edge"]["rate_pct"] = int(s["edge"]["rate_pct"]) + pct
    s["edge"]["intro_rate_pct"] = int(s["edge"]["intro_rate_pct"]) + pct
    s["tempo_scale"] = k  # voices that keep their own pace (giọng mẫu): stretched by this instead
    d = float(tone_value(t, "loud"))
    s["loudness_lufs"] = float(s["loudness_lufs"]) + d
    s["music_below_voice_db"] = float(s["music_below_voice_db"]) + d  # the music stays where it was
    st = float(tone_value(t, "depth"))
    s["tone_semitones"] = st
    s["tone_bass_db"] = max(-1.5, min(2.5, -0.8 * st))  # a deeper voice also gets a little more chest
    s["rasp"] = int(tone_value(t, "rasp"))
    lv = int(tone_value(t, "stress"))
    up = int(s["edge"]["head_pitch_up_hz"])
    s["edge"]["head_pitch_up_hz"] = (0, up, 2 * up)[lv]
    s["head_gain_db"] = (0.0, 0.0, 5.0)[lv]           # the opening phrase louder (≈ +2 dB after the compressor)
    s["head_semitones"] = (0.0, 0.0, 1.0)[lv]         # voices without a pitch knob: the opening phrase shifted up
    s["stress"] = lv
    s["tone_pause"] = float(tone_value(t, "pause"))
    s["tone"] = t
    return s


# ---------------------------------------------------------------- settings

def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def settings(style: dict | None = None, tweaks: dict | None = None, tone: dict | None = None) -> dict:
    """config `loiday.style` on top of DEFAULTS, then the owner's quick tweaks from /giongdoc:
    pitch_shift_hz (added to the voice's pitch), rate_shift_pct (added to both rates), pause_scale (× every pause),
    then the voice's tone layers (LAYERS: speed, loudness, depth, rasp, stress, pauses)."""
    s = _merge(DEFAULTS, style or {})
    t = tweaks or {}
    s["pitch_shift_hz"] = int(t.get("pitch_shift_hz", 0))
    s["rate_shift_pct"] = int(t.get("rate_shift_pct", 0))
    s["pause_scale"] = max(0.4, min(2.5, float(t.get("pause_scale", 1.0))))
    return _apply_tone(s, tone)


def for_voice(s: dict, voice: dict | None) -> dict:
    """The pace this voice asks for: a voice (or a /giongdoc rate tweak) slower / faster than the template's own rate
    moves the target pace by as much — otherwise the pace fit would stretch it straight back."""
    voice = voice or {}
    edge = s["edge"]
    ref = int(edge["voice_rate_ref_pct"])
    own = _int(voice.get("rate"), ref) - ref if not voice.get("engine") else 0
    shift = own + int(s.get("rate_shift_pct", 0))
    if not shift:
        return s
    s = copy.deepcopy(s)
    for key, rate in (("speed_syl_per_s", "rate_pct"), ("intro_speed_syl_per_s", "intro_rate_pct")):
        base = 100.0 + int(edge[rate])
        s[key] = round(float(s[key]) * max(0.5, (base + shift) / max(1.0, base)), 3)
    return s


def pauses(s: dict) -> dict:
    k = s.get("pause_scale", 1.0) * float(s.get("tone_pause", 1.0))
    return {"phrase": float(s["pause_phrase"]) * k, "sentence": float(s["pause_sentence"]) * k,
            "closing": float(s["pause_before_closing"]) * k}


# ---------------------------------------------------------------- text → phrases

def syllables(text: str) -> int:
    """Vietnamese is written one syllable per word: count the tokens that hold a letter or digit."""
    return sum(1 for tok in text.split() if WORD_RE.search(tok))


def clean(text: str) -> str:
    """The text as spoken/shown: phrase marks removed, spaces normalised."""
    return " ".join(text.replace("|", " ").split())


def split_phrases(text: str, lo: int = 6, hi: int = 8) -> list[str]:
    """One sentence → phrases. Writer marks (" | ") win; otherwise cut after , ; : and split long pieces evenly."""
    if "|" in text:
        return [p for p in (" ".join(x.split()) for x in text.split("|")) if syllables(p)]
    toks = text.split()
    pieces, cur = [], []
    for t in toks:
        cur.append(t)
        if re.search(r"[,;:]$", t):
            pieces.append(cur)
            cur = []
    if cur:
        pieces.append(cur)
    out: list[list[str]] = []
    for p in pieces:
        n = syllables(" ".join(p))
        if n > hi + 1:  # long piece → k even parts of about (lo+hi)/2 syllables
            k = max(2, round(n / ((lo + hi) / 2)))
            size = math.ceil(len(p) / k)
            out += [p[i:i + size] for i in range(0, len(p), size)]
        else:
            out.append(p)
    merged: list[list[str]] = []  # a very short bit (≤ 3) joins its neighbour when the result still fits
    for p in out:
        if merged and (syllables(" ".join(p)) <= 3 or syllables(" ".join(merged[-1])) <= 3) \
                and syllables(" ".join(merged[-1] + p)) <= hi + 2:
            merged[-1] += p
        else:
            merged.append(p)
    return [" ".join(p) for p in merged if p]


def plan(lines: list[str], s: dict, voice: dict | None = None) -> list[dict]:
    """Every phrase with how to read it and the silence after it.
    → [{"sentence", "index", "text", "syl", "intro", "head", "rate", "pitch", "pause"}]"""
    voice = voice or {}
    lo, hi = (list(s.get("phrase_syllables") or [6, 8]) + [6, 8])[:2]
    edge = s["edge"]
    ref = edge.get("voice_rate_ref_pct")
    ref = int(edge["rate_pct"]) if ref is None else int(ref)
    shift = _int(voice.get("rate"), ref) - ref + int(s.get("rate_shift_pct", 0))
    base_pitch = _int(voice.get("pitch"), edge["pitch_hz"]) + int(s.get("pitch_shift_hz", 0))
    p = pauses(s)
    n_intro = int(s.get("intro_sentences", 2))
    out = []
    sentences = [split_phrases(ln, int(lo), int(hi)) for ln in lines]
    sentences = [ph for ph in sentences if ph]
    for i, phrases in enumerate(sentences):
        intro = i < n_intro
        rate = int(edge["intro_rate_pct"] if intro else edge["rate_pct"]) + shift
        for j, text in enumerate(phrases):
            head = j == 0 and len(phrases) > 1
            if j < len(phrases) - 1:
                pause = p["phrase"]
            elif i == len(sentences) - 1:
                pause = 0.0
            elif i == len(sentences) - 2 and len(sentences) > 2:
                pause = p["closing"]
            else:
                pause = p["sentence"]
            out.append({"sentence": i, "index": j, "text": text, "syl": syllables(text), "intro": intro,
                        "head": head, "rate": max(-50, min(50, rate)),
                        "pitch": base_pitch + (int(edge["head_pitch_up_hz"]) if head else 0), "pause": round(pause, 3)})
    return out


def _int(v, default) -> int:
    m = re.search(r"[+-]?\d+", str(v)) if v is not None else None
    return int(m.group()) if m else int(default)


def length_budget(target_sec: float, s: dict, lead_tail: float = 2.7) -> dict:
    """How much text fits a video of `target_sec` with this template (sentences of ~2.5 phrases, 2 slow ones first,
    a longer pause before the closing one). `lead_tail` = the cover text before the voice + the breath after it."""
    lo, hi = (list(s.get("phrase_syllables") or [6, 8]) + [6, 8])[:2]
    p = pauses(s)
    per_phrase, n_ph = (lo + hi) / 2, 2.5
    syl = per_phrase * n_ph
    gaps = (n_ph - 1) * p["phrase"] + p["sentence"]
    t_intro = syl / float(s["intro_speed_syl_per_s"]) + gaps
    t_body = syl / float(s["speed_syl_per_s"]) + gaps
    n_intro = int(s.get("intro_sentences", 2))
    avail = max(8.0, float(target_sec) - lead_tail - (p["closing"] - p["sentence"]))
    n = n_intro + max(1.0, (avail - n_intro * t_intro) / t_body) if avail > n_intro * t_intro else avail / t_intro
    n = max(3, int(round(n)))
    total = int(round(n * syl))
    return {"sentences_min": max(3, n - 1), "sentences_max": n + 1, "syllables_min": int(total * 0.9),
            "syllables_max": int(total * 1.05), "phrase_syllables": (int(lo), int(hi))}


def doc_line(text: str, marked: str | None) -> str | None:
    """The writer's phrase-marked copy of a line, if it really is the same line (same letters); else None."""
    from .audio import _norm
    if not marked or "|" not in marked:
        return None
    return " ".join(marked.split()) if _norm(clean(marked)) == _norm(text) else None


def reading_lines(script: dict) -> list[str]:
    """The lines to read, with the writer's phrase marks when there are some."""
    return [s.get("doc") or s["narration"] for s in script.get("scenes") or [] if s.get("narration", "").strip()]


def expected_duration(phrases: list[dict], s: dict) -> float:
    """What the template asks for: speech at the target paces + every pause."""
    t = 0.0
    for ph in phrases:
        t += ph["syl"] / float(s["intro_speed_syl_per_s"] if ph["intro"] else s["speed_syl_per_s"]) + ph["pause"]
    return t


# ---------------------------------------------------------------- synthesis of one phrase

def _tts_text(text: str) -> str:
    """Spoken form: a full stop at the end so every phrase settles down (falling tail)."""
    t = text.strip().rstrip(",;:")
    return t if re.search(r"[.!?…]$", t) else t + "."


def edge_phrase(text: str, voice: str, rate: int, pitch: int, out: Path) -> tuple[Path, list[dict]]:
    """edge-tts, one phrase (already in spoken form) → (mp3, word boundaries in seconds)."""
    from . import audio
    words = audio._tts_words(text, voice, f"{rate:+d}%", out, f"{pitch:+d}Hz")
    return out, words


def _decode(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def _audible(x: np.ndarray, below_peak_db: float = 45.0) -> tuple[float, float]:
    """(first, last) moment with sound: 5 ms RMS above the peak level − `below_peak_db`."""
    n = int(0.005 * SR)
    if x.size < n:
        return 0.0, x.size / SR
    rms = np.sqrt(np.convolve(x.astype(np.float64) ** 2, np.ones(n) / n, mode="same"))
    thr = max(1e-5, float(rms.max()) * 10 ** (-below_peak_db / 20))
    idx = np.flatnonzero(rms > thr)
    if not idx.size:
        return 0.0, x.size / SR
    return max(0.0, (idx[0] - n / 2) / SR), min(x.size / SR, (idx[-1] + n / 2) / SR)


def _stretch(x: np.ndarray, factor: float) -> np.ndarray:
    """Speed × factor with the pitch kept (ffmpeg atempo)."""
    if abs(factor - 1.0) < 1e-3 or x.size == 0:
        return x
    p = subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-",
                        "-af", f"atempo={factor:.5f}", "-f", "f32le", "-"], input=x.tobytes(), capture_output=True,
                       check=True)
    return np.frombuffer(p.stdout, dtype=np.float32).copy()


def _pitch(x: np.ndarray, semitones: float) -> np.ndarray:
    """Pitch × 2^(semitones/12), length and formants kept (ffmpeg rubberband)."""
    if abs(semitones) < 1e-3 or x.size == 0:
        return x
    p = subprocess.run(["ffmpeg", "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-",
                        "-af", f"rubberband=pitch={2 ** (semitones / 12):.5f}:formant=preserved", "-f", "f32le", "-"],
                       input=x.tobytes(), capture_output=True, check=True)
    y = np.frombuffer(p.stdout, dtype=np.float32).copy()
    return np.pad(y, (0, max(0, x.size - y.size)))[:x.size]


def _box(x: np.ndarray, n: int) -> np.ndarray:
    """Moving average over n samples (centered), O(len)."""
    n = max(1, int(n))
    c = np.cumsum(np.concatenate([np.zeros(1), x.astype(np.float64)]))
    k = np.arange(x.size)
    a, b = np.clip(k - n // 2, 0, x.size), np.clip(k + n - n // 2, 0, x.size)
    return ((c[b] - c[a]) / np.maximum(1, b - a)).astype(np.float32)


def _band(x: np.ndarray, lo: float, hi: float) -> np.ndarray:
    f = np.fft.rfftfreq(x.size, 1 / SR)
    X = np.fft.rfft(x)
    X[(f < lo) | (f > hi)] = 0
    return np.fft.irfft(X, x.size).astype(np.float32)


RASP = {1: {"breath": 0.22, "rough": 0.25, "drive": 2.0}, 2: {"breath": 0.42, "rough": 0.45, "drive": 3.2}}


def roughen(x: np.ndarray, level: int) -> np.ndarray:
    """Độ khàn: an older, husky voice. Air (band-passed noise following the voice's own loudness), a fast irregular
    flutter of the amplitude (rough / gravelly) and soft saturation (more harmonics). Silences stay silent."""
    if level <= 0 or x.size < SR // 10:
        return x
    c = RASP[min(2, level)]
    rng = np.random.default_rng(1503)
    env = _box(np.abs(x), int(0.01 * SR))
    peak = float(np.max(np.abs(x))) or 1.0
    noise = _band(rng.standard_normal(x.size).astype(np.float32), 1200, 6500)
    noise /= float(np.sqrt(np.mean(noise ** 2))) or 1.0
    flutter = _band(rng.standard_normal(x.size).astype(np.float32), 25, 70)
    flutter /= float(np.max(np.abs(flutter))) or 1.0
    y = x * (1.0 + c["rough"] * flutter)
    d = c["drive"]
    y = np.tanh(d * y / peak) / math.tanh(d) * peak
    y = y + c["breath"] * env * noise
    return (y * (peak / (float(np.max(np.abs(y))) or 1.0))).astype(np.float32)


def _speech_words(x: np.ndarray, text: str) -> list[dict]:
    """No word timings (Gemini/ElevenLabs/giọng mẫu; `x` = the audible part): spread the words over the phrase,
    weighted by length so long words get more time."""
    toks = clean(text).split()
    d = x.size / SR
    w = [max(1, len(t)) + 2 for t in toks]
    out, t = [], 0.0
    for tok, k in zip(toks, w):
        dt = d * k / sum(w)
        out.append({"text": tok, "start": t, "end": t + dt})
        t += dt
    return out


# ---------------------------------------------------------------- requests, cache

Synth = Callable[[dict, Path], tuple[Path, list[dict]]]


def _requests(phrases: list[dict], engine: str, s: dict) -> list[dict]:
    """What to ask the TTS for: {"ks": phrase indexes, "ph": the request (text, rate, pitch, intro, head)}.
    edge-tts in "sentence" mode: one request per sentence, its phrases joined with commas (a breath where we cut),
    at the pitch of the sentence's other phrases; else one request per phrase."""
    if engine != "edge" or s["edge"].get("request", "sentence") != "sentence":
        return [{"ks": [k], "ph": ph} for k, ph in enumerate(phrases)]
    out: list[dict] = []
    for k, ph in enumerate(phrases):
        if out and phrases[out[-1]["ks"][-1]]["sentence"] == ph["sentence"]:
            out[-1]["ks"].append(k)
        else:
            out.append({"ks": [k]})
    for u in out:
        ps = [phrases[k] for k in u["ks"]]
        text = " ".join(p["text"].strip() if re.search(r"[,;:.!?…]$", p["text"].strip()) or i == len(ps) - 1
                        else p["text"].strip() + "," for i, p in enumerate(ps))
        body = [p for p in ps if not p["head"]] or ps
        u["ph"] = {**ps[0], "text": text, "head": False, "pitch": body[0]["pitch"], "index": 0}
    return out


class _Cache:
    """One file per TTS request (audio + word timings), named by a hash of everything that changes the sound."""

    def __init__(self, root: Path, engine: str, voice: dict):
        self.root, self.engine, self.used = root, engine, set()
        self.voice = {k: v for k, v in voice.items() if k not in ("tone", "option", "pauses")}
        root.mkdir(parents=True, exist_ok=True)

    def key(self, ph: dict, extra: str = "") -> str:
        req = [self.engine, self.voice, _tts_text(ph["text"]), ph.get("rate"), ph.get("pitch"), extra]
        return hashlib.sha1(json.dumps(req, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]

    def get(self, key: str) -> tuple[np.ndarray, list[dict]] | None:
        j = self.root / f"{key}.json"
        a = next((f for f in self.root.glob(f"{key}.*") if f.suffix != ".json"), None)
        if a is None or not j.is_file():
            return None
        try:
            x, words = _decode(a), json.loads(j.read_text(encoding="utf-8"))
        except Exception:  # a broken file: ask again
            return None
        self.used.add(key)
        return x, words

    def put(self, key: str, src: Path, words: list[dict]) -> None:
        """The TTS's own file (mp3 / wav) is kept as it came: decoded later, it is exactly the same audio."""
        src.replace(self.root / f"{key}{src.suffix or '.mp3'}")
        (self.root / f"{key}.json").write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
        self.used.add(key)

    def finish(self, prune: bool) -> None:
        """prune: drop the requests this reading did not use (old text, old voice); else keep the newest files."""
        files = sorted(self.root.glob("*.*"), key=lambda f: f.stat().st_mtime, reverse=True)
        for i, f in enumerate(files):
            if (prune and f.stem not in self.used) or (not prune and i >= CACHE_KEEP and f.stem not in self.used):
                f.unlink(missing_ok=True)


def _cut(x: np.ndarray, words: list[dict], texts: list[str]) -> list[tuple[np.ndarray, list[dict]]] | None:
    """A sentence read in one request → its phrases: words assigned by their letters, cut half-way between the last
    word of a phrase and the first of the next. None when a phrase got no word (then it is read on its own)."""
    from .audio import _assign
    if not words:
        return None
    owner = _assign(words, [clean(t) for t in texts])
    groups = [[w for w, o in zip(words, owner) if o == i] for i in range(len(texts))]
    if any(not g for g in groups):
        return None
    out, start = [], 0.0
    for i, g in enumerate(groups):
        end = x.size / SR if i == len(groups) - 1 else (g[-1]["end"] + groups[i + 1][0]["start"]) / 2
        a, b = int(start * SR), int(end * SR)
        out.append((x[a:b].copy(), [{**w, "start": w["start"] - start, "end": w["end"] - start} for w in g]))
        start = end
    return out


def _read_unit(unit: dict, phrases: list[dict], synth: Synth, store: _Cache, workdir: Path, engine: str, s: dict,
               calls: dict) -> dict[int, tuple[np.ndarray, list[dict]]]:
    """One request (from the cache when it was read before) → {phrase index: (audio, words)}."""
    ph = unit["ph"]
    extra = gemini_style({}, s, ph) if engine == "gemini" else ""
    key = store.key(ph, extra)
    got = store.get(key)
    if got is None:
        if calls["net"] and engine == "edge" and EDGE_GAP:
            _sleep(EDGE_GAP)
        calls["net"] += 1
        f, words = synth(ph, workdir / f"kd_{unit['ks'][0]}.mp3")
        x = _decode(Path(f))
        store.put(key, Path(f), words)
        got = (x, words)
    x, words = got
    if len(unit["ks"]) == 1:
        return {unit["ks"][0]: (x, words)}
    pieces = _cut(x, words, [phrases[k]["text"] for k in unit["ks"]])
    if pieces is None:  # the words did not line up: read these phrases one by one
        out = {}
        for k in unit["ks"]:
            out.update(_read_unit({"ks": [k], "ph": phrases[k]}, phrases, synth, store, workdir, engine, s, calls))
        return out
    out = {}
    up = int(s["edge"]["head_pitch_up_hz"])
    for k, (seg, ws) in zip(unit["ks"], pieces):
        if phrases[k]["head"] and up:  # the opening phrase higher, like the phrase-by-phrase reading (+N Hz)
            base = max(60.0, float(s["pitch_hz_median"]) + ph["pitch"] - int(s["edge"]["pitch_hz"]))
            seg = _pitch(seg, 12 * math.log2((base + up) / base))
        out[k] = (seg, ws)
    return out


# ---------------------------------------------------------------- the whole reading


def read(lines: list[str], voice: dict, workdir: Path, style: dict | None = None, tweaks: dict | None = None,
         synth: Synth | None = None, model: str = "gemini-2.5-flash-preview-tts", cache: Path | None = None) -> dict:
    """Read `lines` with the template → meta {"file", "path", "duration", "scenes", "cues", "words", "phrases",
    "report"} (same shape as audio.narration_track, plus word timings and a report).
    `cache`: where the TTS requests are kept (default: workdir/tts_cache, pruned to this reading; a shared folder is
    capped at CACHE_KEEP files). edge-tts still failing after its backoff → TTSUnavailable(done, total phrases)."""
    s = settings(style, tweaks, voice.get("tone"))
    workdir.mkdir(parents=True, exist_ok=True)
    engine = voice.get("engine") or "edge"
    if engine == "clone":
        s = clone_settings(s, voice)
    s = for_voice(s, voice)
    phrases = plan(lines, s, voice)
    if not phrases:
        raise ValueError("Không có lời đọc")
    synth = synth or _default_synth(engine, voice, s, model)
    # 1) read every phrase (edge-tts: a whole sentence per request, cut at its word boundaries), keep just the
    # spoken part (+PAD), with its words relative to the kept audio. Every request is cached, so a reading that
    # failed half-way (edge-tts down for a while) only asks for what is missing next time.
    store = _Cache(cache or workdir / "tts_cache", engine, voice)
    raws: dict[int, tuple[np.ndarray, list[dict]]] = {}
    calls = {"net": 0}
    for unit in _requests(phrases, engine, s):
        try:
            got = _read_unit(unit, phrases, synth, store, workdir, engine, s, calls)
        except TTSUnavailable as e:
            done = sum(1 for k in range(len(phrases)) if k in raws)
            raise TTSUnavailable(e.cause, done, len(phrases), e.service) from e
        raws.update(got)
    store.finish(prune=cache is None)
    parts = []
    for k, ph in enumerate(phrases):
        x, words = raws[k]
        on, off = _audible(x)
        if words:  # keep the spoken words + PAD, and never cut sound the word timings missed (a consonant's decay)
            a = max(0.0, min(words[0]["start"] - PAD, on - 0.01))
            b = min(x.size / SR, max(words[-1]["end"] + PAD, off + 0.01))
        else:  # no word timings: keep the audible part (+ a breath), spread the words over it
            a, b = max(0.0, on - 0.01), min(x.size / SR, off + 0.01)
        seg = x[int(a * SR):int(b * SR)]
        if not words:  # times in the decoded phrase, like word boundaries (they are made relative to `a` below)
            words = [{**w, "start": w["start"] + on, "end": w["end"] + on}
                     for w in _speech_words(x[int(on * SR):int(off * SR)], ph["text"])]
        ws = [{"text": w["text"], "start": w["start"] - a, "end": w["end"] - a} for w in words]
        parts.append({"x": seg, "words": ws})
    # 2) pace: intro and body measured separately, stretched (pitch kept) when off by more than the tolerance
    fit = {}
    for grp in (True, False):
        idx = [k for k, ph in enumerate(phrases) if ph["intro"] == grp]
        if not idx:
            continue
        syl = sum(phrases[k]["syl"] for k in idx)
        speech = sum(parts[k]["words"][-1]["end"] - parts[k]["words"][0]["start"] for k in idx)
        measured = syl / max(0.05, speech)
        target = float(s["intro_speed_syl_per_s"] if grp else s["speed_syl_per_s"])
        f = target / measured
        if s.get("speed_fit", True):
            f = max(0.75, min(1.35, f)) if abs(f - 1) > float(s["speed_fit_tolerance"]) else 1.0
        else:  # the voice keeps its own pace; only the chosen speed layer moves it
            f = float(s.get("tempo_scale", 1.0)) if abs(float(s.get("tempo_scale", 1.0)) - 1) > 1e-3 else 1.0
        fit["intro" if grp else "body"] = {"measured": round(measured, 2), "target": target, "tempo": round(f, 4)}
        for k in idx:
            if f != 1.0:
                p = parts[k]
                y = _stretch(p["x"], f)
                r = (y.size / SR) / (p["x"].size / SR) if p["x"].size else 1.0
                p["x"] = y
                p["words"] = [{**w, "start": w["start"] * r, "end": w["end"] * r} for w in p["words"]]
    # stress: the opening phrase of each sentence a little louder (and higher, for voices without a pitch knob)
    g, up = float(s.get("head_gain_db", 0.0)), float(s.get("head_semitones", 0.0))
    if engine == "google":  # no pitch knob: the opening phrase raised like edge-tts's +N Hz (0 / 8 / 16 by stress)
        up = _hz_semitones(s, int(s["edge"]["head_pitch_up_hz"]))
    for ph, p in zip(phrases, parts):
        if ph["head"] and (g or (up and engine != "edge")):
            x = _pitch(p["x"], up) if up and engine != "edge" else p["x"]
            p["x"] = (x * 10 ** (g / 20)).astype(np.float32)
    for p in parts:  # silence actually heard before/after each phrase (stretching smears the edges a little)
        on, off = _audible(p["x"])
        p["head"], p["tail"] = on, max(0.0, p["x"].size / SR - off)
    # 3) join with exact silences: from the last word of one phrase to the first word of the next = its pause
    fade = int(FADE * SR)
    chunks, words_out, cues, t = [], [], [], 0.0
    sent_span: dict[int, list[float]] = {}
    for k, (ph, p) in enumerate(zip(phrases, parts)):
        x = p["x"].copy()
        if x.size > 2 * fade:
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            x[:fade] *= ramp
            x[-fade:] *= ramp[::-1]
        if k:
            gap = phrases[k - 1]["pause"] - parts[k - 1]["tail"] - p["head"]
            if gap > 0:
                n = int(round(gap * SR))
                chunks.append(np.zeros(n, dtype=np.float32))
                t += n / SR
            elif gap < 0:  # pause shorter than the kept breaths: overlap is not allowed, trim the breath instead
                cut = min(int(round(-gap * SR)), int(p["head"] * SR))
                x = x[cut:]
                p["words"] = [{**w, "start": w["start"] - cut / SR, "end": w["end"] - cut / SR} for w in p["words"]]
        ws = [{"text": w["text"], "start": round(t + w["start"], 3), "end": round(t + w["end"], 3)} for w in p["words"]]
        words_out += [{**w, "sentence": ph["sentence"], "phrase": k} for w in ws]
        cues += _phrase_cues(ph["text"], ws)
        span = sent_span.setdefault(ph["sentence"], [ws[0]["start"], ws[-1]["end"]])
        span[1] = ws[-1]["end"]
        chunks.append(x)
        t += x.size / SR
    y = np.concatenate(chunks) if chunks else np.zeros(1, dtype=np.float32)
    y = roughen(y, int(s.get("rasp", 0)))
    # 4) pitch towards the template's median (default male edge voice only), the depth layer, then the polish chain
    raw = workdir / "kd_raw.wav"
    _write_wav(raw, y)
    shift = pitch_correction(raw, words_out, s, voice) if engine == "edge" else 0.0
    out = workdir / "narration.mp3"
    natural = engine == "clone" and not s["clone"].get("eq", False)
    tweak = _hz_semitones(s, int(s.get("pitch_shift_hz", 0))) if engine == "google" else 0.0  # /giongdoc cao độ
    loud = polish(raw, out, s, shift + float(s.get("tone_semitones", 0.0)) + tweak, natural=natural)
    raw.unlink(missing_ok=True)
    dur = _duration(out)
    scenes = [{"start": a, "end": b} for _, (a, b) in sorted(sent_span.items())]
    report = {"expected_sec": round(expected_duration(phrases, s), 2), "speech_fit": fit,
              "pitch_shift_semitones": round(shift, 2), "loudness": loud, "phrases": len(phrases),
              "eq": not natural, "pauses": pauses(s), "tone": s.get("tone"),
              "tone_semitones": float(s.get("tone_semitones", 0.0)), "rasp": int(s.get("rasp", 0))}
    meta = {"file": out.name, "duration": dur, "engine": engine, "voice": voice.get("voice") or voice.get("name"),
            "style": "khuon_doc", "scenes": scenes, "cues": cues, "words": words_out,
            "phrases": [{k: ph[k] for k in ("sentence", "text", "rate", "pitch", "pause", "intro")} for ph in phrases],
            "report": report}
    (workdir / "narration.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    log.info("Khuôn đọc: %d vế, %.1fs (dự kiến %.1fs), tốc độ %s, chỉnh cao độ %.2f cung, %s LUFS", len(phrases), dur,
             report["expected_sec"], fit, shift, loud.get("output_i"))
    return {**meta, "path": str(out)}


def _phrase_cues(text: str, ws: list[dict]) -> list[dict]:
    """One subtitle line per phrase (the phrase is already 6–8 syllables); the script's own words and punctuation
    when they line up with the spoken words, karaoke word timings attached."""
    toks = clean(text).split()
    if len(toks) != len(ws):
        toks = [w["text"] for w in ws]
    groups = [list(range(len(ws)))]
    if len(ws) > MAX_CUE_WORDS:
        k = math.ceil(len(ws) / MAX_CUE_WORDS)
        size = math.ceil(len(ws) / k)
        groups = [list(range(i, min(len(ws), i + size))) for i in range(0, len(ws), size)]
    return [{"start": ws[g[0]]["start"], "end": ws[g[-1]]["end"], "text": " ".join(toks[i] for i in g),
             "words": [{"text": toks[i], "start": ws[i]["start"], "end": ws[i]["end"]} for i in g]} for g in groups]


def _write_wav(path: Path, x: np.ndarray, sr: int = SR) -> None:
    pcm = (np.clip(x, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


# ---------------------------------------------------------------- engines

def clone_settings(s: dict, voice: dict) -> dict:
    """A sample voice keeps its own pace and pauses (the owner's /giongdoc pause scale still applies)."""
    s = copy.deepcopy(s)
    c = s.get("clone") or {}
    if c.get("keep_pace", True):
        s["speed_fit"] = False
    p = voice.get("pauses") or {}
    if c.get("pauses_from_sample", True) and p.get("phrase") and p.get("sentence"):
        s["pause_phrase"], s["pause_sentence"] = float(p["phrase"]), float(p["sentence"])
        s["pause_before_closing"] = max(float(s["pause_before_closing"]), float(p["sentence"]) + 0.3)
    return s


def _default_synth(engine: str, voice: dict, s: dict, model: str) -> Synth:
    if engine == "clone":
        from . import voiceclone

        def clone(ph: dict, out: Path):
            f = voiceclone.synth(_tts_text(ph["text"]), str(voice["id"]), Path(voice["ref"]), out,
                                 str((s.get("clone") or {}).get("precision") or "fp32"))
            return f, []
        return clone
    if engine == "google":
        from . import googletts

        def ggl(ph: dict, out: Path):
            f = out.with_suffix(".wav")
            googletts.synth(_tts_text(ph["text"]), str(voice.get("name") or googletts.DEFAULT), f,
                            rate=1 + int(ph["rate"]) / 100)
            return f, []
        return ggl
    if engine == "gemini":
        from . import wisdom

        def gem(ph: dict, out: Path):
            v = {**voice, "style": gemini_style(voice, s, ph)}
            f = out.with_suffix(".wav")
            wisdom.gemini_tts(_tts_text(ph["text"]), v, f, model)
            return f, []
        return gem
    if engine == "elevenlabs":
        def el(ph: dict, out: Path):
            f = out.with_suffix(".wav")
            elevenlabs_tts(_tts_text(ph["text"]), voice, s, f)
            return f, []
        return el

    def edge(ph: dict, out: Path):
        return edge_phrase(_tts_text(ph["text"]), voice.get("voice") or s["edge"]["voice"], ph["rate"], ph["pitch"],
                           out)
    return edge


def gemini_style(voice: dict, s: dict, ph: dict) -> str:
    """The described voice (owner's own description, else the template's voice_en) + how to say this phrase."""
    base = (voice.get("style") or s.get("voice_en") or "").strip().rstrip(".:")
    pace = "slow and unhurried, leading the listener in" if ph["intro"] else "calm, steady pace"
    lv = int(s.get("stress", 1))
    if lv == 0:
        shape = "even and level, no emphasis"
    elif ph["head"]:
        shape = ("open this phrase clearly higher with firm emphasis, then settle down at its end" if lv == 2
                 else "open this phrase slightly higher, then settle down at its end")
    else:
        shape = "keep it lower and let it fall gently at the end"
    return f"{base}. Read only this short phrase, {pace}; {shape}"


ELEVEN_API = "https://api.elevenlabs.io"


def elevenlabs_voice_id(voice: dict, s: dict) -> str:
    """The voice to speak with: an explicit voice_id, else one designed from the description (voice_en) once and
    remembered in data/elevenlabs_voices.json."""
    import os

    import httpx
    if voice.get("voice_id"):
        return str(voice["voice_id"])
    desc = (voice.get("style") or s.get("voice_en") or "").strip()
    cache = Path(os.getenv("KHUONDOC_CACHE") or "data") / "elevenlabs_voices.json"
    known = json.loads(cache.read_text(encoding="utf-8")) if cache.is_file() else {}
    if desc in known:
        return known[desc]
    hdr = {"xi-api-key": os.environ["ELEVENLABS_API_KEY"]}
    r = httpx.post(f"{ELEVEN_API}/v1/text-to-voice/design", headers=hdr, timeout=120,
                   json={"voice_description": desc[:1000], "auto_generate_text": True})
    r.raise_for_status()
    gen = (r.json().get("previews") or [{}])[0].get("generated_voice_id")
    if not gen:
        raise RuntimeError("ElevenLabs không tạo được giọng từ mô tả")
    r = httpx.post(f"{ELEVEN_API}/v1/text-to-voice", headers=hdr, timeout=120,
                   json={"voice_name": "Loi ran day", "voice_description": desc[:1000], "generated_voice_id": gen})
    r.raise_for_status()
    vid = r.json()["voice_id"]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({**known, desc: vid}, ensure_ascii=False), encoding="utf-8")
    return vid


def elevenlabs_tts(text: str, voice: dict, s: dict, out: Path) -> float:
    """One phrase with ElevenLabs → WAV trimmed to the speech; returns its duration."""
    import os

    import httpx
    vid = elevenlabs_voice_id(voice, s)
    r = httpx.post(f"{ELEVEN_API}/v1/text-to-speech/{vid}", params={"output_format": "pcm_24000"}, timeout=120,
                   headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]},
                   json={"text": text, "model_id": voice.get("model") or "eleven_multilingual_v2",
                         "language_code": "vi"})
    r.raise_for_status()
    raw = out.with_suffix(".pcm")
    raw.write_bytes(r.content)
    _run(["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", str(raw),
          "-af", "silenceremove=start_periods=1:start_threshold=-50dB,areverse,"
                 "silenceremove=start_periods=1:start_threshold=-50dB,areverse", str(out)])
    raw.unlink(missing_ok=True)
    return _duration(out)


# ---------------------------------------------------------------- pitch + polish

def _hz_semitones(s: dict, hz: int) -> float:
    """An edge-tts style "+N Hz" as semitones around the template's median pitch (for voices without a pitch knob)."""
    base = float(s["pitch_hz_median"])
    return 12 * math.log2(max(30.0, base + hz) / base) if hz else 0.0


def pitch_correction(path: Path, words: list[dict], s: dict, voice: dict) -> float:
    """Semitones to move the median pitch to `pitch_hz_median` (default male edge voice only; ±2, small drifts
    ignored). 0 = leave it."""
    if not s.get("pitch_fit", True) or (voice.get("voice") or s["edge"]["voice"]) != s["edge"]["voice"] or not words:
        return 0.0
    from . import voicematch
    m = voicematch.measure(path, words[0]["start"], words[-1]["end"])
    if not m or not m.get("f0"):
        return 0.0
    # the target follows the pitch the owner picked (voice pitch and /giongdoc tweak, edge-tts "±N Hz")
    own = _int(voice.get("pitch"), s["edge"]["pitch_hz"]) + int(s.get("pitch_shift_hz", 0)) - int(s["edge"]["pitch_hz"])
    target = max(60.0, float(s["pitch_hz_median"]) + own)
    st = 12 * math.log2(target / float(m["f0"]))
    return 0.0 if abs(st) < 0.75 else max(-2.0, min(2.0, st))


def eq_chain(s: dict, semitones: float = 0.0) -> str:
    pitch = f"rubberband=pitch={2 ** (semitones / 12):.5f}:formant=preserved," if semitones else ""
    bass = 3 + float(s.get("tone_bass_db", 0.0))
    return (f"{pitch}highpass=f=70,lowshelf=f=150:g={bass:g},equalizer=f=3900:t=h:width=2000:g=-2,lowpass=f=9000,"
            "acompressor=threshold=0.1:ratio=3:attack=15:release=250:makeup=1.5:knee=4")


def polish(src: Path, out: Path, s: dict, semitones: float = 0.0, natural: bool = False) -> dict:
    """EQ + light compression, then loudness to `loudness_lufs` (two passes: measure, then apply).
    natural=True (sample voice): no EQ, no compression — only a plain gain to the loudness, peaks limited."""
    i, lra, tp = float(s["loudness_lufs"]), float(s["lra"]), float(s["true_peak"])
    if natural:
        if abs(semitones) > 1e-3:  # the depth layer on a sample voice: pitch only, colour untouched
            shifted = src.with_name(src.stem + "_p.wav")
            _run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-af",
                  f"rubberband=pitch={2 ** (semitones / 12):.5f}:formant=preserved", str(shifted)])
            try:
                return _gain_to(shifted, out, i, tp)
            finally:
                shifted.unlink(missing_ok=True)
        return _gain_to(src, out, i, tp)
    pre = eq_chain(s, semitones)
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(src), "-af",
                        f"{pre},loudnorm=I={i}:LRA={lra}:TP={tp}:print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr)
    ln = f"loudnorm=I={i}:LRA={lra}:TP={tp}"
    if m:
        j = json.loads(m.group())
        if all(_finite(j.get(k)) for k in ("input_i", "input_lra", "input_tp", "input_thresh", "target_offset")):
            ln += (f":measured_I={j['input_i']}:measured_LRA={j['input_lra']}:measured_TP={j['input_tp']}"
                   f":measured_thresh={j['input_thresh']}:offset={j['target_offset']}")
    p = subprocess.run(["ffmpeg", "-hide_banner", "-y", "-i", str(src), "-af",
                        f"{pre},{ln}:print_format=json,aresample={OUT_SR}", "-ac", "1", "-c:a", "libmp3lame",
                        "-b:a", "192k", str(out)], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"ffmpeg polish lỗi: {p.stderr[-400:]}")
    m = re.search(r"\{[^{}]*\"output_i\"[^{}]*\}", p.stderr)
    j = json.loads(m.group()) if m else {}
    return {k: _num(j.get(k)) for k in ("input_i", "output_i", "output_lra", "output_tp", "normalization_type")}


def _gain_to(src: Path, out: Path, target: float, tp: float) -> dict:
    """Loudness by a plain gain (the voice's own dynamics and colour untouched) + a peak limiter."""
    before = lufs(src)
    gain = (target - before) if math.isfinite(before) else 0.0
    p = subprocess.run(["ffmpeg", "-hide_banner", "-y", "-i", str(src), "-af",
                        f"volume={gain:.2f}dB,alimiter=limit={10 ** (tp / 20):.4f}:level=disabled,aresample={OUT_SR}",
                        "-ac", "1", "-c:a", "libmp3lame", "-b:a", "192k", str(out)], capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f"ffmpeg loudness lỗi: {p.stderr[-400:]}")
    return {"input_i": _num(before), "output_i": _num(lufs(out)), "normalization_type": "gain"}


def _finite(v) -> bool:
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _num(v):
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return v


def lufs(path: Path) -> float:
    """Integrated loudness (EBU R128) of a file."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", p.stderr)
    return float(m[-1]) if m else float("nan")
