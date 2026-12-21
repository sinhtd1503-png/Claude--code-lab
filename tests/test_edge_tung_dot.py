"""edge-tts fails in bursts on Microsoft's side (websocket closed 1006 → ConnectionClosedBeforeAudio /
NoAudioReceived). The reading must survive it:

  - backoff 3, 10, 30, 60, 120 s, then TTSUnavailable (no "handler error");
  - every request cached in the video's audio folder: a retry only asks for what is missing;
  - one request per sentence (phrases cut at the word boundaries), 0.3 s between requests;
  - on Telegram: "⚠️ Dịch vụ giọng Microsoft đang trục trặc tạm thời — đã đọc xong X/Y vế…" + 🔄 Thử lại that runs
    the same voice step again.

Run:  python3 tests/test_edge_tung_dot.py

The real audio._tts_words / video.tts_retry run; only the websocket stream (audio._stream) is faked: it speaks like
test_khuondoc's fake voice, or fails with ConnectionClosedBeforeAudio on demand. Waits are recorded, not slept.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

TMP = Path(tempfile.mkdtemp(prefix="edge_tung_dot_"))
DATA = TMP / "data"
DATA.mkdir()
(TMP / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                                 .replace('data_dir: "data"', f'data_dir: "{DATA}"'), encoding="utf-8")
os.environ["AGENT_CONFIG"] = str(TMP / "config.yaml")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
for k in ("GEMINI_API_KEY", "ELEVENLABS_API_KEY", "PIXABAY_API_KEY"):
    os.environ.pop(k, None)

import edge_tts  # noqa: E402

from tiktok_agent import audio, khuondoc, video  # noqa: E402

REAL_EDGE = khuondoc.edge_phrase
import test_khuondoc as T  # noqa: E402  (its fake voice; it replaces edge_phrase — put the real one back)

khuondoc.edge_phrase = REAL_EDGE
from tiktok_agent import worker as W  # noqa: E402

W.WORKER_TOKEN = "t"
NAM = {"voice": "vi-VN-NamMinhNeural", "pitch": "-10Hz", "rate": "-15%"}
STREAM: list[str] = []
FAIL = {"next": 0, "starts": ()}   # fail the next N requests / every request whose text starts with one of these
WAITS: list[float] = []            # backoff (video._sleep)
GAPS: list[float] = []             # spacing between requests (khuondoc._sleep)


async def fake_stream(text, voice, rate, out, pitch="+0Hz"):
    STREAM.append(text)
    if FAIL["next"] > 0 or any(text.startswith(s) for s in FAIL["starts"]):
        FAIL["next"] = max(0, FAIL["next"] - 1)
        out.write_bytes(b"")
        raise edge_tts.exceptions.ConnectionClosedBeforeAudio("WebSocket closed (1006) before any audio")
    _, words = T.fake_edge(text, voice, int(rate.rstrip("%")), int(pitch.rstrip("Hz")), out)
    return words


audio._stream = fake_stream
video._sleep = WAITS.append
khuondoc._sleep = GAPS.append
N = {"n": 0}


def check(cond: bool, what: str) -> None:
    N["n"] += 1
    print(("  ✅ " if cond else "  ❌ ") + what)
    assert cond, what


def reset(fail_next: int = 0, starts: tuple = ()) -> None:
    STREAM.clear()
    WAITS.clear()
    GAPS.clear()
    FAIL["next"], FAIL["starts"] = fail_next, starts


def test_edge_version():
    import importlib.metadata as md
    import inspect
    v = tuple(int(x) for x in md.version("edge-tts").split(".")[:3])
    check(v >= (7, 4, 2), f"edge-tts {md.version('edge-tts')} ≥ 7.4.2")
    sig = inspect.signature(edge_tts.Communicate.__init__).parameters
    check("boundary" in sig and "pitch" in sig and hasattr(edge_tts.exceptions, "ConnectionClosedBeforeAudio"),
          "API không đổi: Communicate(text, voice, rate, pitch, boundary='WordBoundary'), có ConnectionClosedBeforeAudio")
    req = (ROOT / "requirements.txt").read_text()
    check("edge-tts>=7.4.2" in req, "requirements.txt: edge-tts>=7.4.2")


def test_backoff():
    reset(fail_next=2)
    words = audio._tts_words("Có những điều.", "vi-VN-NamMinhNeural", "-15%", TMP / "b.mp3", "-10Hz")
    check(words and len(STREAM) == 3 and WAITS == [3, 10], f"lỗi 1006 hai lần → chờ {WAITS}s rồi đọc được")
    reset(fail_next=99)
    try:
        audio._tts_words("Có những điều.", "vi-VN-NamMinhNeural", "-15%", TMP / "b.mp3", "-10Hz")
        raised = None
    except video.TTSUnavailable as e:
        raised = e
    check(raised is not None and WAITS == [3, 10, 30, 60, 120] and len(STREAM) == 6,
          f"vẫn lỗi: chờ {WAITS} (tổng {sum(WAITS)}s ≈ 4 phút), 6 lần thử rồi báo TTSUnavailable")
    check(isinstance(raised.cause, edge_tts.exceptions.ConnectionClosedBeforeAudio), "giữ lỗi gốc để ghi log")


def test_resume_only_missing():
    lines = T.SCRIPT6
    phrases = khuondoc.plan(lines, khuondoc.settings({}), NAM)
    wd = TMP / "resume"
    reset(starts=("Đến khi lớn rồi",))   # the 4th sentence keeps failing
    try:
        khuondoc.read(lines, NAM, wd, {})
        err = None
    except video.TTSUnavailable as e:
        err = e
    first3 = sum(1 for p in phrases if p["sentence"] < 3)
    check(err is not None and (err.done, err.total) == (first3, len(phrases)),
          f"câu 4 lỗi mãi → TTSUnavailable: đã đọc {err.done}/{err.total} vế (3 câu đầu)")
    asked = [t for t in STREAM if not t.startswith("Đến khi lớn rồi")]
    check(len(asked) == 3 and len(STREAM) == 3 + 6, "đọc 3 câu đầu (1 lần/câu), câu 4 thử 6 lần, dừng ở đó")
    check(len(list((wd / "tts_cache").glob("*.json"))) == 3, "3 câu đã đọc nằm trong cache của thư mục âm thanh")
    check(GAPS and all(g == 0.3 for g in GAPS) and len(GAPS) == 3, f"giãn 0.3s giữa các lần gọi ({len(GAPS)} lần)")
    reset()                               # Microsoft is back
    meta = khuondoc.read(lines, NAM, wd, {})
    check(len(STREAM) == 3 and STREAM[0].startswith("Đến khi lớn rồi"), f"thử lại: chỉ đọc 3 câu còn thiếu ({len(STREAM)})")
    clean = khuondoc.read(lines, NAM, TMP / "clean", {})
    lag = max(abs(a["start"] - b["start"]) + abs(a["end"] - b["end"]) for a, b in zip(meta["cues"], clean["cues"]))
    check(abs(meta["duration"] - clean["duration"]) < 0.02 and len(meta["cues"]) == len(clean["cues"]) and lag < 0.002
          and [c["text"] for c in meta["cues"]] == [c["text"] for c in clean["cues"]],
          f"ghép từ cache = đọc một lượt ({meta['duration']:.2f}s / {clean['duration']:.2f}s, phụ đề lệch {lag:.3f}s)")
    reset()
    khuondoc.read(lines, NAM, wd, {})
    check(not STREAM, "đọc lại y nguyên (vd đổi lớp khàn / độ lớn): không gọi edge-tts lần nào")
    reset()
    khuondoc.read(lines[:5] + ["Hôm nay, | hãy gọi cho cha."], NAM, wd, {})
    check(len(STREAM) == 1 and "cha" in STREAM[0], "sửa 1 câu → chỉ đọc lại câu đó")
    check(len(list((wd / "tts_cache").glob("*.json"))) == 6, "cache chỉ giữ các câu của lời đọc hiện tại")


def test_sentence_requests():
    reset()
    meta = khuondoc.read(T.SCRIPT6, NAM, TMP / "sent", {})
    n_ph = len(meta["phrases"])
    check(len(STREAM) == 6 and n_ph >= 14, f"6 câu → 6 lần gọi edge-tts cho {n_ph} vế (trước đây {n_ph} lần)")
    check(STREAM[0] == "Có những điều trong cuộc sống, ta chỉ hiểu ra, khi đã đi qua năm tháng.",
          "câu gửi đi: các vế nối bằng dấu phẩy, kết bằng dấu chấm")
    gaps = [round(b - a, 3) for a, b in T.runs(Path(meta["path"]), 0.15)[0]]
    want = [p["pause"] for p in meta["phrases"][:-1]]
    err = max(abs(g - w) for g, w in zip(gaps, want))
    check(len(gaps) == len(want) and err <= 0.05, f"cắt vế theo WordBoundary, khoảng lặng vẫn đúng khuôn (lệch {err:.3f}s)")
    reset()
    st = {"edge": {"request": "phrase"}}
    khuondoc.read(T.SCRIPT6[:2], NAM, TMP / "phr", st)
    check(len(STREAM) == len(khuondoc.plan(T.SCRIPT6[:2], khuondoc.settings(st), NAM)),
          "config edge.request: phrase → vẫn đọc từng vế như cũ")


def test_telegram():
    sc = {"kind": "wisdom", "title": "T", "scenes": [{"narration": khuondoc.clean(x), "doc": x} for x in T.SCRIPT6]}
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 30})
    W.DB_.update_content(cid, script=sc, status="voice_review")
    reset(starts=("Đừng đợi đến lúc",))   # the 5th sentence keeps failing
    step = {"action": "wvoice", "id": cid}
    r = W.cont(step, "t")
    txt = "\n".join(str(m["payload"].get("text") or "") for m in r["messages"])
    btn = [b["callback_data"] for m in r["messages"]
           for row in (m["payload"].get("reply_markup") or {}).get("inline_keyboard", []) for b in row]
    total = len(khuondoc.plan(T.SCRIPT6, khuondoc.settings(W.wstyle()), W.wisdom_voice_default()))
    check("Dịch vụ giọng Microsoft đang trục trặc tạm thời" in txt and "Lỗi:" not in txt,
          "hết backoff: không văng lỗi, báo dịch vụ Microsoft trục trặc tạm thời")
    check(f"/{total}</b> vế" in txt and "bot giữ phần đã đọc" in txt and "🔄 Thử lại" in txt,
          "báo đã đọc xong X/Y vế, bấm 🔄 Thử lại sau vài phút")
    rt = [b for b in btn if b.startswith("rt:")]
    check(len(rt) == 1, "có nút 🔄 Thử lại")
    check(W.DB_.get_content(cid)["status"] == "voice_review", "video vẫn ở bước giọng đọc")
    reset()
    r = W.tg_button({"data": rt[0], "message_id": 5, "chat_id": os.environ["TELEGRAM_CHAT_ID"]}, "t")
    check(r["next"] == step, "🔄 Thử lại → chạy lại đúng bước giọng đọc của video")
    r = W.cont(r["next"], "t")
    check(any(m["method"] == "sendAudio" for m in r["messages"]) and len(STREAM) == 2,
          f"lần thử lại chỉ đọc 2 câu còn thiếu ({len(STREAM)} lần gọi) rồi gửi bản nghe giọng đọc")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"▶ {name}")
            fn()
    print(f"\n{N['n']} kiểm tra đạt")
