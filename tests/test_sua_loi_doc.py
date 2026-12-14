"""Sửa lời đọc (chủ đề 3) ở BẤT KỲ bước nào thì bot phải chạy tiếp, không được dừng ở
"Đã lưu lời đọc bạn sửa… Bot sẽ đọc lời mới ở bước giọng đọc".

Run:  python3 tests/test_sua_loi_doc.py     (edge-tts giả lập, không cần mạng)
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

TMP = Path(tempfile.mkdtemp(prefix="sua_loi_doc_"))
DATA = TMP / "data"
DATA.mkdir()
(TMP / "config.yaml").write_text((ROOT / "config.yaml").read_text(encoding="utf-8")
                                 .replace('data_dir: "data"', f'data_dir: "{DATA}"'), encoding="utf-8")
os.environ["AGENT_CONFIG"] = str(TMP / "config.yaml")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")
for k in ("GEMINI_API_KEY", "ELEVENLABS_API_KEY", "PIXABAY_API_KEY"):
    os.environ.pop(k, None)

import test_khuondoc as T  # noqa: E402  (installs the fake edge-tts)
from tiktok_agent import khuondoc  # noqa: E402
from tiktok_agent import worker as W  # noqa: E402

NEW_TEXT = "\n".join(T.SCRIPT6)
N = {"n": 0}


def check(cond: bool, what: str) -> None:
    N["n"] += 1
    print(("  ✅ " if cond else "  ❌ ") + what)
    assert cond, what


def make(status: str, image: bool = True, auto_off: bool = False) -> int:
    sc = {"kind": "wisdom", "title": "T", "hook": "h", "lesson": "l", "thumb_text": "Gọi cho mẹ",
          "closing_line": "Về nhà khi còn có thể", "image_prompt_en": "old hands", "image_query_en": "hands",
          "caption": "c", "hashtags": ["a"], "scenes": [{"narration": "Câu cũ một, đọc thử."},
                                                        {"narration": "Câu cũ hai, đọc thử."}]}
    if auto_off:
        sc["auto_off"] = True
    if image:
        img = DATA / "wisdom" / "bg.jpg"
        img.parent.mkdir(parents=True, exist_ok=True)
        if not img.is_file():
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x553322:s=1080x1920",
                            "-frames:v", "1", str(img)], check=True)
        sc["wisdom"] = {"image": "wisdom/bg.jpg", "image_source": "test"}
    cid = W.DB_.create_content({"topic": "loiday", "target_sec": 30})
    W.DB_.update_content(cid, script=sc, status=status)
    return cid


def texts(r: dict) -> str:
    return "\n".join(str(m["payload"].get("text") or m["payload"].get("caption") or "") for m in r["messages"])


def run_chain(r: dict, limit: int = 6) -> list[str]:
    """Follow next_step the way n8n does (/continue), stopping before the render itself."""
    actions = []
    for _ in range(limit):
        nxt = r.get("next")
        if not nxt:
            break
        actions.append(nxt["action"])
        if nxt["action"] == "render":
            break
        r = _continue(nxt)
    return actions


def _continue(body: dict) -> dict:
    W.WORKER_TOKEN = "test-token"
    return W.cont(body, "test-token")


def status(cid: int) -> str:
    return W.DB_.get_content(cid)["status"]


def test_font_review():
    cid = make("font_review")
    r = W.apply_wisdom_edit(cid, NEW_TEXT)
    t = texts(r)
    check("Bot sẽ đọc lời mới ở bước giọng đọc." not in t, "bước chữ: không còn dừng ở câu cũ")
    check("Tự chạy tiếp" in t or "tự chạy tiếp" in t.lower(), "bước chữ: báo bot tự chạy tiếp")
    check(r.get("next") == {"action": "wvoice", "id": cid} and status(cid) == "voice_review",
          "bước chữ: tự duyệt chữ → sang bước giọng đọc")
    acts = run_chain(r)
    check(acts == ["wvoice", "wmusicstep", "render"] and status(cid) == "rendering",
          f"chạy tiếp hết: {' → '.join(acts)} (tới dựng video)")
    sc = W.DB_.get_content(cid)["script"]
    check(sc["scenes"][0]["narration"] == khuondoc.clean(T.SCRIPT6[0]) and sc["scenes"][0]["doc"] == T.SCRIPT6[0],
          "giọng đọc dùng lời mới (có dấu | chia vế)")


def test_image_review_with_image():
    cid = make("image_review")
    r = W.apply_wisdom_edit(cid, NEW_TEXT)
    check("Bot sẽ đọc lời mới ở bước giọng đọc." not in texts(r), "bước ảnh: không còn dừng")
    check(any(m["method"] == "sendPhoto" for m in r["messages"]), "bước ảnh: gửi lại ảnh nền đang dùng")
    acts = run_chain(r)
    check(acts == ["wvoice", "wmusicstep", "render"], f"bước ảnh: tự duyệt ảnh + chữ rồi chạy tiếp: {' → '.join(acts)}")


def test_image_review_without_image():
    cid = make("image_review", image=False)
    r = W.apply_wisdom_edit(cid, NEW_TEXT)
    t = texts(r)
    check("chờ <b>ảnh nền</b>" in t and "[ANH:" in t, "chưa có ảnh: báo đang chờ ảnh, kèm tin xin ảnh để trả lời")
    check(W.is_auto(cid), "chưa có ảnh: có ảnh xong sẽ tự chạy tiếp")
    img = DATA / "wisdom" / "bg.jpg"
    r2 = W.wisdom_owner_image(cid, img)
    check(r2.get("next") == {"action": "wvoice", "id": cid}, "gửi ảnh xong → tự chạy sang giọng đọc")


def test_manual_mode():
    cid = make("font_review", auto_off=True)
    r = W.apply_wisdom_edit(cid, NEW_TEXT)
    check(not r.get("next") and status(cid) == "font_review" and any(m["method"] == "sendPhoto" for m in r["messages"]),
          "chế độ 🖐 duyệt từng bước: không tự duyệt, nhưng gửi lại bước chữ để bấm tiếp")
    check("duyệt từng bước" in texts(r), "chế độ 🖐: nói rõ bạn duyệt từng bước")


def test_voice_review():
    cid = make("voice_review")
    r = W.apply_wisdom_edit(cid, NEW_TEXT)
    acts = run_chain(r)
    check(acts == ["wvoice", "wmusicstep", "render"], f"bước giọng: đọc lại rồi chạy tiếp: {' → '.join(acts)}")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"▶ {name}")
            fn()
    print(f"\n{N['n']} kiểm tra đạt")
