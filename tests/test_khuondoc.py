"""Khuôn đọc (reading template) for topic 3 – Lời răn dạy.

Run:  python3 tests/test_khuondoc.py         (or: python3 -m pytest tests/test_khuondoc.py)
      KHUONDOC_LIVE=1 python3 tests/test_khuondoc.py   → also reads the sample with the real edge-tts (needs internet)

edge-tts is replaced by a fake voice that speaks one tone per syllable at a speed set by `rate` (like edge-tts, the
template's rates alone do not hit the target pace, so the pace fit is exercised) with silence before/after, and
returns WordBoundary-like timings. Everything else (cutting, stretching, silences, EQ, loudness) is the real code.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tiktok_agent import khuondoc, series, voicematch, wisdom  # noqa: E402

SR = 24000
TMP = Path(tempfile.mkdtemp(prefix="khuondoc_test_"))

# A 6-sentence script written the way the new prompt asks: 2 slow opening sentences, 2–3 phrases of 6–8 syllables,
# a short affirming closing sentence; phrases marked with " | ".
SCRIPT6 = [
    "Có những điều trong cuộc sống, | ta chỉ hiểu ra | khi đã đi qua năm tháng.",
    "Như bát cơm mẹ vẫn để phần, | lặng lẽ trên mâm | mỗi lần ta về muộn.",
    "Ngày nhỏ ta mong mau được lớn, | để đi thật xa, | đến những nơi mình chưa biết.",
    "Đến khi lớn rồi mới nhận ra, | nơi bình yên nhất | là căn nhà có mẹ chờ.",
    "Đừng đợi đến lúc thật rảnh rỗi, | mới gọi về nhà | hỏi han cha mẹ đôi câu.",
    "Hôm nay, | hãy gọi cho mẹ.",
]


# ---------------------------------------------------------------- fakes

def _tone(n: int, f0: float) -> np.ndarray:
    t = np.arange(n) / SR
    x = sum((0.5 / k) * np.sin(2 * np.pi * f0 * k * t) for k in range(1, 6))
    env = np.minimum(1.0, np.minimum(t / 0.01, (n / SR - t) / 0.01))
    return (0.25 * x * env).astype(np.float32)


def _write(path: Path, x: np.ndarray) -> None:
    w = path.with_suffix(".wav")
    with wave.open(str(w), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(SR)
        fh.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    if path.suffix != ".wav":
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(w), "-c:a", "libmp3lame", "-b:a", "96k", str(path)],
                       check=True)
        w.unlink()


F0_BASE = {"hz": 118.0}  # fake voice: f0 = F0_BASE + pitch offset (edge's -10Hz → 108 Hz)
CALLS: list[dict] = []


def fake_edge(text: str, voice: str, rate: int, pitch: int, out: Path):
    """One tone per syllable; at rate 0 it speaks 4.0 syllables/s. 0.15 s silence before, 0.35 s after."""
    CALLS.append({"text": text, "rate": rate, "pitch": pitch, "voice": voice})
    toks = [t for t in khuondoc._tts_text(text).split() if khuondoc.WORD_RE.search(t)]
    syl = 1.0 / (4.0 * (1 + rate / 100))
    lead, tail = 0.15, 0.35
    chunks, words, t = [np.zeros(int(lead * SR), np.float32)], [], lead
    for tok in toks:
        on = int(round(0.75 * syl * SR))
        chunks += [_tone(on, F0_BASE["hz"] + pitch), np.zeros(int(round(syl * SR)) - on, np.float32)]
        words.append({"text": tok, "start": t, "end": t + on / SR})
        t += syl
    chunks.append(np.zeros(int(tail * SR), np.float32))
    _write(out, np.concatenate(chunks))
    return out, words


def fake_gemini(text: str, voice: dict, out: Path, model: str) -> float:
    """Gemini TTS already trims its silence: speech only, 3.6 syllables/s."""
    CALLS.append({"text": text, "style": voice.get("style"), "engine": "gemini"})
    toks = [t for t in text.split() if khuondoc.WORD_RE.search(t)]
    syl = 1 / 3.6
    x = np.concatenate([np.concatenate([_tone(int(0.75 * syl * SR), 120.0),
                                        np.zeros(int(0.25 * syl * SR), np.float32)]) for _ in toks])
    x = x[:len(x) - int(0.25 * syl * SR)]
    _write(out, x)
    return len(x) / SR


GOOGLE_F0 = {"Vindemiatrix": 200.0, "Gacrux": 180.0, "Sulafat": 205.0, "Kore": 210.0}  # others: male voices
GOOGLE_CALLS: list[dict] = []


class _Resp:
    def __init__(self, status: int, data: dict):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


def fake_google_post(url, json=None, timeout=None, headers=None):
    """Google Cloud TTS text:synthesize: a WAV (base64) at 24 kHz, 4.0 syllables/s × speakingRate, its own silences
    before/after (Chirp 3 HD gives no word timings). f0 by voice: male 112 Hz, female ~200 Hz."""
    import base64
    import io
    body = json
    GOOGLE_CALLS.append({"url": url, "body": body, "key": (headers or {}).get("X-goog-api-key")})
    name = body["voice"]["name"].rsplit("-", 1)[-1]
    rate = float(body["audioConfig"].get("speakingRate", 1.0))
    toks = [t for t in body["input"]["text"].split() if khuondoc.WORD_RE.search(t)]
    syl = 1.0 / (4.0 * rate)
    f0 = GOOGLE_F0.get(name, 112.0)
    parts = [np.zeros(int(0.12 * SR), np.float32)]
    for _ in toks:
        on = int(round(0.75 * syl * SR))
        parts += [_tone(on, f0), np.zeros(int(round(syl * SR)) - on, np.float32)]
    parts.append(np.zeros(int(0.3 * SR), np.float32))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(SR)
        fh.writeframes((np.clip(np.concatenate(parts), -1, 1) * 32767).astype("<i2").tobytes())
    return _Resp(200, {"audioContent": base64.b64encode(buf.getvalue()).decode()})


khuondoc.edge_phrase = fake_edge
from tiktok_agent import googletts  # noqa: E402

googletts._post = fake_google_post
os.environ.setdefault("GOOGLE_TTS_API_KEY", "test-key")
khuondoc._sleep = lambda sec: None  # the 0.3 s gap between edge-tts requests (checked in test_edge_tung_dot)
wisdom.gemini_tts = fake_gemini


# ---------------------------------------------------------------- measuring the output

def decode(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def runs(path: Path, min_gap: float, hop: float = 0.005) -> tuple[list[tuple[float, float]], list[float]]:
    """(silent gaps ≥ min_gap between sounds, sound onsets after such gaps)."""
    x = decode(path)
    n = int(hop * SR)
    rms = np.sqrt(np.convolve(x ** 2, np.ones(n) / n, mode="same"))[::n]
    loud = rms > 10 ** (-50 / 20)
    idx = np.flatnonzero(loud)
    first, last = idx[0], idx[-1]
    gaps, onsets, k = [], [first * hop], first
    while k < last:
        if not loud[k]:
            j = k
            while j < last and not loud[j]:
                j += 1
            if (j - k) * hop >= min_gap:
                gaps.append((k * hop, j * hop))
                onsets.append(j * hop)
            k = j
        else:
            k += 1
    return gaps, onsets


def speed(meta: dict, intro: bool) -> float:
    """Measured pace of the output (syllables per second while speaking) from its word timings."""
    syl, sec = 0, 0.0
    for k, ph in enumerate(meta["phrases"]):
        if ph["intro"] != intro:
            continue
        ws = [w for w in meta["words"] if w["phrase"] == k]
        syl += len(ws)
        sec += ws[-1]["end"] - ws[0]["start"]
    return syl / sec


CHECKS = {"n": 0}


def check(cond: bool, what: str) -> None:
    CHECKS["n"] += 1
    print(("  ✅ " if cond else "  ❌ ") + what)
    assert cond, what


# ---------------------------------------------------------------- tests

def test_phrases_and_plan():
    s = khuondoc.settings({})
    check(khuondoc.syllables("Ngày nhỏ, ta mong mau lớn.") == 6, "đếm âm tiết tiếng Việt (6)")
    check(khuondoc.split_phrases("Ngày nhỏ, | ta mong mau lớn, | để được đi thật xa.") ==
          ["Ngày nhỏ,", "ta mong mau lớn,", "để được đi thật xa."], "dấu | của người viết được giữ đúng vế")
    auto = khuondoc.split_phrases("Có những điều trong cuộc sống ta chỉ hiểu ra khi đã đi qua năm tháng dài.")
    check(all(5 <= khuondoc.syllables(p) <= 9 for p in auto) and len(auto) == 2,
          f"không có dấu | → tự chia vế ~6–8 âm tiết: {auto}")
    ph = khuondoc.plan(SCRIPT6, s, {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-15%"})
    intro = [p for p in ph if p["intro"]]
    check({p["sentence"] for p in intro} == {0, 1}, "2 câu đầu là phần mở chậm")
    check(all(p["rate"] == -25 for p in intro) and all(p["rate"] == -15 for p in ph if not p["intro"]),
          "edge rate: -25% cho 2 câu đầu, -15% phần còn lại")
    heads = [p for p in ph if p["head"]]
    check(all(p["pitch"] == -2 for p in heads) and all(p["pitch"] == -10 for p in ph if not p["head"]),
          "vế đầu câu -2Hz (cao hơn 8Hz), các vế sau -10Hz")
    gaps = [p["pause"] for p in ph]
    check(gaps[-1] == 0 and ph[-2]["pause"] == 0.25 and sorted(set(gaps[:-1])) == [0.25, 0.4, 1.0],
          "khoảng lặng: 0.25 giữa vế, 0.4 giữa câu, 1.0 trước câu kết")
    closing_pause = [p for p in ph if p["sentence"] == 4][-1]["pause"]
    check(closing_pause == 1.0, "lặng 1.0s ngay trước câu kết")
    slow = khuondoc.plan(SCRIPT6, s, {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-20%"})
    check(slow[0]["rate"] == -30 and slow[-1]["rate"] == -20, "giọng được chọn chậm hơn 5% → cả khuôn chậm hơn 5%")
    tw = khuondoc.settings({}, {"pitch_shift_hz": -2, "rate_shift_pct": 5, "pause_scale": 1.2})
    p2 = khuondoc.plan(SCRIPT6, tw, {"pitch": "-10Hz", "rate": "-15%"})
    check(p2[0]["pitch"] == -4 and p2[0]["rate"] == -20 and abs(p2[0]["pause"] - 0.3) < 1e-9,
          "chỉnh nhanh /giongdoc: cao độ, tốc độ, độ dài ngắt")
    check(khuondoc.doc_line("Ngày nhỏ, ta mong mau lớn.", "Ngày nhỏ, | ta mong mau lớn.") is not None
          and khuondoc.doc_line("Ngày nhỏ, ta mong mau lớn.", "Ngày nhỏ, | ta mong lớn.") is None,
          "doc_phrases chỉ được dùng khi đúng nguyên văn câu")


def test_reading_edge_6_sentences():
    CALLS.clear()
    F0_BASE["hz"] = 118.0
    s = khuondoc.settings({})
    voice = {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-15%"}
    meta = khuondoc.read(SCRIPT6, voice, TMP / "edge", {})
    out = Path(meta["path"])
    ph = khuondoc.plan(SCRIPT6, s, voice)
    check(len(CALLS) == len(SCRIPT6) and all("|" not in c["text"] for c in CALLS),
          f"mỗi câu 1 lần gọi edge-tts ({len(CALLS)} lần cho {len(ph)} vế), cắt vế theo WordBoundary")
    check(all(c["text"].endswith(".") for c in CALLS), "mỗi câu kết bằng dấu chấm để cuối câu hạ giọng")
    # 1) duration / pace
    exp = khuondoc.expected_duration(ph, s)
    dur = meta["duration"]
    check(abs(dur - exp) / exp <= 0.10, f"tổng thời lượng {dur:.2f}s khớp khuôn {exp:.2f}s (±10%)")
    si, sb = speed(meta, True), speed(meta, False)
    check(abs(si - 3.2) / 3.2 <= 0.10, f"tốc độ 2 câu đầu {si:.2f} âm tiết/s ≈ 3.2 (±10%)")
    check(abs(sb - 4.2) / 4.2 <= 0.10, f"tốc độ phần còn lại {sb:.2f} âm tiết/s ≈ 4.2 (±10%)")
    # 2) silences measured in the audio itself
    gaps, onsets = runs(out, 0.15)
    want = [p["pause"] for p in ph[:-1]]
    got = [round(b - a, 3) for a, b in gaps]
    check(len(got) == len(want), f"số khoảng lặng trong file = số chỗ ngắt ({len(got)}/{len(want)})")
    err = max(abs(g - w) for g, w in zip(got, want))
    check(err <= 0.05, f"khoảng lặng đúng khuôn (lệch tối đa {err:.3f}s ≤ 0.05s)")
    # 3) loudness
    i = khuondoc.lufs(out)
    check(abs(i + 16) <= 1.0, f"âm lượng đầu ra {i:.2f} LUFS (-16 ±1)")
    # 4) subtitles + karaoke word timings follow the new timeline
    starts = [c["start"] for c in meta["cues"]]
    check(len(starts) == len(onsets), "mỗi vế một dòng phụ đề")
    lag = max(abs(a - b) for a, b in zip(starts, onsets))
    check(lag <= 0.1, f"phụ đề lệch tối đa {lag:.3f}s so với tiếng (≤ 0.1s)")
    _, syl_on = runs(out, 0.03)
    wl = max(min(abs(w["start"] - o) for o in syl_on) for w in meta["words"])
    check(wl <= 0.1, f"mốc từng chữ (karaoke) lệch tối đa {wl:.3f}s (≤ 0.1s)")
    check(meta["cues"][0]["text"] == "Có những điều trong cuộc sống,", "phụ đề giữ nguyên chữ và dấu câu của kịch bản")
    check(len(meta["scenes"]) == 6 and all(sc["end"] > sc["start"] for sc in meta["scenes"]), "mốc 6 câu")
    m = voicematch.measure(out, meta["words"][0]["start"], meta["words"][-1]["end"])
    check(abs(m["f0"] - 108) <= 6, f"cao độ trung vị {m['f0']:.1f} Hz ≈ 108")
    rep = json.loads((TMP / "edge" / "narration.json").read_text(encoding="utf-8"))["report"]
    print("     báo cáo:", rep)


def test_pitch_fit():
    CALLS.clear()
    F0_BASE["hz"] = 140.0  # a voice that comes out too high (130 Hz) → pulled to ~108 Hz, pace untouched
    meta = khuondoc.read(SCRIPT6[:3], {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz"}, TMP / "pitch", {})
    F0_BASE["hz"] = 118.0
    m = voicematch.measure(Path(meta["path"]), meta["words"][0]["start"], meta["words"][-1]["end"])
    shift = meta["report"]["pitch_shift_semitones"]
    check(shift <= -1.5, f"giọng quá cao → hạ {shift} cung")
    want = 130 * 2 ** (shift / 12)  # 130 Hz moved by the (capped) correction
    check(abs(m["f0"] - want) <= 5, f"cao độ sau chỉnh {m['f0']:.1f} Hz ≈ {want:.1f} Hz (giới hạn ±2 cung)")
    other = khuondoc.read(SCRIPT6[:2], {"voice": "vi-VN-HoaiMyNeural", "pitch": "-5Hz"}, TMP / "female", {})
    check(other["report"]["pitch_shift_semitones"] == 0, "giọng khác giọng nam mặc định → không kéo về 108 Hz")


def test_reading_gemini():
    CALLS.clear()
    s = khuondoc.settings({})
    meta = khuondoc.read(SCRIPT6, {"engine": "gemini", "name": "Charon", "style": ""}, TMP / "gem", {})
    ph = khuondoc.plan(SCRIPT6, s, {})
    check(len(CALLS) == len(ph), "Gemini TTS: cũng đọc từng vế")
    check(all("Northern accent" in c["style"] for c in CALLS), "Gemini nhận mô tả giọng voice_en của khuôn")
    check("slightly higher" in CALLS[0]["style"] and "fall" in CALLS[1]["style"], "vế đầu mở cao, vế sau hạ")
    gaps, onsets = runs(Path(meta["path"]), 0.15)
    err = max(abs((b - a) - w) for (a, b), w in zip(gaps, [p["pause"] for p in ph[:-1]]))
    check(len(gaps) == len(ph) - 1 and err <= 0.05, f"Gemini: khoảng lặng đúng (lệch {err:.3f}s)")
    lag = max(abs(c["start"] - o) for c, o in zip(meta["cues"], onsets))
    check(lag <= 0.1, f"Gemini: phụ đề lệch {lag:.3f}s")
    check(abs(khuondoc.lufs(Path(meta["path"])) + 16) <= 1, "Gemini: -16 LUFS")
    exp = khuondoc.expected_duration(ph, s)
    check(abs(meta["duration"] - exp) / exp <= 0.10, f"Gemini: thời lượng {meta['duration']:.1f}s ≈ {exp:.1f}s")


def test_voice_track_switch():
    sc = {"scenes": [{"narration": khuondoc.clean(x), "doc": x} for x in SCRIPT6[:2]]}
    CALLS.clear()
    meta = wisdom.voice_track(sc, {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-12%"}, TMP / "vt",
                              style={})
    check(meta.get("style") == "khuon_doc" and len(CALLS) == 2 and len(meta["phrases"]) == 6,
          "wisdom.voice_track dùng khuôn đọc khi bật (2 câu → 2 lần gọi, 6 vế)")
    check(khuondoc.reading_lines(sc)[0] == SCRIPT6[0], "bước đọc dùng doc_phrases (có dấu |)")


def test_prompt_and_worker():
    data = TMP / "data"
    data.mkdir(exist_ok=True)
    cfg = (ROOT / "config.yaml").read_text(encoding="utf-8").replace('data_dir: "data"', f'data_dir: "{data}"')
    (TMP / "config.yaml").write_text(cfg, encoding="utf-8")
    os.environ["AGENT_CONFIG"] = str(TMP / "config.yaml")
    os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
    for k in ("GEMINI_API_KEY", "ELEVENLABS_API_KEY"):
        os.environ.pop(k, None)
    from tiktok_agent import worker as W

    seen = {}

    def fake_parse(system, user, schema, **kw):
        seen["user"] = user
        return schema(title="T", hook=SCRIPT6[0].replace(" |", ""), lines=[khuondoc.clean(x) for x in SCRIPT6],
                      doc_phrases=SCRIPT6, lesson="l", image_prompt_en="x", image_query_en="x", thumb_text="x",
                      closing_line="x", caption="c", hashtags=["a"])
    series._parse = fake_parse
    script, _ = W._write_wisdom({"theme": "Đạo hiếu", "target_sec": 60})
    u = seen["user"]
    check("6–8 âm tiết" in u and "2–3 VẾ" in u and "2 câu ĐẦU" in u and "CÂU CUỐI" in u and "doc_phrases" in u,
          "prompt Lời răn dạy: vế 6–8 âm tiết, 2–3 vế/câu, 2 câu mở chậm, câu kết ngắn, đánh dấu ' | '")
    b = khuondoc.length_budget(60, khuondoc.settings(W.wstyle()))
    check(f"{b['syllables_min']}–{b['syllables_max']} âm tiết" in u, f"độ dài tính theo khuôn: {b}")
    check(script["scenes"][0] == {"narration": khuondoc.clean(SCRIPT6[0]), "doc": SCRIPT6[0]},
          "kịch bản lưu doc (có |) cạnh lời đọc sạch")
    _, secs = W.reading_estimate(script)
    st0 = khuondoc.settings(W.wstyle())
    exp = khuondoc.expected_duration(khuondoc.plan(SCRIPT6, st0), st0)
    check(abs(secs - exp) < 0.01, f"ước tính thời lượng đọc 6 câu theo khuôn: {secs:.1f}s")
    # music 14–16 dB under the voice for topic 3
    v = W.cfg_for({"script": {"kind": "wisdom"}})["video"]
    check(14 <= v["music_below_voice_db"] <= 16 and v.get("music_duck", True), "nhạc nền thấp hơn giọng 15 dB, có ducking")
    check(W.cfg_for({"script": {"kind": "dialogue"}})["video"]["music_below_voice_db"] == 12, "chủ đề khác giữ như cũ")
    # /giongdoc
    r = W.khuon_cmd("/giongdoc")
    m = r["messages"][0]["payload"]
    btns = [b["callback_data"] for row in m["reply_markup"]["inline_keyboard"] for b in row]
    check("kd:0" in btns and "Nghe thử khuôn đọc" in json.dumps(m["reply_markup"], ensure_ascii=False),
          "/giongdoc có nút 🔊 Nghe thử khuôn đọc")
    check("3.2" in m["text"] and "4.2" in m["text"] and "0.25s" in m["text"] and "Chirp 3 HD" in m["text"]
          and "Google TTS tháng này" in m["text"], "/giongdoc hiện khuôn hiện tại (giọng Google, số ký tự tháng này)")
    W.khuon_button(1, None)
    W.khuon_button(3, None)
    W.khuon_button(6, None)
    t = W.wtweaks()
    check(t == {"pitch_shift_hz": -2, "rate_shift_pct": -5, "pause_scale": 1.15}, f"nút chỉnh nhanh: {t}")
    W.khuon_cmd("/giongdoc pitch -12 rate -18 ngat 1.2")
    st = khuondoc.settings(W.wstyle(), W.wtweaks())
    ph = khuondoc.plan(SCRIPT6, st, W.wisdom_voice_default())
    check(ph[1]["pitch"] == -12 and ph[-1]["rate"] == -18 and abs(ph[0]["pause"] - 0.3) < 1e-9,
          "/giongdoc pitch -12 rate -18 ngat 1.2")
    nxt = W.khuon_button(0, None)
    check(nxt["next"] == {"action": "kdsample"}, "bấm Nghe thử → bước đọc mẫu")
    CALLS.clear()
    GOOGLE_CALLS.clear()
    res = W.khuon_sample()
    a = res["messages"][0]
    check(a["method"] == "sendAudio" and (data / a["file"]).is_file() and "kd:0" in a["payload"]["reply_markup"],
          "đọc 2 câu mẫu → gửi bản nghe thử kèm nút chỉnh")
    texts = [c["body"]["input"]["text"] for c in GOOGLE_CALLS]
    check(not CALLS and len(texts) >= 4 and all(t.endswith(".") and "|" not in t for t in texts)
          and all(c["key"] == "test-key" and c["body"]["voice"]["name"].startswith("vi-VN-Chirp3-HD-")
                  for c in GOOGLE_CALLS),
          f"câu mẫu đọc bằng Google Chirp 3 HD, từng vế ({len(texts)} lần gọi), không gọi Microsoft")
    W.khuon_cmd("/giongdoc macdinh")
    check(W.wtweaks() == {}, "/giongdoc macdinh về mặc định")
    # the narration cache follows the template
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 60})
    W.DB_.update_content(cid, script=script, status="voice_review")
    m1, h1 = W._wisdom_meta(cid, script, W.wisdom_voice_default())
    W.khuon_button(2, None)
    _, h2 = W._wisdom_meta(cid, script, W.wisdom_voice_default())
    check(h1 != h2 and m1.get("style") == "khuon_doc", "đổi khuôn → đọc lại (không dùng bản cũ)")
    W.khuon_cmd("/giongdoc macdinh")


def test_live_edge():
    if os.getenv("KHUONDOC_LIVE") != "1":
        print("  (bỏ qua edge-tts thật — đặt KHUONDOC_LIVE=1 để thử)")
        return
    import importlib
    real = importlib.reload(khuondoc)
    meta = real.read(SCRIPT6, {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-15%"}, TMP / "live", {})
    s = real.settings({})
    exp = real.expected_duration(real.plan(SCRIPT6, s), s)
    print("     live:", meta["duration"], exp, meta["report"])
    check(abs(meta["duration"] - exp) / exp <= 0.10, "edge-tts thật: thời lượng khớp khuôn ±10%")
    check(abs(real.lufs(Path(meta["path"])) + 16) <= 1, "edge-tts thật: -16 LUFS")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"▶ {name}")
            fn()
    print(f"\n{CHECKS['n']} kiểm tra đạt")
