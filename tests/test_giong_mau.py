"""Giọng mẫu (/giongmau): video Lời răn dạy đọc bằng đúng giọng trong file mẫu (VieNeu-TTS, sao chép giọng).

Run:  python3 tests/test_giong_mau.py

VieNeu-TTS is replaced by a fake model (same API as documented: Vieneu(), add_voice(), infer(voice=...), save())
that speaks at 150 Hz, 3.8 syllables/s with its own silences — a voice and pace different from the reading template,
so the test can check that the sample's voice, pace and pauses are kept. Telegram downloads are local copies.
"""
from __future__ import annotations

import importlib.machinery
import os
import shutil
import subprocess
import sys
import tempfile
import types
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

TMP = Path(tempfile.mkdtemp(prefix="giong_mau_"))
DATA = TMP / "data"
DATA.mkdir()
(TMP / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                                 .replace('data_dir: "data"', f'data_dir: "{DATA}"'), encoding="utf-8")
os.environ["AGENT_CONFIG"] = str(TMP / "config.yaml")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
for k in ("GEMINI_API_KEY", "ELEVENLABS_API_KEY", "PIXABAY_API_KEY"):
    os.environ.pop(k, None)

SR48 = 48000
LOG: dict = {"add_voice": [], "infer": []}


def tones(n_syl: int, f0: float, syl: float, sr: int = SR48) -> np.ndarray:
    out = []
    for _ in range(n_syl):
        on = int(0.75 * syl * sr)
        t = np.arange(on) / sr
        x = sum((0.5 / k) * np.sin(2 * np.pi * f0 * k * t) for k in range(1, 6))
        env = np.minimum(1.0, np.minimum(t / 0.01, (on / sr - t) / 0.01))
        out += [(0.2 * x * env).astype(np.float32), np.zeros(int(syl * sr) - on, np.float32)]
    return np.concatenate(out)[:-int(0.25 * syl * sr)]


class FakeVieneu:
    sample_rate = SR48

    def __init__(self, **kw):
        self.voices = {}

    def add_voice(self, name, path, denoise=True):
        assert Path(path).is_file()
        LOG["add_voice"].append((name, path))
        self.voices[name] = path

    def remove_voice(self, name):
        self.voices.pop(name, None)

    def infer(self, text, voice=None, ref_audio=None, **kw):
        assert voice in self.voices or ref_audio, "giọng mẫu chưa được nạp"
        LOG["infer"].append(text)
        n = sum(1 for t in text.split() if any(ch.isalnum() for ch in t))
        return np.concatenate([np.zeros(int(0.25 * SR48), np.float32), tones(n, 150.0, 1 / 3.8),
                               np.zeros(int(0.4 * SR48), np.float32)])

    def save(self, audio, path):
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR48)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())


fake = types.ModuleType("vieneu")
fake.Vieneu = FakeVieneu
fake.__spec__ = importlib.machinery.ModuleSpec("vieneu", None)
sys.modules["vieneu"] = fake

import test_khuondoc as T  # noqa: E402  (fake edge-tts for the other voices)
from tiktok_agent import khuondoc, voicematch, voiceclone  # noqa: E402
from tiktok_agent import worker as W  # noqa: E402

N = {"n": 0}


def check(cond: bool, what: str) -> None:
    N["n"] += 1
    print(("  ✅ " if cond else "  ❌ ") + what)
    assert cond, what


def make_sample(path: Path, sentences: int = 6) -> Path:
    """A recorded 'speaker': 3 phrases per sentence, 0.2 s between phrases, 0.7 s between sentences, 130 Hz."""
    parts = [np.zeros(int(0.3 * SR48), np.float32)]
    for _ in range(sentences):
        for k in range(3):
            parts.append(tones(7, 130.0, 1 / 3.5))
            parts.append(np.zeros(int((0.2 if k < 2 else 0.7) * SR48), np.float32))
    w = path.with_suffix(".wav")
    with wave.open(str(w), "wb") as fh:
        fh.setnchannels(1)
        fh.setsampwidth(2)
        fh.setframerate(SR48)
        fh.writeframes((np.concatenate(parts) * 32767).astype("<i2").tobytes())
    if path.suffix != ".wav":
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(w), "-c:a", "libopus", str(path)], check=True)
    return path


SRC = make_sample(TMP / "mau.ogg")
SHORT = TMP / "short.wav"
with wave.open(str(SHORT), "wb") as fh:
    fh.setnchannels(1)
    fh.setsampwidth(2)
    fh.setframerate(SR48)
    fh.writeframes((tones(5, 130.0, 0.3) * 32767).astype("<i2").tobytes())


def fake_download(file_id: str, dst: Path) -> None:
    shutil.copy(file_id, dst)


W._tg_download = fake_download
W.WORKER_TOKEN = "t"


def cont(nxt: dict) -> dict:
    return W.cont(nxt, "t")


def buttons(r: dict) -> list[str]:
    out = []
    for m in r["messages"]:
        mk = m["payload"].get("reply_markup") or {}
        if isinstance(mk, str):
            import json
            mk = json.loads(mk)
        out += [b["callback_data"] for row in mk.get("inline_keyboard", []) for b in row]
    return out


def text(r: dict) -> str:
    return "\n".join(str(m["payload"].get("text") or m["payload"].get("caption") or "") for m in r["messages"])


# ---------------------------------------------------------------- tests

def test_analyse():
    st = voiceclone.analyse(SRC, TMP / "an")
    p = st["pauses"]
    check(abs(p["phrase"] - 0.2) <= 0.04 and abs(p["sentence"] - 0.7) <= 0.05,
          f"đo khoảng ngắt của người nói: vế {p['phrase']}s, câu {p['sentence']}s (mẫu 0.2 / 0.7)")
    check(voiceclone.REF_MIN <= st["ref_speech"] and st["ref_sec"] <= voiceclone.REF_MAX + 0.2,
          f"đoạn tham chiếu {st['ref_sec']}s (≤ 8s, có {st['ref_speech']}s tiếng nói)")
    check(abs(st["f0"] - 130) <= 5, f"cao độ mẫu {st['f0']} Hz")
    try:
        voiceclone.analyse(SHORT, TMP / "an2")
        ok = False
    except ValueError as e:
        ok = "quá ít tiếng nói" in str(e)
    check(ok, "mẫu quá ngắn → báo lỗi dễ hiểu")


def test_consent_gate_and_cancel():
    r = W.receive_audio({"file_id": str(SRC), "file_size": 1000, "kind": "voice", "mime_type": "audio/ogg"})
    vid = [b for b in buttons(r) if b.startswith("gk:")][0].split(":")[1]
    check("đã đồng ý" in text(r) and f"gn:{vid}" in buttons(r), "tin nhắn thoại → hỏi xác nhận người nói đã đồng ý")
    v = {"engine": "clone", "id": vid}
    check(not W.engine_ok(v) and v not in [x for _, x in W.wvoice_presets()], "chưa xác nhận → chưa dùng được")
    W.delete_sample(int(vid), None, cancelled=True)
    check(vid not in W.samples() and not W.sample_dir(vid).exists(), "❌ Huỷ → xoá file mẫu")


def test_setup_and_default():
    LOG["add_voice"].clear()
    r = W.receive_audio({"file_id": str(SRC), "file_size": 1000, "file_name": "ong_noi.m4a",
                         "caption": "giọng mẫu Ông nội", "kind": "audio", "mime_type": "audio/mp4"})
    vid = [b for b in buttons(r) if b.startswith("gk:")][0].split(":")[1]
    check(W.samples()[vid]["name"] == "Ông nội", "file kèm chú thích “giọng mẫu Tên” → giọng mẫu, đặt tên theo chú thích")
    r = W.consent_sample(int(vid), None)
    check(r["next"] == {"action": "vsample", "id": int(vid)} and W.samples()[vid]["consent"]["text"] == W.CONSENT_TEXT,
          "xác nhận → lưu lời xác nhận, bắt đầu phân tích")
    r = cont(r["next"])
    check(W.samples()[vid]["status"] == "ready" and W.wisdom_voice_default() == {"engine": "clone", "id": vid},
          "phân tích xong → thành giọng đọc mặc định của chủ đề 3")
    check(any(m["method"] == "sendAudio" for m in r["messages"]) and "Giọng mẫu" in text(r),
          "gửi ngay bản nghe thử 2 câu bằng giọng mẫu")
    check(LOG["add_voice"] and LOG["add_voice"][-1][1].endswith("ref.wav"), "mô hình nạp đoạn tham chiếu của mẫu")
    check(("🧬 Giọng mẫu: Ông nội", {"engine": "clone", "id": vid}) in W.wvoice_presets(),
          "🎙 Giọng khác có cả giọng mẫu")
    r = W.samples_cmd()
    check("Ông nội" in text(r) and "đang dùng" in text(r) and f"gx:{vid}" in buttons(r), "/giongmau liệt kê giọng mẫu")
    return vid


def test_reading_keeps_the_sample():
    vid = next(k for k, v in W.samples().items() if v.get("status") == "ready")
    sc = {"kind": "wisdom", "title": "T", "scenes": [{"narration": khuondoc.clean(x), "doc": x} for x in T.SCRIPT6]}
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 30})
    W.DB_.update_content(cid, script=sc, status="voice_review")
    LOG["infer"].clear()
    meta, _ = W._wisdom_meta(cid, sc, {"engine": "clone", "id": vid})
    st = khuondoc.settings(W.wstyle())
    ph = khuondoc.plan(T.SCRIPT6, khuondoc.clone_settings(st, W.resolve_voice({"engine": "clone", "id": vid})))
    check(len(LOG["infer"]) == len(ph) and all("|" not in t for t in LOG["infer"]), f"đọc từng vế bằng giọng mẫu ({len(ph)})")
    out = Path(meta["path"])
    gaps, onsets = T.runs(out, 0.15)
    want = [p["pause"] for p in ph[:-1]]
    err = max(abs((b - a) - w) for (a, b), w in zip(gaps, want))
    check(len(gaps) == len(want) and err <= 0.05, f"khoảng ngắt theo người nói trong mẫu (lệch {err:.3f}s)")
    u = sorted(set(round(w, 3) for w in want))
    check(len(u) == 3 and abs(u[0] - 0.2) <= 0.04 and abs(u[1] - 0.7) <= 0.04 and u[2] == 1.0,
          f"ngắt giữa vế / câu lấy từ mẫu (0.2 / 0.7), trước câu kết 1.0: {u}")
    fit = meta["report"]["speech_fit"]
    check(all(x["tempo"] == 1.0 for x in fit.values()), "giữ nhịp nói của giọng mẫu (không kéo tốc độ)")
    sp = T.speed(meta, False)
    check(abs(sp - 3.8) / 3.8 <= 0.1, f"tốc độ giữ như mô hình nói: {sp:.2f} âm tiết/s")
    check(meta["report"]["eq"] is False and meta["report"]["pitch_shift_semitones"] == 0,
          "không EQ, không nén, không đổi cao độ")
    m = voicematch.measure(out, meta["words"][0]["start"], meta["words"][-1]["end"])
    check(abs(m["f0"] - 150) <= 4, f"cao độ đầu ra {m['f0']:.1f} Hz = giọng mô hình sao chép (150 Hz)")
    i = khuondoc.lufs(out)
    check(abs(i + 16) <= 1, f"âm lượng {i:.2f} LUFS")
    lag = max(abs(c["start"] - o) for c, o in zip(meta["cues"], onsets))
    check(lag <= 0.1, f"phụ đề lệch {lag:.3f}s")


def test_reply_at_voice_step():
    sc = {"kind": "wisdom", "title": "T", "scenes": [{"narration": khuondoc.clean(x), "doc": x} for x in T.SCRIPT6[:3]]}
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 30})
    W.DB_.update_content(cid, script=sc, status="voice_review")
    r = W.receive_audio({"file_id": str(SRC), "file_size": 1000, "file_name": "a.mp3", "kind": "audio",
                         "reply_to_text": f"🎙 #{cid} · Bước 4/7 – duyệt giọng đọc [GIONGDOC:{cid}]"})
    vid = [b for b in buttons(r) if b.startswith("gk:")][0].split(":")[1]
    check(not list((DATA / "music").glob("*")) if (DATA / "music").exists() else True,
          "trả lời tin giọng đọc bằng file → là giọng mẫu, không bị lấy làm nhạc nền")
    r = cont(W.consent_sample(int(vid), None)["next"])
    check(r["next"] == {"action": "wvoice", "id": cid}, "xác nhận xong → đọc lại đúng video đó bằng giọng mẫu")
    r = cont(r["next"])
    check("🧬 Giọng mẫu" in text(r) and W.DB_.get_content(cid)["script"]["wisdom"]["voice"] == {"engine": "clone",
                                                                                                 "id": vid},
          "bước giọng đọc của video hiện giọng mẫu")


def test_music_still_music():
    mp3 = TMP / "nhac.mp3"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=f=220:d=5", str(mp3)], check=True)
    n = len(W.samples())
    W.receive_audio({"file_id": str(mp3), "file_size": 1000, "file_name": "nhac.mp3", "kind": "audio"})
    check(len(W.samples()) == n and any(W.music_dir().glob("*.mp3")), "file mp3 bình thường vẫn vào thư viện nhạc")


def test_delete_and_missing_model():
    vid = next(k for k, v in W.samples().items() if v.get("status") == "ready")
    W.use_sample(int(vid), None)
    W.delete_sample(int(vid), None)
    check(vid not in W.samples() and W.wisdom_voice_default().get("engine") == "google",
          "xoá giọng mẫu đang dùng → về giọng mặc định")
    orig = voiceclone.available
    voiceclone.available = lambda: False
    try:
        r = W.receive_audio({"file_id": str(SRC), "file_size": 1000, "kind": "voice"})
        v2 = [b for b in buttons(r) if b.startswith("gk:")][0].split(":")[1]
        r = cont(W.consent_sample(int(v2), None)["next"])
        check("chưa cài mô hình" in text(r) and W.wisdom_voice_default().get("engine") == "google",
              "VPS chưa cài VieNeu → báo cập nhật, không đổi giọng")
    finally:
        voiceclone.available = orig


def test_tokenizers_has_encode():
    """vieneu 3.9 needs tokenizers>=0.20 with no upper bound; tokenizers 1.0 removed Tokenizer.encode and the sample
    voice failed with "'tokenizers.Tokenizer' object has no attribute 'encode'". Checked on the real packages in a
    separate process (this file replaces vieneu with a fake)."""
    req = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    i = next(k for k, ln in enumerate(req) if ln.startswith("vieneu"))
    check(req[i + 1].split("#")[0].strip() == "tokenizers>=0.20,<1",
          "requirements.txt: tokenizers>=0.20,<1 ngay dưới vieneu")
    code = ("import importlib.util, sys\n"
            "if importlib.util.find_spec('vieneu') is None: print('skip'); sys.exit()\n"
            "import tokenizers, vieneu\n"
            "print(tokenizers.__version__, hasattr(tokenizers.Tokenizer, 'encode'))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
    got = (out.stdout.strip().splitlines() or [""])[-1]
    if got == "skip":
        print("  ⏭ máy này chưa cài vieneu: bỏ qua kiểm tra import thật (chạy trong Docker để kiểm)")
        return
    check(out.returncode == 0 and got.endswith("True"),
          f"import vieneu + tokenizers thật: Tokenizer.encode còn ({got or out.stderr.strip()[-200:]})")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"▶ {name}")
            fn()
    print(f"\n{N['n']} kiểm tra đạt")
