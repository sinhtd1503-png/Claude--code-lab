"""Topic 3 (Lời răn dạy) reads with Google Cloud Text-to-Speech, Chirp 3 HD voices, instead of Microsoft (edge-tts);
after each approval the bot shows where the video stands (✅ done / 👉 waiting for you / ⬜ still to do).

Run:  python3 tests/test_giong_google.py

Google's REST endpoint is replaced by test_khuondoc's fake (googletts._post): it answers the real request built by
googletts.synth (base64 WAV, speakingRate applied, no word timings — like Chirp 3 HD). Failures are injected per
request: HTTP 429 / 403 / 400 bodies like Google's. Waits are recorded, not slept.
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

TMP = Path(tempfile.mkdtemp(prefix="giong_google_"))
DATA = TMP / "data"
DATA.mkdir()
(TMP / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                                 .replace('data_dir: "data"', f'data_dir: "{DATA}"'), encoding="utf-8")
os.environ["AGENT_CONFIG"] = str(TMP / "config.yaml")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
for k in ("GEMINI_API_KEY", "ELEVENLABS_API_KEY", "PIXABAY_API_KEY"):
    os.environ.pop(k, None)

import test_khuondoc as T  # noqa: E402  (fake Google endpoint + fake edge-tts, SCRIPT6, measuring helpers)
from tiktok_agent import googletts, khuondoc, video, voicematch  # noqa: E402
from tiktok_agent import worker as W  # noqa: E402

W.WORKER_TOKEN = "t"
FAIL = {"starts": (), "status": 0, "message": "", "next": 0}
WAITS: list[float] = []
video._sleep = WAITS.append
khuondoc._sleep = lambda sec: None


def google(url, json=None, timeout=None, headers=None):
    text = json["input"]["text"]
    if FAIL["next"] > 0 or any(text.startswith(s) for s in FAIL["starts"]):
        FAIL["next"] = max(0, FAIL["next"] - 1)
        T.GOOGLE_CALLS.append({"url": url, "body": json, "key": (headers or {}).get("X-goog-api-key"), "failed": 1})
        return T._Resp(FAIL["status"], {"error": {"code": FAIL["status"], "message": FAIL["message"]}})
    return T.fake_google_post(url, json=json, timeout=timeout, headers=headers)


googletts._post = google
N = {"n": 0}


def check(cond: bool, what: str) -> None:
    N["n"] += 1
    print(("  ✅ " if cond else "  ❌ ") + what)
    assert cond, what


def reset(starts=(), status=0, message="", nxt=0) -> None:
    T.GOOGLE_CALLS.clear()
    T.CALLS.clear()
    WAITS.clear()
    FAIL.update(starts=starts, status=status, message=message, next=nxt)


def ok_calls() -> list[dict]:
    return [c for c in T.GOOGLE_CALLS if not c.get("failed")]


def texts(r: dict) -> str:
    return "\n".join(str(m["payload"].get("text") or m["payload"].get("caption") or "") for m in r["messages"])


def buttons(r: dict) -> list[str]:
    out = []
    for m in r["messages"]:
        mk = m["payload"].get("reply_markup") or {}
        mk = json.loads(mk) if isinstance(mk, str) else mk
        out += [b["callback_data"] for row in mk.get("inline_keyboard", []) for b in row]
    return out


def video_item(lines=None, status="voice_review", voice=None) -> int:
    sc = {"kind": "wisdom", "title": "T", "scenes": [{"narration": khuondoc.clean(x), "doc": x}
                                                    for x in (lines or T.SCRIPT6)]}
    if voice:
        sc["wisdom"] = {"voice": voice}
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 30})
    W.DB_.update_content(cid, script=sc, status=status)
    return cid


def f0(meta: dict, a: float | None = None, b: float | None = None) -> float:
    return voicematch.measure(Path(meta["path"]), meta["words"][0]["start"] if a is None else a,
                              meta["words"][-1]["end"] if b is None else b)["f0"]


# ---------------------------------------------------------------- the Google request and the reading

def test_request():
    reset()
    v = {"engine": "google", "name": "Algenib"}
    meta = khuondoc.read(T.SCRIPT6, v, TMP / "g1", {})
    calls = T.GOOGLE_CALLS
    ph = meta["phrases"]
    check(not T.CALLS and len(calls) == len(ph), f"đọc bằng Google, từng vế ({len(calls)} lần gọi), không gọi Microsoft")
    c = calls[0]
    check(c["url"] == "https://texttospeech.googleapis.com/v1/text:synthesize" and c["key"] == "test-key",
          "REST v1 text:synthesize, khoá gửi trong header X-goog-api-key (không nằm trên URL để khỏi lộ trong log)")
    check(c["body"]["voice"] == {"languageCode": "vi-VN", "name": "vi-VN-Chirp3-HD-Algenib"}
          and c["body"]["audioConfig"]["audioEncoding"] == "LINEAR16" and "pitch" not in c["body"]["audioConfig"],
          "giọng vi-VN-Chirp3-HD-Algenib, WAV, không gửi pitch (Chirp 3 HD không có)")
    rates = {round(x["body"]["audioConfig"]["speakingRate"], 2) for x in calls}
    check(rates == {0.75, 0.85}, f"speakingRate theo khuôn: 2 câu đầu 0.75, phần sau 0.85 ({sorted(rates)})")
    st = khuondoc.settings({})
    exp = khuondoc.expected_duration(khuondoc.plan(T.SCRIPT6, st, v), st)
    check(abs(meta["duration"] - exp) / exp <= 0.10, f"thời lượng {meta['duration']:.1f}s khớp khuôn {exp:.1f}s (±10%)")
    gaps = [round(b - a, 3) for a, b in T.runs(Path(meta["path"]), 0.15)[0]]
    want = [p["pause"] for p in ph[:-1]]
    err = max(abs(g - w) for g, w in zip(gaps, want))
    check(len(gaps) == len(want) and err <= 0.05, f"khoảng lặng đúng khuôn (lệch {err:.3f}s)")
    i = khuondoc.lufs(Path(meta["path"]))
    check(abs(i + 16) <= 1, f"âm lượng {i:.1f} LUFS")


def test_layers_on_google():
    """Chirp 3 HD has no pitch knob: depth, the opening phrase (+8 Hz like before) and /giongdoc pitch are done after
    reading."""
    v = {"engine": "google", "name": "Charon"}
    base = khuondoc.read(T.SCRIPT6[:3], v, TMP / "l0", {})
    deep = khuondoc.read(T.SCRIPT6[:3], {**v, "tone": {"depth": "tram"}}, TMP / "l1", {})
    st = 12 * np.log2(f0(deep) / f0(base))
    check(abs(st + 1.5) < 0.4, f"🎚 trầm: {st:+.2f} cung (muốn −1.5)")
    ph = khuondoc.plan(T.SCRIPT6[:3], khuondoc.settings({}), v)
    k = next(i for i, p in enumerate(ph) if p["head"] and i + 1 < len(ph) and not ph[i + 1]["head"])
    ws = [w for w in base["words"] if w["phrase"] == k]
    ws2 = [w for w in base["words"] if w["phrase"] == k + 1]
    up = 12 * np.log2(f0(base, ws[0]["start"], ws[-1]["end"]) / f0(base, ws2[0]["start"], ws2[-1]["end"]))
    check(abs(up - 12 * np.log2(116 / 108)) < 0.4, f"💥 vế đầu câu mở cao hơn {up:+.2f} cung (như +8 Hz)")
    tw = khuondoc.read(T.SCRIPT6[:3], v, TMP / "l2", {}, {"pitch_shift_hz": 8})
    st = 12 * np.log2(f0(tw) / f0(base))
    check(abs(st - 12 * np.log2(116 / 108)) < 0.4, f"/giongdoc cao độ +8 Hz cũng có tác dụng với Google ({st:+.2f} cung)")


def test_options_and_migration():
    opts = W.wvoice_options()
    names = [o["voice"].get("name") for o in opts]
    check(names == ["Algenib", "Charon", "Rasalgethi", "Vindemiatrix", "Gacrux", "Achird"]
          and all(o["voice"]["engine"] == "google" for o in opts),
          f"6 phương án giọng là giọng Google Chirp 3 HD: {', '.join(names)}")
    check(W.wisdom_voice_default() == {"engine": "google", "name": "Charon"}, "giọng mặc định: Google Charon")
    W.DB_.kv_set(W.WVOICE_KEY, {"voice": "vi-VN-HoaiMyNeural", "pitch": "-5Hz", "rate": "-10%", "option": "me",
                                "tone": {"speed": "cham"}})
    d = W.wisdom_voice_default()
    check(d["engine"] == "google" and d["name"] == "Vindemiatrix" and d["option"] == "me" and d["tone"]["speed"] == "cham",
          "giọng Microsoft đã chọn trước đây (Người mẹ) → giọng Google của phương án đó, giữ các lớp")
    W.DB_.kv_set(W.WVOICE_KEY, {"voice": "vi-VN-NamMinhNeural", "pitch": "-20Hz", "rate": "-18%"})
    check(W.wisdom_voice_default() == {"engine": "google", "name": "Charon"}, "giọng nam Microsoft cũ → Google Charon")
    W.DB_.kv_set(W.WVOICE_KEY, {})
    cid = video_item(T.SCRIPT6[:2], voice={"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-12%"})
    reset()
    W.prepare_wisdom_audio(cid)
    check(ok_calls() and not T.CALLS, "video đang dở với giọng Microsoft → đọc lại bằng Google, không gọi Microsoft")
    lb = W.voice_label(W.DB_.get_content(cid)["script"]["wisdom"]["voice"])
    check(lb.startswith("Google – Charon") and "Microsoft" not in lb and "Neural" not in lb,
          f"tên giọng hiện giọng Google: “{lb}”")
    check(W.voice_label({"engine": "google", "name": "Kore"}).startswith("Google – giọng Kore ("),
          "giọng Google ngoài danh sách cũng có tên dễ hiểu")


def test_usage_counter():
    r = W.khuon_cmd("/giongdoc")
    t = texts(r)
    check("Google TTS tháng này" in t and "1.000.000" in t, "/giongdoc hiện số ký tự đã dùng tháng này / 1 triệu miễn phí")
    n0 = int((W.DB_.kv_get(W.GTTS_KEY) or {}).get(W.dt.date.today().strftime("%Y-%m"), 0))
    reset()
    khuondoc.read(["Một câu thật ngắn để đếm."], {"engine": "google", "name": "Kore"}, TMP / "cnt", {})
    n1 = int((W.DB_.kv_get(W.GTTS_KEY) or {}).get(W.dt.date.today().strftime("%Y-%m"), 0))
    sent = sum(len(c["body"]["input"]["text"]) for c in ok_calls())
    check(n1 - n0 == sent, f"đếm đúng số ký tự gửi Google ({sent})")


# ---------------------------------------------------------------- when Google fails

def test_transient_then_resume():
    cid = video_item()
    step = {"action": "wvoice", "id": cid}
    reset(starts=("Đừng đợi đến lúc",), status=503, message="The service is currently unavailable.")
    r = W.cont(step, "t")
    t = texts(r)
    total = len(khuondoc.plan(T.SCRIPT6, khuondoc.settings(W.wstyle()), None))
    done = sum(1 for p in khuondoc.plan(T.SCRIPT6, khuondoc.settings(W.wstyle()), None) if p["sentence"] < 4)
    check(WAITS == [3, 10, 30, 60, 120], f"Google 503: chờ {WAITS}s rồi mới báo")
    check("Dịch vụ giọng Google đang trục trặc tạm thời" in t and f"<b>{done}/{total}</b> vế" in t
          and "Lỗi:" not in t, f"báo dịch vụ Google trục trặc, đã đọc xong {done}/{total} vế")
    rt = [b for b in buttons(r) if b.startswith("rt:")]
    check(len(rt) == 1, "có nút 🔄 Thử lại")
    reset()
    r = W.tg_button({"data": rt[0], "message_id": 5, "chat_id": os.environ["TELEGRAM_CHAT_ID"]}, "t")
    check(r["next"] == step, "🔄 Thử lại → chạy lại đúng bước giọng đọc")
    r = W.cont(r["next"], "t")
    check(any(m["method"] == "sendAudio" for m in r["messages"]) and len(ok_calls()) == total - done,
          f"thử lại chỉ đọc {total - done} vế còn thiếu rồi gửi bản nghe")


def test_refused():
    cid = video_item(T.SCRIPT6[:2])
    reset(nxt=99, status=403, message="Cloud Text-to-Speech API has not been used in project 123 before or it is "
                                      "disabled.")
    r = W.cont({"action": "wvoice", "id": cid}, "t")
    t = texts(r)
    check("chưa bật Cloud Text-to-Speech API" in t and any(b.startswith("rt:") for b in buttons(r)) and not WAITS,
          "403 chưa bật API → báo ngay cách sửa (không chờ), có nút 🔄 Thử lại")
    reset(nxt=99, status=400, message="API key not valid. Please pass a valid API key.")
    r = W.cont({"action": "wvoice", "id": cid}, "t")
    check("khoá GOOGLE_TTS_API_KEY không đúng" in texts(r), "khoá sai → báo khoá không đúng")
    reset()
    old = os.environ.pop("GOOGLE_TTS_API_KEY")
    try:
        r = W.cont({"action": "vtry", "id": 0}, "t")
    finally:
        os.environ["GOOGLE_TTS_API_KEY"] = old
    check("GOOGLE_TTS_API_KEY" in texts(r) and "HUONG_DAN.md" in texts(r) and not T.GOOGLE_CALLS and not T.CALLS,
          "chưa có khoá → hướng dẫn thêm GOOGLE_TTS_API_KEY, không gọi Microsoft thay thế")


def test_speaking_rate_rejected():
    reset(nxt=1, status=400, message="Speaking rate is not supported for this voice.")
    out = googletts.synth("Thử giọng.", "Charon", TMP / "sr.wav", rate=0.85)
    c = T.GOOGLE_CALLS
    check(out.is_file() and len(c) == 2 and "speakingRate" not in c[1]["body"]["audioConfig"],
          "giọng không nhận speakingRate → gửi lại không có speakingRate (khuôn tự canh tốc độ)")


# ---------------------------------------------------------------- where the video stands

def test_progress():
    cid = video_item(T.SCRIPT6[:2])
    W.prepare_wisdom_audio(cid)
    r = W.approve_wisdom_voice(cid, 7)
    t = texts(r)
    check(r["next"] == {"action": "wmusicstep", "id": cid}, "duyệt giọng → sang bước nhạc nền như cũ")
    for line in ("✅ 1. 📝 Kịch bản", "✅ 2. 🖼 Ảnh nền", "✅ 3. 🔤 Chữ & phụ đề", "✅ 4. 🎙 Giọng đọc",
                 "👉 5. <b>🎵 Nhạc nền</b> — bạn nghe giọng + nhạc rồi bấm ✅ Duyệt nhạc nền", "⬜ 6. 🎬 Video",
                 "⬜ 7. 📤 Đăng TikTok"):
        check(line in t, f"tiến độ sau khi duyệt giọng: {line}")
    check("xong 4/7 bước" in t and "Còn lại sau bước này: 🎬 Video → 📤 Đăng TikTok" in t,
          "ghi rõ đã xong 4/7 bước và các bước còn lại")
    t = W.progress_text(cid, "rendering")
    check("✅ 5. 🎵 Nhạc nền" in t and "⏳ 6. <b>🎬 Video</b> — bot đang dựng video" in t, "đang dựng video: ⏳")
    t = W.progress_text(cid, "video_review")
    check("👉 6. <b>🎬 Video</b> — bạn xem video rồi bấm ✅ Duyệt & đăng TikTok" in t, "video xong: 👉 bạn xem và duyệt")
    t = W.progress_text(cid, "posted")
    check("xong 7/7 bước" in t and "⬜" not in t and "👉" not in t, "đã đăng: 7/7 ✅")
    for fn, st, want in ((W.approve_wisdom_image, "image_review", "👉 3. <b>🔤 Chữ & phụ đề</b>"),
                         (W.approve_wisdom_music, "music_review", "⏳ 6. <b>🎬 Video</b>")):
        c2 = video_item(T.SCRIPT6[:2], status=st)
        if st == "image_review":
            sc = W.DB_.get_content(c2)["script"]
            sc["wisdom"] = {"image": "x.jpg"}
            W.DB_.update_content(c2, script=sc)
        check(want in texts(fn(c2, None)), f"duyệt {st.split('_')[0]} cũng hiện tiến độ: {want}")


def test_description_google():
    cid = video_item(T.SCRIPT6[:2], voice={"engine": "google", "name": "Charon"})
    r = W.wisdom_voice_step(cid, text="giọng nữ, chậm hơn")
    v = W.DB_.get_content(cid)["script"]["wisdom"]["voice"]
    check(v["engine"] == "google" and v["name"] == "Vindemiatrix" and v["tone"]["speed"] == "cham",
          "lời ngắn 'giọng nữ, chậm hơn' → Google Vindemiatrix, chậm (không tốn phí Claude)")
    check("giọng nữ" in texts(r) and "tốc độ: chậm" in texts(r), "báo lại đã chỉnh gì")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"▶ {name}")
            fn()
    print(f"\n{N['n']} kiểm tra đạt")
