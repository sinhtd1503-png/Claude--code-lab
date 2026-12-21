"""🎛 Phương án giọng (topic 3 – Lời răn dạy): 6 voice options, each tuned by tone layers (tốc độ, độ lớn, độ trầm,
độ khàn, nhấn giọng, ngắt nghỉ) → 🔊 nghe thử → ✅ dùng; still not right → description in words or a giọng mẫu.

Run:  python3 tests/test_phuong_an_giong.py

The point of the feature is that every choice is HEARD, so the layers are checked on the audio itself (pace, median
pitch, loudness, silences, noise of the husky voice, the opening phrase's emphasis), with the fake edge-tts of
test_khuondoc. Also checked: the old knobs the template used to undo (a voice's own pitch / rate, /giongdoc rate)
now change the sound, and the whole Telegram flow.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

TMP = Path(tempfile.mkdtemp(prefix="phuong_an_giong_"))
DATA = TMP / "data"
DATA.mkdir()
(TMP / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                                 .replace('data_dir: "data"', f'data_dir: "{DATA}"'), encoding="utf-8")
os.environ["AGENT_CONFIG"] = str(TMP / "config.yaml")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
for k in ("GEMINI_API_KEY", "ELEVENLABS_API_KEY", "PIXABAY_API_KEY"):
    os.environ.pop(k, None)

import test_khuondoc as T  # noqa: E402  (fake edge-tts, SCRIPT6, measuring helpers)
from tiktok_agent import khuondoc, voicematch, wisdom  # noqa: E402
from tiktok_agent import worker as W  # noqa: E402

W.WORKER_TOKEN = "t"
NAM = {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-15%"}
LINES = T.SCRIPT6[:4]
N = {"n": 0}


def check(cond: bool, what: str) -> None:
    N["n"] += 1
    print(("  ✅ " if cond else "  ❌ ") + what)
    assert cond, what


def read(voice: dict, name: str, tweaks: dict | None = None, lines=None) -> dict:
    return khuondoc.read(lines or LINES, voice, TMP / name, {}, tweaks)


def f0(meta: dict) -> float:
    return voicematch.measure(Path(meta["path"]), meta["words"][0]["start"], meta["words"][-1]["end"])["f0"]


def gaps(meta: dict) -> list[float]:
    return [round(b - a, 3) for a, b in T.runs(Path(meta["path"]), 0.15)[0]]


def hf_ratio(meta: dict) -> float:
    """Share of the energy above 1.2 kHz while speaking (the fake voice's harmonics stop at ~600 Hz)."""
    x = T.decode(Path(meta["path"]))
    a, b = int(meta["words"][0]["start"] * T.SR), int(meta["words"][-1]["end"] * T.SR)
    X = np.abs(np.fft.rfft(x[a:b])) ** 2
    f = np.fft.rfftfreq(b - a, 1 / T.SR)
    return float(X[f > 1200].sum() / X.sum())


def phrase_db(meta: dict, k: int) -> float:
    x = T.decode(Path(meta["path"]))
    ws = [w for w in meta["words"] if w["phrase"] == k]
    seg = x[int(ws[0]["start"] * T.SR):int(ws[-1]["end"] * T.SR)]
    return 20 * np.log10(float(np.sqrt(np.mean(seg ** 2))) + 1e-9)


def head_lift(meta: dict) -> float:
    """How much louder (dB) the opening phrase of a sentence is than the phrase after it, on average."""
    ph = meta["phrases"]
    d = [phrase_db(meta, k) - phrase_db(meta, k + 1) for k in range(len(ph) - 1)
         if ph[k + 1]["sentence"] == ph[k]["sentence"] and k == min(j for j, p in enumerate(ph)
                                                                     if p["sentence"] == ph[k]["sentence"])]
    return float(np.mean(d))


def buttons(r: dict) -> list[str]:
    out = []
    for m in r["messages"]:
        mk = m["payload"].get("reply_markup") or {}
        mk = json.loads(mk) if isinstance(mk, str) else mk
        out += [b["callback_data"] for row in mk.get("inline_keyboard", []) for b in row]
    return out


def labels(r: dict) -> list[str]:
    out = []
    for m in r["messages"]:
        mk = m["payload"].get("reply_markup") or {}
        mk = json.loads(mk) if isinstance(mk, str) else mk
        out += [b["text"] for row in mk.get("inline_keyboard", []) for b in row]
    return out


def text(r: dict) -> str:
    return "\n".join(str(m["payload"].get("text") or m["payload"].get("caption") or "") for m in r["messages"])


def tap(data: str, mid: int | None = 77) -> dict:
    return W.tg_button({"data": data, "message_id": mid, "chat_id": os.environ["TELEGRAM_CHAT_ID"]}, "t")


def cont(r: dict) -> dict:
    return W.cont(r["next"], "t")


# ---------------------------------------------------------------- every layer is heard

BASE: dict = {}


def test_base():
    T.F0_BASE["hz"] = 118.0
    BASE["m"] = read(NAM, "base")
    BASE["pace"] = T.speed(BASE["m"], False)
    BASE["f0"] = f0(BASE["m"])
    BASE["lufs"] = khuondoc.lufs(Path(BASE["m"]["path"]))
    BASE["gaps"] = gaps(BASE["m"])
    BASE["hf"] = hf_ratio(BASE["m"])
    check(abs(BASE["pace"] - 4.2) / 4.2 < 0.06 and abs(BASE["f0"] - 108) < 5 and abs(BASE["lufs"] + 16) < 1,
          f"mức vừa = khuôn như cũ: {BASE['pace']:.2f} âm tiết/s, {BASE['f0']:.0f} Hz, {BASE['lufs']:.1f} LUFS")


def test_speed():
    for lv, k in (("cham", 0.85), ("nhanh", 1.12)):
        m = read({**NAM, "tone": {"speed": lv}}, f"speed_{lv}")
        p = T.speed(m, False)
        check(abs(p / BASE["pace"] - k) < 0.05, f"⏩ tốc độ {lv}: {p:.2f} âm tiết/s = {p / BASE['pace']:.2f} × vừa")
    m = read({**NAM, "tone": {"speed": "cham"}}, "speed_cham2")
    check(m["duration"] > BASE["m"]["duration"] * 1.08, f"⏩ chậm → bài đọc dài hơn ({m['duration']:.1f}s)")


def test_depth():
    for lv, st in (("cao", 1.5), ("tram", -1.5), ("sau", -3.0)):
        m = read({**NAM, "tone": {"depth": lv}}, f"depth_{lv}")
        want = BASE["f0"] * 2 ** (st / 12)
        got = f0(m)
        check(abs(got - want) < 3.5, f"🎚 độ trầm {lv}: {got:.1f} Hz (muốn ≈ {want:.1f} Hz, vừa {BASE['f0']:.1f})")
    nu = {"voice": "vi-VN-HoaiMyNeural", "pitch": "-5Hz", "rate": "-10%"}
    a, b = f0(read(nu, "nu_vua")), f0(read({**nu, "tone": {"depth": "tram"}}, "nu_tram"))
    check(b < a * 0.94, f"🎚 giọng nữ cũng trầm xuống: {a:.1f} → {b:.1f} Hz")


def test_loud():
    for lv, want in (("nho", -20.0), ("lon", -13.0)):
        m = read({**NAM, "tone": {"loud": lv}}, f"loud_{lv}")
        i = khuondoc.lufs(Path(m["path"]))
        check(abs(i - want) < 1.0, f"🔊 độ lớn {lv}: {i:.1f} LUFS (muốn {want})")
    st = khuondoc.settings({}, None, {"loud": "nho"})
    check(st["music_below_voice_db"] == 11, "🔊 giọng nhỏ đi 4 dB → nhạc nền vẫn ở mức cũ (cách giọng 11 dB)")


def test_pause():
    for lv, k in (("ngan", 0.75), ("dai", 1.4)):
        g = gaps(read({**NAM, "tone": {"pause": lv}}, f"pause_{lv}"))
        err = max(abs(a - b * k) for a, b in zip(g, BASE["gaps"]))
        check(len(g) == len(BASE["gaps"]) and err < 0.05, f"⏸ ngắt {lv}: mọi khoảng lặng × {k} (lệch {err:.3f}s)")


def test_rasp():
    hf = {}
    for lv in ("hoi", "khan"):
        m = read({**NAM, "tone": {"rasp": lv}}, f"rasp_{lv}")
        hf[lv] = hf_ratio(m)
        check(len(gaps(m)) == len(BASE["gaps"]), f"🪵 {lv}: khoảng lặng vẫn lặng (không có tiếng xì nền)")
        check(m["report"]["rasp"] == (1 if lv == "hoi" else 2), "🪵 báo cáo ghi độ khàn")
    check(BASE["hf"] < 0.001 and hf["hoi"] > 0.01 and hf["khan"] > max(0.03, hf["hoi"] * 2),
          f"🪵 độ khàn nghe rõ: hơi thở/tiếng rè ≥ 1.2 kHz {BASE['hf']:.4f} → {hf['hoi']:.4f} → {hf['khan']:.4f}")


def head_f0(meta: dict) -> tuple[float, float]:
    """Median pitch of the opening phrases of the sentences and of the phrases right after them."""
    ph, hs, bs = meta["phrases"], [], []
    for k in range(len(ph) - 1):
        if ph[k + 1]["sentence"] == ph[k]["sentence"] and (k == 0 or ph[k - 1]["sentence"] != ph[k]["sentence"]):
            for j, out in ((k, hs), (k + 1, bs)):
                ws = [w for w in meta["words"] if w["phrase"] == j]
                out.append(voicematch.measure(Path(meta["path"]), ws[0]["start"], ws[-1]["end"])["f0"])
    return float(np.median(hs)), float(np.median(bs))


def test_stress():
    manh = read({**NAM, "tone": {"stress": "manh"}}, "stress_manh")
    deu = read({**NAM, "tone": {"stress": "deu"}}, "stress_deu")
    for name, m, up in (("vừa", BASE["m"], 8), ("nhấn mạnh", manh, 16), ("đều đều", deu, 0)):
        h, b = head_f0(m)
        want = 12 * np.log2((108 + up) / 108)
        got = 12 * np.log2(h / b)
        check(abs(got - want) < 0.4, f"💥 {name}: vế đầu câu cao hơn vế sau {got:+.2f} cung (muốn +{up}Hz ≈ "
                                     f"{want:+.2f} cung)")
    lift_m, lift_v = head_lift(manh), head_lift(BASE["m"])
    check(lift_m > lift_v + 1.5, f"💥 nhấn mạnh: vế đầu câu to hơn vế sau {lift_m:.1f} dB (vừa {lift_v:.1f} dB)")
    check(abs(head_lift(deu) - lift_v) < 1.0, "💥 đều đều: không thêm âm lượng")


def test_old_knobs_now_heard():
    """Before: the template pulled every NamMinh voice back to 108 Hz and stretched every rate back to 4.2 syl/s,
    so 'Nam sâu lắng, chậm rãi' (-20Hz, -18%) or /giongdoc rate sounded like the default voice."""
    m = read({**NAM, "pitch": "-20Hz"}, "own_pitch")
    check(abs(f0(m) - 98) < 4 and m["report"]["pitch_shift_semitones"] == 0,
          f"giọng chọn -20Hz giữ -20Hz: {f0(m):.1f} Hz (trước đây bị kéo về 108)")
    m = read({**NAM, "rate": "-25%"}, "own_rate")
    want = 4.2 * 75 / 85
    check(abs(T.speed(m, False) - want) / want < 0.05,
          f"giọng chọn chậm hơn 10% đọc chậm hơn: {T.speed(m, False):.2f} âm tiết/s (muốn {want:.2f})")
    m = read(NAM, "tweak_rate", {"rate_shift_pct": -10})
    check(abs(T.speed(m, False) - want) / want < 0.05, "/giongdoc tốc độ −10% nghe chậm hẳn (không bị kéo lại)")
    T.F0_BASE["hz"] = 140.0
    m = read(NAM, "still_fit")
    T.F0_BASE["hz"] = 118.0
    check(m["report"]["pitch_shift_semitones"] <= -1.5, "giọng mặc định lệch cao vẫn được kéo về khuôn")


def test_clone_layers():
    """A sample voice (giọng mẫu) keeps its own pace, but the speed and depth layers still move it."""
    sr = T.SR

    def synth(ph, out):
        toks = [t for t in khuondoc._tts_text(ph["text"]).split() if khuondoc.WORD_RE.search(t)]
        syl = 1 / 3.8
        x = np.concatenate([np.concatenate([T._tone(int(0.75 * syl * sr), 150.0), np.zeros(int(0.25 * syl * sr),
                                                                                             np.float32)])
                            for _ in toks])
        T._write(out.with_suffix(".wav"), x)
        return out.with_suffix(".wav"), []
    v = {"engine": "clone", "id": "1", "ref": "x.wav", "pauses": {}}
    a = khuondoc.read(LINES[:2], v, TMP / "clone_vua", {}, synth=synth)
    b = khuondoc.read(LINES[:2], {**v, "tone": {"speed": "cham", "depth": "tram"}}, TMP / "clone_tone", {},
                      synth=synth)
    ra = khuondoc.lufs(Path(b["path"]))
    check(b["duration"] > a["duration"] * 1.1, f"🧬 giọng mẫu chậm lại theo lớp tốc độ: {a['duration']:.1f}s → "
                                               f"{b['duration']:.1f}s")
    check(abs(f0(b) - 150 * 2 ** (-1.5 / 12)) < 4 and b["report"]["eq"] is False and abs(ra + 16) < 1,
          f"🧬 giọng mẫu trầm xuống {f0(b):.1f} Hz, vẫn không EQ, {ra:.1f} LUFS")


# ---------------------------------------------------------------- Telegram

def _video(lines=None) -> int:
    sc = {"kind": "wisdom", "title": "T", "scenes": [{"narration": khuondoc.clean(x), "doc": x}
                                                    for x in (lines or T.SCRIPT6[:3])]}
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 30})
    W.DB_.update_content(cid, script=sc, status="voice_review")
    W.prepare_wisdom_audio(cid)
    return cid


def test_flow_in_a_video():
    cid = _video()
    r = W.reply(W.voice_review_msg(cid))
    check(f"vo:{cid}" in buttons(r) and f"nv:{cid}" not in buttons(r) and f"vd:{cid}" not in buttons(r),
          "bước giọng đọc: nút 🎛 Phương án giọng thay cho Giọng khác / Tự nhập giọng")
    r = tap(f"vo:{cid}")
    opts = [b for b in buttons(r) if b.startswith("vp:")]
    check(len(opts) == 6 and f"vz:{cid}" in buttons(r) and "Ông cụ từng trải" in text(r) and "Bước 1/3" in text(r),
          "bước 1: 6 phương án giọng (+ nút không phương án nào hợp)")
    r = tap(opts[0])
    check(r["next"] == {"action": "vtry", "id": cid}, "chọn phương án → đọc thử ngay")
    T.CALLS.clear()
    T.GOOGLE_CALLS.clear()
    r = cont(r)
    a = r["messages"][0]
    check(a["method"] == "sendAudio" and "Ông cụ" in text(r) and "Bước 3/3" in text(r), "gửi bản nghe thử phương án")
    said = [c["body"]["input"]["text"] for c in T.GOOGLE_CALLS]
    check(said and said[0].startswith("Có những điều trong cuộc sống") and not T.CALLS
          and all(c["body"]["voice"]["name"] == "vi-VN-Chirp3-HD-Algenib" for c in T.GOOGLE_CALLS),
          "nghe thử bằng chính 2 câu đầu của video, giọng Google Algenib (không gọi Microsoft)")
    lb = labels(r)
    check(all(x in lb for x in ("⏩ ✅Chậm", "🎚 ✅Vừa", "🪵 ✅Trong", "⏸ ✅Dài", "🔊 ✅Vừa", "💥 ✅Vừa")),
          "bước 2: 6 hàng lớp, ✅ đúng mức của phương án Ông cụ")
    code = {t: d for t, d in zip(labels(r), buttons(r))}
    r = tap(code["🪵 Khàn"], mid=91)
    e = r["messages"][0]
    check(e["method"] == "editMessageReplyMarkup" and e["payload"]["message_id"] == 91,
          "bấm 1 mức → sửa ngay nút trên tin nghe thử (không gửi tin mới)")
    r = tap(code["🎚 Rất trầm"], mid=91)
    lb = labels(r)
    check("🪵 ✅Khàn" in lb and "🎚 ✅Rất trầm" in lb and any("đã chỉnh 2 lớp" in x for x in lb),
          "chọn 2 lớp → nút 🔊 Nghe thử ngay (đã chỉnh 2 lớp)")
    r = cont(tap(f"vt:{cid}"))
    check(r["messages"][0]["method"] == "sendAudio" and "khàn" in text(r) and not any("đã chỉnh" in x for x in labels(r)),
          "🔊 nghe lại với lớp mới")
    r = tap(f"vu:{cid}")
    check(r["next"] == {"action": "wvoice", "id": cid, "draft": 1}, "✅ Dùng giọng này → đọc lại lời của video")
    r = cont(r)
    v = W.DB_.get_content(cid)["script"]["wisdom"]["voice"]
    check(v.get("option") == "ongcu" and v["tone"]["rasp"] == "khan" and v["tone"]["depth"] == "sau",
          "video lưu giọng Ông cụ + lớp đã chỉnh")
    check("Ông cụ" in text(r) and f"na:{cid}" in buttons(r) and r.get("next") is None,
          "quay về bước duyệt giọng (chờ bạn duyệt, không tự chạy tiếp)")
    meta = json.loads((DATA / "audio" / str(cid) / "wisdom" / "narration.json").read_text(encoding="utf-8"))
    check(meta["report"]["rasp"] == 2 and meta["report"]["tone_semitones"] == -3.0, "bài đọc của video áp đúng lớp")
    check(W.wisdom_voice_default() == v, "giọng này thành giọng mặc định cho video Lời răn dạy sau")
    r = tap(f"vz:{cid}")
    check(f"[GIONGDOC:{cid}]" in text(r) and "Mô tả bằng lời" in text(r) and "Giọng mẫu" in text(r)
          and f"vo:{cid}" in buttons(r) and "vs:0" in buttons(r),
          "😕 Vẫn chưa ưng → mới tới mô tả bằng lời hoặc gửi file giọng mẫu")
    r = tap("vs:0")
    check("[GIONGMAU]" in text(r), "🧬 Giọng mẫu đã có → /giongmau")


def test_music_follows_loudness():
    cid = _video(T.SCRIPT6[:2])
    W.DB_.kv_set(W.VDRAFT_KEY, {})
    tap(f"vp:{cid * 100 + 3}")          # 👩 Người mẹ dịu dàng: nhỏ nhẹ
    cont(tap(f"vu:{cid}"))
    item = W.DB_.get_content(cid)
    check(item["script"]["wisdom"]["voice"]["name"] == "Vindemiatrix", "phương án Người mẹ = giọng nữ Google Vindemiatrix")
    check(W.cfg_for(item)["video"]["music_below_voice_db"] == 11, "giọng nhỏ nhẹ → nhạc cách giọng 11 dB (nhạc giữ mức)")


def test_description():
    cid = _video(T.SCRIPT6[:2])
    W.DB_.update_content(cid, script={**W.DB_.get_content(cid)["script"],
                                      "wisdom": {"voice": {**NAM, "rate": "-12%"}}})
    r = W.wisdom_voice_step(cid, text="trầm hơn nữa, khàn")
    v = W.DB_.get_content(cid)["script"]["wisdom"]["voice"]
    check(v["tone"]["depth"] == "sau" and v["tone"]["rasp"] == "hoi", f"lời ngắn 'trầm hơn nữa, khàn' → lớp: {v['tone']}")
    check("độ trầm: rất trầm" in text(r), "báo lại đã chỉnh gì")
    seen = {}

    def fake_pick(desc, cur):
        seen["desc"] = desc
        return wisdom.GoogleVoicePick(name="Algenib", note_vi="Giọng ông cụ kể chuyện",
                                      tone=wisdom.ToneLevels(speed="cham", rasp="khan", depth="tram", pause="dai"))
    wisdom.design_google_voice = fake_pick
    W.BUDGET.ensure = lambda *a, **k: None  # the Claude budget is approved
    r = W.wisdom_voice_step(cid, text="giọng ông cụ miền Bắc khàn khàn, chậm rãi như kể chuyện cho cháu nghe")
    v = W.DB_.get_content(cid)["script"]["wisdom"]["voice"]
    check(seen and v["engine"] == "google" and v["name"] == "Algenib" and v["tone"]["rasp"] == "khan"
          and v["tone"]["speed"] == "cham", "mô tả dài → Claude chọn giọng Google + mức từng lớp")
    check("Giọng ông cụ kể chuyện" in text(r) and "khàn" in text(r), "báo lại giọng đã chọn và các lớp")
    schema = json.dumps(wisdom.GoogleVoicePick.model_json_schema(), ensure_ascii=False)
    check("rasp" in schema and "khan" in schema and "Độ khàn" in schema, "Claude được hỏi đủ các lớp giọng")


def test_default_voice_from_giongdoc():
    W.DB_.kv_set(W.VDRAFT_KEY, {})
    r = W.khuon_cmd("/giongdoc")
    check("vo:0" in buttons(r), "/giongdoc có nút 🎛 Phương án giọng")
    r = tap("vp:5")                      # 🧑 Người anh tâm tình
    r = cont(r)
    check(r["messages"][0]["method"] == "sendAudio" and "Người anh" in text(r), "không có video: đọc 2 câu mẫu")
    r = tap("vu:0")
    check(r.get("next") is None and W.wisdom_voice_default()["option"] == "anh", "✅ Dùng → giọng mặc định chủ đề 3")
    r = W.wisdom_voice_step(0, text="chậm hơn, nhỏ nhẹ hơn")
    t = W.wisdom_voice_default()
    check(r["messages"][-1]["method"] == "sendAudio" and W._draft(0)["tone"]["speed"] == "cham"
          and W._draft(0)["tone"]["loud"] == "vua" and t["option"] == "anh",
          "mô tả từ /giongdoc → nghe thử ngay, chưa đổi giọng mặc định khi chưa bấm Dùng")


def test_length_follows_tone():
    a = khuondoc.length_budget(60, khuondoc.settings({}))
    b = khuondoc.length_budget(60, khuondoc.settings({}, None, {"speed": "cham", "pause": "dai"}))
    check(b["syllables_max"] < a["syllables_max"] * 0.9, f"giọng chậm, ngắt dài → kịch bản ngắn hơn: "
                                                          f"{a['syllables_max']} → {b['syllables_max']} âm tiết")
    sc = {"kind": "wisdom", "scenes": [{"narration": khuondoc.clean(x), "doc": x} for x in T.SCRIPT6],
          "wisdom": {"voice": {**NAM, "tone": {"speed": "cham"}}}}
    _, slow = W.reading_estimate(sc)
    _, norm = W.reading_estimate({**sc, "wisdom": {"voice": NAM}})
    check(slow > norm * 1.1, f"ước tính thời lượng theo lớp tốc độ: {norm:.1f}s → {slow:.1f}s")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"▶ {name}")
            fn()
    print(f"\n{N['n']} kiểm tra đạt")
