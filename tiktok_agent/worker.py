"""HTTP worker used by n8n.

n8n owns the schedule and every Telegram call; this service owns the state (SQLite), Claude calls,
budget checks, clip handling, video rendering and TikTok posting.

Every endpoint returns the same shape, so the n8n workflow can stay generic:
    {"messages": [<Telegram call>, ...], "next": {"action": "render", "id": 12} | null}
A Telegram call is {"method": "sendMessage", "payload": {...}} or, for media,
{"method": "sendVideo", "field": "video", "file": "<path under data/>", "payload": {...}}.

Run:  uvicorn tiktok_agent.worker:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import contextvars
import datetime as dt
import html
import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

import hashlib

from . import audio, content, dialogue, fonts, gdrive, googletts, khuondoc, scraper, series, video, voiceclone, wisdom
from .ai_video import AIAuthError, AIBudgetExceeded, AIPolicyError, AIQuotaError, AIVideoSource
from .budget import LABELS, Budget, BudgetNeeded
from .cast import Cast, bible_characters, deaccent, parse_edit, parse_voice
from .config import load_settings
from .db import DB
from .manual_clips import ManualClipSource
from .publisher import TikTokPublisher

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("worker")

S = load_settings(os.getenv("AGENT_CONFIG") or None)
TZ = ZoneInfo(S["schedule"]["timezone"])
DATA = S.data_dir.resolve()
os.environ.setdefault("KHUONDOC_CACHE", str(DATA))  # ElevenLabs voices designed from a description are kept here
DB_ = DB(DATA / "agent.db")
DRIVE = (gdrive.GDrive(DB_, os.environ["GOOGLE_CLIENT_ID"], os.environ["GOOGLE_CLIENT_SECRET"])
         if os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET") else None)
BUDGET = Budget(DB_, S.raw.get("budget"), S["schedule"]["timezone"])
CAST = Cast(DATA, S.raw.get("cast"))
CAST.load()  # creates data/nhan_vat.yaml from config.yaml on first run
LOCK = threading.RLock()          # guards SQLite + manifests
HEAVY = threading.Lock()          # one render / paid generation at a time
BUSY: set[str] = set()            # avoids running the same Claude job twice on double taps

WORKER_TOKEN = os.getenv("WORKER_TOKEN", "")
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
TG_API = os.getenv("TELEGRAM_API", "https://api.telegram.org").rstrip("/")
CHAT = S.telegram_chat_id
AI_CFG = {**(S.raw.get("ai_video") or {}), "enabled": True, "scenes": "all"}
SCENES = int(S["content"].get("scenes", 3))  # default; /socanh overrides (see scenes_count)
CLIP_SEC = int(AI_CFG.get("max_shot_sec", 8))
PLAN_DAYS = int(S["content"].get("plan_days", 30))

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, status TEXT, data TEXT, feedback TEXT
);
CREATE TABLE IF NOT EXISTS plan_days (
    id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id INTEGER, day_no INTEGER, idea TEXT,
    status TEXT, content_id INTEGER
);
"""
DB_.conn.executescript(SCHEMA)


def _claude_usage(usage) -> None:
    c = (S.raw.get("budget") or {}).get("services", {}).get("claude", {})
    pin, pout = float(c.get("price_in_per_m", 4)), float(c.get("price_out_per_m", 20))
    inp = (getattr(usage, "input_tokens", 0) or 0) \
        + 1.25 * (getattr(usage, "cache_creation_input_tokens", 0) or 0) \
        + 0.1 * (getattr(usage, "cache_read_input_tokens", 0) or 0)
    out = getattr(usage, "output_tokens", 0) or 0
    with LOCK:
        BUDGET.record("claude", (inp * pin + out * pout) / 1e6, f"in={int(inp)} out={out}")


content.USAGE_HOOK = _claude_usage
app = FastAPI(title="TikTok agent worker")


# ====================================================================== Telegram message builders

def kb(*rows) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows if row]}


TG_LIMIT = 4096


def visible_len(text: str) -> int:
    """Length Telegram counts for an HTML message (tags removed, entities decoded)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def msg(text: str, buttons: dict | None = None, chat: int | None = None) -> dict:
    p = {"chat_id": chat or CHAT, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if visible_len(text) > TG_LIMIT or len(text) > 3 * TG_LIMIT:
        # never cut HTML (a cut tag makes Telegram refuse the whole message): send it as plain text instead
        p["text"] = html.unescape(re.sub(r"<[^>]+>", "", text))[:TG_LIMIT - 1]
        p.pop("parse_mode")
    if buttons:
        p["reply_markup"] = buttons
    return {"method": "sendMessage", "payload": p}


def long_msg(text: str, buttons: dict | None = None) -> list[dict]:
    """Split on line breaks so no message exceeds Telegram's 4096 chars (HTML tags never span lines here)."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    out = [msg(c) for c in chunks if c.strip()]
    if buttons and out:
        out[-1]["payload"]["reply_markup"] = buttons
    return out


def safe_caption(caption: str, limit: int = 1024) -> str:
    """Telegram captions max 1024 chars; cutting HTML mid-tag makes Telegram refuse the whole message."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", caption))
    if len(plain) <= limit:
        return caption
    return esc(plain[:limit - 30].rstrip() + "…")


def media(kind: str, path: Path, caption: str, buttons: dict | None = None) -> dict:
    payload = {"chat_id": str(CHAT), "caption": safe_caption(caption), "parse_mode": "HTML",
               "reply_markup": json.dumps(buttons or {"inline_keyboard": []}, ensure_ascii=False)}
    if kind == "video":
        payload["supports_streaming"] = "true"
    method = {"video": "sendVideo", "photo": "sendPhoto", "audio": "sendAudio"}[kind]
    return {"method": method, "field": kind,
            "file": str(Path(path).resolve().relative_to(DATA)), "payload": payload}


def clear_buttons(message_id: int | None) -> list[dict]:
    if not message_id:
        return []
    return [{"method": "editMessageReplyMarkup",
             "payload": {"chat_id": CHAT, "message_id": message_id, "reply_markup": {"inline_keyboard": []}}}]


def reply(*messages, next_step: dict | None = None) -> dict:
    flat: list[dict] = []
    for m in messages:
        flat.extend(m if isinstance(m, list) else [m])
    return {"messages": flat, "next": next_step}


esc = html.escape


def budget_msg(req: dict) -> dict:
    s = req["service"]
    text = (f"💰 <b>Yêu cầu duyệt ngân sách #NS{req['id']}</b>\n\n"
            f"Dịch vụ: <b>{esc(LABELS.get(s, s))}</b>\nTháng: {req['month']}\n"
            f"Đã dùng tháng này: ${BUDGET.spent(s):.2f} · hạn mức hiện tại: ${BUDGET.allowance(s):.2f}\n"
            + (f"Lần này cần tối thiểu: <b>${req['need_usd']:.2f}</b>\n" if req.get("need_usd") else "")
            + f"\nLý do: {esc(req['reason'] or '')}\n\n"
            "Chọn mức duyệt thêm cho tháng này (chỉ là hạn mức tối đa, dùng bao nhiêu tính bấy nhiêu). "
            "Hệ thống sẽ không tiêu thêm đồng nào cho dịch vụ này tới khi bạn duyệt.")
    opts = BUDGET.options(req)
    rows = [[(f"✅ Duyệt ${o:g}", f"bo:{req['id']}_{int(round(o * 100))}") for o in opts[i:i + 2]]
            for i in range(0, len(opts), 2)]
    return msg(text, kb(*rows, [("❌ Từ chối", f"bx:{req['id']}")]))


HELP = ("🤖 <b>Trợ lý kênh TikTok</b>\n\n"
        "/kehoach – lập kế hoạch 30 ngày mới\n"
        "/kichban – viết kịch bản (chọn chủ đề 1 Ký ức / 2 Gia đình / 3 Lời răn dạy; gõ nhanh /kichban 3)\n"
        "/clip – gửi lại prompt clip đang chờ (/clip 2 = riêng cảnh 2)\n"
        "/tansuat – tần suất ra video (vd /tansuat 2 = 2 ngày 1 video, áp dụng từ ngày mai)\n"
        "/socanh – số cảnh mỗi video (vd /socanh 4 ≈ 32 giây)\n"
        "/doithu, /kenhmau – xem/sửa kênh đối thủ và kênh mẫu (vd /doithu them @kenh), rồi lập kế hoạch mới\n"
        "/font – xem/đổi font chữ đầu video, phụ đề, câu kết (có ảnh minh hoạ)\n"
        "/trangthai – xem tình trạng hệ thống\n"
        "/ngansach – chi phí tháng này\n"
        "/nhanvat – 6 nhân vật cố định (ảnh mẫu, ngoại hình, cách nói)\n"
        "/giong – nghe/chọn giọng từng nhân vật; /giong Ông pitch -10 rate -5 – nhập cao độ/tốc độ\n"
        "/giongdoc – giọng đọc Lời răn dạy: 🎛 6 phương án giọng + chỉnh tốc độ, độ lớn, độ trầm, độ khàn, nhấn giọng, "
        "ngắt nghỉ → nghe thử; khuôn đọc chung\n"
        "/giongmau – gửi file giọng mẫu: video Lời răn dạy đọc bằng đúng giọng đó (người nói phải đồng ý)\n"
        "/themnv Tên - vai – thêm nhân vật mới (vd /themnv Cô Lan - cô giáo)\n"
        "📷 Gửi ảnh + chú thích tên nhân vật (vd 'Ông', 'Bé Na') – ảnh mẫu (gửi 1 lần, dùng mãi)\n"
        "/nhac – thư viện nhạc nền (gửi file mp3 để thêm)\n"
        "/phongcach – xem/sửa mô tả phong cách kênh mẫu\n"
        "/drive – kết nối Google Drive (tự lưu kịch bản đã duyệt)\n"
        "/tiktok – kết nối tài khoản TikTok\n\n"
        "Mỗi sáng bot gửi 1 kịch bản thoại giữa các nhân vật + nhạc nền. Duyệt → hệ thống tự tạo clip AI có thoại "
        "(hoặc gửi prompt để bạn tạo trên Flow) → ghép video → gửi để duyệt → duyệt xong đăng TikTok.")


# ====================================================================== state helpers

def now_ts() -> int:
    return int(time.time())


def get_plan(pid: int) -> dict | None:
    r = DB_.conn.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d["data"] = json.loads(d["data"])
    return d


def active_plan() -> dict | None:
    r = DB_.conn.execute("SELECT id FROM plans WHERE status='approved' ORDER BY id DESC LIMIT 1").fetchone()
    return get_plan(r["id"]) if r else None


def latest_plan() -> dict | None:
    r = DB_.conn.execute("SELECT id FROM plans ORDER BY id DESC LIMIT 1").fetchone()
    return get_plan(r["id"]) if r else None


def remaining_days() -> int:
    r = DB_.conn.execute("SELECT COUNT(*) n FROM plan_days d JOIN plans p ON p.id=d.plan_id "
                         "WHERE p.status='approved' AND d.status='planned'").fetchone()
    return int(r["n"])


def owner_notes(limit: int = 8) -> list[str]:
    rows = DB_.conn.execute("SELECT feedback FROM content WHERE feedback IS NOT NULL AND feedback != '' "
                            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [r["feedback"] for r in rows]


def manual() -> ManualClipSource:
    return ManualClipSource(AI_CFG, DB_, DATA, S["schedule"]["timezone"])


def fix_bible(bible: dict) -> dict:
    """Every bible gets the channel's fixed visual style and the owner's photo characters — set once, used always."""
    b = dict(bible or {})
    style = (niche().get("visual_style_en") or "").strip()
    if style:
        b["style_en"] = " ".join(style.split())
    cast = cast_items()
    return series.set_cast(b, bible_characters(cast)) if cast else b


# ---------------------------------------------------------------- topics (1 = childhood memories, 2 = family reminders)

TOPICS = {1: "kyuc", 2: "giadinh", 3: "loiday"}
TOPIC_LABEL = {"kyuc": "🕰 Chủ đề 1 · Ký ức tuổi thơ", "giadinh": "👨‍👩‍👧 Chủ đề 2 · Gia đình",
               "loiday": "📜 Chủ đề 3 · Lời răn dạy"}
TOPIC_KEYS = ("name", "description", "audience", "tone", "pillars", "core_values", "caption_hint", "style_reference",
              "visual_style_en", "format_vi")


def topics_cfg() -> dict:
    return S.raw.get("topics") or {}


def ask_topic() -> bool:
    t = topics_cfg()
    return bool(t.get("ask", True)) and bool(t.get("giadinh") or t.get("loiday"))


def topic_of(idea: dict | None) -> str:
    t = (idea or {}).get("topic")
    return t if t in ("giadinh", "loiday") else "kyuc"


def is_wisdom(script: dict | None) -> bool:
    return (script or {}).get("kind") == "wisdom"


def topic_niche(topic: str) -> dict:
    """The writer's brief: the channel niche (topic 1), or the same channel with topic 2's brief on top."""
    base = niche()
    if topic not in ("giadinh", "loiday"):
        return base
    t = topics_cfg().get(topic) or {}
    return {**base, **{k: t[k] for k in TOPIC_KEYS if t.get(k)}}


def modern_char(c: dict) -> dict:
    """The present-day version of a cast member (topic 2): same key, name, voice and way to recognise them; role,
    look + outfit, way of speaking and reference photo of today's life. Owner edits (nhan_vat.yaml `modern`) win
    over config.yaml (topics → giadinh → cast); the 1990s photo is never used (it would bring back old clothes)."""
    d = ((topics_cfg().get("giadinh") or {}).get("cast") or {}).get(c["key"]) or {}
    m = c.get("modern") or {}
    pick = lambda k: " ".join(str(m.get(k) or d.get(k) or "").split())
    return {**c, "role": pick("role") or c["role"], "look_en": pick("look_en") or c["look_en"],
            "speech_vi": pick("speech_vi") or c["speech_vi"], "image": m.get("image") or ""}


def family_bible() -> dict:
    """Topic 2: the SAME family (names, voices) in today's life — present-day versions of every character, a fixed
    present-day home and style, so every clip of every topic-2 video matches."""
    t = topics_cfg().get("giadinh") or {}
    clean = lambda x: " ".join(str(x or "").split())
    b = {"era": clean(t.get("era")) or "Gia đình Việt Nam ngày nay",
         "setting_en": clean(t.get("setting_en")) or "a present-day Vietnamese family home",
         "style_en": clean(t.get("visual_style_en")) or clean(niche().get("visual_style_en")),
         "film_en": clean(t.get("film_en")) or "a short heartfelt film about a present-day Vietnamese family"}
    items = cast_items()
    return series.set_cast(b, [modern_char({**bc, "modern": c.get("modern") or {}}) | {"modern": None}
                               for c, bc in zip(items, bible_characters(items))])


def content_bible(item: dict) -> dict:
    if topic_of(item["idea"]) == "giadinh":
        return family_bible()
    plan = get_plan(item["idea"]["plan_id"]) if item["idea"].get("plan_id") else None
    return fix_bible((plan or {}).get("data", {}).get("bible", {}))


def topic_choice_msg(daily: bool = False) -> dict:
    t = topics_cfg().get("giadinh") or {}
    w = topics_cfg().get("loiday") or {}
    head = "☀️ <b>Đến giờ viết kịch bản hôm nay.</b> " if daily else ""
    lines = [f"{head}📝 <b>Chọn chủ đề kịch bản:</b>",
             "1️⃣ <b>Ký ức tuổi thơ 8x 9x</b> — theo kế hoạch 30 ngày như hiện tại."]
    rows = [("1️⃣ Ký ức tuổi thơ", "tp:1")]
    if t:
        lines.append(f"2️⃣ <b>{esc(t.get('name') or 'Gia đình')}</b> — tình huống gia đình ngày nay, nhắc nhở nhẹ nhàng "
                     "điều dễ bị lãng quên; cùng gia đình nhân vật ở phiên bản hiện đại.")
        rows.append(("2️⃣ Gia đình", "tp:2"))
    if w:
        lines.append(f"3️⃣ <b>{esc(w.get('name') or 'Lời răn dạy')}</b> — không thoại: một ảnh nền, giọng đọc trầm ấm "
                     f"những triết lý sống trong gia đình, phụ đề theo lời đọc (~{int(w.get('target_sec', 60))} giây).")
        rows.append(("3️⃣ Lời răn dạy", "tp:3"))
    lines += ["", "<i>Gõ nhanh: /kichban 1, /kichban 2" + (", /kichban 3" if w else "") + "</i>"]
    return msg("\n".join(lines), kb(rows))


def duration_msg() -> dict:
    ds = [int(x) for x in wcfg().get("durations") or [30, 45, 60, 90, 120]]
    row = [(f"{d // 60} phút" if d % 60 == 0 and d >= 60 else f"{d} giây", f"ld:{d}") for d in ds]
    return msg("📜 <b>Lời răn dạy – chọn thời lượng video</b>\nBài đọc (số câu, số chữ) sẽ viết vừa đúng thời lượng này. "
               "Gõ nhanh: <code>/kichban 3 90</code>.", kb(row[:3], row[3:]) if len(row) > 3 else kb(row))


def choose_duration(sec: int, mid: int | None) -> dict:
    if not 15 <= sec <= 300:
        return reply(clear_buttons(mid), msg("Thời lượng từ 15 đến 300 giây."))
    return reply(clear_buttons(mid), msg(f"⏳ Đang viết lời răn dạy ~{sec} giây (khoảng 1 phút)…"),
                 next_step={"action": "script", "topic": "loiday", "sec": sec})


def length_msg(topic: str) -> dict:
    """Topics 1–2: how long the video is = how many 8-second clips (scenes) the script has."""
    tn = next(k for k, v in TOPICS.items() if v == topic)
    cur = scenes_count()
    row = [(f"{'✓ ' if k == cur else ''}{k} cảnh ≈ {k * CLIP_SEC}s", f"lk:{tn * 10 + k}") for k in range(2, 7)]
    return msg(f"{TOPIC_LABEL[topic]} – <b>chọn độ dài video</b>\nMỗi cảnh là 1 clip {CLIP_SEC} giây; kịch bản, thoại và số "
               f"prompt clip viết đúng theo số cảnh này. Gõ nhanh: <code>/kichban {tn} 4</code>.", kb(row[:3], row[3:]))


def choose_length(n: int, mid: int | None) -> dict:
    tn, k = divmod(n, 10)
    topic = TOPICS.get(tn)
    if topic not in ("kyuc", "giadinh") or not 2 <= k <= 6:
        return reply(clear_buttons(mid))
    return reply(clear_buttons(mid), msg(f"⏳ Đang viết kịch bản {TOPIC_LABEL[topic]} – {k} cảnh ≈ {k * CLIP_SEC}s "
                                         "(khoảng 1 phút)…"),
                 next_step={"action": "script", "topic": topic, "scenes": k})


def choose_topic(n: int, mid: int | None) -> dict:
    topic = TOPICS.get(n)
    if not topic:
        return reply(clear_buttons(mid))
    if topic == "loiday":
        return reply(clear_buttons(mid), duration_msg())
    return reply(clear_buttons(mid), length_msg(topic))


def kichban_cmd(text: str) -> dict:
    m = re.search(r"\b([123])\b(?:\s+(\d{1,3}))?", text.partition(" ")[2])
    if m and m.group(1) == "3" and m.group(2):
        return choose_duration(int(m.group(2)), None)
    if m and m.group(2) and 2 <= int(m.group(2)) <= 6:
        return choose_length(int(m.group(1)) * 10 + int(m.group(2)), None)
    if m:
        return choose_topic(int(m.group(1)), None)
    if ask_topic():
        return reply(topic_choice_msg())
    return reply(msg("⏳ Đang viết kịch bản (khoảng 1 phút)…"), next_step={"action": "script"})


def topic_titles(topic: str, limit: int = 40) -> list[str]:
    rows = DB_.conn.execute("SELECT idea, script FROM content WHERE script IS NOT NULL ORDER BY id DESC LIMIT 200").fetchall()
    out = []
    for r in rows:
        try:
            idea, sc = json.loads(r["idea"] or "{}"), json.loads(r["script"] or "{}")
        except (TypeError, ValueError):
            continue
        if topic_of(idea) == topic and sc.get("title"):
            out.append(sc["title"])
    return out[:limit]


def is_dialogue(script: dict | None) -> bool:
    return any("lines" in s for s in (script or {}).get("scenes", []))


def rel(p: Path) -> str:
    return str(Path(p).resolve().relative_to(DATA))


# ====================================================================== plan

# ---------------------------------------------------------------- competitor / reference channels (Telegram)

CHANNELS_KEY = "channels"
USER_RX = re.compile(r"^[A-Za-z0-9._]{2,24}$")


def channels() -> tuple[list[str], list[str]]:
    """(reference channels, competitors): the owner's Telegram list if set, else config.yaml."""
    with LOCK:
        kv = DB_.kv_get(CHANNELS_KEY) or {}
    refs = kv.get("reference") if "reference" in kv else S.raw.get("reference_channels") or []
    comps = kv.get("competitors") if "competitors" in kv else S["competitors"] or []
    clean = lambda xs: list(dict.fromkeys(str(c).lstrip("@").strip() for c in xs if str(c).strip()))
    return clean(refs), clean(comps)


def parse_channel(tok: str) -> str | None:
    """'@abc', 'abc', 'tiktok.com/@abc/video/1', or a short vt.tiktok.com link (resolved) → 'abc'."""
    t = tok.strip().strip("<>,;")
    if re.match(r"https?://(vt|vm)\.tiktok\.com/", t) or re.match(r"https?://(www\.)?tiktok\.com/t/", t):
        try:
            t = str(httpx.get(t, follow_redirects=True, timeout=15, headers={"User-Agent": "Mozilla/5.0"}).url)
        except httpx.HTTPError:
            return None
    m = re.search(r"tiktok\.com/@([A-Za-z0-9._]+)", t)
    name = m.group(1) if m else t.lstrip("@")
    return name if USER_RX.match(name) else None


def channels_text() -> str:
    refs, comps = channels()
    return ("📺 <b>Kênh mẫu</b> (học cách trình bày, ưu tiên nhất): "
            + (", ".join(f"@{esc(c)}" for c in refs) or "<i>chưa có</i>")
            + "\n🔎 <b>Kênh đối thủ</b> (học chủ đề, hook): " + (", ".join(f"@{esc(c)}" for c in comps) or "<i>chưa có</i>"))


CHANNEL_HELP = ("Cách sửa (dán @tên, link kênh hoặc link video TikTok, nhiều kênh cách nhau dấu cách):\n"
                "<code>/doithu them @kenh1 @kenh2</code> · <code>/doithu xoa @kenh1</code> · "
                "<code>/doithu dat @a @b</code> (thay cả danh sách)\n"
                "<code>/kenhmau them @kenh</code> · <code>/kenhmau xoa @kenh</code> · <code>/kenhmau dat @kenh</code>")


def channels_cmd(text: str, which: str) -> dict:
    """/doithu (which=competitors) and /kenhmau (which=reference): show / them / xoa / dat."""
    args = text.split()[1:]
    if not args:
        return reply(msg(f"{channels_text()}\n\n{CHANNEL_HELP}", kb([("🔄 Lập kế hoạch mới theo danh sách này", "pn:0")])))
    op = deaccent(args[0])
    names, bad = [], []
    for tok in args[1:]:
        n = parse_channel(tok)
        (names if n else bad).append(n or tok)
    if op not in ("them", "add", "xoa", "del", "dat", "set") or (not names and op != "dat"):
        return reply(msg(("⚠️ Không đọc được: " + esc(", ".join(bad)) + "\n\n" if bad else "") + CHANNEL_HELP))
    refs, comps = channels()
    cur = refs if which == "reference" else comps
    if op in ("them", "add"):
        new = cur + [x for x in names if x not in cur]
    elif op in ("xoa", "del"):
        new = [x for x in cur if x.lower() not in {n.lower() for n in names}]
    else:
        new = names
    with LOCK:
        kv = DB_.kv_get(CHANNELS_KEY) or {}
        kv.update({"reference": refs, "competitors": comps})
        kv[which] = new
        kv["changed_at"] = now_ts()
        DB_.kv_set(CHANNELS_KEY, kv)
    warn = ("\n⚠️ Không đọc được: " + esc(", ".join(bad))) if bad else ""
    return reply(msg(f"✅ Đã cập nhật.{warn}\n\n{channels_text()}\n\n"
                     "Kế hoạch đang chạy vẫn giữ nguyên. Bấm nút dưới để quét các kênh này và lập <b>kế hoạch mới</b>; "
                     "duyệt xong, mọi kịch bản sau đó viết theo kế hoạch mới.",
                     kb([("🔄 Lập kế hoạch mới theo danh sách này", "pn:0")])))


def replan_for_channels(mid: int | None) -> dict:
    refs, comps = channels()
    fb = ("Danh sách kênh vừa được chủ kênh cập nhật. Kênh mẫu: " + (", ".join("@" + c for c in refs) or "không có")
          + ". Kênh đối thủ: " + (", ".join("@" + c for c in comps) or "không có")
          + ". Hãy rút pattern MỚI từ dữ liệu các kênh này (hook, chủ đề, nhịp, caption) và lập kế hoạch theo đó; "
            "giữ nguyên gia đình nhân vật cố định.")
    return reply(clear_buttons(mid), msg("⏳ Đang quét các kênh và lập kế hoạch mới (2–5 phút)…"),
                 next_step={"action": "plan_channels", "feedback": fb})


def create_plan(feedback: str | None = None, previous: dict | None = None) -> dict:
    if "plan" in BUSY:
        return reply(msg("⏳ Đang lập kế hoạch, vui lòng chờ…"))
    svc = (S.raw.get("budget") or {}).get("services", {})
    with LOCK:
        BUDGET.ensure("claude", float(svc.get("claude", {}).get("est_plan_usd", 0.8)),
                      f"Lập kế hoạch {PLAN_DAYS} ngày (phân tích đối thủ + series bible).",
                      resume={"action": "plan_channels", "feedback": feedback} if feedback and not previous
                      else {"action": "plan"})
    BUSY.add("plan")
    try:
        refs, comps = channels()
        competitors = list(dict.fromkeys(refs + comps))
        notes = []
        if S.apify_token and competitors:
            est = float(svc.get("apify", {}).get("est_scrape_usd", 0.5))
            with LOCK:
                BUDGET.ensure("apify", est, "Quét video mới của các kênh đối thủ.", resume={"action": "plan_channels", "feedback": feedback} if feedback and not previous
                      else {"action": "plan"})
            try:
                vids = scraper.scrape_profiles(S.apify_token, competitors, S["scraper"]["videos_per_profile"])
                with LOCK:
                    DB_.upsert_videos(vids)
                    BUDGET.record("apify", est, f"{len(vids)} video")
                notes.append(f"Đã quét {len(vids)} video của {len(competitors)} kênh (kênh mẫu: "
                             f"{', '.join('@' + r for r in refs) or 'chưa đặt'}).")
            except httpx.HTTPError as e:
                log.warning("Apify lỗi: %s", type(e).__name__)
                notes.append("⚠️ Quét đối thủ lỗi lần này, dùng dữ liệu đã lưu.")
        else:
            notes.append("ℹ️ Chưa có APIFY_TOKEN → lập kế hoạch không có dữ liệu đối thủ mới.")
        with LOCK:
            since = now_ts() - S["scraper"]["lookback_days"] * 86400
            n = S["scraper"]["top_n_for_analysis"]
            ref_top = DB_.top_videos(since, n, authors=refs) if refs else []
            top = DB_.top_videos(since, max(5, n - len(ref_top)), exclude=refs)
            recent = DB_.recent_titles(60)
        if refs and not ref_top:
            notes.append("ℹ️ Chưa có dữ liệu video của kênh mẫu — dùng mô tả phong cách trong config.yaml.")
        cast = bible_characters(cast_items())
        plan = series.make_plan(niche(), top, recent, PLAN_DAYS, feedback=feedback, previous=previous,
                                reference=ref_top, cast=cast)
        data = plan.model_dump()
        data["bible"] = fix_bible(data["bible"])
        if cast:
            notes.append(f"👨‍👩‍👧‍👦 Gia đình cố định: {', '.join(c['name'] for c in cast)} (/nhanvat để xem/sửa).")
        with LOCK:
            cur = DB_.conn.execute("INSERT INTO plans (ts, status, data, feedback) VALUES (?, 'review', ?, ?)",
                                   (now_ts(), json.dumps(data, ensure_ascii=False), feedback))
            pid = cur.lastrowid
            DB_.conn.execute("UPDATE plans SET status='replaced' WHERE status='review' AND id != ?", (pid,))
            for d in data["days"]:
                DB_.conn.execute("INSERT INTO plan_days (plan_id, day_no, idea, status) VALUES (?,?,?, 'planned')",
                                 (pid, d["day"], json.dumps(d, ensure_ascii=False)))
            DB_.conn.commit()
        return reply(msg("\n".join(notes)), plan_messages(pid))
    finally:
        BUSY.discard("plan")


def plan_messages(pid: int) -> list[dict]:
    p = get_plan(pid)
    d = p["data"]
    b = d["bible"]
    lines = [f"🗓 <b>Kế hoạch {len(d['days'])} ngày #KH{pid}</b>", "",
             f"🏡 <b>Gia đình xuyên suốt</b> ({esc(b['era'])}):"]
    lines += [f"• <b>{esc(c['name'])}</b> – {esc(c['role'])}" for c in b["characters"]]
    lines += ["", "📈 <b>Học từ kênh mẫu:</b>"] + [f"• {esc(x)}" for x in d["patterns"][:6]]
    lines += ["", "📅 <b>Lịch nội dung:</b>"]
    for day in d["days"]:
        lines.append(f"<b>{day['day']}.</b> {esc(day['title'])} <i>({esc(day['theme'])})</i> – {esc(day['lesson'])}")
    lines += ["", f"👉 Duyệt để bắt đầu. Muốn sửa: <b>Trả lời (Reply)</b> tin nhắn này và gõ góp ý. (#KH{pid})"]
    return long_msg("\n".join(lines), kb([("✅ Duyệt kế hoạch", f"pa:{pid}"), ("🔄 Lập lại", f"pr:{pid}")]))


def approve_plan(pid: int, message_id: int | None) -> dict:
    with LOCK:
        p = get_plan(pid)
        if not p or p["status"] != "review":
            return reply(clear_buttons(message_id), msg(f"Kế hoạch #KH{pid} không còn chờ duyệt."))
        DB_.conn.execute("UPDATE plans SET status='done' WHERE status='approved'")
        DB_.conn.execute("UPDATE plan_days SET status='skipped' WHERE status='planned' AND plan_id != ?", (pid,))
        DB_.conn.execute("UPDATE plans SET status='approved' WHERE id=?", (pid,))
        DB_.conn.commit()
    return reply(clear_buttons(message_id),
                 msg(f"✅ Đã duyệt kế hoạch #KH{pid}. Bot gửi kịch bản lúc 07:00 theo tần suất "
                     f"{freq_label(freq_on(dt.datetime.now(TZ).date())['days'])} (/tansuat để đổi).\n"
                     "Muốn làm ngay kịch bản đầu tiên: gõ /kichban\n\n"
                     "💡 Bước nên làm 1 lần: gõ /nhanvat — gửi ảnh mẫu cho 6 nhân vật để mọi clip giống nhau, "
                     "và /giong để nghe/chọn giọng từng người."))


# ====================================================================== scripts

def thumb_text(sc: dict) -> str:
    return (sc.get("thumb_text") or sc.get("title") or "").strip()


def closing_line(sc: dict) -> str:
    return (sc.get("closing_line") or sc.get("lesson") or "").strip()


def wisdom_script_messages(cid: int, item: dict) -> list[dict]:
    sc, idea = item["script"], item["idea"]
    lines = [f"📝 <b>Kịch bản #{cid}</b> · {TOPIC_LABEL['loiday']} · <i>{esc(idea.get('theme', ''))}</i>",
             f"<b>{esc(sc['title'])}</b>", "", "🎙 <b>Lời đọc:</b>"]
    lines += [f"{i}. {esc(s.get('doc') or s['narration'])}" for i, s in enumerate(sc["scenes"], 1)]
    syl, secs = reading_estimate(sc)
    lines += ["", f"⏱ Thời lượng chọn: <b>{idea.get('target_sec') or wcfg().get('target_sec', 60)} giây</b> · bài đọc "
                  f"≈ {syl} âm tiết ≈ {secs:.0f} giây đọc theo khuôn" + (" (dấu | = chỗ ngắt vế)" if khuon_on() else ""),
              f"🖼 <b>Ý tưởng ảnh nền:</b> <i>{esc(sc.get('image_prompt_en', ''))}</i>"]
    if sc.get("music_mood"):
        lines.append(f"🎵 <b>Không khí nhạc gợi ý:</b> {esc(sc['music_mood'])}")
    lines += [f"💡 <b>Thông điệp:</b> {esc(sc['lesson'])}",
              f"🖼 <b>Chữ trên ảnh bìa:</b> {esc(thumb_text(sc))}",
              f"🔚 <b>Câu kết (hiện ở cuối):</b> {esc(closing_line(sc))}", "",
              f"📣 <b>Caption:</b> {esc(item['caption'])}", "",
              "👉 Duyệt kịch bản → duyệt <b>ảnh nền</b> → duyệt <b>chữ & phụ đề</b> → duyệt <b>giọng đọc</b> → duyệt "
              "<b>nhạc nền</b> → bot dựng video (không cần tạo clip). Muốn sửa lời: <b>Trả lời (Reply)</b> tin này và gõ góp ý."]
    return long_msg("\n".join(lines), kb([("✅ Duyệt kịch bản", f"sa:{cid}"), ("✍️ Tự nhập lời đọc", f"we:{cid}")],
                                         [("🔄 Viết chủ đề khác", f"sr:{cid}"), ("❌ Bỏ", f"sx:{cid}")]))


WISDOM_EDITABLE = ("script_review", "image_review", "font_review", "voice_review", "music_review")


DIALOGUE_EDITABLE = ("script_review", "music_review", "font_review", "awaiting_clips")


def format_dialogue_script(sc: dict) -> str:
    out = [f"Tiêu đề: {sc.get('title', '')}", f"Chữ ảnh bìa: {thumb_text(sc)}", f"Câu kết: {closing_line(sc)}", ""]
    for i, scene in enumerate(sc.get("scenes") or [], 1):
        out.append(f"Cảnh {i}: {scene.get('visual_vi', '')}")
        for ln in scene.get("lines") or []:
            emo = f" ({ln['emotion_vi']})" if ln.get("emotion_vi") else ""
            out.append(f"{ln.get('speaker', '')}{emo}: {ln.get('text', '')}")
        out.append("")
    return "\n".join(out).strip()


def script_edit_msg(cid: int) -> list[dict]:
    """✍️ Tự nhập kịch bản: the current script in a simple editable form; every message carries the reply tag, so
    replying to ANY of them with the full new script works. The pasted script is used as written, then approved."""
    item = DB_.get_content(cid)
    if not item or not item.get("script"):
        return [msg(f"Không tìm thấy kịch bản #{cid}.")]
    wis = is_wisdom(item["script"])
    if item["status"] not in (WISDOM_EDITABLE if wis else DIALOGUE_EDITABLE):
        return [msg(f"#{cid} không còn nhập lại kịch bản được (đã dựng video / đã gửi clip).")]
    tag = f"[SUA:{cid}]"
    auto_off = bool((item["script"] or {}).get("auto_off"))
    toggle = kb([("⏩ Tự chạy tiếp sau khi nhập" if auto_off else "🖐 Tôi muốn duyệt từng bước", f"ab:{cid}")])
    if wis:
        text = "\n".join(s.get("doc") or s["narration"] for s in item["script"]["scenes"])
        head = msg(f"✍️ <b>#{cid} · Tự nhập lời đọc</b> {tag}\n1) Chạm vào khung dưới để <b>sao chép</b> lời đọc hiện tại "
                   "(hoặc soạn mới hoàn toàn).\n2) Sửa theo ý. <b>Mỗi dòng là một câu đọc</b>; dấu <code>|</code> đánh "
                   "chỗ ngắt vế (không bắt buộc — thiếu thì bot tự chia vế 6–8 tiếng).\n"
                   "3) <b>Trả lời (Reply)</b> tin này hoặc tin chứa lời đọc bên dưới bằng <b>toàn bộ</b> lời đọc mới.\n"
                   "Bot dùng nguyên văn rồi <b>tự chạy tiếp</b> các bước sau (ảnh nền → chữ → giọng → nhạc → video).")
    else:
        text = format_dialogue_script(item["script"])
        names = ", ".join(c["name"] for c in content_bible(item).get("characters", []))
        head = msg(f"✍️ <b>#{cid} · Tự nhập kịch bản</b> {tag}\n1) Chạm vào khung dưới để <b>sao chép</b> kịch bản hiện tại "
                   "(hoặc soạn mới theo cùng mẫu).\n2) Sửa theo ý, giữ mẫu:\n<code>Cảnh 1: mô tả hình ảnh\n"
                   "Bà (ấm áp): câu thoại\nBé Na: câu thoại\nCảnh 2: …</code>\n"
                   f"Nhân vật: {esc(names)}. Mỗi cảnh = 1 clip {CLIP_SEC} giây, nên 1–3 câu, tối đa ~16 từ/cảnh.\n"
                   "3) <b>Trả lời (Reply)</b> tin này hoặc tin chứa kịch bản bên dưới bằng <b>toàn bộ</b> kịch bản mới.\n"
                   "Thoại giữ <b>nguyên văn</b>; bot chỉ tự điền phần mô tả tiếng Anh cho prompt clip, rồi <b>tự chạy "
                   "tiếp</b> (nhạc nền → chữ → tạo clip → video).")
    head["payload"]["reply_markup"] = toggle
    head["payload"]["text"] += ("\n\n" + ("🖐 Đang chọn: dừng ở từng bước để bạn duyệt." if auto_off else
                                         "⏩ Đang chọn: bot tự duyệt các bước sau (nhạc, chữ… theo lựa chọn hiện tại; "
                                         "vẫn gửi bản xem/nghe thử). Đăng TikTok luôn chờ bạn bấm."))
    parts = split_text(text, 3300)
    return [head] + [msg(f"{tag} ✂️ Kịch bản hiện tại{f' (phần {k + 1}/{len(parts)})' if len(parts) > 1 else ''} – chạm "
                         f"để chép, sửa, rồi Trả lời tin này:\n<code>{code_esc(part)}</code>")
                     for k, part in enumerate(parts)]


def wisdom_edit_msg(cid: int) -> list[dict]:
    return script_edit_msg(cid)


SCENE_RX = re.compile(r"^\s*(?:🎬\s*)?(?:cảnh|canh|scene)\s*(\d+)\s*[:\-–.)]?\s*(.*)$", re.I)
LINE_RX = re.compile(r"^\s*[-•*]?\s*([^:：()]{1,30}?)\s*(?:\(([^)]{0,60})\))?\s*[:：]\s*(.+)$")
META_KEYS = {"tiêu đề": "title", "tieu de": "title", "title": "title", "chữ ảnh bìa": "thumb_text", "ảnh bìa": "thumb_text",
             "anh bia": "thumb_text", "bìa": "thumb_text", "câu kết": "closing_line", "cau ket": "closing_line",
             "kết": "closing_line", "thông điệp": "lesson", "thong diep": "lesson"}


def parse_dialogue_text(text: str) -> tuple[dict, list[dict]]:
    """'Cảnh 1: …' + 'Tên (cảm xúc): thoại' lines → (meta, scenes [{visual_vi, lines[{speaker, text, emotion_vi}]}])."""
    meta, scenes = {}, []
    for raw in text.replace("\r", "").split("\n"):
        ln = raw.strip()
        if not ln:
            continue
        if m := SCENE_RX.match(ln):
            scenes.append({"visual_vi": m.group(2).strip(), "lines": []})
            continue
        if m := LINE_RX.match(ln):
            key = m.group(1).strip().lower()
            if not scenes and key in META_KEYS:
                meta[META_KEYS[key]] = m.group(3).strip()
                continue
            if scenes:
                scenes[-1]["lines"].append({"speaker": m.group(1).strip(), "text": m.group(3).strip(),
                                            "emotion_vi": (m.group(2) or "").strip()})
                continue
        if scenes and not scenes[-1]["lines"] and not scenes[-1]["visual_vi"]:
            scenes[-1]["visual_vi"] = ln
    return meta, scenes


def own_dialogue_script(cid: int, text: str) -> dict:
    """Topics 1–2: the owner's pasted script → full script (dialogue verbatim) → approved → the next steps run."""
    meta, parsed = parse_dialogue_text(text)
    with LOCK:
        item = DB_.get_content(cid)
        if not item or is_wisdom(item["script"]) or item["status"] not in DIALOGUE_EDITABLE:
            return reply(msg(f"#{cid} không còn nhập lại kịch bản được."))
        if not parsed or not any(sc["lines"] for sc in parsed):
            return reply(msg("⚠️ Chưa đọc được kịch bản. Hãy theo mẫu, mỗi cảnh bắt đầu bằng <code>Cảnh 1: …</code> và "
                             "mỗi câu thoại <code>Tên: câu thoại</code>."), script_edit_msg(cid))
        if len(parsed) > 6:
            return reply(msg(f"⚠️ Tối đa 6 cảnh (bạn nhập {len(parsed)})."))
        svc = (S.raw.get("budget") or {}).get("services", {})
        BUDGET.ensure("claude", float(svc.get("claude", {}).get("est_fix_usd", 0.03)) * 3,
                      "Chuẩn hoá kịch bản bạn tự nhập.", resume={"action": "ownscript", "id": cid, "text": text})
    bible = content_bible(item)
    out = series.structure_script(topic_niche(topic_of(item["idea"])), bible, text, len(parsed), CLIP_SEC).model_dump()
    scenes = out["scenes"][:len(parsed)]
    while len(scenes) < len(parsed):  # the model dropped a scene: copy the previous one's English fields
        scenes.append(dict(scenes[-1]) if scenes else {"action_en": "", "camera_en": "", "visual_query": "family"})
    for sc, own in zip(scenes, parsed):  # the owner's words win, always
        if own["visual_vi"]:
            sc["visual_vi"] = own["visual_vi"]
        old = sc.get("lines") or []
        sc["lines"] = [{"speaker": ln["speaker"], "text": ln["text"],
                        "emotion_vi": ln["emotion_vi"] or (old[k]["emotion_vi"] if k < len(old) else ""),
                        "delivery_en": old[k]["delivery_en"] if k < len(old) else "natural"}
                       for k, ln in enumerate(own["lines"])]
        sc["characters"] = list(dict.fromkeys([*(sc.get("characters") or []), *(ln["speaker"] for ln in own["lines"])]))
    out["scenes"] = scenes
    out.update({k: v for k, v in meta.items() if v})
    first = next((ln["text"] for sc in scenes for ln in sc["lines"]), "")
    out["hook"] = first or out.get("hook", "")
    link_scenes(out)
    normalize_speakers(out, bible)
    caption = out["caption"] + "\n\n" + " ".join(f"#{h.lstrip('#')}" for h in out["hashtags"])
    with LOCK:
        old_audio = (item["script"] or {}).get("audio") or {}
        out["audio"] = {k: old_audio[k] for k in ("music", "music_db") if k in old_audio}
        out["edited_by_owner"] = True
        out["auto_off"] = bool((item["script"] or {}).get("auto_off"))
        DB_.update_content(cid, script=out, caption=caption, status="script_review")
    note = msg(f"✅ Đã dùng kịch bản bạn nhập: {len(scenes)} cảnh, {sum(len(s['lines']) for s in scenes)} câu thoại (giữ "
               "nguyên văn). ⏩ Tự chạy tiếp các bước sau…")
    nxt = approve_script(cid, None)
    msgs = [note, script_messages_compact(cid), nxt["messages"]]
    if not out["auto_off"]:  # approve the music and the fonts with the current choices; clips need the owner
        with LOCK:
            st = DB_.get_content(cid)["status"]
        if st == "music_review":
            msgs.append(msg("⏩ Tự duyệt nhạc nền (bài đang chọn)."))
            msgs.append(approve_music(cid, None)["messages"])
        with LOCK:
            st = DB_.get_content(cid)["status"]
        if st == "font_review":
            msgs.append(msg("⏩ Tự duyệt chữ (font đang dùng)."))
            msgs.append(approve_fonts(cid, None)["messages"])
        msgs.append(msg("👉 Bước còn lại cần bạn: <b>chọn cách tạo clip</b> (tin trên). Đổi nhạc/chữ sau này: dùng "
                        "/nhac, /font."))
    return reply(*msgs, next_step=nxt.get("next"))


def script_messages_compact(cid: int) -> dict:
    sc = DB_.get_content(cid)["script"]
    return msg(f"📝 <b>Kịch bản #{cid} (bạn nhập)</b> · <b>{esc(sc.get('title', ''))}</b>\n\n"
               + esc(format_dialogue_script(sc))[:3500])


def parse_reading(text: str) -> list[str]:
    """Pasted reading text → lines: one per line (numbering/bullets removed); a single paragraph is split by sentence."""
    lines = [re.sub(r"^\s*(?:\d{1,2}[.)]|[-•*–])\s*", "", ln).strip() for ln in text.replace("\r", "").split("\n")]
    lines = [ln for ln in lines if ln]
    if len(lines) == 1 and len(lines[0].split()) > 25:
        lines = [x.strip() for x in re.split(r"(?<=[.!?…])\s+", lines[0]) if x.strip()]
    return lines


def apply_wisdom_edit(cid: int, text: str) -> dict:
    lines = parse_reading(text)
    with LOCK:
        item = DB_.get_content(cid)
        if not item or not is_wisdom(item["script"]) or item["status"] not in WISDOM_EDITABLE:
            return reply(msg(f"#{cid} không còn sửa lời đọc được."))
        if len(lines) < 2 or sum(len(x.split()) for x in lines) < 12:
            return reply(msg("⚠️ Lời đọc quá ngắn. Hãy dán toàn bộ lời đọc, mỗi câu một dòng."))
        sc = item["script"]
        sc["scenes"] = [{"narration": khuondoc.clean(ln), **({"doc": " ".join(ln.split())} if "|" in ln else {})}
                        for ln in lines]
        sc["hook"] = sc["scenes"][0]["narration"]
        sc["edited_by_owner"] = True
        # the owner wrote it: the following steps run by themselves (unless they chose "🖐 duyệt từng bước"),
        # whatever step the video was at
        sc["auto"] = not sc.get("auto_off")
        DB_.update_content(cid, script=sc)
        status = item["status"]
    syl, secs = reading_estimate(sc)
    target = int(item["idea"].get("target_sec") or wcfg().get("target_sec", 60))
    note = (f"✅ Đã lưu lời đọc bạn sửa: {len(lines)} câu, {syl} âm tiết ≈ {secs:.0f} giây đọc "
            f"(thời lượng chọn: {target} giây).")
    how = (" ⏩ Bot tự chạy tiếp và tự duyệt các bước sau (tới video); đăng TikTok vẫn chờ bạn bấm." if is_auto(cid)
           else " Bạn duyệt từng bước như thường.")
    if status == "voice_review":
        return reply(msg(note + how + " ⏳ Đang đọc lại…"), next_step={"action": "wvoice", "id": cid})
    if status == "music_review":
        return reply(msg(note + how + " ⏳ Đang đọc lại và ghép nhạc…"), next_step={"action": "wmusicstep", "id": cid})
    if status == "script_review":  # approve it and run the next steps
        nxt = approve_script(cid, None)
        return reply(msg(note + how), nxt["messages"], next_step=nxt.get("next"))
    # image / font step: the new text is read at the voice step; show the step the video is at again (its old
    # message may be far up the chat) and, when running by itself, approve it and go on
    head = reply(msg(note + how + " Lời mới sẽ được đọc ở bước giọng đọc."))
    if status == "font_review":
        return auto_chain(cid, reply(head["messages"], wisdom_font_msg(cid)), approve_fonts)
    with LOCK:
        has_image = bool(((DB_.get_content(cid)["script"].get("wisdom") or {}).get("image")))
    if has_image:
        return auto_chain(cid, reply(head["messages"], image_review_msg(cid)), _auto_image_fonts)
    # no background yet: it is being made (it continues by itself when ready) or the bot asked for a photo
    return reply(head["messages"], manual_image_msg(
        cid, "🖼 Video đang chờ <b>ảnh nền</b>: nếu bot đang tạo ảnh, xong sẽ tự chạy tiếp; nếu bot đã xin ảnh, trả lời "
             "tin dưới bằng một ảnh (hoặc bấm 🔄 / 🖼)."))


def script_messages(cid: int) -> list[dict]:
    item = DB_.get_content(cid)
    sc, idea = item["script"], item["idea"]
    if is_wisdom(sc):
        return wisdom_script_messages(cid, item)
    day = "" if topic_of(idea) != "kyuc" else f" · Ngày {idea.get('day', '?')}/{PLAN_DAYS}"
    ns = len(sc.get("scenes") or [])
    lines = [f"📝 <b>Kịch bản #{cid}</b> · {TOPIC_LABEL[topic_of(idea)]}{day} · {ns} cảnh ≈ {ns * CLIP_SEC}s · "
             f"<i>{esc(idea.get('theme', ''))}</i>",
             f"<b>{esc(sc['title'])}</b>", "", f"🎣 <b>Hook:</b> {esc(sc['hook'])}", ""]
    for i, s in enumerate(sc["scenes"], 1):
        lines.append(f"🎬 <b>Cảnh {i}</b> – {esc(s['visual_vi'])}")
        if "lines" in s:
            lines += [f"   💬 <b>{esc(ln['speaker'])}</b> <i>({esc(ln.get('emotion_vi', ''))})</i>: “{esc(ln['text'])}”"
                      for ln in s["lines"]] or ["   <i>(không thoại – chỉ hình và âm thanh)</i>"]
        else:
            lines.append(f"🗣 {esc(s['narration'])}")
        lines.append("")
    if sc.get("music_mood"):
        lines.append(f"🎵 <b>Không khí nhạc gợi ý:</b> {esc(sc['music_mood'])}")
    lines += [f"💡 <b>Thông điệp:</b> {esc(sc['lesson'])}",
              f"🖼 <b>Chữ trên ảnh bìa:</b> {esc(thumb_text(sc))}",
              f"🔚 <b>Câu kết (hiện ở clip cuối):</b> {esc(closing_line(sc))}", "",
              f"📣 <b>Caption:</b> {esc(item['caption'])}", ""]
    if is_dialogue(sc):  # order: script → background music → auto or manual clips
        lines.append("👉 Duyệt kịch bản → duyệt <b>nhạc nền</b> → duyệt <b>chữ</b> (ảnh minh hoạ font) → chọn tạo clip tự "
                     "động hay bằng tay. Muốn bot viết lại theo ý: <b>Trả lời (Reply)</b> tin này và gõ góp ý. Muốn tự "
                     "viết: bấm <b>✍️ Tự nhập kịch bản</b> — nhập xong bot tự chạy tiếp.")
        return long_msg("\n".join(lines), kb([("✅ Duyệt kịch bản", f"sa:{cid}"), ("✍️ Tự nhập kịch bản", f"we:{cid}")],
                                             [("🔄 Viết chủ đề khác", f"sr:{cid}"), ("❌ Bỏ", f"sx:{cid}")]))
    voice_msg = audio_message(cid)
    if voice_msg:
        lines.append(("🎧 <b>Nghe thử nhạc nền ở tin tiếp theo</b>, rồi bấm duyệt ở đó. " if is_dialogue(sc) else
                      "🎧 <b>Nghe thử giọng đọc + nhạc nền ở tin tiếp theo</b>, rồi bấm duyệt ở đó. ") +
                     "Muốn sửa thoại/nội dung: <b>Trả lời (Reply)</b> tin này và gõ góp ý.")
        return long_msg("\n".join(lines)) + [voice_msg]
    err = (sc.get("audio_error") or "")[:200]
    lines.append(("⚠️ Chưa tạo được bản nghe thử" + (f" ({esc(err)})" if err else "") + ". ") +
                 "👉 Duyệt để làm video. Muốn sửa chi tiết: <b>Trả lời (Reply)</b> tin này và gõ góp ý.")
    return long_msg("\n".join(lines), kb([("✅ Duyệt kịch bản", f"sa:{cid}")],
                                         [("🔄 Viết chủ đề khác", f"sr:{cid}"), ("❌ Bỏ", f"sx:{cid}")]))


# ---------------------------------------------------------------- voice-over + music preview (approved with the script)

def voice_options() -> list[str]:
    v = S.raw.get("voice", {})
    opts = list(v.get("options") or [])
    if v.get("name") and v["name"] not in opts:
        opts.insert(0, v["name"])
    return opts or ["vi-VN-HoaiMyNeural", "vi-VN-NamMinhNeural"]


VOICE_LABELS = {"vi-VN-HoaiMyNeural": "Hoài My (nữ)", "vi-VN-NamMinhNeural": "Nam Minh (nam)"}


def _narr_hash(voice: str, rate: str, narrations: list[str]) -> str:
    return hashlib.sha1(json.dumps([voice, rate, narrations], ensure_ascii=False).encode()).hexdigest()[:16]


def prepare_audio(cid: int, voice: str | None = None, music: str | None = None) -> dict:
    """(Re)build the narration + preview for a script. `music` is a path relative to DATA, or "" for none."""
    with LOCK:
        item = DB_.get_content(cid)
    sc = item["script"]
    cur = sc.get("audio") or {}
    voice = voice or cur.get("voice") or voice_options()[0]
    rate = S.raw.get("voice", {}).get("rate", "-8%")
    if music is None:
        if "music" in cur:
            music = cur["music"]
        else:  # library track → path relative to DATA; a fixed track from config may live elsewhere (absolute)
            m = pick_music(cid)
            music = (rel(Path(m)) if Path(m).resolve().is_relative_to(DATA) else str(Path(m).resolve())) if m else ""
    narrations = [s["narration"] for s in sc["scenes"]]
    h = _narr_hash(voice, rate, narrations)
    d = DATA / "audio" / str(cid)
    meta_file = d / "narration.json"
    if cur.get("hash") == h and meta_file.is_file() and (d / "narration.mp3").is_file():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    else:
        meta = audio.narration_track(narrations, voice, rate, d)
    total = sum(audio.scene_durations(meta))
    prev = audio.preview(d / "narration.mp3", str(DATA / music) if music else None, total, cfg_for(item),
                         d / f"preview_{now_ts()}.mp3", spans=[(x["start"], x["end"]) for x in meta["scenes"]])
    for old in d.glob("preview_*.mp3"):
        if old != prev:
            old.unlink(missing_ok=True)
    sc["audio"] = {"voice": voice, "rate": rate, "music": music, "hash": h, "preview": rel(prev),
                   "total": round(total, 2), "music_db": cur.get("music_db", 0)}
    sc.pop("audio_error", None)
    with LOCK:
        DB_.update_content(cid, script=sc)
    return sc["audio"]


def prepare_music(cid: int, music: str | None = None) -> dict:
    """Dialogue scripts: the voices come from the clips, so the owner approves the dialogue text + the music."""
    with LOCK:
        item = DB_.get_content(cid)
    sc = item["script"]
    cur = sc.get("audio") or {}
    if music is None:
        if "music" in cur:
            music = cur["music"]
        else:
            m = pick_music(cid)
            music = (rel(Path(m)) if Path(m).resolve().is_relative_to(DATA) else str(Path(m).resolve())) if m else ""
    total = float(len(sc["scenes"]) * CLIP_SEC)
    d = DATA / "audio" / str(cid)
    d.mkdir(parents=True, exist_ok=True)
    mpath = (str(DATA / music) if music and not Path(music).is_absolute() else music) or None
    fixed = voice_mode() == "fixed"
    if fixed:  # the approved preview IS the final soundtrack: fixed character voices + music
        normalize_speakers(sc, content_bible(item))
        chars = {c["name"]: c for c in content_bible(item).get("characters", [])}
        tracks = dialogue.voice_tracks(sc["scenes"], chars, S.raw, float(CLIP_SEC), d / "voices")
        prev = dialogue.dialogue_preview(tracks, mpath, total, cfg_for(item), d / f"music_{now_ts()}.mp3")
    else:
        prev = dialogue.music_preview(mpath, total, S.raw, d / f"music_{now_ts()}.mp3")
    for old in d.glob("music_*.mp3"):
        if old != prev:
            old.unlink(missing_ok=True)
    sc["audio"] = {"mode": "dialogue", "voices": "fixed" if fixed else "clip", "music": music,
                   "preview": rel(prev) if prev else "", "total": total, "music_db": cur.get("music_db", 0)}
    sc.pop("audio_error", None)
    with LOCK:
        DB_.update_content(cid, script=sc)
    return sc["audio"]


def music_level_override(item: dict) -> dict:
    """The owner asked for louder / softer music on this video ("nhạc to hơn"): shift the mix by `music_db` dB."""
    db = float(((item.get("script") or {}).get("audio") or {}).get("music_db") or 0)
    if not db:
        return {}
    vid = S.raw.get("video", {}) or {}
    return {"music_below_voice_db": float(vid.get("music_below_voice_db", 12)) - db,
            "music_volume": round(float(vid.get("music_volume", 0.22)) * 10 ** (db / 20), 4)}


def cfg_for(item: dict) -> dict:
    vid = {**S.raw.get("video", {})}
    sc = (item or {}).get("script") or {}
    tone = ((sc.get("wisdom") or {}).get("voice") or {}).get("tone") if is_wisdom(sc) else None
    if is_wisdom(sc) and (khuon_on() or tone):
        # reading template: the music bed sits 14–16 dB under the voice (config loiday.style.music_below_voice_db);
        # the loudness layer moves the voice and this gap together, so the music stays where it was
        vid["music_below_voice_db"] = float(khuondoc.settings(wstyle(), None, tone)["music_below_voice_db"])
    db = float((((item or {}).get("script") or {}).get("audio") or {}).get("music_db") or 0)
    if db:
        vid["music_below_voice_db"] = float(vid.get("music_below_voice_db", 12)) - db
        vid["music_volume"] = round(float(vid.get("music_volume", 0.22)) * 10 ** (db / 20), 4)
    return {**S.raw, "video": vid}


def music_text(cid: int, text: str) -> dict:
    """The owner describes the music they want: a track (by name or mood), louder / softer, or none."""
    with LOCK:
        item = DB_.get_content(cid)
    if not item or item["status"] not in ("music_review", "script_review"):
        return reply(msg(f"#{cid} không còn ở bước duyệt nhạc."))
    sc = item["script"]
    a = sc.get("audio") or {}
    tracks = {t.stem: rel(t) for t in music_tracks()}
    est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_fix_usd", 0.03))
    with LOCK:
        BUDGET.ensure("claude", est, "Chọn nhạc nền theo mô tả.", resume={"action": "wmusic", "id": cid, "text": text})
    cur = {"track": Path(a["music"]).stem if a.get("music") else "", "level_db": float(a.get("music_db") or 0)}
    pick = wisdom.music_from_text(text, list(tracks), cur, sc.get("music_mood", ""))
    music = "" if pick.none else tracks.get(pick.track, a.get("music", ""))
    with LOCK:
        sc = DB_.get_content(cid)["script"]
        sc.setdefault("audio", {})["music_db"] = round(pick.level_db, 1)
        DB_.update_content(cid, script=sc)
    note = f"✍️ <i>{esc(pick.note_vi)}</i>"
    if is_wisdom(sc):
        prepare_wisdom_audio(cid, music=music, mix=True)
        return reply(wisdom_music_msg(cid, note))
    if is_dialogue(sc):
        prepare_music(cid, music)
    else:
        prepare_audio(cid, music=music)
    return reply(msg(note), audio_message(cid) or msg("⚠️ Chưa tạo được bản nghe thử."))


def _try_prepare_audio(cid: int) -> None:
    try:
        with LOCK:
            dlg = is_dialogue(DB_.get_content(cid)["script"])
        prepare_music(cid) if dlg else prepare_audio(cid)
    except Exception as e:  # edge-tts outage etc. — the script can still be approved; render retries TTS
        log.warning("Không tạo được bản nghe thử #%s: %s", cid, e)
        with LOCK:
            item = DB_.get_content(cid)
            sc = item["script"]
            sc["audio_error"] = str(e)[:300]
            DB_.update_content(cid, script=sc)


def audio_message(cid: int) -> dict | None:
    item = DB_.get_content(cid)
    a = (item["script"] or {}).get("audio") or {}
    if a.get("mode") == "dialogue":
        rows = [[("✅ Duyệt nhạc nền", f"ma:{cid}"), ("🎵 Đổi nhạc", f"am:{cid}")],
                [("📚 Chọn trong thư viện", f"ml:{cid}"), ("📤 Tải bài mới", f"mp:{cid}")],
                [("✍️ Tự nhập nhạc", f"md:{cid}")]]
        if not a.get("preview") or not (DATA / a["preview"]).is_file():
            return msg(f"🎵 <b>#{cid} – Nhạc nền: thư viện đang trống.</b>\nGửi file nhạc mp3/m4a (không bản quyền) vào "
                       "đây, rồi bấm <b>🎵 Đổi nhạc</b> để nghe thử. Video cần nhạc nền xuyên suốt từ đầu đến cuối.",
                       kb([("🎵 Đổi nhạc", f"am:{cid}")], [("⏭ Tạm bỏ qua (không nhạc)", f"ma:{cid}")]))
        music = esc(Path(a["music"]).stem) if a.get("music") else "không nhạc"
        if a.get("voices") == "fixed":
            cap = (f"🎧 <b>#{cid} – Nghe thử thoại + nhạc</b> ({a['total']:.0f}s)\n🎵 Nhạc: {music}\n\n"
                   "Đây chính là âm thanh của video thành phẩm: mỗi nhân vật luôn đúng giọng cố định của mình ở mọi "
                   "clip (/giong để nghe/đổi giọng từng người).")
        else:
            cap = (f"🎵 <b>#{cid} – Nhạc nền:</b> {music} ({a['total']:.0f}s)\n\n"
                   "Trong video, nhạc sẽ nhỏ hơn và tự hạ xuống khi nhân vật nói. Giọng nhân vật do video AI tạo "
                   "cùng clip (khớp khẩu hình).")
        lvl = float(a.get("music_db") or 0)
        cap += ((f"\n🔊 Mức nhạc trong video: {lvl:+.0f} dB so với mặc định." if lvl else "")
                + f"\n\n[NHAC:{cid}] Muốn khác: <b>Trả lời</b> tin này bằng mô tả, vd <i>nhạc piano buồn hơn</i>, "
                  "<i>nhạc to hơn một chút</i>, <i>bỏ nhạc</i>.")
        return media("audio", DATA / a["preview"], cap[:1000], kb(*rows))
    if not a.get("preview") or not (DATA / a["preview"]).is_file():
        return None
    music = Path(a["music"]).stem if a.get("music") else "không nhạc"
    cap = (f"🎧 <b>#{cid} – Nghe thử</b> ({a['total']:.0f}s)\n🎙 Giọng: {esc(VOICE_LABELS.get(a['voice'], a['voice']))}"
           f"\n🎵 Nhạc: {esc(music)}\n\nĐây chính là âm thanh của video thành phẩm.")
    buttons = kb([("✅ Duyệt kịch bản & âm thanh", f"sa:{cid}")],
                 [("🎵 Đổi nhạc", f"am:{cid}"), ("🎙 Đổi giọng", f"av:{cid}")],
                 [("🔄 Viết chủ đề khác", f"sr:{cid}"), ("❌ Bỏ", f"sx:{cid}")])
    return media("audio", DATA / a["preview"], cap, buttons)


def change_audio(cid: int, what: str) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
    if not item or item["status"] not in ("script_review", "music_review"):
        return reply(msg(f"Kịch bản #{cid} không còn ở bước duyệt."))
    a = item["script"].get("audio") or {}
    if is_dialogue(item["script"]):
        opts = [rel(t) for t in music_tracks()]  # every video has music: no "no music" option
        if not opts:
            return reply(msg("🎵 Thư viện nhạc đang trống. Gửi file mp3/m4a vào đây để thêm nhạc, rồi bấm Đổi nhạc."))
        cur = a.get("music", "")
        prepare_music(cid, opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0])
        return reply(audio_message(cid))
    if what == "music":
        opts = [rel(t) for t in music_tracks()]
        if not opts:
            return reply(msg("🎵 Thư viện nhạc đang trống. Gửi file mp3/m4a vào đây để thêm nhạc, rồi bấm Đổi nhạc."))
        cur = a.get("music", "")
        nxt = opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0]
        prepare_audio(cid, music=nxt)
    else:
        opts = voice_options()
        cur = a.get("voice") or opts[0]
        prepare_audio(cid, voice=opts[(opts.index(cur) + 1) % len(opts)] if cur in opts else opts[0])
    return reply(audio_message(cid) or msg("⚠️ Không tạo được bản nghe thử, thử lại sau."))


def _write(idea: dict, bible: dict, patterns: list[str], feedback=None, previous=None) -> tuple[dict, str]:
    n = max(2, min(6, int(idea.get("scenes") or scenes_count())))
    script = series.write_script(topic_niche(topic_of(idea)), bible, idea, patterns, n, CLIP_SEC, owner_notes(),
                                 feedback=feedback, previous=previous).model_dump()
    script["scenes"] = script["scenes"][:n]
    link_scenes(script)
    normalize_speakers(script, bible)
    caption = script["caption"] + "\n\n" + " ".join(f"#{h.lstrip('#')}" for h in script["hashtags"])
    return script, caption


def scenes_count() -> int:
    with LOCK:
        kv = DB_.kv_get("scene_count") or {}
    return max(2, min(6, int(kv.get("n") or SCENES)))


def scenes_cmd(text: str) -> dict:
    arg = text.partition(" ")[2].strip()
    m = re.search(r"\d+", arg)
    if not m:
        n = scenes_count()
        return reply(msg(f"🎬 <b>Số cảnh mỗi video:</b> {n} cảnh × {CLIP_SEC} giây ≈ {n * CLIP_SEC} giây.\n\n"
                         "Đổi: gõ <code>/socanh N</code> (2–6) hoặc bấm nút. Áp dụng cho kịch bản viết tiếp theo "
                         "(kịch bản, thoại, prompt và số clip tự điều chỉnh).",
                         kb([(f"{k} cảnh (~{k * CLIP_SEC}s)", f"sn:{k}") for k in (3, 4, 5)])))
    return set_scenes(int(m.group()))


def set_scenes(n: int, mid: int | None = None) -> dict:
    if not 2 <= n <= 6:
        return reply(msg("Số cảnh phải từ 2 đến 6 (mỗi cảnh là 1 clip 8 giây)."))
    with LOCK:
        DB_.kv_set("scene_count", {"n": n, "ts": now_ts()})
    usd = float((S.raw.get("budget") or {}).get("services", {}).get("gemini_video", {}).get("usd_per_clip", 0.19))
    return reply(clear_buttons(mid), msg(
        f"✅ Mỗi video giờ gồm <b>{n} cảnh</b> (≈ {n * CLIP_SEC} giây). Áp dụng từ kịch bản viết tiếp theo; kịch bản "
        f"đang làm giữ nguyên.\nTạo tay: {n} clip trên Flow mỗi video. Tự động (Gemini): ≈ ${usd * n:.2f}/video."))


def link_scenes(script: dict) -> dict:
    """Make every scene start where the previous one ended (the writer is asked to; this enforces it)."""
    prev = None
    for sc in script.get("scenes", []):
        if prev is not None and prev.get("end_en"):
            sc["start_en"] = prev["end_en"]
        prev = sc
    return script


def normalize_speakers(script: dict, bible: dict) -> dict:
    """Map every speaker / on-screen name to the exact cast name, and make sure speakers are listed in the scene."""
    names = {c["name"].strip().lower(): c["name"] for c in bible.get("characters", [])}

    def fix(n: str) -> str:
        if n.strip().lower() in names:
            return names[n.strip().lower()]
        c = CAST.find(n)
        return c["name"] if c and c["name"].strip().lower() in names else n

    for sc in script.get("scenes", []):
        on = [fix(n) for n in sc.get("characters") or []]
        for ln in sc.get("lines") or []:
            ln["speaker"] = fix(ln.get("speaker", ""))
            if ln["speaker"] not in on:
                on.append(ln["speaker"])
        if "characters" in sc or on:
            sc["characters"] = list(dict.fromkeys(on))
    return script


# ---------------------------------------------------------------- posting frequency (/tansuat)

FREQ_KEY = "frequency"


def freq_periods() -> list[dict]:
    """[{from: 'YYYY-MM-DD', days: N}] oldest first; the first period comes from config (default every day)."""
    base = max(1, int(S["content"].get("every_days", 1) or 1))
    with LOCK:
        saved = (DB_.kv_get(FREQ_KEY) or {}).get("periods") or []
    return [{"from": "2000-01-01", "days": base}] + saved


def freq_on(day: dt.date) -> dict:
    return [p for p in freq_periods() if dt.date.fromisoformat(p["from"]) <= day][-1]


def is_due(day: dt.date) -> bool:
    p = freq_on(day)
    return (day - dt.date.fromisoformat(p["from"])).days % int(p["days"]) == 0


def next_due_days(start: dt.date, count: int = 5) -> list[dt.date]:
    out, d = [], start
    while len(out) < count and (d - start).days < 400:
        if is_due(d):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def freq_label(n: int) -> str:
    return "mỗi ngày 1 video" if n == 1 else f"{n} ngày 1 video"


def set_frequency(n: int, mid: int | None = None) -> dict:
    if not 1 <= n <= 30:
        return reply(msg("Tần suất phải từ 1 đến 30 ngày. Ví dụ <code>/tansuat 2</code> = 2 ngày ra 1 video."))
    tomorrow = dt.datetime.now(TZ).date() + dt.timedelta(days=1)
    with LOCK:
        saved = [p for p in (DB_.kv_get(FREQ_KEY) or {}).get("periods") or [] if p["from"] < tomorrow.isoformat()]
        saved.append({"from": tomorrow.isoformat(), "days": n, "set_at": now_ts()})
        DB_.kv_set(FREQ_KEY, {"periods": saved[-20:]})
    dates = ", ".join(d.strftime("%d/%m") for d in next_due_days(tomorrow))
    return reply(clear_buttons(mid), msg(
        f"✅ Đã đặt tần suất: <b>{freq_label(n)}</b>, áp dụng từ ngày mai ({tomorrow.strftime('%d/%m')}). "
        f"Hôm nay giữ như cũ.\n📅 Các ngày bot gửi kịch bản (07:00): {dates}\n\n"
        "Kế hoạch 30 ý tưởng vẫn dùng lần lượt, chỉ giãn ra theo tần suất mới. Cần video gấp: gõ /kichban bất kỳ lúc nào."))


def frequency_cmd(text: str) -> dict:
    arg = text.partition(" ")[2].strip()
    if arg:
        m = re.search(r"\d+", arg)
        return set_frequency(int(m.group())) if m else reply(msg("Gõ số ngày, ví dụ <code>/tansuat 2</code>."))
    today = dt.datetime.now(TZ).date()
    cur = freq_on(today)["days"]
    tomorrow = today + dt.timedelta(days=1)
    nxt = freq_on(tomorrow)["days"]
    dates = ", ".join(d.strftime("%d/%m") for d in next_due_days(today))
    lines = [f"🗓 <b>Tần suất ra video:</b> {freq_label(cur)}"
             + (f" (từ ngày mai: {freq_label(nxt)})" if nxt != cur else ""),
             f"📅 Các ngày gửi kịch bản sắp tới (07:00): {dates}", "",
             "Đổi tần suất: gõ <code>/tansuat N</code> (N = số ngày ra 1 video, 1–30) hoặc bấm nút. "
             "Áp dụng từ ngày mai."]
    return reply(msg("\n".join(lines), kb([("Mỗi ngày", "tf:1"), ("2 ngày/lần", "tf:2"), ("3 ngày/lần", "tf:3")],
                                          [("4 ngày/lần", "tf:4"), ("Mỗi tuần", "tf:7")])))


def next_script(scheduled: bool = False, topic: str | None = None, sec: int | None = None,
                scenes: int | None = None) -> dict:
    topic = topic if topic in TOPIC_LABEL else None
    ask = ask_topic()
    with LOCK:
        plan = active_plan()
        if scheduled:
            if not plan and not ask:
                lp = latest_plan()
                if lp and lp["status"] == "review":
                    return reply(msg(f"⏳ Kế hoạch #KH{lp['id']} đang chờ bạn duyệt, chưa viết kịch bản."))
                return reply()  # the plan job will create one
            today = dt.datetime.now(TZ).date().isoformat()
            if (DB_.kv_get("last_daily") or {}).get("date") == today:
                return reply()
            if not is_due(dt.datetime.now(TZ).date()):
                return reply()  # not a video day under the current frequency (/tansuat)
            DB_.kv_set("last_daily", {"date": today})
            if ask and topic is None:
                return reply(topic_choice_msg(daily=True))
    if topic == "giadinh":
        return family_script(scenes)
    if topic == "loiday":
        return wisdom_script(sec)
    with LOCK:
        if not plan:
            lp = latest_plan()
            if lp and lp["status"] == "review":
                return reply(msg(f"⏳ Kế hoạch #KH{lp['id']} đang chờ bạn duyệt, chưa viết kịch bản."))
            return reply(msg("Chưa có kế hoạch ký ức 30 ngày. Gõ /kehoach để lập kế hoạch"
                             + (", hoặc /kichban 2 để viết chủ đề Gia đình." if ask else ".")))
        row = DB_.conn.execute("SELECT * FROM plan_days WHERE plan_id=? AND status='planned' ORDER BY day_no LIMIT 1",
                               (plan["id"],)).fetchone()
        if not row:
            return reply(msg("🎉 Đã dùng hết kế hoạch. Gõ /kehoach để lập kế hoạch mới."))
        svc = (S.raw.get("budget") or {}).get("services", {})
        BUDGET.ensure("claude", float(svc.get("claude", {}).get("est_script_usd", 0.15)),
                      "Viết kịch bản hằng ngày.", resume={"action": "script", "topic": "kyuc"})
        key = f"day{row['id']}"
        if key in BUSY:
            return reply(msg("⏳ Đang viết kịch bản…"))
        BUSY.add(key)
    try:
        idea = {**json.loads(row["idea"]), "plan_id": plan["id"], "plan_day_id": row["id"],
                **({"scenes": int(scenes)} if scenes else {})}
        script, caption = _write(idea, fix_bible(plan["data"]["bible"]), plan["data"]["patterns"])
        with LOCK:
            cid = DB_.create_content(idea)
            DB_.update_content(cid, script=script, caption=caption, status="script_review")
            DB_.conn.execute("UPDATE plan_days SET status='scripted', content_id=? WHERE id=?", (cid, row["id"]))
            DB_.conn.commit()
        _try_prepare_audio(cid)
        return reply(script_messages(cid))
    finally:
        BUSY.discard(key)


def family_script(scenes: int | None = None) -> dict:
    """Topic 2: no monthly plan — each time the next pillar, a situation the writer picks, never a repeat."""
    t = topics_cfg().get("giadinh") or {}
    pillars = t.get("pillars") or ["Gia đình"]
    with LOCK:
        svc = (S.raw.get("budget") or {}).get("services", {})
        BUDGET.ensure("claude", float(svc.get("claude", {}).get("est_script_usd", 0.15)),
                      "Viết kịch bản chủ đề Gia đình.", resume={"action": "script", "topic": "giadinh", "scenes": scenes})
        if "family" in BUSY:
            return reply(msg("⏳ Đang viết kịch bản…"))
        BUSY.add("family")
        k = int((DB_.kv_get("giadinh_pillar") or {}).get("i") or 0)
        DB_.kv_set("giadinh_pillar", {"i": k + 1})
        avoid = topic_titles("giadinh")
        plan = active_plan()
    try:
        idea = {"topic": "giadinh", "open": True, "theme": pillars[k % len(pillars)], "avoid": avoid,
                **({"scenes": int(scenes)} if scenes else {})}
        script, caption = _write(idea, family_bible(), (plan or {}).get("data", {}).get("patterns") or [])
        idea["title"] = script["title"]
        with LOCK:
            cid = DB_.create_content(idea)
            DB_.update_content(cid, script=script, caption=caption, status="script_review")
        _try_prepare_audio(cid)
        return reply(script_messages(cid))
    finally:
        BUSY.discard("family")


# ---------------------------------------------------------------- topic 3: Những lời răn dạy (image + reading voice)

WSTYLE_KEY, WVOICE_KEY = "style_loiday", "voice_loiday"
WISDOM_FONTS = {"cover": "prata", "subtitle": "bvp", "ending": "prata"}


def wcfg() -> dict:
    return topics_cfg().get("loiday") or {}


KHUON_KEY = "khuon_doc"   # the owner's quick tweaks of the reading template (/giongdoc)


def wstyle() -> dict:
    """The reading template (config loiday.style); {} = the built-in defaults. The default voice's own rate
    (loiday.voice.rate) is the reference: that voice reads at exactly the template's rates."""
    st = dict(wcfg().get("style") or {})
    ref = (wcfg().get("voice") or {}).get("rate")
    if ref is not None and (st.get("edge") or {}).get("voice_rate_ref_pct") is None:
        st["edge"] = {**(st.get("edge") or {}), "voice_rate_ref_pct": khuondoc._int(ref, -15)}
    return st


def wtweaks() -> dict:
    with LOCK:
        return DB_.kv_get(KHUON_KEY) or {}


def khuon_on() -> bool:
    return bool(khuondoc.settings(wstyle()).get("enabled", True))


def reading_estimate(sc: dict) -> tuple[int, float]:
    """(syllables, seconds of reading) of a topic-3 script with the current template (pauses included)."""
    lines = khuondoc.reading_lines(sc)
    syl = sum(khuondoc.syllables(khuondoc.clean(x)) for x in lines)
    if not khuon_on():
        return syl, syl / 2.3
    v = (sc.get("wisdom") or {}).get("voice") or wisdom_voice_default()
    st = khuondoc.for_voice(khuondoc.settings(wstyle(), wtweaks(), v.get("tone")), v)
    return syl, khuondoc.expected_duration(khuondoc.plan(lines, st, v if not v.get("engine") else None), st)


def _write_wisdom(idea: dict, feedback=None, previous=None) -> tuple[dict, str]:
    w = series.write_wisdom(topic_niche("loiday"), idea, int(idea.get("target_sec") or wcfg().get("target_sec", 60)),
                            owner_notes(),
                            feedback=feedback, previous=previous, style=wstyle(),
                            tone=wisdom_voice_default().get("tone")).model_dump()
    raw = [ln.strip() for ln in w.pop("lines")]
    marks = w.pop("doc_phrases", None) or []
    marks = marks if len(marks) == len(raw) else []
    scenes = []
    for k, ln in enumerate(raw):
        if not ln:
            continue
        ln = khuondoc.clean(ln)
        doc = khuondoc.doc_line(ln, marks[k] if marks else None)
        scenes.append({"narration": ln, **({"doc": doc} if doc else {})})
    script = {"kind": "wisdom", **w, "scenes": scenes}
    if previous and previous.get("wisdom"):  # keep the owner's picks (style/voice) across rewrites
        script["wisdom"] = {k: v for k, v in previous["wisdom"].items() if k in ("style", "voice")}
    caption = script["caption"] + "\n\n" + " ".join(f"#{h.lstrip('#')}" for h in script["hashtags"])
    return script, caption


def wisdom_script(sec: int | None = None) -> dict:
    pillars = wcfg().get("pillars") or ["Gia đình"]
    sec = int(sec or wcfg().get("target_sec", 60))
    with LOCK:
        svc = (S.raw.get("budget") or {}).get("services", {})
        BUDGET.ensure("claude", float(svc.get("claude", {}).get("est_script_usd", 0.15)),
                      "Viết lời răn dạy.", resume={"action": "script", "topic": "loiday", "sec": sec})
        if "wisdom" in BUSY:
            return reply(msg("⏳ Đang viết kịch bản…"))
        BUSY.add("wisdom")
        k = int((DB_.kv_get("loiday_pillar") or {}).get("i") or 0)
        DB_.kv_set("loiday_pillar", {"i": k + 1})
        avoid = topic_titles("loiday")
    try:
        idea = {"topic": "loiday", "theme": pillars[k % len(pillars)], "avoid": avoid, "target_sec": sec}
        script, caption = _write_wisdom(idea)
        idea["title"] = script["title"]
        with LOCK:
            cid = DB_.create_content(idea)
            DB_.update_content(cid, script=script, caption=caption, status="script_review")
        return reply(script_messages(cid))
    finally:
        BUSY.discard("wisdom")


def _wdir(cid: int) -> Path:
    d = DATA / "wisdom" / str(cid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _wsave(cid: int, **fields) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        sc = item["script"]
        sc.setdefault("wisdom", {}).update(fields)
        DB_.update_content(cid, script=sc)
    return sc


def wisdom_image(cid: int, extra: str = "", source: str = "auto") -> dict:
    """Make (another) background image. source "auto": Gemini if there is a key, else a Pixabay photo; "pixabay":
    a Pixabay photo. If the AI image fails, the owner gets the prompt to make it by hand (reply with the photo).
    `extra` = the owner's description of the image they want."""
    with LOCK:
        item = DB_.get_content(cid)
    if not item or not is_wisdom(item["script"]) or item["status"] != "image_review":
        return reply(msg(f"#{cid} không ở bước duyệt ảnh nền."))
    sc = item["script"]
    ws = sc.get("wisdom") or {}
    tries = int(ws.get("image_tries", 0)) + 1
    style = " ".join(str(wcfg().get("visual_style_en") or niche().get("visual_style_en") or "").split())
    prompt = wisdom.image_prompt(sc, style, extra) if extra or source != "pixabay" or not ws.get("image_prompt") \
        else ws["image_prompt"]
    d = _wdir(cid)
    raw, src = d / f"raw_{now_ts()}_{secrets.token_hex(2)}.img", ""
    icfg = wcfg().get("image") or {}
    if source == "auto" and os.getenv("GEMINI_API_KEY"):
        usd = float(icfg.get("usd_per_image", 0.04))
        with LOCK:
            BUDGET.ensure("gemini_image", usd, f"Tạo ảnh nền cho lời răn dạy #{cid} (≈ ${usd:.2f}/ảnh).",
                          resume={"action": "wimage", "id": cid, "extra": extra})
        try:
            wisdom.gemini_image(prompt, raw, icfg.get("model") or "gemini-2.5-flash-image")
            with LOCK:
                BUDGET.record("gemini_image", usd, f"#{cid} ảnh nền")
            src = "Gemini (AI)"
        except Exception as e:
            log.warning("Gemini ảnh #%s lỗi: %s", cid, e)
            _wsave(cid, image_prompt=prompt, image_tries=tries)
            return reply(manual_image_msg(cid, f"⚠️ Tạo ảnh tự động bị lỗi: <i>{esc(str(e)[:200])}</i>"))
    if not src:
        if not S.pixabay_api_key:
            _wsave(cid, image_prompt=prompt, image_tries=tries)
            return reply(manual_image_msg(cid, "ℹ️ Chưa có GEMINI_API_KEY hay PIXABAY_API_KEY để tạo ảnh tự động."))
        try:
            q = extra[:80] if extra and re.fullmatch(r"[A-Za-z0-9 ,'-]+", extra) else sc.get("image_query_en") or "family"
            wisdom.pixabay_image(S.pixabay_api_key, q, raw, skip=tries - 1)
            src = "Pixabay (ảnh chụp miễn phí)"
        except Exception as e:
            log.warning("Pixabay ảnh #%s lỗi: %s", cid, e)
            _wsave(cid, image_prompt=prompt, image_tries=tries)
            return reply(manual_image_msg(cid, f"⚠️ Không lấy được ảnh Pixabay: <i>{esc(str(e)[:200])}</i>"))
    img = wisdom.normalize_image(raw, d / f"bg_{now_ts()}_{secrets.token_hex(2)}.jpg")
    raw.unlink(missing_ok=True)
    _wsave(cid, image=rel(img), image_source=src, image_prompt=prompt, image_tries=tries)
    return auto_chain(cid, reply(image_review_msg(cid)), _auto_image_fonts)


def manual_image_msg(cid: int, note: str = "") -> dict:
    """The image prompt to make the background by hand; the owner replies to THIS message with the photo."""
    item = DB_.get_content(cid)
    ws = item["script"].get("wisdom") or {}
    p = ws.get("image_prompt") or wisdom.image_prompt(
        item["script"], " ".join(str(wcfg().get("visual_style_en") or "").split()))
    rows = [[("🔄 Thử tạo tự động lại", f"ir:{cid}")]]
    if S.pixabay_api_key:
        rows[0].append(("🖼 Lấy ảnh Pixabay", f"ip:{cid}"))
    if ws.get("image"):
        rows.append([("↩️ Dùng lại ảnh trước", f"ix:{cid}")])
    return msg((f"{note}\n\n" if note else "")
               + f"✋ <b>#{cid} · Tạo ảnh nền bằng tay</b> [ANH:{cid}]\n"
                 "1) Chạm vào prompt dưới để sao chép.\n"
                 "2) Dán vào <b>Google Flow</b> (chế độ <i>ảnh</i>, khung <b>dọc 9:16</b>) hoặc Gemini / ChatGPT → tạo → lưu "
                 "ảnh đẹp nhất.\n"
                 "3) <b>Trả lời (Reply) đúng tin này</b> bằng ảnh đó. Hoặc trả lời bằng chữ mô tả ảnh khác bạn muốn.\n\n"
                 f"<code>{code_esc(p)}</code>", kb(*rows))


def image_review_msg(cid: int, note: str = "") -> dict:
    item = DB_.get_content(cid)
    ws = item["script"].get("wisdom") or {}
    img = DATA / ws["image"] if ws.get("image") else None
    if not (img and img.is_file()):
        return manual_image_msg(cid, note)
    cap = (f"🖼 <b>#{cid} · Bước 2/7 – duyệt ảnh nền</b> [ANH:{cid}]\nNguồn: {esc(ws.get('image_source', ''))}"
           + (f"\n{note}" if note else "")
           + "\n\nKhông ưng thì:\n• <b>🔄 Ảnh khác</b>;\n• <b>✍️ Tự tạo</b>: lấy prompt để tạo trên Flow/Gemini;\n"
             "• <b>Trả lời</b> tin này bằng <b>ảnh của bạn</b>;\n• hoặc <b>Trả lời</b> bằng chữ <b>mô tả ảnh</b> muốn có, vd "
             "<i>bàn tay mẹ già nắm tay con bên hiên nhà lúc hoàng hôn</i>.")
    return media("photo", img, cap[:1000], kb([("✅ Duyệt ảnh nền", f"ia:{cid}"), ("🔄 Ảnh khác", f"ir:{cid}")],
                                             [("✍️ Tự nhập mô tả ảnh", f"id:{cid}"), ("✋ Tự tạo (lấy prompt)", f"ig:{cid}")]))


def describe_image_prompt(cid: int) -> dict:
    return msg(f"✍️ <b>#{cid} · Tự nhập mô tả ảnh nền</b> [ANH:{cid}]\n<b>Trả lời (Reply) tin này</b> bằng mô tả ảnh bạn muốn "
               "(ai/vật gì, ở đâu, ánh sáng, cảm xúc), vd <i>đôi dép cũ của mẹ trước hiên nhà lúc chiều mưa, ánh đèn vàng "
               "hắt ra từ cửa sổ</i> — hoặc trả lời bằng <b>một ảnh</b> của bạn. Bot tạo ảnh và gửi duyệt lại.")


def is_auto(cid: int) -> bool:
    """The owner entered the script themself: the following steps approve themselves with the current choices."""
    with LOCK:
        it = DB_.get_content(cid)
    return bool(it and (it["script"] or {}).get("auto"))


def set_auto(cid: int, on: bool) -> None:
    with LOCK:
        sc = DB_.get_content(cid)["script"]
        sc["auto"] = on
        DB_.update_content(cid, script=sc)


def auto_chain(cid: int, first: dict, approve) -> dict:
    """Show the preview; when the video runs by itself, approve it right away and go on."""
    if not is_auto(cid):
        return first
    nxt = approve(cid, None)
    return reply(first["messages"], msg("⏩ Tự duyệt (chạy tự động sau khi bạn nhập kịch bản)."), nxt["messages"],
                 next_step=nxt.get("next"))


def _auto_image_fonts(cid: int, mid: int | None) -> dict:
    r1 = approve_wisdom_image(cid, mid)
    with LOCK:
        st = DB_.get_content(cid)["status"]
    if st != "font_review":
        return r1
    r2 = approve_fonts(cid, None)
    return reply(r1["messages"], r2["messages"], next_step=r2.get("next"))


def toggle_auto(cid: int, mid: int | None) -> dict:
    with LOCK:
        it = DB_.get_content(cid)
        if not it:
            return reply()
        sc = it["script"]
        sc["auto_off"] = not sc.get("auto_off")
        sc["auto"] = False if sc["auto_off"] else sc.get("auto", False)
        DB_.update_content(cid, script=sc)
    off = sc["auto_off"]
    return reply(clear_buttons(mid), msg(
        f"🖐 #{cid}: sau khi bạn nhập kịch bản, bot dừng ở <b>từng bước</b> để bạn duyệt." if off else
        f"⏩ #{cid}: sau khi bạn nhập kịch bản, bot <b>tự duyệt các bước sau</b> (vẫn gửi bản xem/nghe thử).",
        kb([("⏩ Tự chạy tiếp" if off else "🖐 Duyệt từng bước", f"ab:{cid}")])))


def wisdom_owner_image(cid: int, src: Path) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
    if not item or not is_wisdom(item["script"]) or item["status"] != "image_review":
        return reply(msg(f"#{cid} không còn ở bước duyệt ảnh nền."))
    img = wisdom.normalize_image(src, _wdir(cid) / f"bg_{now_ts()}_{secrets.token_hex(2)}.jpg")
    _wsave(cid, image=rel(img), image_source="ảnh của bạn")
    return auto_chain(cid, reply(msg("📥 Đã nhận ảnh của bạn (cắt khung dọc 9:16 như video)."), image_review_msg(cid)),
                      _auto_image_fonts)


def approve_wisdom_image(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "image_review":
            return reply(clear_buttons(mid), msg(f"#{cid} không ở bước duyệt ảnh nền."))
        if not (item["script"].get("wisdom") or {}).get("image"):
            return reply(msg("Chưa có ảnh nền. Trả lời tin ảnh nền bằng một ảnh, hoặc bấm 🔄."))
        DB_.update_content(cid, status="font_review")
    return reply(clear_buttons(mid), msg(f"✅ Đã duyệt ảnh nền #{cid}.\n\n{progress_text(cid, 'font_review')}"),
                 wisdom_font_msg(cid))


def wisdom_style() -> dict:
    """Fonts + subtitle look for topic 3 (remembered for the next topic-3 videos)."""
    with LOCK:
        kv = DB_.kv_get(WSTYLE_KEY) or {}
    f = {**WISDOM_FONTS, **(wcfg().get("fonts") or {}), **(kv.get("fonts") or {})}
    f = {r: (k if k in fonts.available() else fonts.DEFAULTS[r]) for r, k in f.items() if r in fonts.ROLES}
    sub = {**fonts.SUB_PRESETS[1], **(wcfg().get("sub") or {}), **(kv.get("sub") or {})}
    sub.pop("label", None)
    return {"fonts": f, "sub": sub}


def set_wisdom_style(fonts_: dict | None = None, sub: dict | None = None) -> None:
    with LOCK:
        kv = DB_.kv_get(WSTYLE_KEY) or {}
        if fonts_:
            kv["fonts"] = {**(kv.get("fonts") or {}), **fonts_}
        if sub:
            kv["sub"] = {k: v for k, v in sub.items() if k != "label"}
        DB_.kv_set(WSTYLE_KEY, kv)


def wisdom_font_msg(cid: int, note: str = "") -> dict:
    item = DB_.get_content(cid)
    sc = item["script"]
    st = wisdom_style()
    ws = sc.get("wisdom") or {}
    bg = DATA / ws["image"] if ws.get("image") else None
    first = sc["scenes"][0]["narration"] if sc.get("scenes") else fonts.SAMPLE["subtitle"]
    words = first.split()
    texts = {"cover": thumb_text(sc), "subtitle": " ".join(words[:7]), "ending": closing_line(sc)}
    cap = (f"🔤 <b>#{cid} · Bước 3/7 – duyệt chữ & phụ đề</b> [CHU:{cid}]\n"
           + "\n".join(f"• {fonts.ROLE_LABEL[r]}: <b>{esc(fonts.CATALOG[st['fonts'][r]]['label'])}</b>" for r in fonts.ROLES)
           + f"\n• Kiểu phụ đề: <b>{esc(fonts.sub_label(st['sub']))}</b>"
           + (f"\n{note}" if note else "")
           + "\n\nBấm 🔤 / 🎨 để thử kiểu khác, hoặc <b>Trả lời</b> tin này bằng chữ mô tả, vd <i>phụ đề vàng, chữ to, "
             "có nền mờ, font viết tay cho câu kết</i>.")
    rows = [[("✅ Duyệt chữ & phụ đề", f"fa:{cid}")],
            [("🔤 Font đầu", f"wf:{cid * 10}"), ("🔤 Font phụ đề", f"wf:{cid * 10 + 1}"), ("🔤 Font kết", f"wf:{cid * 10 + 2}")],
            [("🎨 Kiểu phụ đề khác", f"sb:{cid}")],
            [("✍️ Nhập font đầu", f"fd:{cid * 10}"), ("✍️ Nhập phụ đề", f"fd:{cid * 10 + 1}"),
             ("✍️ Nhập font kết", f"fd:{cid * 10 + 2}")]]
    try:
        d = DATA / "fonts_preview"
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob(f"w{cid}_*.jpg"):
            old.unlink(missing_ok=True)
        f = fonts.preview({"fonts": st["fonts"], "sub_style": st["sub"]}, texts, bg if bg and bg.is_file() else None,
                          d / "work", d / f"w{cid}_{now_ts()}.jpg")
        return media("photo", f, cap[:1000], kb(*rows))
    except Exception as e:
        log.warning("wisdom font preview #%s: %s", cid, e)
        return msg(cap + f"\n⚠️ Chưa tạo được ảnh minh hoạ ({esc(str(e)[:150])}).", kb(*rows))


def _in_font_review(cid: int) -> bool:
    with LOCK:
        item = DB_.get_content(cid)
    return bool(item) and is_wisdom(item["script"]) and item["status"] == "font_review"


def cycle_wisdom_font(n: int, mid: int | None) -> dict:
    cid, r = divmod(n, 10)
    if r >= len(fonts.ROLES) or not _in_font_review(cid):
        return reply(clear_buttons(mid))
    role = fonts.ROLES[r]
    set_wisdom_style(fonts_={role: fonts.next_key({"fonts": wisdom_style()["fonts"]}, role)})
    return reply(clear_buttons(mid), wisdom_font_msg(cid))


def cycle_wisdom_sub(cid: int, mid: int | None) -> dict:
    if not _in_font_review(cid):
        return reply(clear_buttons(mid))
    cur = wisdom_style()["sub"]
    keys = ("color", "size", "box", "position")
    idx = next((i for i, p in enumerate(fonts.SUB_PRESETS) if all(cur.get(k) == p[k] for k in keys)), -1)
    set_wisdom_style(sub=fonts.SUB_PRESETS[(idx + 1) % len(fonts.SUB_PRESETS)])
    return reply(clear_buttons(mid), wisdom_font_msg(cid))


def wisdom_style_text(cid: int, text: str, role: str | None = None) -> dict:
    """The owner's words → fonts + subtitle look (Claude picks from the font catalog). `role` = only the cover text,
    the subtitles or the closing line. Topic 3 keeps its own style; topics 1–2 share the channel's style."""
    with LOCK:
        item = DB_.get_content(cid)
    if not item or item["status"] != "font_review":
        return reply(msg(f"#{cid} không còn ở bước duyệt chữ."))
    wis = is_wisdom(item["script"])
    est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_fix_usd", 0.03))
    with LOCK:
        BUDGET.ensure("claude", est, "Chọn font & kiểu phụ đề theo mô tả.",
                      resume={"action": "wstyle", "id": cid, "text": text, "role": role})
    cur = wisdom_style() if wis else {"fonts": current_fonts(), "sub": {**fonts.SUB_PRESETS[0], **current_sub()}}
    desc = text if role not in fonts.ROLES else (f"CHỈ đổi phần {fonts.ROLE_LABEL[role]} (trường '{role}'"
                                                  + (" và kiểu phụ đề" if role == "subtitle" else "")
                                                  + "); các phần khác giữ nguyên như hiện tại. Mô tả: " + text)
    pick = wisdom.style_from_text(desc, cur)
    roles = fonts.ROLES if role not in fonts.ROLES else (role,)
    new_fonts = {r: getattr(pick, r) for r in roles}
    sub = ({"color": pick.color, "size": round(pick.size, 2), "box": pick.box, "position": pick.position}
           if role in (None, "subtitle") else None)
    if wis:
        set_wisdom_style(fonts_=new_fonts, sub=sub)
    else:
        for r, k in new_fonts.items():
            set_font(r, k)
        if sub:
            set_sub(sub)
    note = f"✍️ <i>{esc(pick.note_vi)}</i>"
    return reply(wisdom_font_msg(cid, note=note) if wis else font_review_msg(cid, note=note))


DESCRIBE_FONT_HINT = {
    "cover": "chữ to ở giây đầu (ảnh bìa), vd <i>chữ viết tay mềm mại, màu trắng, cảm giác hoài niệm</i>",
    "subtitle": "phụ đề chạy theo lời, vd <i>chữ tròn dễ đọc, màu vàng nhạt, to hơn, có nền mờ, đặt cao hơn</i>",
    "ending": "câu kết ở cuối video, vd <i>font có chân thanh lịch, trang trọng, như lời đề tặng</i>"}


def describe_font_prompt(n: int) -> dict:
    cid, r = divmod(n, 10)
    if r >= len(fonts.ROLES):
        return reply()
    role = fonts.ROLES[r]
    return reply(msg(f"✍️ <b>#{cid} · Mô tả {esc(fonts.ROLE_LABEL[role])}</b> [CHU:{cid}:{r}]\n<b>Trả lời (Reply) tin "
                     f"này</b> bằng mô tả kiểu chữ bạn muốn cho {DESCRIBE_FONT_HINT[role]}.\nBot chọn font hợp nhất "
                     "(9 font đủ dấu tiếng Việt) và gửi lại ảnh minh hoạ; các phần khác giữ nguyên."))


def cycle_sub(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
    if item and is_wisdom(item["script"]):
        return cycle_wisdom_sub(cid, mid)
    if not item or item["status"] != "font_review":
        return reply(clear_buttons(mid))
    cur = {**fonts.SUB_PRESETS[0], **current_sub()}
    keys = ("color", "size", "box", "position")
    idx = next((i for i, p in enumerate(fonts.SUB_PRESETS) if all(cur.get(k) == p[k] for k in keys)), -1)
    set_sub(fonts.SUB_PRESETS[(idx + 1) % len(fonts.SUB_PRESETS)])
    return reply(clear_buttons(mid), font_review_msg(cid))


def _wvoice(p: dict) -> dict:
    """_wvoice_base + the tone layers ("tone", see khuondoc.LAYERS) and the voice option it came from ("option")."""
    out = _wvoice_base(p)
    if (p or {}).get("tone"):
        out["tone"] = khuondoc.tone(p["tone"])
    if (p or {}).get("option"):
        out["option"] = str(p["option"])
        if not (p or {}).get("engine"):  # a Microsoft voice from an option: that option's Google voice now
            opt = next((o for o in (wcfg().get("voice_options") or VOICE_OPTIONS)
                        if (o.get("key") or o.get("label")) == out["option"] and o.get("engine") == "google"), None)
            if opt:
                out["name"] = _wvoice_base(opt)["name"]
    return out


def _wvoice_base(p: dict) -> dict:
    """A voice spec in canonical form: Google Chirp 3 HD {engine: google, name}, Gemini {engine, name, style} or
    ElevenLabs {engine, voice_id, style} (style = the voice description; empty = the template's voice_en) or
    a sample voice {engine: clone, id} (giọng mẫu, see /giongmau). Topic 3 no longer reads with Microsoft (edge-tts):
    an old edge-tts spec {voice, pitch, rate} becomes the Google voice of the same gender."""
    if (p or {}).get("engine") == "google" or not (p or {}).get("engine"):
        name = (p or {}).get("name")
        if not (p or {}).get("engine"):
            name = "Vindemiatrix" if "HoaiMy" in str((p or {}).get("voice") or "") else googletts.DEFAULT
        return {"engine": "google", "name": name if name in wisdom.GEMINI_VOICES else googletts.DEFAULT}
    if (p or {}).get("engine") == "clone":
        return {"engine": "clone", "id": str(p.get("id") or "")}
    if (p or {}).get("engine") == "elevenlabs":
        out = {"engine": "elevenlabs", "style": " ".join(str(p.get("style") or "").split())}
        vid = str(p.get("voice_id") or os.getenv("ELEVENLABS_VOICE_ID") or "").strip()
        return {**out, "voice_id": vid} if vid else out
    if (p or {}).get("engine") == "gemini":
        name = p.get("name") if p.get("name") in wisdom.GEMINI_VOICES else "Charon"
        return {"engine": "gemini", "name": name, "style": " ".join(str(p.get("style") or "").split())}
    return {"engine": "google", "name": googletts.DEFAULT}


def gemini_ok() -> bool:
    return bool(os.getenv("GEMINI_API_KEY"))


def elevenlabs_ok() -> bool:
    return bool(os.getenv("ELEVENLABS_API_KEY"))


def engine_ok(v: dict) -> bool:
    e = (v or {}).get("engine")
    if e == "clone":
        return bool(sample_ready(str(v.get("id") or ""))) and voiceclone.available()
    return e not in ("gemini", "elevenlabs") or (gemini_ok() if e == "gemini" else elevenlabs_ok())


def wisdom_voice_default() -> dict:
    with LOCK:
        kv = DB_.kv_get(WVOICE_KEY) or {}
    base = wcfg().get("voice") or {"engine": "google", "name": googletts.DEFAULT}
    if kv and (not kv.get("engine") or kv.get("engine") == "google" or engine_ok(kv)):
        return _wvoice(kv)  # (a Microsoft voice chosen before the switch → its Google counterpart)
    return _wvoice(base)


def wvoice_presets() -> list[tuple[str, dict]]:
    out = []
    for p in wcfg().get("voices") or []:
        if not engine_ok(p):
            continue
        out.append((p.get("label") or "", _wvoice(p)))
    for vid, it in samples().items():  # giọng mẫu the owner uploaded (consent given, analysed)
        v = {"engine": "clone", "id": vid}
        if it.get("status") == "ready" and engine_ok(v):
            out.append((f"🧬 Giọng mẫu: {it.get('name') or vid}", v))
    return out or [("", wisdom_voice_default())]


def voice_label(v: dict) -> str:
    v = _wvoice(v)
    if v.get("option") or v.get("tone"):
        opt = next((o for o in wvoice_options() if o["voice"].get("option") == v.get("option")), None)
        base = opt["label"] if opt else voice_label({k: x for k, x in v.items() if k not in ("tone", "option")})
        lv = khuondoc.tone_label(v.get("tone"), only_changed=True)
        return base + (f" ({lv})" if lv else "")
    hit = next((lb for lb, pv in wvoice_presets() if pv == v and lb), None)
    if hit:
        return hit
    if v.get("engine") == "google":
        return f"Google – giọng {v['name']} ({wisdom.GEMINI_VOICES.get(v['name'], '')})"
    if v.get("engine") == "gemini":
        return f"AI Gemini – giọng {v['name']} ({wisdom.GEMINI_VOICES.get(v['name'], '')})"
    if v.get("engine") == "clone":
        return f"🧬 Giọng mẫu: {(samples().get(v['id']) or {}).get('name') or v['id']}"
    if v.get("engine") == "elevenlabs":
        return "AI ElevenLabs – " + (v.get("style")[:80] if v.get("style") else "giọng theo mô tả của khuôn đọc")
    return f"{VOICE_LABELS.get(v['voice'], v['voice'])}, cao độ {v['pitch']}, tốc độ {v['rate']}"


def _wisdom_meta(cid: int, sc: dict, voice: dict) -> tuple[dict, str]:
    """The reading voice of a topic-3 video (cached by text + voice). Gemini voices are budget-gated."""
    if voice.get("engine") == "clone" and not engine_ok(voice):  # sample deleted / model missing: default voice
        log.warning("Giọng mẫu %s không dùng được — đọc bằng giọng mặc định", voice.get("id"))
        voice = _wvoice(wcfg().get("voice") or {})
    d = DATA / "audio" / str(cid) / "wisdom"
    d.mkdir(parents=True, exist_ok=True)
    a = sc.get("audio") or {}
    style, tweaks = (wstyle(), wtweaks()) if khuon_on() else (None, None)
    key = json.dumps({"v": voice, "khuon": [style, tweaks]}, sort_keys=True, ensure_ascii=False) if style is not None \
        else json.dumps(voice, sort_keys=True)
    h = _narr_hash(key, "", khuondoc.reading_lines(sc) if style is not None else wisdom.narrations(sc))
    mf = d / "narration.json"
    if a.get("hash") == h and mf.is_file() and (d / "narration.mp3").is_file():
        return {**json.loads(mf.read_text(encoding="utf-8")), "path": str(d / "narration.mp3")}, h
    model = wcfg().get("tts_model") or "gemini-2.5-flash-preview-tts"
    svc = {"gemini": "gemini_tts", "elevenlabs": "elevenlabs_tts"}.get(voice.get("engine") or "")
    if svc:
        _, secs = reading_estimate(sc)
        per_min = float(wcfg().get("tts_usd_per_min" if svc == "gemini_tts" else "elevenlabs_usd_per_min",
                                   0.02 if svc == "gemini_tts" else 0.15))
        usd = round(per_min * max(0.5, secs / 60), 4)
        with LOCK:
            BUDGET.ensure(svc, usd, f"Giọng đọc AI theo mô tả cho #{cid} (≈ ${usd:.3f}).",
                          resume={"action": "wvoice", "id": cid})
        meta = wisdom.voice_track(sc, voice, d, model, style=style, tweaks=tweaks)
        with LOCK:
            BUDGET.record(svc, usd, f"#{cid} giọng đọc")
        return meta, h
    return wisdom.voice_track(sc, resolve_voice(voice), d, model, style=style, tweaks=tweaks), h


def prepare_wisdom_audio(cid: int, voice: dict | None = None, music: str | None = None, mix: bool = False) -> dict:
    """Voice step: preview = the voice alone. Music step (mix=True): voice + music exactly as in the video."""
    with LOCK:
        item = DB_.get_content(cid)
    sc = item["script"]
    ws = sc.get("wisdom") or {}
    a = sc.get("audio") or {}
    voice = _wvoice(voice or ws.get("voice") or wisdom_voice_default())
    if music is None:
        if "music" in a:
            music = a["music"]
        else:
            m = pick_music(cid)
            music = (rel(Path(m)) if Path(m).resolve().is_relative_to(DATA) else str(Path(m).resolve())) if m else ""
    meta, h = _wisdom_meta(cid, sc, voice)
    d = DATA / "audio" / str(cid) / "wisdom"
    mpath = (str(DATA / music) if music and not Path(music).is_absolute() else music) or None
    prev = wisdom.preview(meta, mpath if mix else None, cfg_for(DB_.get_content(cid)), d / f"preview_{now_ts()}.mp3")
    for old in d.glob("preview_*.mp3"):
        if old != prev:
            old.unlink(missing_ok=True)
    sc["audio"] = {"mode": "wisdom", "music": music, "hash": h, "preview": rel(prev), "mixed": mix,
                   "total": round(wisdom.total_sec(meta), 2), "music_db": a.get("music_db", 0)}
    sc.setdefault("wisdom", {})["voice"] = voice
    with LOCK:
        DB_.update_content(cid, script=sc)
    return sc["audio"]


def voice_review_msg(cid: int, note: str = "") -> dict:
    item = DB_.get_content(cid)
    sc = item["script"]
    a = sc.get("audio") or {}
    v = (sc.get("wisdom") or {}).get("voice") or wisdom_voice_default()
    cap = (f"🎙 <b>#{cid} · Bước 4/7 – duyệt giọng đọc</b> [GIONGDOC:{cid}] ({a.get('total', 0):.0f}s, chỉ giọng – nhạc "
           f"duyệt ở bước sau)\n🗣 Giọng: <b>{esc(voice_label(v))}</b>\n" + (f"{note}\n" if note else "")
           + f"\nKhông ưng: bấm <b>🎛 Phương án giọng</b> → chọn 1 trong {len(wvoice_options())} phương án → chỉnh tốc độ, "
             "độ lớn, độ trầm, độ khàn, nhấn giọng, ngắt nghỉ → 🔊 nghe thử → duyệt. Vẫn chưa ưng mới cần mô tả giọng "
             "bằng lời hoặc gửi file giọng mẫu.")
    rows = [[("✅ Duyệt giọng đọc", f"na:{cid}")],
            [("🎛 Phương án giọng", f"vo:{cid}")],
            [("✍️ Tự nhập lời đọc", f"we:{cid}")]]
    if a.get("preview") and (DATA / a["preview"]).is_file():
        return media("audio", DATA / a["preview"], cap[:1000], kb(*rows))
    return msg(cap + "\n⚠️ Chưa có bản nghe thử.", kb(*rows))


def describe_voice_prompt(cid: int) -> dict:
    return msg(f"✍️ <b>#{cid} · Mô tả giọng đọc</b> [GIONGDOC:{cid}]\n<b>Trả lời (Reply) tin này</b> bằng mô tả giọng bạn "
               "muốn: tuổi, nam/nữ, chất giọng (ấm, trầm, khàn, trong…), cảm xúc, tốc độ, giọng miền. Ví dụ:\n"
               "• <i>giọng ông cụ miền Bắc, trầm khàn, chậm rãi như kể chuyện cho cháu nghe</i>\n"
               "• <i>giọng người mẹ trẻ, dịu dàng, hơi nghẹn ngào</i>\n"
               "• <i>giọng nam trung niên, ấm, rõ, như phát thanh viên đêm khuya</i>\n"
               "Bot tạo giọng theo mô tả và gửi nghe thử.")


TONE_WORDS = (  # (regex on the deaccented text, layer, steps: + = towards the last level of the layer)
    (r"bot\s*khan|het\s*khan|khong\s*khan|trong\s*(?:hon|treo)|\btrong\b", "rasp", -9),
    (r"\bkhan\b|\bduc\b|\bom\b", "rasp", 1),
    (r"tram|sau\s*(?:hon|lang)?\b|thap\s*hon|\bgia\s*hon", "depth", 1),
    (r"cao\s*hon|\bthanh\s*hon|\btre\s*hon", "depth", -1),
    (r"nhanh|le\s*hon", "speed", 1),
    (r"cham|tu\s*ton|thong\s*tha", "speed", -1),
    (r"\bto\s*(?:hon|ro|len)?\b|\blon\s*hon|vang\s*hon|manh\s*me", "loud", 1),
    (r"nho\s*(?:hon|nhe|lai)|thi\s*tham|thu\s*thi|khe\s*hon", "loud", -1),
    (r"nhan\s*(?:manh|giong|nhieu)|\bnhan\s*hon|truyen\s*cam", "stress", 1),
    (r"\bdeu\b|bot\s*nhan|khong\s*nhan", "stress", -1),
    (r"(?:ngat|nghi|dung)\s*(?:lau|dai)|(?:lau|dai)\s*hon", "pause", 1),
    (r"(?:ngat|nghi|dung)\s*(?:ngan|it)|lien\s*mach", "pause", -1),
)


def parse_tone(text: str, cur: dict | None) -> tuple[dict, list[str]] | None:
    """Short requests about the tone layers ('trầm hơn', 'khàn hơn nữa', 'nhỏ nhẹ, chậm') → (tone, what changed)."""
    tone, notes, seen = khuondoc.tone(cur), [], set()
    for rx, layer, step in TONE_WORDS:
        t = next((c for c in re.split(r"[,;.\n]|\bva\b|\bvoi\b", deaccent(str(text).lower())) if re.search(rx, c)), None)
        if layer in seen or t is None:
            continue
        seen.add(layer)
        many = 2 if re.search(r"nua|nhieu|han\s*luon|that\s*(?:nhieu|ro)|\brat\b", t) else 1  # in that clause only
        levels = list(khuondoc.LAYERS[layer]["levels"])
        i = levels.index(tone[layer])
        j = max(0, min(len(levels) - 1, i + (step * many if abs(step) < 9 else step)))
        if layer == "speed" and step < 0 and re.search(r"\bcham\s*rai\b", t) and i == j:
            continue
        tone[layer] = levels[j]
        notes.append(f"{khuondoc.LAYERS[layer]['label'].split(' ', 1)[1].lower()}: "
                     f"{khuondoc.LAYERS[layer]['levels'][levels[j]][0].lower()}")
    return (tone, notes) if notes else None


GENDER_WORDS = ((r"giong\s*nu\b|\bnu\s*gioi\b|giong\s*phu\s*nu", "Vindemiatrix", "giọng nữ"),
                (r"giong\s*nam\b|\bnam\s*gioi\b|giong\s*dan\s*ong", googletts.DEFAULT, "giọng nam"))


def describe_voice(text: str, cur: dict, resume: dict) -> tuple[dict, str]:
    """The owner's words → a voice. Short requests about the layers / male-female are applied directly (free);
    a description goes to Claude, which picks the Google Chirp 3 HD voice AND the level of every layer — the layers
    are always applied, so the change is always heard."""
    quick = parse_tone(text, cur.get("tone"))
    t = deaccent(str(text).lower())
    gender = next(((name, what) for rx, name, what in GENDER_WORDS if re.search(rx, t)), None)
    if (quick or gender) and len(text.split()) <= 6:
        base = {"engine": "google", "name": gender[0]} if gender else _wvoice_base(cur)
        v = {**base, "tone": quick[0] if quick else cur.get("tone")}
        if cur.get("option") and not gender:
            v["option"] = cur["option"]
        notes = ([gender[1]] if gender else []) + (quick[1] if quick else [])
        return _wvoice(v), "✍️ <i>" + esc("; ".join(notes)) + "</i>"
    est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_fix_usd", 0.03))
    with LOCK:
        BUDGET.ensure("claude", est, "Chọn giọng đọc theo mô tả.", resume=resume)
    pick = wisdom.design_google_voice(text, cur)
    voice = _wvoice({"engine": "google", "name": pick.name, "tone": pick.tone.model_dump()})
    lv = khuondoc.tone_label(voice.get("tone"), only_changed=True)
    return voice, (f"✍️ <i>{esc(pick.note_vi)}</i>\n🗣 {esc(voice_label({k: x for k, x in voice.items() if k != 'tone'}))}"
                   + (f"\n🎛 {esc(lv)}" if lv else ""))


def wisdom_voice_step(cid: int, preset=None, music=None, text=None, draft=False) -> dict:
    """Voice step: a preset ("next"), the voice tuned in 🎛 Phương án giọng (draft) or the owner's description.
    cid 0 = no video: a description for the default voice (from /giongdoc)."""
    if cid == 0 and text:
        return describe_default_voice(text)
    with LOCK:
        item = DB_.get_content(cid)
    if not item or not is_wisdom(item["script"]) or item["status"] != "voice_review":
        return reply(msg(f"#{cid} không ở bước duyệt giọng đọc."))
    sc = item["script"]
    cur = _wvoice((sc.get("wisdom") or {}).get("voice") or wisdom_voice_default())
    voice, note = None, ""
    if preset == "next":
        ps = [v for _, v in wvoice_presets()]
        voice = ps[(ps.index(cur) + 1) % len(ps)] if cur in ps else ps[0]
    if draft:
        voice = _draft(cid) or None
        note = "🎛 Giọng theo phương án bạn đã chỉnh và nghe thử." if voice else ""
    if text:
        voice, note = describe_voice(text, cur, {"action": "wvoice", "id": cid, "text": text})
    try:
        prepare_wisdom_audio(cid, voice=voice)
    except (BudgetNeeded, video.TTSUnavailable, googletts.GoogleTTSError):  # TTS down / not set up: the old
        # voice would fail the same way
        raise
    except Exception as e:  # e.g. the Gemini TTS model is unavailable: keep the previous voice, say why
        log.warning("Giọng đọc #%s lỗi: %s", cid, e)
        if not voice:
            raise
        note = f"⚠️ Chưa tạo được giọng mới ({esc(str(e)[:200])}) — giữ giọng cũ."
        voice = None
        prepare_wisdom_audio(cid, voice=cur)
    if voice:
        with LOCK:
            DB_.kv_set(WVOICE_KEY, _wvoice(voice))  # remembered for the next topic-3 videos
    if preset is None and not text and not draft:
        return auto_chain(cid, reply(voice_review_msg(cid, note)), approve_wisdom_voice)
    return reply(voice_review_msg(cid, note))


# ---------------------------------------------------------------- topic 3: where the video stands (✅ / 👉 / ⬜)

WISDOM_STEPS = [  # (statuses while this step is the current one, step, what happens there, who acts)
    (("script_review",), "📝 Kịch bản", "duyệt kịch bản", "owner"),
    (("image_review",), "🖼 Ảnh nền", "duyệt ảnh nền", "owner"),
    (("font_review",), "🔤 Chữ & phụ đề", "duyệt chữ & phụ đề", "owner"),
    (("voice_review",), "🎙 Giọng đọc", "nghe rồi bấm ✅ Duyệt giọng đọc", "owner"),
    (("music_review",), "🎵 Nhạc nền", "nghe giọng + nhạc rồi bấm ✅ Duyệt nhạc nền", "owner"),
    (("rendering", "failed", "video_review"), "🎬 Video", "xem video rồi bấm ✅ Duyệt & đăng TikTok", "owner"),
    (("publishing", "post_failed", "posted"), "📤 Đăng TikTok", "bot đăng video lên TikTok", "bot"),
]


def progress_text(cid: int, status: str | None = None) -> str:
    """The 7 steps of a topic-3 video: ✅ done, 👉 waiting for the owner, ⏳ the bot is working, ⬜ still to do."""
    if status is None:
        with LOCK:
            status = (DB_.get_content(cid) or {}).get("status") or ""
    idx = next((i for i, st in enumerate(WISDOM_STEPS) if status in st[0]), 0)
    if status == "posted":
        idx = len(WISDOM_STEPS)
    out = [f"🧭 <b>Tiến độ video #{cid}</b> · xong {idx}/{len(WISDOM_STEPS)} bước"]
    for i, (_, name, todo, who) in enumerate(WISDOM_STEPS):
        if i < idx:
            out.append(f"✅ {i + 1}. {name}")
            continue
        if i > idx:
            out.append(f"⬜ {i + 1}. {name}")
            continue
        if status == "rendering":
            out.append(f"⏳ {i + 1}. <b>{name}</b> — bot đang dựng video (1–3 phút)")
        elif status in ("failed", "post_failed"):
            out.append(f"⚠️ {i + 1}. <b>{name}</b> — lỗi, xem tin báo lỗi để làm lại")
        elif who == "bot" or status == "publishing":
            out.append(f"⏳ {i + 1}. <b>{name}</b> — {todo}")
        else:
            out.append(f"👉 {i + 1}. <b>{name}</b> — bạn {todo}")
    nxt = [WISDOM_STEPS[i][1] for i in range(idx + 1, len(WISDOM_STEPS))]
    if nxt:
        out.append("Còn lại sau bước này: " + " → ".join(nxt))
    return "\n".join(out)


def approve_wisdom_voice(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "voice_review":
            return reply(clear_buttons(mid), msg(f"#{cid} không ở bước duyệt giọng đọc."))
        DB_.update_content(cid, status="music_review")
    return reply(clear_buttons(mid), msg(f"✅ Đã duyệt giọng đọc #{cid}.\n\n{progress_text(cid, 'music_review')}\n\n"
                                         "🎵 <b>Bước 5/7 – nhạc nền:</b> đang ghép thử giọng + nhạc… (bot gửi bản nghe "
                                         "để bạn duyệt tiếp)"), next_step={"action": "wmusicstep", "id": cid})


# ---------------------------------------------------------------- topic 3: phương án giọng (options + tone layers)
# 🎛 Phương án giọng: 1) pick one of the voice options (+ the giọng mẫu already set up), 2) tune its tone layers
# (khuondoc.LAYERS: speed, loudness, depth, rasp, stress, pauses), 3) 🔊 listen, ✅ use. Still not right → a
# description in words, or a giọng mẫu file. cid 0 = no video (the default voice, from /giongdoc).

VOICE_OPTIONS = [  # Google Chirp 3 HD voices; config topics.loiday.voice_options replaces these
    {"key": "ongcu", "label": "👴 Ông cụ từng trải", "desc": "nam lớn tuổi, trầm khàn, chậm rãi, ngắt dài",
     "engine": "google", "name": "Algenib", "tone": {"speed": "cham", "pause": "dai"}},
    {"key": "cha", "label": "👨 Người cha trầm ấm", "desc": "nam trung niên, trầm, rõ, như người kể chuyện",
     "engine": "google", "name": "Charon", "tone": {}},
    {"key": "demkhuya", "label": "🎙 Phát thanh viên đêm khuya", "desc": "nam, truyền cảm, nhỏ nhẹ, đều, chậm",
     "engine": "google", "name": "Rasalgethi",
     "tone": {"speed": "cham", "loud": "nho", "depth": "tram", "stress": "deu", "pause": "dai"}},
    {"key": "me", "label": "👩 Người mẹ dịu dàng", "desc": "nữ, dịu dàng, thủ thỉ, chậm",
     "engine": "google", "name": "Vindemiatrix", "tone": {"speed": "cham", "loud": "nho"}},
    {"key": "ba", "label": "👵 Bà kể chuyện", "desc": "nữ lớn tuổi, chín chắn, trầm, chậm, ngắt dài",
     "engine": "google", "name": "Gacrux", "tone": {"speed": "cham", "depth": "tram", "pause": "dai"}},
    {"key": "anh", "label": "🧑 Người anh tâm tình", "desc": "nam trẻ, thân thiện, to rõ, nhấn mạnh, ngắt gọn",
     "engine": "google", "name": "Achird", "tone": {"loud": "lon", "stress": "manh", "pause": "ngan"}},
]
VDRAFT_KEY = "voice_draft"   # {str(cid): {"voice": voice being tuned, "changed": [layers changed since listening]}}
LAYER_KEYS = list(khuondoc.LAYERS)


def wvoice_options() -> list[dict]:
    """[{label, desc, voice}] — the configured options (engine available) + every ready giọng mẫu."""
    out = []
    for o in wcfg().get("voice_options") or VOICE_OPTIONS:
        v = _wvoice({**o, "option": o.get("key") or o.get("label"), "tone": o.get("tone") or {}})
        v["tone"] = khuondoc.tone(o.get("tone"))
        if engine_ok(v):
            out.append({"label": str(o.get("label") or o.get("key")), "desc": str(o.get("desc") or ""), "voice": v})
    for vid, it in samples().items():
        v = {"engine": "clone", "id": vid, "option": f"mau{vid}", "tone": khuondoc.tone(None)}
        if it.get("status") == "ready" and engine_ok(v):
            out.append({"label": f"🧬 Giọng mẫu: {it.get('name') or vid}", "desc": "đúng giọng trong file mẫu",
                        "voice": v})
    return out


def _drafts() -> dict:
    with LOCK:
        return DB_.kv_get(VDRAFT_KEY) or {}


def _draft(cid: int) -> dict:
    return dict((_drafts().get(str(cid)) or {}).get("voice") or {})


def _draft_set(cid: int, voice: dict, changed: list[str] | None = None) -> None:
    with LOCK:
        kv = DB_.kv_get(VDRAFT_KEY) or {}
        kv[str(cid)] = {"voice": voice, "changed": changed or []}
        DB_.kv_set(VDRAFT_KEY, kv)


def _current_voice(cid: int) -> dict:
    if cid:
        with LOCK:
            item = DB_.get_content(cid)
        v = ((item or {}).get("script") or {}).get("wisdom", {}).get("voice") if item else None
        if v:
            return _wvoice(v)
    return wisdom_voice_default()


def voice_options_msg(cid: int, note: str = "") -> dict:
    opts = wvoice_options()
    cur = _current_voice(cid)
    lines = ["🎛 <b>Phương án giọng · Lời răn dạy</b>" + (f" · video #{cid}" if cid else "") + f" [GIONGDOC:{cid}]",
             "<b>Bước 1/3:</b> chọn phương án gần ý bạn nhất. <b>Bước 2:</b> chỉnh tốc độ, độ lớn, độ trầm, độ khàn, "
             "nhấn giọng, ngắt nghỉ. <b>Bước 3:</b> 🔊 nghe thử rồi ✅ dùng.", ""]
    for i, o in enumerate(opts, 1):
        on = o["voice"].get("option") == cur.get("option")
        lines.append(f"{'✅' if on else f'{i}.'} <b>{esc(o['label'])}</b> — {esc(o['desc'])}")
    if note:
        lines += ["", note]
    btn = [(o["label"], f"vp:{cid * 100 + i}") for i, o in enumerate(opts[:99])]
    rows = [btn[i:i + 2] for i in range(0, len(btn), 2)]
    rows.append([("😕 Không phương án nào hợp", f"vz:{cid}")])
    return msg("\n".join(lines), kb(*rows))


def layers_kb(cid: int, v: dict, changed: list[str] | None = None) -> dict:
    t = khuondoc.tone(v.get("tone"))
    rows = []
    for li, layer in enumerate(LAYER_KEYS):
        icon = khuondoc.LAYERS[layer]["label"].split(" ", 1)[0]
        rows.append([(f"{icon} {'✅' if t[layer] == key else ''}{name}", f"vl:{cid * 1000 + li * 10 + j}")
                     for j, (key, (name, _)) in enumerate(khuondoc.LAYERS[layer]["levels"].items())])
    n = len(changed or [])
    rows.append([("🔊 Nghe thử ngay" + (f" (đã chỉnh {n} lớp)" if n else ""), f"vt:{cid}"),
                 ("✅ Dùng giọng này", f"vu:{cid}")])
    rows.append([("↩️ Phương án khác", f"vo:{cid}"), ("😕 Vẫn chưa ưng", f"vz:{cid}")])
    return kb(*rows)


def pick_voice_option(n: int, mid: int | None) -> dict:
    cid, i = divmod(n, 100)
    opts = wvoice_options()
    if not 0 <= i < len(opts):
        return reply(msg("Phương án này không còn. Bấm lại 🎛 Phương án giọng."))
    v = dict(opts[i]["voice"])
    _draft_set(cid, v)
    return reply(clear_buttons(mid), msg(f"⏳ Đang đọc thử <b>{esc(opts[i]['label'])}</b>…"),
                 next_step={"action": "vtry", "id": cid})


def set_voice_layer(n: int, mid: int | None) -> dict:
    cid, rest = divmod(n, 1000)
    li, j = divmod(rest, 10)
    if not 0 <= li < len(LAYER_KEYS):
        return reply()
    layer = LAYER_KEYS[li]
    levels = list(khuondoc.LAYERS[layer]["levels"])
    if not 0 <= j < len(levels):
        return reply()
    d = _drafts().get(str(cid)) or {}
    v = dict(d.get("voice") or _current_voice(cid))
    t = khuondoc.tone(v.get("tone"))
    changed = list(d.get("changed") or [])
    if t[layer] != levels[j]:
        t[layer] = levels[j]
        changed = changed + ([layer] if layer not in changed else [])
    v["tone"] = t
    _draft_set(cid, v, changed)
    if not mid:
        return reply(msg("🎛 " + esc(khuondoc.tone_label(t)), layers_kb(cid, v, changed)))
    return reply({"method": "editMessageReplyMarkup",
                  "payload": {"chat_id": CHAT, "message_id": mid, "reply_markup": layers_kb(cid, v, changed)}})


def voice_try(cid: int) -> dict:
    """🔊 The voice being tuned reads two sentences (the video's own first two, else the template's sample) → audio
    with the layer buttons, so the owner can tune and listen again."""
    v = _draft(cid) or _current_voice(cid)
    lines = []
    if cid:
        with LOCK:
            item = DB_.get_content(cid)
        if item and is_wisdom(item["script"]):
            lines = khuondoc.reading_lines(item["script"])[:2]
    lines = lines or list(khuondoc.settings(wstyle()).get("sample_lines") or khuondoc.DEFAULTS["sample_lines"])[:2]
    svc = {"gemini": "gemini_tts", "elevenlabs": "elevenlabs_tts"}.get(v.get("engine") or "")
    if svc:
        with LOCK:
            BUDGET.ensure(svc, 0.01, "Nghe thử phương án giọng (2 câu).", resume={"action": "vtry", "id": cid})
    if v.get("engine") == "clone" and not engine_ok(v):
        return reply(msg("⚠️ Giọng mẫu này chưa dùng được (VPS chưa cài mô hình hoặc giọng đã xoá).",
                         kb([("↩️ Phương án khác", f"vo:{cid}")])))
    root = DATA / "audio" / "phuongan"
    d = root / f"try_{now_ts()}_{secrets.token_hex(2)}"
    meta = khuondoc.read(lines, resolve_voice(v), d, wstyle(), wtweaks(), cache=DATA / "audio" / "tts_cache",
                         model=wcfg().get("tts_model") or "gemini-2.5-flash-preview-tts")
    if svc:
        with LOCK:
            BUDGET.record(svc, 0.01, "nghe thử phương án giọng")
    for old in root.glob("try_*"):
        if old != d and old.is_dir():
            for f in old.iterdir():
                f.unlink(missing_ok=True)
            old.rmdir()
    _draft_set(cid, v)  # listened: the change counter starts again
    cap = (f"🔊 <b>Nghe thử · {esc(voice_label(v))}</b> [GIONGDOC:{cid}] · {meta['duration']:.1f}s\n"
           "<b>Bước 3/3:</b> ưng thì bấm <b>✅ Dùng giọng này</b>" + (f" (đọc lại video #{cid})" if cid else "") + ".\n"
           "Chưa ưng: chỉnh các hàng dưới (✅ = đang chọn) rồi 🔊 nghe lại. Hàng: ⏩ tốc độ · 🔊 độ lớn · 🎚 độ trầm · "
           "🪵 độ khàn · 💥 nhấn giọng · ⏸ ngắt nghỉ.")
    return reply(media("audio", Path(meta["path"]), cap[:1000], layers_kb(cid, v)))


def use_voice_draft(cid: int, mid: int | None) -> dict:
    v = _draft(cid)
    if not v:
        return reply(msg("Chưa có phương án nào đang chỉnh. Bấm 🎛 Phương án giọng để chọn."))
    v = _wvoice(v)
    with LOCK:
        DB_.kv_set(WVOICE_KEY, v)  # the topic-3 voice from now on
        item = DB_.get_content(cid) if cid else None
    head = f"✅ Từ giờ video Lời răn dạy đọc bằng <b>{esc(voice_label(v))}</b>."
    if item and item["status"] == "voice_review":
        return reply(clear_buttons(mid), msg(head + f"\n⏳ Đang đọc lại lời của video #{cid}…"),
                     next_step={"action": "wvoice", "id": cid, "draft": 1})
    return reply(clear_buttons(mid), msg(head + " Chỉnh nhịp / ngắt chung: /giongdoc."))


def voice_fallback_msg(cid: int) -> dict:
    return msg(f"😕 <b>Vẫn chưa ưng giọng?</b> [GIONGDOC:{cid}] Còn 2 cách:\n\n"
               "1) ✍️ <b>Mô tả bằng lời:</b> <b>Trả lời (Reply) tin này</b> bằng mô tả giọng muốn có, vd <i>giọng ông cụ "
               "miền Bắc, khàn, chậm rãi như kể chuyện cho cháu</i>. Hệ thống chọn giọng gốc và mức của từng lớp theo "
               "mô tả rồi gửi nghe thử" + (" (giọng AI Gemini)" if gemini_ok() else "") + ".\n"
               "2) 🧬 <b>Giọng mẫu:</b> <b>Trả lời tin này</b> bằng <b>file ghi âm / tin nhắn thoại</b> 10–60 giây (giọng "
               "của bạn hoặc người <b>đã đồng ý</b>): video đọc bằng đúng giọng đó.",
               kb([("↩️ Quay lại phương án giọng", f"vo:{cid}")], [("🧬 Giọng mẫu đã có", "vs:0")]))


def describe_default_voice(text: str) -> dict:
    """A description sent from the /giongdoc panel (no video): it becomes the voice being tuned → listen."""
    cur = _draft(0) or wisdom_voice_default()
    voice, note = describe_voice(text, cur, {"action": "wvoice", "id": 0, "text": text})
    _draft_set(0, voice)
    r = voice_try(0)
    return {**r, "messages": [msg(note)] + r["messages"]} if note else r


# ---------------------------------------------------------------- topic 3: the reading template (/giongdoc)

KD_BUTTONS = {1: ("pitch_shift_hz", -2), 2: ("pitch_shift_hz", 2), 3: ("rate_shift_pct", -5), 4: ("rate_shift_pct", 5),
              5: ("pause_scale", -0.15), 6: ("pause_scale", 0.15)}


def _kd_set(**changes) -> dict:
    t = {**wtweaks(), **changes}
    t["pitch_shift_hz"] = max(-30, min(30, int(t.get("pitch_shift_hz", 0))))
    t["rate_shift_pct"] = max(-30, min(30, int(t.get("rate_shift_pct", 0))))
    t["pause_scale"] = round(max(0.4, min(2.5, float(t.get("pause_scale", 1.0)))), 2)
    with LOCK:
        DB_.kv_set(KHUON_KEY, t)
    return t


def _kd_buttons() -> dict:
    return kb([("🎛 Phương án giọng (6 giọng + chỉnh lớp)", "vo:0")],
              [("🔊 Nghe thử khuôn đọc", "kd:0")],
              [("🔉 Cao độ −2Hz", "kd:1"), ("🔊 Cao độ +2Hz", "kd:2")],
              [("🐢 Chậm hơn 5%", "kd:3"), ("🐇 Nhanh hơn 5%", "kd:4")],
              [("⏸ Ngắt ngắn hơn", "kd:5"), ("⏸ Ngắt dài hơn", "kd:6")],
              [("♻️ Về mặc định", "kd:7")])


GTTS_KEY = "google_tts_chars"   # {"YYYY-MM": characters sent to Google TTS} (free tier: 1 million / month)


def _count_google_chars(n: int) -> None:
    month = dt.date.today().strftime("%Y-%m")
    with LOCK:
        kv = DB_.kv_get(GTTS_KEY) or {}
        kv[month] = int(kv.get(month, 0)) + int(n)
        DB_.kv_set(GTTS_KEY, {k: v for k, v in kv.items() if k >= (dt.date.today() - dt.timedelta(days=62))
                              .strftime("%Y-%m")})


googletts.USAGE_HOOK = _count_google_chars


def google_usage_line() -> str:
    with LOCK:
        n = int((DB_.kv_get(GTTS_KEY) or {}).get(dt.date.today().strftime("%Y-%m"), 0))
    key = "" if googletts.available() else " ⚠️ chưa có GOOGLE_TTS_API_KEY (xem HUONG_DAN.md → Giọng Google)"
    return f"☁️ Google TTS tháng này: {n:,} / 1,000,000 ký tự miễn phí (Chirp 3 HD){key}".replace(",", ".")


def khuon_text(note: str = "") -> str:
    st = khuondoc.settings(wstyle(), wtweaks())
    v = wisdom_voice_default()
    e, p = st["edge"], khuondoc.pauses(st)
    ph = khuondoc.plan(["a b c d e f g, h i j k l m n.", "a b c d e f g.", "a b c d e f g.", "a b c d e f g."], st,
                       v if not v.get("engine") else None)
    body = next(x for x in ph if not x["intro"])
    edge = not v.get("engine")
    lines = ["🎙 <b>Khuôn đọc · Lời răn dạy</b> [KHUONDOC]" + ("" if st.get("enabled", True) else
                                                                " — <b>đang tắt</b> (config loiday.style.enabled)"),
             "Chỉ áp nhịp, ngắt, ngữ điệu và màu âm cho giọng đọc của kênh (không nhái giọng người khác). "
             "Giọng đọc: Google Cloud Text-to-Speech (Chirp 3 HD).", "",
             f"🗣 Giọng: <b>{esc(voice_label(v))}</b>"]
    if edge:
        lines.append(f"🎚 Cao độ: <b>{ph[0]['pitch'] - int(e['head_pitch_up_hz']):+d}Hz</b>, vế đầu mỗi câu "
                     f"+{int(e['head_pitch_up_hz'])}Hz (mở rồi hạ giọng) · mục tiêu ~{st['pitch_hz_median']} Hz")
        lines.append(f"⏩ Tốc độ: 2 câu đầu <b>{ph[0]['rate']:+d}%</b>, phần sau <b>{body['rate']:+d}%</b> → canh về "
                     f"{st['intro_speed_syl_per_s']} / {st['speed_syl_per_s']} âm tiết/giây")
    else:
        lines.append(f"⏩ Tốc độ canh về {st['intro_speed_syl_per_s']} (2 câu đầu) / {st['speed_syl_per_s']} âm tiết/giây"
                     + (f" · cao độ chỉnh thêm <b>{int(st.get('pitch_shift_hz', 0)):+d}Hz</b>, vế đầu mỗi câu cao "
                        f"hơn {int(e['head_pitch_up_hz'])}Hz — làm sau khi đọc (Google Chirp 3 HD không có nút cao độ)"
                        if v.get("engine") == "google" else " (giọng AI: cao độ theo mô tả giọng)"))
    lines += [google_usage_line()] if v.get("engine") == "google" else []
    lines += [f"⏸ Ngắt: giữa vế <b>{p['phrase']:.2f}s</b> · giữa câu <b>{p['sentence']:.2f}s</b> · trước câu kết "
              f"<b>{p['closing']:.2f}s</b>",
              f"🔈 Màu âm: {esc(str(st.get('timbre', '')))}; {st['loudness_lufs']:g} LUFS (LRA ≤ {st['lra']:g}); nhạc nền "
              f"thấp hơn giọng ~{st['music_below_voice_db']:g} dB", "",
              "Gõ nhanh: <code>/giongdoc pitch -12 rate -18 ngat 1.2</code> (cao độ nền Hz, tốc độ phần sau %, hệ số "
              "độ dài ngắt), <code>/giongdoc macdinh</code> để về mặc định. Áp dụng cho các bài đọc chủ đề 3 từ giờ."]
    if note:
        lines += ["", note]
    return "\n".join(lines)


def khuon_cmd(text: str = "") -> dict:
    """/giongdoc → the template panel; /giongdoc pitch -12 rate -18 ngat 1.2 → set; /giongdoc macdinh → reset."""
    arg = deaccent(text.partition(" ")[2].strip().lower())
    if not arg:
        return reply(msg(khuon_text(), _kd_buttons()))
    if re.search(r"mac ?dinh|reset", arg):
        with LOCK:
            DB_.kv_set(KHUON_KEY, {})
        return reply(msg(khuon_text("♻️ Đã về khuôn mặc định."), _kd_buttons()))
    st = khuondoc.settings(wstyle())
    v = wisdom_voice_default()
    changes, notes = {}, []
    ph = khuondoc.plan(["a b c d e f g, h i j k l m n."] * 3, st, v if not v.get("engine") else None)
    if m := re.search(r"(?:pitch|cao(?: do)?)\s*([+-]?\d+)", arg):
        changes["pitch_shift_hz"] = int(m.group(1)) - (ph[0]["pitch"] - int(st["edge"]["head_pitch_up_hz"]))
        notes.append(f"cao độ nền {int(m.group(1)):+d}Hz")
    if m := re.search(r"(?:rate|toc(?: do)?)\s*([+-]?\d+)", arg):
        changes["rate_shift_pct"] = int(m.group(1)) - ph[-1]["rate"]
        notes.append(f"tốc độ phần sau {int(m.group(1)):+d}%")
    if m := re.search(r"(?:ngat|pause)\s*(\d+(?:[.,]\d+)?)", arg):
        changes["pause_scale"] = float(m.group(1).replace(",", "."))
        notes.append(f"độ dài ngắt ×{changes['pause_scale']:g}")
    if not changes:
        return reply(msg("🤔 Chưa hiểu. Ví dụ: <code>/giongdoc pitch -12 rate -18 ngat 1.2</code> hoặc "
                         "<code>/giongdoc macdinh</code>.", _kd_buttons()))
    _kd_set(**changes)
    return reply(msg(khuon_text("✅ Đã chỉnh: " + esc(", ".join(notes)) + ". Bấm 🔊 để nghe thử."), _kd_buttons()))


def khuon_button(n: int, mid: int | None) -> dict:
    if n == 0:
        return reply(msg("⏳ Đang đọc thử 2 câu mẫu theo khuôn…"), next_step={"action": "kdsample"})
    if n == 7:
        with LOCK:
            DB_.kv_set(KHUON_KEY, {})
        return reply(clear_buttons(mid), msg(khuon_text("♻️ Đã về khuôn mặc định."), _kd_buttons()))
    if n not in KD_BUTTONS:
        return reply()
    key, step = KD_BUTTONS[n]
    t = wtweaks()
    cur = float(t.get(key, 1.0 if key == "pause_scale" else 0))
    _kd_set(**{key: cur + step})
    return reply(clear_buttons(mid), msg(khuon_text("✅ Đã chỉnh. Bấm 🔊 để nghe thử."), _kd_buttons()))


def khuon_sample() -> dict:
    """Two sample sentences read with the current voice + template → an audio message with the same buttons."""
    st = wstyle()
    lines = list(khuondoc.settings(st).get("sample_lines") or khuondoc.DEFAULTS["sample_lines"])[:2]
    voice = wisdom_voice_default()
    svc = {"gemini": "gemini_tts", "elevenlabs": "elevenlabs_tts"}.get(voice.get("engine") or "")
    usd = 0.01
    if svc:
        with LOCK:
            BUDGET.ensure(svc, usd, "Nghe thử khuôn đọc (2 câu mẫu).", resume={"action": "kdsample"})
    root = DATA / "audio" / "khuondoc"
    d = root / f"sample_{now_ts()}_{secrets.token_hex(2)}"
    meta = khuondoc.read(lines, resolve_voice(voice), d, st, wtweaks(), cache=DATA / "audio" / "tts_cache",
                         model=wcfg().get("tts_model") or "gemini-2.5-flash-preview-tts")
    if svc:
        with LOCK:
            BUDGET.record(svc, usd, "nghe thử khuôn đọc")
    for old in root.glob("sample_*"):
        if old != d and old.is_dir():
            for f in old.iterdir():
                f.unlink(missing_ok=True)
            old.rmdir()
    r = meta.get("report") or {}
    fit = r.get("speech_fit") or {}
    cap = (f"🔊 <b>Nghe thử khuôn đọc</b> [KHUONDOC] · {meta['duration']:.1f}s\n🗣 {esc(voice_label(voice))}\n"
           + ("🧬 Giữ nguyên giọng mẫu: nhịp và khoảng ngắt của người nói, không chỉnh EQ.\n"
              if voice.get("engine") == "clone" else "")
           + "".join(f"⏩ {'2 câu đầu' if k == 'intro' else 'phần sau'}: {x['measured']} → {x['target']} âm tiết/giây\n"
                     for k, x in fit.items())
           + (f"🔈 {r['loudness'].get('output_i')} LUFS" if (r.get("loudness") or {}).get("output_i") is not None else ""))
    return reply(media("audio", Path(meta["path"]), cap, _kd_buttons()))


# ---------------------------------------------------------------- topic 3: giọng mẫu (voice copied from a sample)

SAMPLES_KEY = "voice_samples"   # {"next": n, "items": {id: {name, status, file, created, consent, stats, cid}}}
CONSENT_TEXT = ("Người nói trong file mẫu là tôi, hoặc đã đồng ý cho kênh dùng giọng của họ để đọc video; tôi không "
                "dùng giọng này để mạo danh hay lừa dối.")


def samples() -> dict:
    with LOCK:
        return dict((DB_.kv_get(SAMPLES_KEY) or {}).get("items") or {})


def sample_ready(vid: str) -> dict | None:
    it = samples().get(vid)
    return it if it and it.get("status") == "ready" and it.get("consent") else None


def _sample_save(vid: str, item: dict | None) -> None:
    with LOCK:
        kv = DB_.kv_get(SAMPLES_KEY) or {}
        items = kv.setdefault("items", {})
        if item is None:
            items.pop(vid, None)
        else:
            items[vid] = item
        DB_.kv_set(SAMPLES_KEY, kv)


def sample_dir(vid: str) -> Path:
    return DATA / "voices" / vid


def resolve_voice(v: dict) -> dict:
    """What the reader needs for a sample voice: its reference clip and the speaker's own pauses."""
    if (v or {}).get("engine") != "clone":
        return v
    it = sample_ready(str(v.get("id") or "")) or {}
    st = it.get("stats") or {}
    return {**v, "ref": str(sample_dir(v["id"]) / (st.get("ref") or "ref.wav")), "pauses": st.get("pauses") or {}}


def is_voice_sample(body: dict) -> bool:
    """A voice note, a reply to the giọng mẫu prompt or to the voice step, or a file captioned "giọng mẫu"."""
    ref, cap = str(body.get("reply_to_text") or ""), deaccent(str(body.get("caption") or "").lower())
    return (body.get("kind") == "voice" or bool(re.search(r"\[(?:GIONGMAU|GIONGDOC:\d+)\]", ref))
            or bool(re.search(r"giong\s*mau", cap)))


def receive_voice_sample(body: dict) -> dict:
    size = int(body.get("file_size") or 0)
    if size > 20 * 1024 * 1024:
        return reply(msg("⚠️ File giọng mẫu lớn hơn 20 MB, bot không tải được. Hãy gửi đoạn ngắn hơn (10–60 giây là đủ)."))
    with LOCK:
        kv = DB_.kv_get(SAMPLES_KEY) or {}
        n = int(kv.get("next") or 1)
        kv["next"] = n + 1
        DB_.kv_set(SAMPLES_KEY, kv)
    vid = str(n)
    d = sample_dir(vid)
    d.mkdir(parents=True, exist_ok=True)
    name_in = str(body.get("file_name") or "")
    ext = Path(name_in).suffix.lower() if Path(name_in).suffix.lower() in (".mp3", ".m4a", ".aac", ".ogg", ".oga",
                                                                             ".opus", ".wav", ".flac") else \
        {"audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/wav": ".wav", "audio/x-wav": ".wav",
         "audio/mpeg": ".mp3"}.get(str(body.get("mime_type") or ""), ".ogg" if body.get("kind") == "voice" else ".mp3")
    src = d / f"mau{ext}"
    _tg_download(str(body["file_id"]), src)
    try:
        dur = video._duration(src)
    except Exception:
        dur = 0.0
    if dur <= 0:
        for f in d.iterdir():
            f.unlink(missing_ok=True)
        d.rmdir()
        return reply(msg("⚠️ Không đọc được file giọng mẫu. Hãy gửi mp3, m4a, wav hoặc tin nhắn thoại."))
    cap = re.sub(r"(?i)gi[oọ]ng\s*m[aẫ]u[:\s-]*", "", str(body.get("caption") or "")).strip()
    name = (cap or Path(name_in).stem or f"Giọng mẫu {vid}")[:40]
    m = re.search(r"\[GIONGDOC:(\d+)\]", str(body.get("reply_to_text") or ""))
    _sample_save(vid, {"name": name, "status": "pending", "file": src.name, "created": now_ts(), "duration": round(dur, 1),
                       "cid": int(m.group(1)) if m else None})
    return reply(msg(f"🧬 <b>Đã nhận giọng mẫu #{vid}</b> · <i>{esc(name)}</i> · {dur:.0f} giây\n\n"
                     "Hệ thống sẽ <b>sao chép giọng này</b> để đọc video chủ đề 3. Chỉ dùng giọng của chính bạn hoặc của "
                     "người <b>đã đồng ý</b> cho kênh dùng giọng họ. Bấm xác nhận để tiếp tục (lời xác nhận được lưu "
                     f"cùng giọng mẫu):\n<i>“{esc(CONSENT_TEXT)}”</i>",
                     kb([("✅ Tôi xác nhận", f"gk:{vid}")], [("❌ Huỷ, xoá file", f"gn:{vid}")])))


def consent_sample(vid: int, mid: int | None) -> dict:
    it = samples().get(str(vid))
    if not it or it.get("status") != "pending":
        return reply(clear_buttons(mid), msg(f"Giọng mẫu #{vid} không còn chờ xác nhận."))
    it.update(status="analysing", consent={"at": now_ts(), "chat": CHAT, "text": CONSENT_TEXT})
    _sample_save(str(vid), it)
    return reply(clear_buttons(mid), msg(f"✅ Đã lưu xác nhận. ⏳ Đang phân tích giọng mẫu #{vid} và đọc thử "
                                         "(lần đầu bot tải mô hình giọng, có thể mất vài phút)…"),
                 next_step={"action": "vsample", "id": vid})


def delete_sample(vid: int, mid: int | None, cancelled: bool = False) -> dict:
    key = str(vid)
    it = samples().get(key)
    if not it:
        return reply(clear_buttons(mid))
    d = sample_dir(key)
    if d.is_dir():
        for f in d.iterdir():
            f.unlink(missing_ok=True)
        d.rmdir()
    _sample_save(key, None)
    voiceclone.unload(key)
    with LOCK:
        kv = DB_.kv_get(WVOICE_KEY) or {}
        if kv.get("engine") == "clone" and str(kv.get("id")) == key:
            DB_.kv_set(WVOICE_KEY, {})
    return reply(clear_buttons(mid), msg(("❌ Đã huỷ và xoá" if cancelled else "🗑 Đã xoá") +
                                         f" giọng mẫu #{vid} ({esc(it.get('name', ''))})."))


def setup_sample(vid: int) -> dict:
    """After consent: analyse the sample, make it the topic-3 voice, read the two sample sentences in it."""
    key = str(vid)
    it = samples().get(key)
    if not it or not it.get("consent"):
        return reply(msg(f"Giọng mẫu #{vid} chưa được xác nhận."))
    try:
        stats = voiceclone.analyse(sample_dir(key) / it["file"], sample_dir(key))
    except ValueError as e:
        it["status"] = "failed"
        _sample_save(key, it)
        return reply(msg(f"⚠️ Giọng mẫu #{vid}: {esc(str(e))}\nGửi file khác bằng /giongmau.",
                         kb([("🗑 Xoá mẫu này", f"gx:{vid}")])))
    it.update(status="ready", stats=stats)
    _sample_save(key, it)
    p = stats.get("pauses") or {}
    info = (f"🧬 <b>Giọng mẫu #{vid} sẵn sàng</b> · <i>{esc(it['name'])}</i>\n"
            f"• Tiếng nói: {stats['speech']:.0f}/{stats['duration']:.0f} giây; đoạn tham chiếu {stats['ref_sec']:.1f} giây"
            + (f"\n• Cao độ trung vị ~{stats['f0']:.0f} Hz" if stats.get("f0") else "")
            + (f"\n• Ngắt của người nói: giữa vế ~{p['phrase']:.2f}s, giữa câu ~{p['sentence']:.2f}s" if p else
               "\n• Mẫu ít chỗ ngắt: dùng khoảng ngắt của khuôn đọc")
            + "\n• Giữ nguyên giọng, nhịp nói, không chỉnh EQ; chỉ chuẩn âm lượng -16 LUFS.")
    if not voiceclone.available():
        return reply(msg(info + "\n\n⚠️ VPS chưa cài mô hình sao chép giọng (VieNeu-TTS). Cập nhật VPS (lệnh đầu "
                                "TIEN_DO.md) rồi bấm <b>▶️ Dùng</b> trong /giongmau."))
    with LOCK:
        DB_.kv_set(WVOICE_KEY, {"engine": "clone", "id": key})  # the topic-3 voice from now on
    cid = it.get("cid")
    if cid:
        with LOCK:
            item = DB_.get_content(int(cid))
        if item and is_wisdom(item["script"]) and item["status"] in ("voice_review", "music_review"):
            _wsave(int(cid), voice={"engine": "clone", "id": key})
            act = "wvoice" if item["status"] == "voice_review" else "wmusicstep"
            return reply(msg(info + f"\n\n⏳ Đang đọc lại video #{cid} bằng giọng mẫu…"),
                         next_step={"action": act, "id": int(cid)})
    sample = khuon_sample()
    return reply(msg(info + "\n\n✅ Đặt làm <b>giọng đọc mặc định</b> cho các video Lời răn dạy. Nghe thử bên dưới:"),
                 sample["messages"])


def use_sample(vid: int, mid: int | None) -> dict:
    v = {"engine": "clone", "id": str(vid)}
    if not sample_ready(str(vid)):
        return reply(clear_buttons(mid), msg(f"Giọng mẫu #{vid} chưa sẵn sàng."))
    if not voiceclone.available():
        return reply(msg("⚠️ VPS chưa cài mô hình sao chép giọng (VieNeu-TTS). Cập nhật VPS rồi thử lại."))
    with LOCK:
        DB_.kv_set(WVOICE_KEY, v)
    return reply(clear_buttons(mid), msg(f"✅ Video Lời răn dạy từ giờ đọc bằng {esc(voice_label(v))}. ⏳ Đọc thử…"),
                 next_step={"action": "kdsample"})


def samples_cmd() -> dict:
    """/giongmau: the uploaded sample voices + how to send one."""
    items = samples()
    cur = wisdom_voice_default()
    lines = ["🧬 <b>Giọng mẫu</b> [GIONGMAU] — video Lời răn dạy đọc bằng đúng giọng trong file mẫu (sao chép giọng, "
             "chạy trên VPS, miễn phí).", "",
             "<b>Gửi mẫu:</b> <b>Trả lời (Reply) tin này</b> bằng file ghi âm (mp3, m4a, wav) hoặc <b>tin nhắn thoại</b>; "
             "hoặc gửi file kèm chú thích <code>giọng mẫu Tên</code>.",
             "• 10–60 giây đọc chậm rãi, đúng giọng muốn dùng, phòng yên tĩnh, không nhạc nền.",
             "• Chỉ dùng giọng của bạn hoặc của người <b>đã đồng ý</b> — bot hỏi xác nhận trước khi dùng.", ""]
    rows = []
    for vid, it in sorted(items.items(), key=lambda kv: int(kv[0])):
        on = cur == {"engine": "clone", "id": vid}
        st = {"ready": "sẵn sàng", "pending": "chờ xác nhận", "analysing": "đang phân tích",
              "failed": "không dùng được"}.get(it.get("status"), it.get("status"))
        lines.append(f"{'✅' if on else '•'} #{vid} <b>{esc(it.get('name', ''))}</b> · {it.get('duration', 0):.0f}s · {st}"
                     + (" · <i>đang dùng</i>" if on else ""))
        btn = [("🗑 Xoá #" + vid, f"gx:{vid}")]
        if it.get("status") == "ready" and not on:
            btn.insert(0, ("▶️ Dùng #" + vid, f"gu:{vid}"))
        rows.append(btn)
    if not items:
        lines.append("<i>Chưa có giọng mẫu nào.</i>")
    if not voiceclone.available():
        lines += ["", "⚠️ VPS chưa cài mô hình sao chép giọng (VieNeu-TTS): cập nhật VPS bằng lệnh đầu TIEN_DO.md."]
    lines += ["", "Giọng đang dùng: " + esc(voice_label(cur)) + ". Đổi lại giọng máy: /giongdoc → 🎛 Phương án giọng."]
    return reply(msg("\n".join(lines), kb(*rows) if rows else None))


# ---------------------------------------------------------------- topic 3: background music step

def wisdom_music_msg(cid: int, note: str = "") -> dict:
    item = DB_.get_content(cid)
    a = item["script"].get("audio") or {}
    lvl = float(a.get("music_db") or 0)
    music = esc(Path(a["music"]).stem) if a.get("music") else "không nhạc"
    n = len(music_tracks())
    cap = (f"🎵 <b>#{cid} · Bước 5/7 – duyệt nhạc nền</b> [NHAC:{cid}] ({a.get('total', 0):.0f}s, giọng + nhạc đúng như "
           f"video)\n🎵 Bài: <b>{music}</b>" + (f" · mức {lvl:+.0f} dB" if lvl else "") + f" · thư viện {n} bài\n"
           + (f"{note}\n" if note else "")
           + "\nKhông ưng: <b>🎵 Bài khác</b>, <b>📚 Chọn trong thư viện</b>, <b>🔇 Không nhạc</b>, <b>✍️ Mô tả nhạc</b> "
             "(hoặc <b>Trả lời</b> tin này bằng mô tả, vd <i>piano chậm, sâu lắng, nhỏ hơn</i>), hoặc <b>📤 Tải bài mới</b>: "
             "gửi file mp3 trả lời tin này — bot dùng ngay cho video.")
    rows = [[("✅ Duyệt nhạc & dựng video", f"wm:{cid}")],
            [("🎵 Bài khác", f"nm:{cid}"), ("🔇 Không nhạc", f"mn:{cid}"), ("✍️ Tự nhập nhạc", f"md:{cid}")],
            [("📚 Chọn trong thư viện", f"ml:{cid}"), ("📤 Tải bài mới", f"mp:{cid}")]]
    if a.get("preview") and (DATA / a["preview"]).is_file():
        return media("audio", DATA / a["preview"], cap[:1000], kb(*rows))
    return msg(cap + "\n⚠️ Chưa có bản nghe thử.", kb(*rows))


def describe_music_prompt(cid: int) -> dict:
    return msg(f"✍️ <b>#{cid} · Mô tả nhạc nền</b> [NHAC:{cid}]\n<b>Trả lời (Reply) tin này</b> bằng mô tả nhạc bạn muốn: "
               "nhạc cụ, không khí, nhanh/chậm, to/nhỏ so với giọng. Ví dụ: <i>piano buồn, rất nhỏ</i>, <i>guitar "
               "mộc ấm áp</i>, <i>bỏ nhạc</i>.\nBot chọn bài hợp nhất trong thư viện nhạc của bạn (theo tên file) và "
               "chỉnh mức to nhỏ. Thư viện chưa có bài hợp: gửi file mp3 vào bot (đặt tên gợi tả, vd "
               "<code>piano buon.mp3</code>).")


def wisdom_music_step(cid: int, music: str | None = None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
    if not item or not is_wisdom(item["script"]) or item["status"] != "music_review":
        return reply(msg(f"#{cid} không ở bước duyệt nhạc nền."))
    a = item["script"].get("audio") or {}
    pick = None
    if music == "next":
        opts = [rel(t) for t in music_tracks()]
        if not opts:
            return reply(msg("🎵 Thư viện nhạc đang trống. Gửi file mp3/m4a vào đây rồi bấm 🎵 Bài khác."))
        cm = a.get("music", "")
        pick = opts[(opts.index(cm) + 1) % len(opts)] if cm in opts else opts[0]
    elif music == "none":
        pick = ""
    elif music:
        pick = music
    prepare_wisdom_audio(cid, music=pick, mix=True)
    if music is None:
        return auto_chain(cid, reply(wisdom_music_msg(cid)), approve_wisdom_music)
    return reply(wisdom_music_msg(cid))


def approve_wisdom_music(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or not is_wisdom(item["script"]) or item["status"] != "music_review":
            return reply(clear_buttons(mid), msg(f"#{cid} không ở bước duyệt nhạc nền."))
        DB_.update_content(cid, status="rendering")
    return reply(clear_buttons(mid), msg(f"✅ Đã duyệt nhạc nền #{cid}.\n\n{progress_text(cid, 'rendering')}"),
                 next_step={"action": "render", "id": cid})


def render_wisdom(cid: int) -> dict:
    if not HEAVY.acquire(timeout=1800):
        return reply(msg("⏳ Máy đang bận dựng video khác, thử lại sau ít phút."))
    try:
        with LOCK:
            item = DB_.get_content(cid)
        sc = item["script"]
        ws = sc.get("wisdom") or {}
        img = DATA / ws.get("image", "")
        if not ws.get("image") or not img.is_file():
            raise RuntimeError("chưa có ảnh nền đã duyệt")
        a = sc.get("audio") or {}
        meta, _ = _wisdom_meta(cid, sc, _wvoice(ws.get("voice") or wisdom_voice_default()))
        music = a.get("music") if "music" in a else rel(Path(pick_music(cid))) if pick_music(cid) else ""
        mpath = (str(DATA / music) if music and not Path(music).is_absolute() else music) or ""
        st = ws.get("style") or wisdom_style()
        cfg = {**S.raw, "video": {**cfg_for(item)["video"], "background_music": mpath, "fonts": st["fonts"],
                                  "sub_style": st["sub"]}}
        path = wisdom.render(sc, img, meta, DATA / "videos" / f"{cid}_{now_ts()}", cfg)
        with LOCK:
            sc2 = DB_.get_content(cid)["script"]
            sc2["auto"] = False  # the video is ready: publishing is always the owner's call
            DB_.update_content(cid, video_path=str(path), status="video_review", error=None, script=sc2)
        dur = video._duration(path)
        drive_note = upload_video_drive(cid, path)
        cap = (f"🎞 <b>Video #{cid}</b> · {esc(sc['title'])} · {dur:.0f}s{drive_note}\n\n{esc(item['caption'])}")
        out = [media("video", path, cap, kb([("✅ Duyệt & đăng TikTok", f"va:{cid}")],
                                            [("🔁 Làm lại ảnh/chữ/giọng", f"vc:{cid}"), ("❌ Bỏ", f"vx:{cid}")]))]
        out.append(msg(progress_text(cid, "video_review")))
        thumb = Path(path).parent / "thumbnail.jpg"
        if thumb.is_file():
            out.append(media("photo", thumb, f"🖼 <b>Ảnh bìa #{cid}</b>: “{esc(thumb_text(sc))}”\n"
                                             f"🔚 Câu kết: “{esc(closing_line(sc))}”"))
        rep_file = Path(path).parent / "mix_report.json"
        warns = json.loads(rep_file.read_text(encoding="utf-8")).get("warnings", []) if rep_file.is_file() else []
        if warns:
            out.append(msg(f"🎵 <b>Kiểm tra âm thanh #{cid}:</b>\n" + "\n".join(f"• {esc(w)}" for w in warns)))
        return reply(out)
    except Exception as e:
        log.exception("render wisdom #%s failed", cid)
        with LOCK:
            DB_.update_content(cid, status="failed", error=str(e)[:2000])
        return reply(msg(f"⚠️ Dựng video #{cid} lỗi: {esc(str(e)[:400])}",
                         kb([("🔁 Thử lại", f"rr:{cid}"), ("🔁 Làm lại ảnh/chữ/giọng", f"vc:{cid}")])))
    finally:
        HEAVY.release()


OPEN_HINT = {"kyuc": "MỘT ký ức tuổi thơ 8x 9x thật cụ thể (một đồ vật, trò chơi, món ăn, âm thanh hay khoảnh khắc) sống "
                     "lại qua các nhân vật",
             "giadinh": "một tình huống gia đình cụ thể, đời thường, ngày nay"}


def fresh_idea(item: dict) -> dict:
    """🔄 Viết bản khác (no feedback): a NEW idea — the next pillar that differs from the current one, every earlier
    title avoided, the rejected version named — keeping only the chosen length."""
    old_idea, sc = item["idea"] or {}, item["script"] or {}
    topic = topic_of(old_idea)
    pillars = (wcfg() if topic == "loiday" else topics_cfg().get("giadinh") or {} if topic == "giadinh"
               else niche()).get("pillars") or ["Gia đình"]
    key = f"{topic}_pillar"
    with LOCK:
        k = int((DB_.kv_get(key) or {}).get("i") or 0)
        for step in range(len(pillars)):
            theme = pillars[(k + step) % len(pillars)]
            if theme != old_idea.get("theme"):
                break
        DB_.kv_set(key, {"i": k + step + 1})
    idea = {"topic": topic, "theme": theme, "open": True, "avoid": [*topic_titles(topic), sc.get("title", "")],
            "not_like": f"{sc.get('title', '')} — {old_idea.get('theme', '')} — {sc.get('lesson', '')}"[:400]}
    if topic in OPEN_HINT:
        idea["open_hint"] = OPEN_HINT[topic]
    for k2 in ("scenes", "target_sec", "plan_id", "plan_day_id"):
        if old_idea.get(k2):
            idea[k2] = old_idea[k2]
    return idea


def rewrite_script(cid: int, feedback: str | None, message_id: int | None = None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] not in ("script_review",):
            return reply(clear_buttons(message_id), msg(f"Kịch bản #{cid} không còn ở bước duyệt."))
        svc = (S.raw.get("budget") or {}).get("services", {})
        BUDGET.ensure("claude", float(svc.get("claude", {}).get("est_script_usd", 0.15)),
                      "Viết lại kịch bản theo góp ý.", resume=None)
        if f"c{cid}" in BUSY:
            return reply(msg("⏳ Đang viết lại…"))
        BUSY.add(f"c{cid}")
    try:
        if not feedback:  # a completely new idea, not another take on the same one
            idea = fresh_idea(item)
            if is_wisdom(item["script"]):
                script, caption = _write_wisdom(idea)
            else:
                script, caption = _write(idea, content_bible({**item, "idea": idea}),
                                         ((active_plan() or {}).get("data") or {}).get("patterns") or [])
            idea["title"] = script["title"]
            with LOCK:
                old_audio = (item["script"] or {}).get("audio") or {}
                if not is_wisdom(script):
                    script["audio"] = {k: old_audio[k] for k in ("music", "music_db") if k in old_audio}
                DB_.update_content(cid, idea=idea, script=script, caption=caption)
            if not is_wisdom(script):
                _try_prepare_audio(cid)
            return reply(clear_buttons(message_id), msg(f"✍️ Chủ đề mới: <b>{esc(idea['theme'])}</b>"), script_messages(cid))
        if is_wisdom(item["script"]):
            script, caption = _write_wisdom(item["idea"], feedback=feedback, previous=item["script"])
            with LOCK:
                DB_.update_content(cid, script=script, caption=caption, feedback=feedback or item["feedback"])
            return reply(clear_buttons(message_id), msg("✍️ Bản mới:"), script_messages(cid))
        plan = get_plan(item["idea"]["plan_id"]) if item["idea"].get("plan_id") else active_plan()
        script, caption = _write(item["idea"], content_bible(item), (plan or {}).get("data", {}).get("patterns") or [],
                                 feedback=feedback, previous=item["script"])
        with LOCK:
            old_audio = (item["script"] or {}).get("audio") or {}
            script["audio"] = {k: old_audio[k] for k in ("voice", "music") if k in old_audio}  # keep owner's picks
            DB_.update_content(cid, script=script, caption=caption, feedback=feedback or item["feedback"])
        _try_prepare_audio(cid)
        return reply(clear_buttons(message_id), msg("✍️ Bản mới:"), script_messages(cid))
    finally:
        BUSY.discard(f"c{cid}")


# ====================================================================== clips

CLIP_MODES = ("extend", "independent")


def clip_mode(cid: int) -> str | None:
    """How the owner makes the clips by hand: "extend" (ONE video built with Flow's Extend), "independent" (one
    8-second clip per scene, joined by the bot) or None (not chosen yet). Narration videos are always independent."""
    m = manual().load(cid) or {}
    if m.get("mode") in CLIP_MODES:
        return m["mode"]
    item = DB_.get_content(cid)
    return None if item and is_dialogue(item["script"]) else "independent"


def manual_choice_msg(cid: int, head: str = "") -> dict:
    n = len(manual().load(cid)["shots"])
    return msg((head or f"✋ <b>#{cid} – Tạo tay trên Google Flow: chọn cách làm</b>") + "\n"
               f"• <b>🎞 Kéo dài (Extend):</b> bot gửi prompt đầy đủ cho đoạn 1 và {n - 1} prompt kéo dài. Bạn làm "
               "tất cả trong Flow thành <b>1 video hoàn chỉnh</b> rồi gửi lại <b>đúng 1 video</b> — bot không cắt, "
               "không ghép, chỉ thêm nhạc nền, phụ đề, ảnh bìa và câu kết. Hình và giọng liền mạch nhất.\n"
               f"• <b>🧩 Clip độc lập:</b> bot gửi {n} prompt riêng (mỗi cảnh 1 clip 8 giây); bạn gửi lại {n} clip, "
               "bot ghép theo thứ tự.",
               kb([("🎞 Kéo dài – gửi 1 video", f"ce:{cid}")], [("🧩 Clip độc lập – gửi từng clip", f"cm:{cid}")]))


def cast_photo_messages(cid: int, item: dict, bible: dict) -> list[dict]:
    out, used = [], []
    for sc in item["script"]["scenes"]:
        for c in series.scene_cast(bible, sc):
            if c not in used:
                used.append(c)
    for c in used:
        img = CAST.image_path(c)
        if img:
            out.append(media("photo", img, f"🧩 Ảnh mẫu <b>{esc(c['name'])}</b> — thêm vào Ingredients khi cảnh có "
                                           f"{esc(c['name'])}"))
    missing = [c["name"] for c in used if not CAST.image_path(c)]
    if missing:
        two = topic_of(item.get("idea")) == "giadinh"
        out.append(msg(f"⚠️ Chưa có ảnh mẫu{' hiện đại' if two else ''} cho: {esc(', '.join(missing))}. Gõ "
                       f"{'/nhanvat 2' if two else '/nhanvat'} để lấy prompt tạo ảnh chân dung và gửi lại cho bot"
                       f"{' (chú thích vd <code>2 Bà</code>)' if two else ''} — từ lần sau các clip sẽ giống mặt hơn."))
    return out


VOICE_NOTE_KEEP = ("\n🎙 Âm thanh: <b>giữ nguyên</b> như video bạn gửi (giọng, âm lượng, tốc độ); bot chỉ thêm nhạc "
                   "nhỏ phía dưới và phụ đề.")


def prompt_messages(cid: int) -> list[dict]:
    mode = clip_mode(cid)
    if mode is None:
        return [manual_choice_msg(cid)]
    if mode == "extend":
        return extend_messages(cid)
    m = manual().load(cid)
    n = len(m["shots"])
    out = [msg(f"🎥 <b>#{cid} – {n} clip độc lập</b> — bot gửi lần lượt {n} tin <b>Cảnh 1…{n}</b> bên dưới "
               f"(mỗi tin cách nhau ~1 giây). Thiếu cảnh nào: gõ <code>/clip 2</code> (số cảnh) hoặc <code>/clip</code> "
               "để gửi lại tất cả.\n\n"
               "1) Mở <b>labs.google/flow</b> trên Safari (tài khoản Google miễn phí).\n"
               "2) Chạm vào khung prompt của từng cảnh bên dưới để <b>sao chép</b> → dán vào Flow → chọn "
               "khung <b>dọc 9:16</b>, 8 giây → tạo → tải clip về.\n"
               "3) Quay lại Telegram, <b>Trả lời (Reply)</b> đúng tin nhắn \"Cảnh N\" và gửi clip đó "
               "(<b>giữ nguyên âm thanh</b> — Flow tạo luôn giọng thoại của nhân vật). "
               f"Hoặc gửi cả {n} clip một lượt theo đúng thứ tự cảnh.\n\n"
               "🧩 <b>Nhân vật giống nhau:</b> lưu các ảnh mẫu bên dưới; ở MỌI cảnh, trong Flow bấm <b>+ Ingredients</b> "
               "và thêm đúng các ảnh ghi dưới cảnh đó (cùng ảnh cho cả video).\n"
               "🔗 <b>Liền mạch:</b> tạo <b>theo thứ tự</b> Cảnh 1 → 2 → 3…, gửi clip cảnh trước cho bot rồi mới tạo cảnh "
               "sau. Bot gửi lại <b>khung hình cuối</b> của cảnh trước → trong Flow chọn <i>Frames to Video</i>, đặt ảnh đó "
               "làm <b>khung bắt đầu</b>, rồi dán prompt cảnh sau.\n"
               "✏️ <b>Muốn đổi hình ảnh / hành động / âm thanh của cảnh nào:</b> Trả lời tin prompt cảnh đó bằng mô tả, "
               "bot viết lại prompt."
               + ("\n🎙 Giọng: khi ghép, bot thay bằng <b>giọng cố định</b> của từng nhân vật (/giong)."
                  if voice_mode() == "fixed" else
                  "\n🎙 Âm thanh: giữ nguyên clip bạn gửi; chỉ câu nào lệch giọng <b>rõ</b> so với các câu khác của cùng "
                  "nhân vật trong video này mới được chỉnh nhẹ cao độ (/giong).")
)]
    item = DB_.get_content(cid)
    bible = content_bible(item)
    out += cast_photo_messages(cid, item, bible)
    for i, s in enumerate(m["shots"]):
        scene = item["script"]["scenes"][i]
        out.extend(scene_prompt_msg(cid, i, n, scene, s["prompt"], ingredients_note(bible, scene, i)))
    rows = [[("🎞 Đổi sang kéo dài – gửi 1 video", f"ce:{cid}")]] if clip_mode_choosable(item) else []
    if os.getenv("GEMINI_API_KEY"):
        usd = float((S.raw.get("budget") or {}).get("services", {}).get("gemini_video", {}).get("usd_per_clip", 0.19))
        rows.append([(f"🤖 Tạo tự động bằng Gemini (≈ ${usd * n:.2f})", f"pg:{cid}")])
    if rows:
        out.append(msg("Muốn đổi cách làm?", kb(*rows)))
    return out


def clip_mode_choosable(item: dict) -> bool:
    return bool(item) and is_dialogue(item["script"])


def extend_messages(cid: int) -> list[dict]:
    """Extend mode: the full prompt of part 1, then one short Extend prompt per following part, then ONE message to
    reply to with the finished video."""
    m = manual().load(cid)
    n = len(m["shots"])
    item = DB_.get_content(cid)
    bible = content_bible(item)
    scenes = item["script"]["scenes"]
    out = [msg(f"🎞 <b>#{cid} – 1 video kéo dài ({n} đoạn)</b>\n\n"
               "1) Mở <b>labs.google/flow</b> → tạo dự án mới, khung <b>dọc 9:16</b>.\n"
               "2) <b>Đoạn 1:</b> bấm <b>+ Ingredients</b>, thêm ảnh mẫu các nhân vật bên dưới, dán prompt "
               "<b>Đoạn 1</b> → tạo.\n"
               f"3) <b>Đoạn 2…{n}:</b> trên clip vừa tạo bấm <b>Extend</b> (kéo dài / Add to scene) và dán lần lượt "
               "prompt kéo dài tương ứng. Đoạn nào chưa ưng thì tạo lại đoạn đó trước khi kéo tiếp.\n"
               f"4) Xong cả {n} đoạn: tải về <b>toàn bộ video</b> (Scene builder → Download), rồi <b>Trả lời</b> tin "
               "<b>📥 Gửi video kéo dài</b> ở cuối bằng <b>đúng 1 video</b> đó.\n\n"
               "Bot <b>không cắt, không ghép</b> video này: giữ nguyên hình, giọng và tiếng; chỉ thêm nhạc nền đã duyệt, "
               "phụ đề, chữ ảnh bìa và câu kết.\n"
               "✏️ Muốn đổi hình ảnh / hành động / âm thanh của đoạn nào: <b>Trả lời</b> tin prompt đoạn đó bằng mô tả."
               + VOICE_NOTE_KEEP)]
    out += cast_photo_messages(cid, item, bible)
    out.extend(scene_prompt_msg(cid, 0, n, scenes[0], m["shots"][0]["prompt"], ingredients_note(bible, scenes[0], 0),
                                label="Đoạn 1 (prompt đầy đủ)"))
    for i in range(1, n):
        out.extend(extend_msg(cid, i, n, item["script"], bible))
    out.append(msg(f"📥 <b>#{cid} · Gửi video kéo dài</b> — Trả lời tin này bằng <b>1 video hoàn chỉnh</b> (đủ {n} đoạn).",
                   kb([("🧩 Đổi sang clip độc lập", f"cm:{cid}")])))
    return out


def extend_msg(cid: int, i: int, n: int, script: dict, bible: dict) -> list[dict]:
    """Part i+1 (i ≥ 1) of an Extend video: the short prompt to paste after pressing Extend."""
    if i == 0:
        return []
    m = manual().load(cid) or {}
    p = (m.get("extend_override") or {}).get(str(i)) or series.extend_prompt(bible, script["scenes"][i], i, n, script)
    return [msg(f"🔁 <b>#{cid} · Đoạn {i + 1}/{n} – kéo dài:</b> bấm <b>Extend</b> trên đoạn {i} rồi dán:"
                f"\n\n<code>{code_esc(p)}</code>")]


def ingredients_note(bible: dict, scene: dict, i: int = 0) -> str:
    names = [c["name"] for c in series.scene_cast(bible, scene)]
    note = f"\n🧩 Ingredients: {esc(', '.join(names))}" if names else ""
    if i > 0:
        note += f"\n🔗 Khung bắt đầu: khung cuối của cảnh {i} (bot gửi sau khi nhận clip cảnh {i})"
    return note


PROMPT_CHUNK = 3500


def split_text(text: str, limit: int = PROMPT_CHUNK) -> list[str]:
    """Split RAW text into pieces <= limit chars: at line breaks first, then at sentence ends, hard cut last."""
    pieces: list[str] = []
    for line in text.split("\n"):
        while len(line) > limit:
            cut = max(line.rfind(". ", 0, limit), line.rfind("; ", 0, limit), line.rfind(", ", 0, limit))
            cut = cut + 1 if cut > limit // 3 else (line.rfind(" ", 0, limit) if line.rfind(" ", 0, limit) > 0 else limit)
            pieces.append(line[:cut].rstrip())
            line = line[cut:].lstrip()
        pieces.append(line)
    chunks, cur = [], ""
    for p in pieces:
        add = p if not cur else cur + "\n" + p
        if len(add) > limit and cur:
            chunks.append(cur)
            cur = p
        else:
            cur = add
    if cur.strip():
        chunks.append(cur)
    return chunks or [""]


def code_esc(text: str) -> str:
    return html.escape(text, quote=False)  # quotes need no escaping inside <code> (and &quot; wastes 5 chars)


def scene_prompt_msg(cid: int, i: int, n: int, scene: dict, prompt: str, note: str = "", label: str = "") -> list[dict]:
    """One scene prompt; split into several messages (each its own complete <code> block) if it is long."""
    head = f"🎬 <b>#{cid} · {label}</b>" if label else f"🎬 <b>#{cid} · Cảnh {i + 1}/{n}</b>"
    parts = split_text(prompt)
    out = []
    for k, part in enumerate(parts):
        label = f" · phần {k + 1}/{len(parts)}" if len(parts) > 1 else ""
        top = (f"{head}{label} – {esc(scene['visual_vi'])}{note}" if k == 0 else f"{head}{label}")
        if k == 0 and len(parts) > 1:
            top += f"\n⚠️ Prompt dài: chép lần lượt {len(parts)} phần, dán nối tiếp vào cùng một ô prompt trong Flow."
        out.append(msg(f"{top}\n\n<code>{code_esc(part)}</code>"))
    out[-1]["payload"]["reply_markup"] = kb([("🛡 Flow báo vi phạm chính sách → viết lại", f"fp:{cid * 100 + i}")])
    return out


def fix_prompt(n: int) -> dict:
    """Owner says Flow refused scene i of video cid: rewrite that prompt to be policy-safe and resend it."""
    cid, i = divmod(n, 100)
    with LOCK:
        item = DB_.get_content(cid)
        m = manual().load(cid)
        if not item or not m or i >= len(m["shots"]) or item["status"] not in ("awaiting_clips", "failed"):
            return reply(msg(f"#{cid} không còn ở bước tạo clip."))
        est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_fix_usd", 0.03))
        BUDGET.ensure("claude", est, "Viết lại prompt clip cho đúng chính sách Google.", resume={"action": "fixprompt", "id": n})
    out = series.safer_prompt(m["shots"][i]["prompt"])
    with LOCK:
        m = manual().load(cid)
        m["shots"][i]["prompt"] = out.prompt_en
        manual().save(cid, m)
    note = (ingredients_note(content_bible(item), item["script"]["scenes"][i], i)
            + f"\n🛡 <i>Đã viết lại an toàn hơn: {esc(out.changes_vi)}</i>")
    return reply(scene_prompt_msg(cid, i, len(m["shots"]), item["script"]["scenes"][i], out.prompt_en, note))


def revise_scene_prompt(n: int, text: str, ext: bool = False) -> dict:
    """Owner's description for one clip prompt (scene i of video cid, or its Extend prompt) → rewritten prompt."""
    cid, i = divmod(n, 100)
    with LOCK:
        item = DB_.get_content(cid)
        m = manual().load(cid)
        if not item or not m or i >= len(m["shots"]) or item["status"] not in ("awaiting_clips", "failed"):
            return reply(msg(f"#{cid} không còn ở bước tạo clip."))
        est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_fix_usd", 0.03))
        BUDGET.ensure("claude", est, "Sửa prompt clip theo mô tả.",
                      resume={"action": "revprompt", "id": n, "text": text, "ext": ext})
    bible, sc, total = content_bible(item), item["script"], len(m["shots"])
    base = (((m.get("extend_override") or {}).get(str(i)) or series.extend_prompt(bible, sc["scenes"][i], i, total, sc))
            if ext else m["shots"][i]["prompt"])
    out = series.revise_prompt(base, text)
    with LOCK:
        m = manual().load(cid)
        if ext:
            m.setdefault("extend_override", {})[str(i)] = out.prompt_en
        else:
            m["shots"][i]["prompt"] = out.prompt_en
        manual().save(cid, m)
    done = msg(f"✏️ Đã sửa prompt {'đoạn' if ext or clip_mode(cid) == 'extend' else 'cảnh'} {i + 1}: "
               f"<i>{esc(out.changes_vi)}</i>")
    if ext:
        return reply(done, extend_msg(cid, i, total, sc, bible))
    label = "Đoạn 1 (prompt đầy đủ)" if clip_mode(cid) == "extend" else ""
    return reply(done, scene_prompt_msg(cid, i, total, sc["scenes"][i], out.prompt_en,
                                        ingredients_note(bible, sc["scenes"][i], i), label=label))


def approve_script(cid: int, message_id: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "script_review":
            return reply(clear_buttons(message_id), msg(f"Kịch bản #{cid} không còn chờ duyệt."))
        if is_wisdom(item["script"]):
            sc = item["script"]
            sc["approved_at"] = now_ts()
            DB_.update_content(cid, status="image_review", script=sc)
    if is_wisdom(item["script"]):
        saved = sync_drive()
        return reply(clear_buttons(message_id),
                     msg(f"✅ Đã duyệt kịch bản #{cid}.{saved}\n\n{progress_text(cid, 'image_review')}\n\n"
                         "🖼 <b>Bước 2/7 – ảnh nền:</b> đang tạo ảnh (≈ 20 giây)…"),
                     next_step={"action": "wimage", "id": cid})
    with LOCK:
        item = DB_.get_content(cid)
        bible = content_bible(item)
        scenes = item["script"]["scenes"]
        shots = [{"scene": i + 1, "shot": 1, "seconds": CLIP_SEC,
                  "prompt": series.clip_prompt(bible, sc, i, len(scenes), item["script"]),
                  "file": None, "tg_message_id": None} for i, sc in enumerate(scenes)]
        manual().save(cid, {"content_id": cid, "day": dt.datetime.now(TZ).date().isoformat(),
                            "shots": shots, "unassigned": []})
        sc = item["script"]
        sc["approved_at"] = now_ts()
        dlg = is_dialogue(sc)
        DB_.update_content(cid, status="music_review" if dlg else "awaiting_clips", script=sc)
    saved = sync_drive()
    if dlg:  # next: approve the background music, then choose auto / manual clips
        a = sc.get("audio") or {}
        if not a.get("preview") or not (DATA / a["preview"]).is_file():
            try:
                prepare_music(cid)
            except Exception as e:
                log.warning("Không tạo được nhạc nghe thử #%s: %s", cid, e)
        return reply(clear_buttons(message_id),
                     msg(f"✅ Đã duyệt kịch bản #{cid}.{saved}\n🎵 <b>Bước 2/4 – duyệt nhạc nền</b> (một bài chạy liền "
                         "từ đầu đến hết video, nhỏ dưới giọng nhân vật). Nghe thử ở tin dưới."),
                     audio_message(cid) or msg("⚠️ Chưa tạo được nhạc nghe thử.",
                                               kb([("🎵 Đổi nhạc", f"am:{cid}")], [("⏭ Bỏ qua", f"ma:{cid}")])))
    if AI_CFG.get("auto_generate"):
        if os.getenv("GEMINI_API_KEY"):
            return reply(clear_buttons(message_id),
                         msg(f"✅ Đã duyệt kịch bản #{cid}.{saved}\n🤖 Hệ thống tự tạo {len(scenes)} clip AI có thoại…"),
                         next_step={"action": "paid", "id": cid})
        return reply(clear_buttons(message_id), msg(
            f"✅ Đã duyệt kịch bản #{cid}.{saved}\nℹ️ Chưa có GEMINI_API_KEY nên chưa tạo clip tự động được — tạo tay "
            "miễn phí trên Google Flow theo hướng dẫn dưới. (Muốn tự động: thêm GEMINI_API_KEY vào .env.)"),
            prompt_messages(cid))
    return reply(clear_buttons(message_id), msg(f"✅ Đã duyệt kịch bản #{cid}.{saved}"), prompt_messages(cid))


def approve_music(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "music_review":
            return reply(clear_buttons(mid), msg(f"#{cid} không ở bước duyệt nhạc."))
        review = bool(S.raw.get("video", {}).get("font_review", True))
        DB_.update_content(cid, status="font_review" if review else "awaiting_clips")
    a = (item["script"] or {}).get("audio") or {}
    name = esc(Path(a["music"]).stem) if a.get("music") else "chưa có nhạc"
    done = msg(f"✅ Đã duyệt nhạc nền #{cid}: <b>{name}</b>.")
    if review:
        return reply(clear_buttons(mid), done, font_review_msg(cid))
    return reply(clear_buttons(mid), done, clip_mode_msg(cid))


# ---------------------------------------------------------------- fonts (cover / subtitles / closing line)

FONT_KEY = "fonts"
ROLE_ARGS = {"dau": "cover", "bia": "cover", "phude": "subtitle", "pd": "subtitle", "ket": "ending", "cuoi": "ending"}


def current_fonts() -> dict:
    with LOCK:
        kv = DB_.kv_get(FONT_KEY) or {}
    base = (S.raw.get("video", {}) or {}).get("fonts") or {}
    return {r: kv.get(r) or base.get(r) or fonts.DEFAULTS[r] for r in fonts.ROLES}


SUB_KEY = "sub_style"


def current_sub() -> dict:
    """Subtitle look for topics 1 and 2 (topic 3 has its own); {} = the classic white text with a dark outline."""
    with LOCK:
        kv = DB_.kv_get(SUB_KEY) or {}
    base = (S.raw.get("video", {}) or {}).get("sub_style") or {}
    return {k: v for k, v in {**base, **kv}.items() if k in ("color", "size", "box", "position")}


def set_sub(sub: dict) -> None:
    with LOCK:
        DB_.kv_set(SUB_KEY, {k: v for k, v in sub.items() if k in ("color", "size", "box", "position")})


def set_font(role: str, key: str) -> None:
    with LOCK:
        kv = DB_.kv_get(FONT_KEY) or {}
        kv[role] = key
        DB_.kv_set(FONT_KEY, kv)


def font_texts(cid: int | None) -> tuple[dict, Path | None]:
    """Sample texts (from the script when there is one) and a background (a character photo) for the preview."""
    if not cid:
        return dict(fonts.SAMPLE), None
    item = DB_.get_content(cid)
    sc = item["script"]
    first = next((ln["text"] for s in sc.get("scenes", []) for ln in s.get("lines") or []), fonts.SAMPLE["subtitle"])
    bg = None
    bible = content_bible(item)
    for c in series.scene_cast(bible, (sc.get("scenes") or [{}])[0]):
        bg = bg or CAST.image_path(c)
    return {"cover": thumb_text(sc), "subtitle": first, "ending": closing_line(sc)}, bg


def font_preview_file(cid: int | None) -> Path:
    texts, bg = font_texts(cid)
    d = DATA / "fonts_preview"
    d.mkdir(parents=True, exist_ok=True)
    for old in d.glob(f"{cid or 0}_*.jpg"):
        old.unlink(missing_ok=True)
    return fonts.preview({"fonts": current_fonts(), "sub_style": current_sub()}, texts, bg, d / "work",
                         d / f"{cid or 0}_{now_ts()}.jpg")


def font_caption(cid: int | None) -> str:
    cur = current_fonts()
    head = (f"🔤 <b>Bước 3/4 – #{cid}: duyệt chữ</b> (ảnh minh hoạ dựng đúng như video thật)\n" if cid
            else "🔤 <b>Font chữ đang dùng</b> (ảnh minh hoạ)\n")
    return (head + "\n".join(f"• {fonts.ROLE_LABEL[r]}: <b>{esc(fonts.CATALOG[cur[r]]['label'])}</b>" for r in fonts.ROLES)
            + f"\n• Kiểu phụ đề: <b>{esc(fonts.sub_label(current_sub()) if current_sub() else 'Trắng viền đen, phía dưới')}</b>")


def font_review_msg(cid: int, note: str = "") -> dict:
    rows = [[("✅ Duyệt chữ", f"fa:{cid}")],
            [("🔤 Font đầu", f"ff:{cid * 10}"), ("🔤 Font phụ đề", f"ff:{cid * 10 + 1}"),
             ("🔤 Font kết", f"ff:{cid * 10 + 2}")],
            [("🎨 Kiểu phụ đề khác", f"sb:{cid}")],
            [("✍️ Nhập font đầu", f"fd:{cid * 10}"), ("✍️ Nhập phụ đề", f"fd:{cid * 10 + 1}"),
             ("✍️ Nhập font kết", f"fd:{cid * 10 + 2}")]]
    try:
        return media("photo", font_preview_file(cid), (font_caption(cid) + f" [CHU:{cid}]" + (f"\n{note}" if note else "")
                     + "\n\nBấm 🔤 / 🎨 để thử kiểu khác, hoặc <b>Trả lời</b> tin này bằng chữ mô tả, vd <i>phụ đề vàng, "
                       "chữ to hơn, có nền mờ; font viết tay cho câu kết</i> (áp dụng cho các video sau).")[:1000],
                     kb(*rows))
    except Exception as e:
        log.warning("font preview #%s: %s", cid, e)
        return msg(font_caption(cid) + f"\n⚠️ Chưa tạo được ảnh minh hoạ ({esc(str(e)[:150])}).", kb(*rows))


def cycle_font(n: int, mid: int | None) -> dict:
    cid, r = divmod(n, 10)
    if r >= len(fonts.ROLES):
        return reply()
    role = fonts.ROLES[r]
    set_font(role, fonts.next_key({"fonts": current_fonts()}, role))
    if cid:
        with LOCK:
            item = DB_.get_content(cid)
        if not item or item["status"] != "font_review":
            return reply(clear_buttons(mid), msg(f"#{cid} không còn ở bước duyệt chữ (font mới vẫn được lưu)."))
        return reply(clear_buttons(mid), font_review_msg(cid))
    return reply(clear_buttons(mid), font_cmd(""))


def approve_fonts(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "font_review":
            return reply(clear_buttons(mid), msg(f"#{cid} không ở bước duyệt chữ."))
        if is_wisdom(item["script"]):
            sc = item["script"]
            sc.setdefault("wisdom", {})["style"] = wisdom_style()
            DB_.update_content(cid, status="voice_review", script=sc)
            return reply(clear_buttons(mid), msg(f"✅ Đã duyệt chữ & phụ đề cho #{cid}.\n\n"
                                                 f"{progress_text(cid, 'voice_review')}\n\n🎙 <b>Bước 4/7 – giọng "
                                                 "đọc:</b> đang đọc thử (≈ 30 giây)…"),
                         next_step={"action": "wvoice", "id": cid})
        DB_.update_content(cid, status="awaiting_clips")
    return reply(clear_buttons(mid), msg(f"✅ Đã duyệt chữ cho #{cid}."), clip_mode_msg(cid))


def font_cmd(text: str) -> dict:
    """/font → preview + buttons; /font dau mali | /font phude bvp | /font ket prata → set directly."""
    args = text.split()[1:]
    if len(args) >= 2:
        role = ROLE_ARGS.get(deaccent(args[0]).replace(" ", ""))
        key = args[1].lower()
        if role and key in fonts.available():
            set_font(role, key)
        else:
            return reply(msg("Cú pháp: <code>/font dau|phude|ket TEN</code>. Tên font: "
                             + ", ".join(f"<code>{k}</code> ({esc(fonts.CATALOG[k]['label'])})" for k in fonts.available())))
    with LOCK:
        r = DB_.conn.execute("SELECT id FROM content WHERE script IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    cid = r["id"] if r else None
    rows = [[("🔤 Font đầu", "fg:0"), ("🔤 Font phụ đề", "fg:1"), ("🔤 Font kết", "fg:2")]]
    try:
        texts, bg = font_texts(cid)
        d = DATA / "fonts_preview"
        d.mkdir(parents=True, exist_ok=True)
        f = fonts.preview({"fonts": current_fonts(), "sub_style": current_sub()}, texts, bg, d / "work",
                          d / f"cmd_{now_ts()}.jpg")
        return reply(media("photo", f, font_caption(None) + "\n\nBấm 🔤 để đổi; hoặc gõ <code>/font ket pacifico</code>. "
                           "Áp dụng cho các video ghép từ giờ.", kb(*rows)))
    except Exception as e:
        return reply(msg(font_caption(None) + f"\n⚠️ Chưa tạo được ảnh minh hoạ ({esc(str(e)[:150])}).", kb(*rows)))


def use_newest_music(cid: int, mid: int | None) -> dict:
    tracks = sorted(music_tracks(), key=lambda t: t.stat().st_mtime)
    with LOCK:
        item = DB_.get_content(cid)
    if not tracks or not item or item["status"] != "music_review":
        return reply(clear_buttons(mid))
    if is_wisdom(item["script"]):
        return reply(clear_buttons(mid), wisdom_music_step(cid, rel(tracks[-1]))["messages"])
    prepare_music(cid, rel(tracks[-1]))
    return reply(clear_buttons(mid), audio_message(cid))


def clip_mode_msg(cid: int) -> dict:
    n = len(manual().load(cid)["shots"])
    usd = float((S.raw.get("budget") or {}).get("services", {}).get("gemini_video", {}).get("usd_per_clip", 0.19))
    rows = []
    if os.getenv("GEMINI_API_KEY"):
        rows.append([(f"🤖 Tự động bằng Gemini (≈ ${usd * n:.2f})", f"pg:{cid}")])
    rows.append([("🎞 Tay – Flow kéo dài, gửi 1 video", f"ce:{cid}")])
    rows.append([("🧩 Tay – Flow clip độc lập, gửi từng clip", f"cm:{cid}")])
    note = "" if os.getenv("GEMINI_API_KEY") else "\n<i>(Tự động cần GEMINI_API_KEY trong .env.)</i>"
    return msg(f"🎬 <b>Bước 4/4 – #{cid}: tạo video {n} đoạn bằng cách nào?</b>\n"
               "• <b>Tự động:</b> hệ thống tạo clip bằng Gemini (trả phí, luôn hỏi duyệt ngân sách trước).\n"
               f"• <b>🎞 Kéo dài (miễn phí):</b> bot gửi prompt đoạn 1 + {n - 1} prompt kéo dài; bạn làm trên Flow thành "
               "1 video hoàn chỉnh và gửi lại đúng 1 video (bot không ghép).\n"
               f"• <b>🧩 Clip độc lập (miễn phí):</b> bot gửi {n} prompt riêng; bạn gửi lại {n} clip 8 giây, bot ghép."
               f"{note}", kb(*rows))


def choose_manual(cid: int, mid: int | None, mode: str = "independent") -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        m = manual().load(cid)
        if not item or not m or item["status"] != "awaiting_clips":
            return reply(clear_buttons(mid), msg(f"#{cid} không ở bước tạo clip."))
        if m.get("mode") != mode:  # switching method: clips received for the other method no longer apply
            for sh in m["shots"]:
                sh["file"], sh["tg_message_id"] = None, None
            m["unassigned"], m["full"] = [], None
        m["mode"] = mode
        manual().save(cid, m)
    return reply(clear_buttons(mid), prompt_messages(cid))


# ---------------------------------------------------------------- Google Drive: one doc with every approved script

APPROVED = ("music_review", "font_review", "image_review", "voice_review", "awaiting_clips", "rendering",
            "video_review", "publishing", "posted", "failed", "video_rejected")


def approved_doc_html() -> str:
    with LOCK:
        rows = DB_.conn.execute(f"SELECT id FROM content WHERE status IN ({','.join('?' * len(APPROVED))}) "
                                "ORDER BY id DESC", APPROVED).fetchall()
        items = [DB_.get_content(r["id"]) for r in rows]
    parts = [f"<h1>{esc(gdrive.DOC_NAME)}</h1>",
             f"<p><i>Tự động cập nhật mỗi khi duyệt kịch bản. Tổng cộng {len(items)} kịch bản, mới nhất ở trên.</i></p>"]
    for it in items:
        sc, idea = it["script"] or {}, it["idea"] or {}
        when = dt.datetime.fromtimestamp(sc.get("approved_at") or it["created_at"], TZ).strftime("%d/%m/%Y %H:%M")
        parts.append(f"<h2>#{it['id']} – {esc(sc.get('title', ''))}</h2>")
        parts.append(f"<p><b>Duyệt:</b> {when} · <b>Ngày</b> {esc(str(idea.get('day', '?')))} · "
                     f"<b>Chủ đề:</b> {esc(idea.get('theme', ''))}</p>")
        if sc.get("hook"):
            parts.append(f"<p><b>Mở đầu:</b> {esc(sc['hook'])}</p>")
        for i, s in enumerate(sc.get("scenes", []), 1):
            if s.get("visual_vi"):
                parts.append(f"<h3>Cảnh {i}: {esc(s['visual_vi'])}</h3>")
            if "lines" in s:
                lines = [f"<li><b>{esc(ln['speaker'])}</b> <i>({esc(ln.get('emotion_vi', ''))})</i>: "
                         f"“{esc(ln['text'])}”</li>" for ln in s["lines"]]
                parts.append("<ul>" + ("".join(lines) or "<li><i>(không thoại)</i></li>") + "</ul>")
            elif s.get("narration"):
                parts.append(f"<p>🗣 {esc(s['narration'])}</p>")
        a = sc.get("audio") or {}
        music = Path(a["music"]).stem if a.get("music") else ("không nhạc" if "music" in a else "")
        if music or sc.get("music_mood"):
            parts.append(f"<p><b>Nhạc nền:</b> {esc(music or '—')}"
                         + (f" ({esc(sc['music_mood'])})" if sc.get("music_mood") else "") + "</p>")
        if sc.get("lesson"):
            parts.append(f"<p><b>Thông điệp:</b> {esc(sc['lesson'])}</p>")
        if sc.get("drive_video"):
            parts.append(f"<p><b>Video:</b> <a href='{esc(sc['drive_video'])}'>{esc(sc['drive_video'])}</a></p>")
        parts.append(f"<p><b>Caption:</b> {esc(it.get('caption') or '')}</p><hr>")
    return "<html><head><meta charset='utf-8'></head><body>" + "".join(parts) + "</body></html>"


def sync_drive() -> str:
    """Upload the approved-scripts doc; returns a short note for the Telegram message (never raises)."""
    if DRIVE is None:
        return ""
    with LOCK:
        connected = DRIVE.connected()
    if not connected:
        return "\n📄 Chưa lưu Google Drive — gõ /drive để kết nối."
    try:
        link = DRIVE.save_doc(approved_doc_html())
        return f"\n📄 Đã lưu vào Google Drive: {esc(link)}" if link else "\n📄 Đã lưu vào Google Drive."
    except Exception as e:
        log.warning("Lưu Google Drive lỗi: %s", e)
        return (f"\n⚠️ Lưu Google Drive lỗi: {esc(str(e)[:200])}. Lần duyệt sau sẽ tự lưu lại toàn bộ "
                "(hoặc /drive → Đồng bộ lại).")


def upload_video_drive(cid: int, path: Path) -> str:
    """Put a freshly rendered video in Drive (TikTok Agent/Video); returns a short note (never raises)."""
    if DRIVE is None:
        return ""
    with LOCK:
        connected = DRIVE.connected()
        item = DB_.get_content(cid)
    if not connected:
        return "\n📁 Chưa lưu video lên Drive (/drive để kết nối)."
    title = re.sub(r'[\\/:*?"<>|]+', " ", (item["script"] or {}).get("title", ""))[:60].strip()
    name = f"#{cid} {title} {dt.datetime.now(TZ).strftime('%Y-%m-%d %H%M')}.mp4"
    try:
        link = DRIVE.upload_video(Path(path), name)
    except Exception as e:
        log.warning("Tải video lên Drive lỗi: %s", e)
        return f"\n⚠️ Chưa tải được video lên Drive: {esc(str(e)[:150])}"
    with LOCK:
        item = DB_.get_content(cid)
        sc = item["script"]
        sc["drive_video"] = link
        DB_.update_content(cid, script=sc)
    sync_drive()  # the script document gets the video link too
    return f"\n📁 Đã lưu video lên Drive (thư mục Video): {esc(link)}" if link else "\n📁 Đã lưu video lên Drive."


def drive_cmd() -> dict:
    if DRIVE is None:
        return reply(msg("📄 <b>Lưu kịch bản lên Google Drive chưa được bật.</b>\n\nCần điền <code>GOOGLE_CLIENT_ID</code> "
                         "và <code>GOOGLE_CLIENT_SECRET</code> (OAuth client loại <i>TVs and Limited Input devices</i>) "
                         "vào .env rồi chạy lại lệnh cài. Xem hướng dẫn trong TIEN_DO.md / HUONG_DAN.md."))
    if DRIVE.connected():
        link = DRIVE.doc_link()
        return reply(msg("📄 <b>Google Drive: đã kết nối.</b>\n" + (f"File kịch bản: {esc(link)}" if link else
                         "Chưa có file — sẽ tạo ở lần duyệt kịch bản tới (hoặc bấm Đồng bộ ngay)."),
                         kb([("📤 Đồng bộ ngay", "ds:0")], [("🔌 Ngắt kết nối", "dx:0")])))
    d = DRIVE.start_device()
    return reply(msg(f"📄 <b>Kết nối Google Drive</b>\n\n1) Mở {esc(d['url'])} trên Safari\n"
                     f"2) Nhập mã: <code>{esc(d['code'])}</code>\n3) Chọn đúng tài khoản Google → Cho phép\n"
                     f"4) Quay lại đây bấm nút dưới.\n\nMã có hiệu lực {d['minutes']} phút. Ứng dụng chỉ thấy được "
                     "thư mục và file do nó tạo ra, không đọc được các file khác trên Drive của bạn.",
                     kb([("✅ Tôi đã cho phép", "dc:0")])))


def drive_check(mid: int | None) -> dict:
    if DRIVE is None:
        return reply(clear_buttons(mid))
    st = DRIVE.poll_device()
    if st == "ok":
        return reply(clear_buttons(mid), msg("✅ Đã kết nối Google Drive. Từ giờ mỗi kịch bản được duyệt sẽ tự lưu "
                                             "vào file trên Drive." + sync_drive()))
    if st == "pending":
        return reply(msg("⏳ Google chưa xác nhận. Nhập mã trên google.com/device, bấm Cho phép, rồi bấm lại nút.",
                         kb([("✅ Tôi đã cho phép", "dc:0")])))
    return reply(clear_buttons(mid), msg("❌ Mã đã hết hạn hoặc bị từ chối. Gõ /drive để lấy mã mới."))


def _tg_download(file_id: str, dst: Path) -> None:
    token = S.telegram_bot_token
    r = httpx.get(f"{TG_API}/bot{token}/getFile", params={"file_id": file_id}, timeout=60)
    body = r.json()
    if not body.get("ok"):
        raise RuntimeError(f"Telegram getFile lỗi: {body.get('description', '')} "
                           "(bot chỉ tải được file ≤ 20MB — hãy gửi clip nhẹ hơn)")
    with httpx.stream("GET", f"{TG_API}/file/bot{token}/{body['result']['file_path']}", timeout=300) as resp:
        resp.raise_for_status()
        with dst.open("wb") as fh:
            for chunk in resp.iter_bytes():
                fh.write(chunk)


# ---------------------------------------------------------------- channel style (editable from Telegram)

def niche() -> dict:
    """Niche from config.yaml, with the style description overridden by /phongcach if the owner set one."""
    n = dict(S["niche"])
    with LOCK:
        custom = DB_.kv_get("style_reference")
    if custom and custom.get("text"):
        n["style_reference"] = custom["text"]
    return n


def style_cmd(text: str) -> dict:
    new = text.partition(" ")[2].strip()
    if new:
        if len(new) < 20:
            return reply(msg("Mô tả phong cách quá ngắn. Hãy viết cụ thể hình ảnh, giọng đọc, nhạc, chữ, độ dài…"))
        with LOCK:
            DB_.kv_set("style_reference", {"text": new[:3000], "ts": now_ts()})
        return reply(msg("✅ Đã lưu phong cách mới. Áp dụng cho kịch bản tiếp theo; gõ /kehoach để lập lại "
                         "kế hoạch theo phong cách này."))
    cur = niche().get("style_reference") or "(chưa có)"
    return reply(msg(f"🎨 <b>Phong cách kênh đang dùng:</b>\n\n{esc(cur)}\n\n"
                     "Muốn sửa: gõ <code>/phongcach</code> + mô tả mới trong cùng một tin nhắn, ví dụ:\n"
                     "<code>/phongcach Clip AI người thật, nắng chiều vàng, giọng nữ trầm ấm, nhạc piano nhẹ, "
                     "câu mở đầu 'Ai còn nhớ…', 20 giây</code>"))


# ---------------------------------------------------------------- the 6 fixed characters (look + photo + voice)

OLD_CAST_KEY = "character_refs"
CORE_KEYS = ("ong", "ba", "bo", "me", "be_trai", "be_gai")
PENDING_SLOT = "pending_photo_slot"
IMG_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
PENDING_PHOTO = "pending_photo"


def cast_items() -> list[dict]:
    return CAST.load()


def _migrate_cast() -> None:
    """Photos sent before the fixed cast existed: attach them to the matching character once."""
    with LOCK:
        old = DB_.kv_get(OLD_CAST_KEY) or {}
    if not old.get("items") or old.get("migrated"):
        return
    for it in old["items"]:
        c = CAST.find(it.get("name", "")) or CAST.find(it.get("role", ""))
        if c and not c.get("image") and it.get("look_en"):
            CAST.update(c["key"], look_en=it["look_en"], image=it.get("image", ""))
    with LOCK:
        DB_.kv_set(OLD_CAST_KEY, {**old, "migrated": True})


def _cast_index(key: str) -> int:
    return next((i for i, c in enumerate(cast_items()) if c["key"] == key), -1)


def card_text(c: dict) -> str:
    tts = c.get("tts") or {}
    return (f"🧑 <b>{esc(c['name'])}</b> – {esc(c['role'])} [NV:{esc(c['key'])}]\n\n"
            f"👀 <b>Ngoại hình:</b> <i>{esc(c['look_en'])}</i>\n"
            f"🗣 <b>Giọng (clip AI):</b> <i>{esc(c['voice_en'])}</i>\n"
            f"🎙 <b>Giọng ghép cố định:</b> {esc(VOICE_LABELS.get(tts.get('voice'), tts.get('voice', '')))} "
            f"· cao độ {esc(tts.get('pitch', '+0Hz'))} · tốc độ {esc(tts.get('rate', '+0%'))}\n"
            f"💬 <b>Cách nói:</b> {esc(c['speech_vi'])}")


def card_buttons(i: int, c: dict) -> dict:
    rows = [[("🔊 Nghe giọng", f"gp:{i}"), ("🎙 Đổi giọng", f"gv:{i}"), ("✏️ Nhập giọng", f"ge:{i}")],
            [("📷 Thay ảnh" if c.get("image") else "📷 Thêm ảnh", f"cp:{i}")]]
    if c.get("image"):
        rows[1].append(("🗑 Xoá ảnh mẫu", f"cx:{i}"))
    if c["key"] not in CORE_KEYS:
        rows.append([("❌ Xoá nhân vật này", f"cd:{i}")])
    return kb(*rows)


def card_msg(i: int, c: dict, bible: dict, extra: str = "") -> dict | list[dict]:
    img = CAST.image_path(c)
    if img:
        text = card_text(c) + extra
        if len(html.unescape(re.sub(r"<[^>]+>", "", text))) <= 1000:
            return media("photo", img, text, card_buttons(i, c))
        return [media("photo", img, f"🧑 <b>{esc(c['name'])}</b> – ảnh mẫu [NV:{esc(c['key'])}]"),
                msg(text, card_buttons(i, c))]
    tip = ("\n\n⚠️ <b>Chưa có ảnh mẫu</b> → clip dễ lệch mặt. Tạo ảnh: dán prompt dưới vào Google Flow (chế độ "
           f"<i>ảnh</i>) hoặc Gemini, lưu ảnh đẹp nhất, rồi gửi vào đây với chú thích <code>{esc(c['name'])}</code>:\n"
           f"<code>{esc(series.portrait_prompt(bible, c))}</code>")
    return msg(card_text(c) + extra + tip, card_buttons(i, c))


MODERN_RX = re.compile(r"^\s*(?:2|chủ đề 2|chu de 2|cd2)\s*[-:·.]?\s+", re.I)
MODERN_RX2 = re.compile(r"\s*[-–(]?\s*\b(?:hiện đại|hien dai|ngày nay|ngay nay)\b\s*\)?", re.I)


def modern_card_msg(c: dict) -> dict:
    """Card of a character's present-day version (topic 2): reply to it to edit, reply with a photo to set the photo."""
    mc = modern_char(c)
    text = (f"🏙 <b>{esc(mc['name'])} – phiên bản hiện đại</b> (chủ đề 2) [NV2:{esc(c['key'])}]\n\n"
            f"🎭 <b>Vai:</b> {esc(mc['role'])}\n"
            f"👀 <b>Ngoại hình + trang phục:</b> <i>{esc(mc['look_en'])}</i>\n"
            f"💬 <b>Cách nói:</b> {esc(mc['speech_vi'])}\n"
            f"🎙 <b>Giọng:</b> giống bản gốc (/giong)")
    img = CAST.image_path(mc)
    if img and len(html.unescape(re.sub(r"<[^>]+>", "", text))) <= 1000:
        return media("photo", img, text)
    if not img:
        text += ("\n\n⚠️ <b>Chưa có ảnh mẫu hiện đại</b> (chủ đề 2 không dùng ảnh thời xưa để khỏi lẫn quần áo cũ). "
                 "Dán prompt dưới vào Google Flow (chế độ ảnh) hoặc Gemini, rồi gửi ảnh vào đây với chú thích "
                 f"<code>2 {esc(mc['name'])}</code>:\n<code>{esc(series.portrait_prompt(family_bible(), mc))}</code>")
    return msg(text)


def edit_modern(key: str, text: str) -> dict:
    c = CAST.get(key)
    if not c:
        return reply(msg("Không tìm thấy nhân vật này. Gõ /nhanvat 2."))
    f = parse_edit(text)
    fields = {k: v for k, v in f.items() if k in ("role", "look_en", "speech_vi")}
    if not fields:
        return reply(msg("Để sửa phiên bản hiện đại, trả lời thẻ với từng dòng dạng:\n<code>Vai: …\nNgoại hình: …\n"
                         "Cách nói: …</code>\n(Tên và giọng dùng chung với bản gốc: sửa ở /nhanvat và /giong.)"))
    c = CAST.update(key, modern={**(c.get("modern") or {}), **fields})
    return reply(msg("✅ Đã lưu phiên bản hiện đại. Kịch bản chủ đề 2 từ giờ dùng mô tả này."), modern_card_msg(c))


def receive_photo(body: dict) -> dict:
    if int(body.get("file_size") or 0) > 20 * 1024 * 1024:
        return reply(msg("⚠️ Ảnh lớn hơn 20 MB, bot không tải được. Hãy gửi ảnh nhẹ hơn."))
    ext = {"image/png": ".png", "image/webp": ".webp"}.get(str(body.get("mime_type") or ""), ".jpg")
    d = DATA / "characters"
    d.mkdir(parents=True, exist_ok=True)
    dst = d / f"nv_{now_ts()}_{secrets.token_hex(3)}{ext}"
    _tg_download(str(body["file_id"]), dst)
    caption = str(body.get("caption") or "").strip()[:300]
    if m := re.search(r"\[ANH:(\d+)\]", str(body.get("reply_to_text") or "")):
        return wisdom_owner_image(int(m.group(1)), dst)
    tag2 = re.search(r"\[NV2:([\w-]+)\]", str(body.get("reply_to_text") or ""))
    mcap = MODERN_RX.match(caption) or MODERN_RX2.search(caption)
    if tag2 or mcap:  # photo of a character's present-day version (topic 2)
        c = CAST.get(tag2.group(1)) if tag2 else CAST.find(MODERN_RX2.sub("", MODERN_RX.sub("", caption)).strip())
        if not c:
            return reply(msg("Ảnh hiện đại của nhân vật nào? Gửi lại với chú thích vd <code>2 Bà</code> hoặc "
                             "<code>Bà hiện đại</code>."))
        return reply(msg(f"⏳ Đang đọc ảnh <b>{esc(c['name'])} – phiên bản hiện đại</b> (chủ đề 2)…"),
                     next_step={"action": "photo", "path": rel(dst), "caption": caption, "key": f"m:{c['key']}"})
    tag = re.search(r"\[NV:([\w-]+)\]", str(body.get("reply_to_text") or ""))
    c = CAST.get(tag.group(1)) if tag else None
    c = c or CAST.find(caption)
    if not c:  # "📷 Thay ảnh" pressed in the last 15 minutes
        with LOCK:
            slot = DB_.kv_get(PENDING_SLOT) or {}
            if slot.get("key") and now_ts() - int(slot.get("ts", 0)) < 900:
                c = CAST.get(slot["key"])
                DB_.kv_set(PENDING_SLOT, {})
    if not c:
        with LOCK:
            DB_.kv_set(PENDING_PHOTO, {"path": rel(dst), "caption": caption, "ts": now_ts()})
        items = cast_items()
        rows = [[(items[k]["name"], f"cs:{k}") for k in range(j, min(j + 3, len(items)))] for j in range(0, len(items), 3)]
        new_name = _split_name(caption)[0]
        rows.append([(f"➕ Nhân vật mới: {new_name}" if new_name else "➕ Nhân vật mới", "cn:0")])
        return reply(msg("🧑‍🎨 Ảnh này là của nhân vật nào? Hoặc thêm thành <b>nhân vật mới</b>"
                         + ("" if new_name else " (gửi lại ảnh kèm chú thích <code>Tên - vai</code>, vd "
                            "<code>Cô Lan - cô giáo chủ nhiệm</code>)") + ".", kb(*rows)))
    return reply(msg(f"⏳ Đang đọc ảnh mẫu của <b>{esc(c['name'])}</b> (khoảng 30 giây)…"),
                 next_step={"action": "photo", "path": rel(dst), "caption": caption, "key": c["key"]})


def _split_name(caption: str) -> tuple[str, str]:
    """'Cô Lan - cô giáo chủ nhiệm' → ('Cô Lan', 'cô giáo chủ nhiệm')"""
    parts = re.split(r"\s*[-–:]\s*", (caption or "").strip(), maxsplit=1)
    name = parts[0].strip()[:40]
    role = parts[1].strip()[:200] if len(parts) > 1 else ""
    return name, role


def ask_photo_for(i: int, mid: int | None) -> dict:
    items = cast_items()
    if not 0 <= i < len(items):
        return reply()
    with LOCK:
        DB_.kv_set(PENDING_SLOT, {"key": items[i]["key"], "ts": now_ts()})
    return reply(msg(f"📷 Gửi ảnh mới cho <b>{esc(items[i]['name'])}</b> ngay bây giờ (trong 15 phút, không cần chú "
                     "thích). Bot sẽ thay ảnh mẫu và mô tả lại ngoại hình theo ảnh."))


def new_from_photo(mid: int | None) -> dict:
    with LOCK:
        pend = DB_.kv_get(PENDING_PHOTO) or {}
    name, _ = _split_name(pend.get("caption", ""))
    if not pend.get("path"):
        return reply(clear_buttons(mid), msg("Không còn ảnh chờ. Gửi lại ảnh kèm chú thích <code>Tên - vai</code>."))
    if not name:
        return reply(clear_buttons(mid), msg("Để thêm nhân vật mới, gửi lại ảnh kèm chú thích <code>Tên - vai</code>, "
                                             "vd <code>Cô Lan - cô giáo chủ nhiệm</code>."))
    with LOCK:
        DB_.kv_set(PENDING_PHOTO, {})
    return reply(clear_buttons(mid), msg(f"⏳ Đang tạo nhân vật mới <b>{esc(name)}</b> từ ảnh…"),
                 next_step={"action": "photo", "path": pend["path"], "caption": pend.get("caption", ""), "key": "new"})


def add_cast_cmd(text: str) -> dict:
    arg = text.partition(" ")[2].strip()
    name, role = _split_name(arg)
    if not name:
        return reply(msg("➕ <b>Thêm nhân vật mới</b>\n\n• Có ảnh: gửi ảnh vào đây, chú thích <code>Tên - vai</code>, vd "
                         "<code>Cô Lan - cô giáo chủ nhiệm, hiền</code> → bấm <b>➕ Nhân vật mới</b>.\n"
                         "• Chưa có ảnh: gõ <code>/themnv Cô Lan - cô giáo chủ nhiệm, hiền</code> → bot viết mô tả "
                         "ngoại hình + giọng, kèm prompt để bạn tạo ảnh rồi gửi lại."))
    if CAST.find(name) and norm_name(CAST.find(name)["name"]) == norm_name(name):
        return reply(msg(f"Đã có nhân vật tên {esc(name)}. Gõ /nhanvat để sửa."))
    return reply(msg(f"⏳ Đang tạo nhân vật <b>{esc(name)}</b>…"),
                 next_step={"action": "newcast", "name": name, "role": role})


def norm_name(s: str) -> str:
    return " ".join(str(s or "").lower().split())


def _new_cast_item(name: str, role: str, ch) -> dict:
    fb = (S.raw.get("voice") or {}).get("fallback") or {}
    vt = ch.voice_type if ch.voice_type in fb else "female"
    return {"name": name, "role": role or ch.role, "aliases": [], "look_en": ch.look_en, "voice_en": ch.voice_en,
            "speech_vi": "", "voice_type": vt, "tts": dict(fb.get(vt) or {})}


def create_cast(name: str, role: str) -> dict:
    est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_fix_usd", 0.03))
    with LOCK:
        BUDGET.ensure("claude", est, "Viết mô tả cố định cho nhân vật mới.",
                      resume={"action": "newcast", "name": name, "role": role})
    b = fix_bible({})
    ch = series.invent_character(name, role, b.get("era") or "Việt Nam thập niên 1990", b.get("style_en", ""))
    c = CAST.add(_new_cast_item(name, role, ch))
    return reply(msg(f"✅ Đã thêm <b>{esc(c['name'])}</b>. Kịch bản từ giờ có thể dùng nhân vật này (kế hoạch mới "
                     "/kehoach sẽ đưa vào lịch)."), card_msg(_cast_index(c["key"]), c, b))


def delete_cast_char(i: int, mid: int | None, confirm: bool) -> dict:
    items = cast_items()
    if not 0 <= i < len(items) or items[i]["key"] in CORE_KEYS:
        return reply(clear_buttons(mid), msg("Không xoá được (6 nhân vật chính luôn giữ lại; chỉ sửa được)."))
    c = items[i]
    if not confirm:
        return reply(msg(f"Xoá hẳn nhân vật <b>{esc(c['name'])}</b>? Kịch bản đã viết vẫn giữ nguyên.",
                         kb([("❌ Xoá", f"cy:{i}"), ("Giữ lại", "nop:0")])))
    CAST.remove(c["key"])
    return reply(clear_buttons(mid), msg(f"🗑 Đã xoá nhân vật {esc(c['name'])}."))


def choose_photo_slot(i: int, mid: int | None) -> dict:
    with LOCK:
        pend = DB_.kv_get(PENDING_PHOTO) or {}
    items = cast_items()
    if not pend.get("path") or not 0 <= i < len(items):
        return reply(clear_buttons(mid), msg("Không còn ảnh chờ gán. Gửi lại ảnh kèm chú thích tên nhân vật."))
    with LOCK:
        DB_.kv_set(PENDING_PHOTO, {})
    return reply(clear_buttons(mid), msg(f"⏳ Đang đọc ảnh mẫu của <b>{esc(items[i]['name'])}</b>…"),
                 next_step={"action": "photo", "path": pend["path"], "caption": pend.get("caption", ""),
                            "key": items[i]["key"]})


def describe_photo(path: str, caption: str, key: str = "") -> dict:
    p = (DATA / str(path)).resolve()
    if not p.is_relative_to(DATA) or not p.is_file():
        return reply(msg("⚠️ Không tìm thấy ảnh vừa gửi, hãy gửi lại."))
    if key.startswith("m:"):
        return describe_modern_photo(p, path, caption, key[2:])
    new = key == "new"
    c = None if new else (CAST.get(key) or CAST.find(caption))
    if not c and not new:
        return reply(msg("⚠️ Không rõ ảnh của nhân vật nào. Gửi lại ảnh kèm chú thích tên, vd <code>Ông</code>."))
    est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_image_usd", 0.05))
    with LOCK:
        BUDGET.ensure("claude", est, "Đọc ảnh nhân vật để viết mô tả cố định.",
                      resume={"action": "photo", "path": path, "caption": caption, "key": key if new else c["key"]})
    era = fix_bible({}).get("era") or "Việt Nam thập niên 1990"
    if new:
        name, role = _split_name(caption)
        ch = series.describe_character(p.read_bytes(), IMG_TYPES.get(p.suffix.lower(), "image/jpeg"), caption, era,
                                       who=f"{name} – {role or 'nhân vật mới'}")
        c = CAST.add({**_new_cast_item(name, role, ch), "image": rel(p)})
        return reply(card_msg(_cast_index(c["key"]), c, fix_bible({}),
                              "\n\n✅ Đã thêm nhân vật mới. Kịch bản từ giờ có thể dùng nhân vật này."))
    ch = series.describe_character(p.read_bytes(), IMG_TYPES.get(p.suffix.lower(), "image/jpeg"), caption, era,
                                   who=f"{c['name']} – {c['role']}")
    had = bool(c.get("image"))
    c = CAST.update(c["key"], look_en=ch.look_en, image=rel(p))
    note = ("\n\n✅ Đã lưu ảnh mẫu" + (" (thay ảnh cũ)" if had else "") + ". Từ giờ <b>mọi kịch bản và prompt clip</b> "
            "dùng đúng mô tả này; ảnh được gửi kèm khi tạo clip tự động và gửi để bạn thêm vào <i>Ingredients</i> khi "
            "tạo tay trên Flow. Sai chỗ nào: <b>Trả lời</b> tin này, gõ vd <code>Ngoại hình: ...</code>")
    return reply(card_msg(_cast_index(c["key"]), c, fix_bible({}), note))


def describe_modern_photo(p: Path, path: str, caption: str, key: str) -> dict:
    c = CAST.get(key)
    if not c:
        return reply(msg("⚠️ Không rõ ảnh của nhân vật nào. Gửi lại với chú thích vd <code>2 Bà</code>."))
    est = float(((S.raw.get("budget") or {}).get("services", {}).get("claude", {})).get("est_image_usd", 0.05))
    with LOCK:
        BUDGET.ensure("claude", est, "Đọc ảnh nhân vật (phiên bản hiện đại).",
                      resume={"action": "photo", "path": path, "caption": caption, "key": f"m:{key}"})
    mc = modern_char(c)
    ch = series.describe_character(p.read_bytes(), IMG_TYPES.get(p.suffix.lower(), "image/jpeg"), caption,
                                   family_bible().get("era", ""), who=f"{mc['name']} – {mc['role']} (ngày nay)")
    c = CAST.update(key, modern={**(c.get("modern") or {}), "look_en": ch.look_en, "image": rel(p)})
    return reply(msg(f"✅ Đã lưu ảnh mẫu hiện đại của <b>{esc(c['name'])}</b>. Kịch bản và prompt clip chủ đề 2 dùng "
                     "ảnh và mô tả này; chủ đề 1 vẫn dùng ảnh cũ."), modern_card_msg(c))


def edit_cast(key: str, text: str) -> dict:
    c = CAST.get(key)
    if not c:
        return reply(msg("Không tìm thấy nhân vật này (có thể đã đổi trong data/nhan_vat.yaml). Gõ /nhanvat."))
    fields = parse_edit(text)
    if not fields and parse_voice(text, c["tts"]):
        return apply_voice(key, text)
    if not fields:
        return reply(msg("Để sửa, trả lời thẻ nhân vật với từng dòng dạng:\n<code>Tên: Bé Na\nVai: em út, hồn nhiên\n"
                         "Ngoại hình: little girl, short bob hair, red shirt…\nGiọng: sweet little girl voice…\n"
                         "Cách nói: xưng 'con', gọi anh là 'anh Tí'</code>\n"
                         "(Ngoại hình và Giọng nên viết tiếng Anh. Hoặc gửi ảnh mẫu để bot tự mô tả.)"))
    c = CAST.update(key, **fields)
    return reply(msg("✅ Đã cập nhật. Áp dụng cho kịch bản và prompt từ giờ."), card_msg(_cast_index(key), c, fix_bible({})))


def delete_cast_image(i: int, mid: int | None) -> dict:
    items = cast_items()
    if not 0 <= i < len(items):
        return reply(clear_buttons(mid))
    CAST.update(items[i]["key"], image="")
    return reply(clear_buttons(mid), msg(f"🗑 Đã bỏ ảnh mẫu của {esc(items[i]['name'])} (mô tả ngoại hình giữ nguyên). "
                                         "Gửi ảnh mới kèm chú thích tên để thay."))


# ---------------------------------------------------------------- fixed voices (/giong)

def voice_mode() -> str:
    with LOCK:
        kv = DB_.kv_get("dialogue_voice") or {}
    saved = kv.get("mode") if kv.get("v") == 3 else None  # choices saved before 20/11 are ignored
    m = saved or (S.raw.get("voice") or {}).get("dialogue_voice") or "match"
    return m if m in ("fixed", "clip", "match") else "match"


def voice_presets() -> list[dict]:
    fb = (S.raw.get("voice") or {}).get("fallback") or {}
    out = [dict(v) for v in fb.values() if isinstance(v, dict) and v.get("voice")]
    return out or [{"voice": "vi-VN-HoaiMyNeural", "pitch": "+0Hz", "rate": "+0%"}]


def voice_cmd() -> dict:
    mode = voice_mode()
    lines = ["🎙 <b>Giọng thoại khi ghép video</b>", "",
             {"match": "✅ <b>Khớp giọng nhân vật</b> (đang dùng, khuyên dùng): giữ giọng thật trong clip, nhưng bot đo "
                       "cao độ + âm lượng từng câu và kéo về <b>giọng chuẩn</b> của mỗi nhân vật — cùng một người thì "
                       "cùng một giọng ở mọi clip (tốc độ nói giữ nguyên).",
              "clip": "✅ <b>Giữ nguyên âm thanh clip</b> (đang dùng): y như từng clip Flow/Gemini, không chỉnh — giọng "
                      "một nhân vật có thể khác nhau giữa các clip.",
              "fixed": "✅ <b>Giọng cố định (máy)</b> (đang dùng): bot THAY tiếng trong clip bằng giọng máy riêng của "
                       "từng nhân vật (giống hệt nhau, nhưng kém tự nhiên)."}[mode], "",
             "Giọng từng nhân vật (bấm để nghe; dưới bản nghe có nút ✏️ để <b>nhập cao độ/tốc độ</b>). Nhập nhanh: "
             "<code>/giong Ông pitch -10 rate -5</code> hoặc <code>/giong Bé Na cao hơn</code>:"]
    lines += [f"• <b>{esc(c['name'])}</b>: {esc(VOICE_LABELS.get(c['tts']['voice'], c['tts']['voice']))} "
              f"{esc(c['tts']['pitch'])} {esc(c['tts']['rate'])}" for c in cast_items()]
    refs = voice_refs()
    if refs:
        lines += ["", "🎯 <b>Giọng chuẩn đã học</b> (từ video đầu tiên): " +
                  ", ".join(f"{esc(k)} {v['f0']:.0f} Hz" for k, v in refs.items())]
    rows = [[(("🔘 " if mode == "match" else "") + "Khớp giọng nhân vật", "gm:3")],
            [(("🔘 " if mode == "clip" else "") + "Giữ nguyên clip", "gm:2"),
             (("🔘 " if mode == "fixed" else "") + "Giọng cố định (máy)", "gm:1")]]
    if refs:
        rows.append([("♻️ Học lại giọng chuẩn ở video tới", "gr:0")])
    items = cast_items()
    rows += [[(f"🔊 {items[k]['name']}", f"gp:{k}") for k in range(j, min(j + 3, len(items)))]
             for j in range(0, len(items), 3)]
    return reply(msg("\n".join(lines), kb(*rows)))


VOICE_EDIT = "pending_voice_edit"
VOICE_HELP = ("Gõ yêu cầu, ví dụ:\n"
              "• <code>pitch -10 rate +5</code> (hoặc <code>cao độ -10 tốc độ 5</code>, hoặc chỉ <code>-10 5</code>)\n"
              "• <code>trầm hơn</code>, <code>cao hơn nhiều</code>, <code>nhanh hơn</code>, <code>chậm hơn</code> "
              "(mỗi lần 5, \"nhiều\" = 10)\n"
              "• <code>giọng nam</code> / <code>giọng nữ</code> (đổi giọng gốc)\n"
              "Cao độ (pitch) tính bằng Hz: âm = trầm, dương = cao (−100…+100). Tốc độ (rate) tính bằng %: "
              "âm = chậm, dương = nhanh (−50…+100).")


def ask_voice_edit(i: int) -> dict:
    items = cast_items()
    if not 0 <= i < len(items):
        return reply()
    c = items[i]
    with LOCK:
        DB_.kv_set(VOICE_EDIT, {"key": c["key"], "ts": now_ts()})
    t = c["tts"]
    return reply(msg(f"✏️ <b>Chỉnh giọng {esc(c['name'])}</b> [GIONG:{esc(c['key'])}]\n"
                     f"Hiện tại: {esc(VOICE_LABELS.get(t['voice'], t['voice']))} · cao độ <b>{esc(t['pitch'])}</b> · "
                     f"tốc độ <b>{esc(t['rate'])}</b>\n\n{VOICE_HELP}\n\nGõ ngay tin tiếp theo (trong 10 phút), hoặc "
                     "<b>Trả lời</b> tin này."))


def apply_voice(key: str, text: str) -> dict:
    c = CAST.get(key)
    if not c:
        return reply(msg("Không tìm thấy nhân vật này. Gõ /giong."))
    got = parse_voice(text, c["tts"])
    if not got:
        return reply(msg(f"🤔 Chưa hiểu yêu cầu giọng cho {esc(c['name'])}.\n\n{VOICE_HELP}"))
    new, notes = got
    CAST.update(key, tts=new)
    head = msg(f"✅ <b>{esc(c['name'])}</b>: " + (esc("; ".join(notes)) if notes else "giữ nguyên")
               + ". Áp dụng cho bản nghe thử và video ghép từ giờ. Nghe thử bên dưới; muốn chỉnh tiếp cứ gõ tiếp "
               "(vd <code>trầm hơn</code>).")
    with LOCK:
        DB_.kv_set(VOICE_EDIT, {"key": key, "ts": now_ts()})  # keep fine-tuning without pressing again
    return reply(head, *voice_sample(_cast_index(key))["messages"])


def voice_cmd_text(text: str) -> dict:
    """/giong → menu; /giong Ông pitch -10 rate +5 → set directly."""
    arg = text.partition(" ")[2].strip()
    if not arg:
        return voice_cmd()
    m = re.search(r"(?:pitch|rate|cao|tốc|toc|trầm|tram|nhanh|chậm|cham|thấp|thap|giọng|giong|[+-]?\d)", arg, re.I)
    name = arg[:m.start()].strip(" :,-") if m else arg
    c = CAST.find(name) if name else None
    if not c:
        return reply(msg("Ghi tên nhân vật trước yêu cầu, ví dụ <code>/giong Ông pitch -10 rate -5</code> hoặc "
                         "<code>/giong Bé Na cao hơn</code>."))
    if not m:
        return ask_voice_edit(_cast_index(c["key"]))
    return apply_voice(c["key"], arg[m.start():])


def pending_voice_text(text: str) -> dict | None:
    with LOCK:
        pv = DB_.kv_get(VOICE_EDIT) or {}
    if pv.get("key") and now_ts() - int(pv.get("ts", 0)) < 600 and not text.startswith("/"):
        c = CAST.get(pv["key"])
        if c and parse_voice(text, c["tts"]):
            return apply_voice(pv["key"], text)
    return None


VOICE_REFS = "voice_refs"


def voice_refs() -> dict:
    with LOCK:
        return (DB_.kv_get(VOICE_REFS) or {}).get("refs") or {}


def reset_voice_refs(mid: int | None) -> dict:
    with LOCK:
        DB_.kv_set(VOICE_REFS, {})
    return reply(clear_buttons(mid), msg("♻️ Đã xoá giọng chuẩn. Video ghép tiếp theo sẽ học lại giọng chuẩn cho từng "
                                         "nhân vật (từ chính video đó)."))


def set_voice_mode(n: int, mid: int | None) -> dict:
    with LOCK:
        DB_.kv_set("dialogue_voice", {"mode": {1: "fixed", 2: "clip", 3: "match"}.get(n, "match"), "v": 3})
    return reply(clear_buttons(mid), *voice_cmd()["messages"])


def voice_sample(i: int) -> dict:
    items = cast_items()
    if not 0 <= i < len(items):
        return reply()
    c = items[i]
    d = DATA / "audio" / "samples"
    d.mkdir(parents=True, exist_ok=True)
    tts = c["tts"]
    f = d / f"{c['key']}_{hashlib.sha1(json.dumps(tts, sort_keys=True).encode()).hexdigest()[:8]}.mp3"
    if not f.is_file():
        text = SAMPLE_LINES.get(c.get("voice_type"), "Ngày xưa ấy mà, cả nhà mình vui lắm.")
        dialogue.tts_line(text, tts, f)
    return reply(media("audio", f, f"🔊 Giọng cố định của <b>{esc(c['name'])}</b> [GIONG:{esc(c['key'])}]\n"
                                   f"{esc(VOICE_LABELS.get(tts['voice'], tts['voice']))} · cao độ {esc(tts['pitch'])} · "
                                   f"tốc độ {esc(tts['rate'])}\nMuốn chỉnh: <b>Trả lời</b> tin này, vd "
                                   "<code>pitch -10 rate +5</code> hoặc <code>trầm hơn</code>",
                       kb([("✏️ Nhập giọng", f"ge:{i}"), ("🎙 Giọng gợi ý khác", f"gv:{i}")])))


SAMPLE_LINES = {"old_male": "Ngày xưa ấy mà, ông cũng thả diều ngoài đê suốt buổi chiều đấy cháu ạ.",
                "old_female": "Cháu ăn từ từ thôi, bà để phần cháu cả rồi.",
                "male": "Con trai bố hôm nay giỏi thế, mai bố dẫn đi chợ phiên nhé.",
                "female": "Con rửa tay đi rồi vào ăn cơm, cả nhà đợi đấy.",
                "boy": "Ơ hay quá! Na ơi ra đây xem anh làm cái này này!",
                "girl": "Thật á? Bà ơi, sao ngày xưa bà lại biết làm cái đấy ạ?"}


def cycle_voice(i: int, mid: int | None) -> dict:
    items = cast_items()
    if not 0 <= i < len(items):
        return reply()
    presets = voice_presets()
    cur = items[i]["tts"]
    idx = next((k for k, p in enumerate(presets) if p == cur), -1)
    CAST.update(items[i]["key"], tts=presets[(idx + 1) % len(presets)])
    return reply(clear_buttons(mid), *voice_sample(i)["messages"])


# ---------------------------------------------------------------- background music library

MUSIC_EXT = (".mp3", ".m4a", ".aac", ".ogg", ".wav")


def music_dir() -> Path:
    d = DATA / str(S.raw.get("video", {}).get("music_dir") or "music")
    d.mkdir(parents=True, exist_ok=True)
    return d


def music_tracks() -> list[Path]:
    return sorted(p for p in music_dir().iterdir() if p.is_file() and p.suffix.lower() in MUSIC_EXT)


def pick_music(cid: int) -> str:
    """Fixed track from config if set, else rotate through the library (one track per video)."""
    fixed = str(S.raw.get("video", {}).get("background_music") or "")
    if fixed and Path(fixed).exists():
        return fixed
    tracks = music_tracks()
    return str(tracks[cid % len(tracks)]) if tracks else ""


def _safe_name(name: str, ext: str) -> str:
    stem = Path(name).stem.replace("đ", "d").replace("Đ", "D")
    stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:40] or f"nhac_{now_ts()}"
    return stem + ext


def receive_audio(body: dict) -> dict:
    if is_voice_sample(body):
        return receive_voice_sample(body)
    size = int(body.get("file_size") or 0)
    if size > 20 * 1024 * 1024:
        return reply(msg("⚠️ File nhạc lớn hơn 20 MB, bot không tải được. Hãy gửi bản mp3 nhẹ hơn."))
    name = str(body.get("file_name") or "")
    ext = Path(name).suffix.lower()
    if ext not in MUSIC_EXT:
        ext = {"audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac", "audio/ogg": ".ogg",
               "audio/wav": ".wav", "audio/x-wav": ".wav"}.get(str(body.get("mime_type") or ""), ".mp3")
    dst = music_dir() / _safe_name(name or str(body.get("title") or ""), ext)
    _tg_download(str(body["file_id"]), dst)
    try:
        ok = video._duration(dst) > 0
    except Exception:
        ok = False
    if not ok:
        dst.unlink(missing_ok=True)
        return reply(msg("⚠️ Không đọc được file nhạc này. Hãy gửi file mp3 hoặc m4a."))
    cid = music_target(str(body.get("reply_to_text") or ""))
    if cid:
        return apply_track(cid, rel(dst), f"🎵 Đã thêm <b>{esc(dst.name)}</b> vào thư viện và dùng cho video #{cid}.")
    return reply(msg(f"🎵 Đã thêm nhạc nền <b>{esc(dst.name)}</b>."), music_list())


MUSIC_STEPS = ("music_review", "script_review", "image_review", "font_review", "voice_review")


def music_target(ref: str) -> int | None:
    """Which video an uploaded track is for: the one replied to, else the one waiting for its music, else a topic-3
    video still before its music step."""
    with LOCK:
        m = re.search(r"\[(?:NHAC|SUA|CHU|ANH):(\d+)", ref) or re.search(r"#(\d+)", ref)
        if m:
            it = DB_.get_content(int(m.group(1)))
            if it and it["status"] in MUSIC_STEPS:
                return it["id"]
        r = DB_.conn.execute("SELECT id FROM content WHERE status='music_review' ORDER BY id DESC LIMIT 1").fetchone()
        if r:
            return r["id"]
        for r in DB_.conn.execute("SELECT id FROM content WHERE status IN ('script_review','image_review','font_review',"
                                  "'voice_review') ORDER BY id DESC LIMIT 5").fetchall():
            if is_wisdom(DB_.get_content(r["id"])["script"]):
                return r["id"]
    return None


def apply_track(cid: int, track: str, head: str = "") -> dict:
    """Use `track` (path relative to DATA, "" = no music) for video cid: preview right away at the music step,
    otherwise remembered for its music step."""
    with LOCK:
        item = DB_.get_content(cid)
    if not item or item["status"] not in MUSIC_STEPS:
        return reply(msg(head or f"#{cid} không còn chọn nhạc được."))
    pre = [msg(head)] if head else []
    if item["status"] == "music_review":
        if is_wisdom(item["script"]):
            return reply(*pre, wisdom_music_step(cid, track or "none")["messages"])
        prepare_music(cid, track)
        return reply(*pre, audio_message(cid) or msg("⚠️ Chưa tạo được bản nghe thử."))
    with LOCK:
        sc = DB_.get_content(cid)["script"]
        sc.setdefault("audio", {})["music"] = track
        DB_.update_content(cid, script=sc)
    return reply(*pre, msg(f"🎵 #{cid} sẽ dùng bài này ở bước duyệt nhạc nền."))


def music_choices_msg(cid: int) -> dict:
    tracks = music_tracks()
    if not tracks:
        return msg(f"🎵 Thư viện nhạc đang trống. Gửi file mp3/m4a (trả lời tin này) để dùng cho #{cid}. [NHAC:{cid}]")
    rows = [[(f"🎵 {t.stem[:30]}", f"mc:{cid * 100 + i}")] for i, t in enumerate(tracks[:30])]
    rows.append([("🔇 Không nhạc", f"mc:{cid * 100 + 99}")])
    return msg(f"📚 <b>#{cid} · Chọn nhạc nền</b> [NHAC:{cid}] — bấm một bài để nghe thử với video. Muốn bài mới: gửi file "
               "mp3 (không bản quyền) trả lời tin này.", kb(*rows))


def upload_music_prompt(cid: int) -> dict:
    return msg(f"📤 <b>#{cid} · Tải nhạc nền mới</b> [NHAC:{cid}]\n<b>Trả lời (Reply) tin này</b> bằng file nhạc (mp3/m4a, "
               "dưới 20 MB, đính kèm dạng tệp hoặc âm thanh). Bot thêm vào thư viện và ghép thử với video ngay.\n"
               "Chỉ dùng nhạc <b>không bản quyền</b> (YouTube Audio Library, Pixabay Music…).")


def choose_track(n: int, mid: int | None) -> dict:
    cid, i = divmod(n, 100)
    if i == 99:
        return reply(clear_buttons(mid), apply_track(cid, "")["messages"])
    tracks = music_tracks()
    if not 0 <= i < len(tracks):
        return reply(clear_buttons(mid), music_choices_msg(cid))
    return reply(clear_buttons(mid), apply_track(cid, rel(tracks[i]))["messages"])


def music_list() -> dict:
    tracks = music_tracks()
    if not tracks:
        return msg("🎵 <b>Thư viện nhạc nền đang trống</b> (thư mục data/music trên VPS chưa có file nào).\n\n"
                   "Nếu bạn đã gửi file mà bot <b>không trả lời \"🎵 Đã thêm nhạc nền\"</b>: hãy chạy lệnh cập nhật VPS "
                   "rồi gửi lại file.\n\nGửi file nhạc (mp3/m4a, dưới 20 MB) vào đây để thêm. "
                   "Chỉ dùng nhạc <b>không bản quyền</b> (YouTube Audio Library, Pixabay Music…). "
                   "Mỗi video sẽ tự xoay vòng một bài, nhạc tự nhỏ lại khi nhân vật nói.")
    lines = ["🎵 <b>Thư viện nhạc nền</b> (mỗi video xoay vòng 1 bài):"]
    lines += [f"{i + 1}. {esc(t.name)}" for i, t in enumerate(tracks)]
    lines += ["", "Gửi thêm file nhạc để bổ sung. Bấm nút để xoá bài không dùng."]
    rows = [[(f"🗑 Xoá {i + 1}. {t.stem[:24]}", f"mx:{i}")] for i, t in enumerate(tracks[:20])]
    return msg("\n".join(lines), kb(*rows))


def delete_music(i: int, mid: int | None) -> dict:
    tracks = music_tracks()
    if not 0 <= i < len(tracks):
        return reply(clear_buttons(mid), music_list())
    name = tracks[i].name
    tracks[i].unlink(missing_ok=True)
    return reply(clear_buttons(mid), msg(f"🗑 Đã xoá {esc(name)}."), music_list())


def last_frame(src: Path, dst: Path) -> Path | None:
    p = subprocess.run(["ffmpeg", "-y", "-v", "error", "-sseof", "-0.15", "-i", str(src), "-frames:v", "1",
                        "-q:v", "3", str(dst)], capture_output=True)
    return dst if p.returncode == 0 and dst.exists() else None


def receive_clip(body: dict) -> dict:
    ref = body.get("reply_to_text") or ""
    m_id = re.search(r"#(\d+)", ref)
    with LOCK:
        if m_id:
            cid = int(m_id.group(1))
        else:
            r = DB_.conn.execute("SELECT id FROM content WHERE status='awaiting_clips' ORDER BY id DESC LIMIT 1").fetchone()
            if not r:
                return reply(msg("Mình chưa có video nào đang chờ clip. Hãy duyệt một kịch bản trước nhé."))
            cid = r["id"]
        item = DB_.get_content(cid)
        if not item or item["status"] != "awaiting_clips":
            return reply(msg(f"Video #{cid} không ở bước chờ clip."))
    src = manual()
    folder = src.manifest_path(cid).parent
    dst = folder / f"in_{body.get('message_id', now_ts())}.mp4"
    _tg_download(body["file_id"], dst)

    with LOCK:
        m = src.load(cid)
        extend = m.get("mode") == "extend" or (not m.get("mode") and "video kéo dài" in ref)
        if extend:  # ONE finished Extend video: nothing to collect or join
            m["mode"], m["full"] = "extend", str(dst)
            src.save(cid, m)
            DB_.update_content(cid, status="rendering")
    if extend:
        return reply(msg(f"📥 Đã nhận video kéo dài cho #{cid}. ⏳ Đang thêm nhạc nền, phụ đề, ảnh bìa, câu kết "
                         "(không cắt, không ghép)…"), next_step={"action": "render", "id": cid})

    scene = None
    m_sc = re.search(r"Cảnh (\d+)", ref) or re.match(r"\s*(?:cảnh|canh|c)?\s*(\d)\b", body.get("caption") or "", re.I)
    if m_sc:
        scene = int(m_sc.group(1))
    with LOCK:
        m = src.load(cid)
        n = len(m["shots"])
        if scene and 1 <= scene <= n:
            m["shots"][scene - 1]["file"] = str(dst)
            m["shots"][scene - 1]["tg_message_id"] = body.get("message_id")
        else:
            scene = None
            m.setdefault("unassigned", []).append({"message_id": body.get("message_id") or 0, "file": str(dst)})
        empty = [s for s in m["shots"] if not s["file"]]
        complete = len(m.get("unassigned", [])) >= len(empty)
        if complete:  # fill empty scenes with the un-labelled clips in the order they were sent
            for s, u in zip(empty, sorted(m["unassigned"], key=lambda u: u["message_id"])):
                s["file"], s["tg_message_id"] = u["file"], u["message_id"]
            m["unassigned"] = []
            DB_.update_content(cid, status="rendering")
        src.save(cid, m)
        got = sum(1 for s in m["shots"] if s["file"]) + len(m.get("unassigned", []))
    if complete:
        return reply(msg(f"📥 Đã nhận đủ {n}/{n} clip cho #{cid}. ⏳ Đang ghép video (1–3 phút)…"),
                     next_step={"action": "render", "id": cid})
    out = [msg(f"📥 #{cid}: đã nhận {'cảnh ' + str(scene) if scene else 'clip'} ({got}/{n}).")]
    if scene and scene < n:
        frame = last_frame(dst, folder / f"last_{scene}.jpg")
        if frame:
            out.append(media("photo", frame, f"🔗 <b>Khung cuối cảnh {scene}</b> → lưu ảnh này, trong Flow chọn "
                                             f"<i>Frames to Video</i> và đặt làm <b>khung bắt đầu</b> cho cảnh "
                                             f"{scene + 1} (cùng ảnh nhân vật ở Ingredients), rồi dán prompt cảnh "
                                             f"{scene + 1}. Hai cảnh sẽ nối liền."))
    return reply(out)


def reset_clips(cid: int, message_id: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if item and is_wisdom(item["script"]) and item["status"] in ("video_review", "failed"):
            DB_.update_content(cid, status="image_review")
            return reply(clear_buttons(message_id), msg(f"🔁 Làm lại #{cid}: duyệt lại ảnh nền → chữ → giọng đọc."),
                         image_review_msg(cid))
        m = manual().load(cid)
        if not item or not m or item["status"] not in ("video_review", "failed", "awaiting_clips"):
            return reply(clear_buttons(message_id), msg(f"Không thay clip được cho #{cid} lúc này."))
        for s in m["shots"]:
            s["file"], s["tg_message_id"] = None, None
        m["unassigned"], m["full"] = [], None
        manual().save(cid, m)
        DB_.update_content(cid, status="awaiting_clips")
    return reply(clear_buttons(message_id), msg(f"🔁 Gửi lại clip cho #{cid}:"), prompt_messages(cid))


# ====================================================================== render / generate

def _render_script(item: dict, prompts: list[str] | None = None) -> dict:
    sc = item["script"]
    if is_dialogue(sc):
        bible = content_bible(item)
        normalize_speakers(sc, bible)

        def refs(scene: dict) -> list[str]:  # characters' reference photos, sent with the prompt (max 3)
            return [str(p) for p in (CAST.image_path(c) for c in series.scene_cast(bible, scene)) if p][:3]

        return {"title": sc["title"], "visual_bible": {}, "thumb_text": thumb_text(sc), "closing_line": closing_line(sc),
                "scenes": [{"lines": s.get("lines") or [], "visual_query": s["visual_query"], "keep_audio": True,
                            **({"prompt_full": prompts[i], "ref_images": refs(s)} if prompts else {})}
                           for i, s in enumerate(sc["scenes"])]}
    scenes = [{"narration": s["narration"], "visual_query": s["visual_query"],
               "shots": [prompts[i]] if prompts else [s["action_en"]]} for i, s in enumerate(sc["scenes"])]
    return {"title": sc["title"], "scenes": scenes, "visual_bible": {}, "thumb_text": thumb_text(sc),
            "closing_line": closing_line(sc), "voice": (sc.get("audio") or {}).get("voice")}


def approved_narration(item: dict) -> dict | None:
    """Narration meta of the approved preview, if it still matches the script text."""
    a = (item["script"] or {}).get("audio") or {}
    d = DATA / "audio" / str(item["id"])
    f = d / "narration.json"
    if not a.get("hash") or not f.is_file() or not (d / "narration.mp3").is_file():
        return None
    narrs = [s["narration"] for s in item["script"]["scenes"]]
    if _narr_hash(a.get("voice", ""), a.get("rate", ""), narrs) != a["hash"]:
        return None
    meta = json.loads(f.read_text(encoding="utf-8"))
    meta["path"] = str(d / "narration.mp3")
    return meta


def approved_music(item: dict) -> str:
    """The track approved with the script; if none (or it was deleted) a library track — every video has music.
    Returns "" only when the library is empty (the render then warns on Telegram)."""
    a = (item["script"] or {}).get("audio") or {}
    m = a.get("music") or ""
    if m and (DATA / m).is_file():
        return str(DATA / m)
    return pick_music(item["id"])


def do_render(cid: int, paid: bool = False) -> dict:
    with LOCK:
        it = DB_.get_content(cid)
    if it and is_wisdom(it["script"]):
        return render_wisdom(cid)
    if not HEAVY.acquire(timeout=1800):
        return reply(msg("⏳ Máy đang bận ghép video khác, thử lại sau ít phút."))
    try:
        with LOCK:
            item = DB_.get_content(cid)
            m = manual().load(cid)
        workdir = DATA / "videos" / f"{cid}_{now_ts()}"
        if paid:
            src = AIVideoSource({**AI_CFG}, DB_, DATA, S["schedule"]["timezone"])
            script = _render_script(item, [s["prompt"] for s in m["shots"]])
        else:
            src = manual()
            script = _render_script(item)
            if m and m.get("mode") == "extend":
                if not m.get("full") or not Path(m["full"]).is_file():
                    raise RuntimeError("chưa nhận được video kéo dài")
                script["single_clip"] = m["full"]
        src.start_run(cid)
        run: dict = {}
        try:
            cfg = {**S.raw, "video": {**S.raw.get("video", {}), "background_music": approved_music(item),
                                      "fonts": current_fonts(), "sub_style": current_sub(),
                                      **music_level_override(item)}}
            if is_dialogue(item["script"]):
                src.strict = paid  # paid clips must not silently turn into stock footage
                path = dialogue.render_dialogue(script, workdir, cfg, S.pixabay_api_key or "", src,
                                                content_bible(item), voice_mode=voice_mode(),
                                                voice_dir=DATA / "audio" / str(cid) / "voices", voice_refs=voice_refs())
                vm = workdir / "voice_match.json"
                if vm.is_file():  # remember each character's reference voice for the next videos
                    with LOCK:
                        DB_.kv_set(VOICE_REFS, {"refs": json.loads(vm.read_text(encoding="utf-8"))["refs"],
                                                "ts": now_ts()})
            else:
                path = video.render(script, workdir, cfg, S.pixabay_api_key or "", ai=src,
                                    narration=approved_narration(item))
        except AIAuthError as e:
            src.finish_run()
            with LOCK:
                DB_.update_content(cid, status="awaiting_clips", error=str(e)[:2000])
            return reply(msg(
                f"⚠️ <b>Không tạo được clip tự động cho #{cid}: Gemini API key không hợp lệ.</b> Chưa tốn đồng nào.\n\n"
                "Cách sửa:\n1) Mở <b>aistudio.google.com/apikey</b> → <b>Create API key</b> → chép khoá (bắt đầu bằng "
                "<code>AIza</code>).\n2) Termius: <code>cd /opt/tiktok-agent &amp;&amp; nano .env</code> → dòng "
                "<code>GEMINI_API_KEY=</code> dán khoá mới (không dấu cách, không ngoặc kép) → lưu.\n"
                "3) Chạy lại lệnh cập nhật VPS (để hệ thống nhận khoá mới), rồi bấm <b>Thử tạo tự động lại</b>.\n\n"
                "Hoặc tạo tay miễn phí trên Google Flow với các prompt bên dưới.",
                kb([("🔁 Thử tạo tự động lại", f"pg:{cid}")])), prompt_messages(cid))
        except AIPolicyError as e:
            run = src.finish_run() or {}
            with LOCK:
                BUDGET.record("gemini_video", float(run.get("est_cost_usd", 0)), f"#{cid} (bị chặn chính sách)")
                m = manual().load(cid)
                tries = int(m.get("policy_retries", 0))
            if tries < 1 and m and e.scene < len(m["shots"]):  # rewrite the refused scene once and try again
                fixed = series.safer_prompt(m["shots"][e.scene]["prompt"], str(e))
                with LOCK:
                    m["shots"][e.scene]["prompt"] = fixed.prompt_en
                    m["policy_retries"] = tries + 1
                    manual().save(cid, m)
                    DB_.update_content(cid, status="rendering")
                return reply(msg(f"🛡 Google từ chối prompt cảnh {e.scene + 1} của #{cid} vì chính sách nội dung. "
                                 f"Đã viết lại an toàn hơn ({esc(fixed.changes_vi)}) và đang tạo lại…"),
                             next_step={"action": "generate", "id": cid})
            with LOCK:
                DB_.update_content(cid, status="awaiting_clips", error=str(e)[:2000])
            return reply(msg(f"⚠️ Google vẫn từ chối cảnh {e.scene + 1} của #{cid} vì chính sách nội dung. Bạn tạo tay "
                             "trên Flow (bấm 🛡 dưới cảnh để viết lại prompt), hoặc bấm Viết bản khác cho kịch bản.",
                             kb([("🔁 Thử tạo tự động lại", f"pg:{cid}")])), prompt_messages(cid))
        except (AIQuotaError, AIBudgetExceeded) as e:
            run = src.finish_run() or {}
            with LOCK:
                BUDGET.record("gemini_video", float(run.get("est_cost_usd", 0)), f"#{cid} (dừng giữa chừng)")
                DB_.update_content(cid, status="awaiting_clips", error=str(e)[:2000])
            return reply(msg(
                f"⚠️ <b>Tạo clip tự động cho #{cid} bị dừng: hết hạn mức / hết credit.</b>\n"
                f"<i>{esc(str(e)[:300])}</i>\n\nBạn chọn:\n"
                "• Nâng hạn mức hoặc đăng ký gói trả phí của Gemini API (Google AI Studio → Billing), rồi bấm "
                "<b>Thử tạo tự động lại</b>.\n• Hoặc tạo tay miễn phí trên Google Flow với các prompt bên dưới.",
                kb([("🔁 Thử tạo tự động lại", f"pg:{cid}")])), prompt_messages(cid))
        finally:
            run = run or src.finish_run() or {}
        with LOCK:
            if paid:
                BUDGET.record("gemini_video", float(run.get("est_cost_usd", 0)), f"#{cid}")
            DB_.update_content(cid, video_path=str(path), status="video_review", error=None)
        fallbacks = run.get("fallbacks") or []
        dur = video._duration(path)
        drive_note = upload_video_drive(cid, path)
        cap = (f"🎞 <b>Video #{cid}</b> · {esc(item['script']['title'])} · {dur:.0f}s{drive_note}\n\n"
               f"{esc(item['caption'])}")
        out = [media("video", path, cap, kb([("✅ Duyệt & đăng TikTok", f"va:{cid}")],
                                            [("🔁 Thay clip", f"vc:{cid}"), ("❌ Bỏ", f"vx:{cid}")]))]
        thumb = Path(path).parent / "thumbnail.jpg"
        if thumb.is_file():
            out.append(media("photo", thumb, f"🖼 <b>Ảnh bìa #{cid}</b>: “{esc(thumb_text(item['script']))}”\n"
                                             f"🔚 Câu kết ở clip cuối: “{esc(closing_line(item['script']))}”\n"
                                             "Đăng thẳng: TikTok lấy đúng khung này làm ảnh bìa. Đăng vào hộp nháp: "
                                             "khi đăng trong app, chọn ảnh bìa ở giây đầu (có chữ)."))
        if fallbacks:
            out.append(msg("⚠️ Một số cảnh thiếu clip AI nên dùng video stock: "
                           + ", ".join(str(f["scene"]) for f in fallbacks)))
        rep_file = Path(path).parent / "mix_report.json"
        warns = json.loads(rep_file.read_text(encoding="utf-8")).get("warnings", []) if rep_file.is_file() else []
        if warns:
            out.append(msg(f"🎵 <b>Kiểm tra âm thanh #{cid}:</b>\n" + "\n".join(f"• {esc(w)}" for w in warns)
                           + "\n\nVẫn duyệt được; muốn sửa: đổi bài nhạc to hơn (/nhac) hoặc tăng "
                           "<code>music_volume</code> trong config.yaml, rồi bấm 🔁 Thay clip để ghép lại."))
        return reply(out)
    except Exception as e:
        log.exception("render #%s failed", cid)
        if paid:  # automatic generation failed: go back to "waiting for clips" so the owner can retry or do it by hand
            with LOCK:
                DB_.update_content(cid, status="awaiting_clips", error=str(e)[:2000])
            return reply(msg(f"⚠️ Tạo clip tự động cho #{cid} lỗi: {esc(str(e)[:300])}\n\n"
                             "Bấm thử lại, hoặc tạo tay trên Google Flow với các prompt bên dưới.",
                             kb([("🔁 Thử tạo tự động lại", f"pg:{cid}")])), prompt_messages(cid))
        with LOCK:
            DB_.update_content(cid, status="failed", error=str(e)[:2000])
        return reply(msg(f"⚠️ Ghép video #{cid} lỗi: {esc(str(e)[:400])}",
                         kb([("🔁 Thử lại", f"rr:{cid}"), ("🔁 Gửi clip khác", f"vc:{cid}")])))
    finally:
        HEAVY.release()


def request_paid(cid: int, message_id: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "awaiting_clips":
            return reply(clear_buttons(message_id), msg(f"#{cid} không ở bước chờ clip."))
        usd = float((S.raw.get("budget") or {}).get("services", {}).get("gemini_video", {}).get("usd_per_clip", 0.19))
        n = len(item["script"]["scenes"])
        BUDGET.ensure("gemini_video", usd * n, f"Tạo tự động {n} clip AI cho video #{cid} (≈ ${usd:.2f}/clip).",
                      resume={"action": "paid", "id": cid})
        m = manual().load(cid)
        if m and m.get("policy_retries"):
            m["policy_retries"] = 0
            manual().save(cid, m)
        DB_.update_content(cid, status="rendering")
    return reply(clear_buttons(message_id), msg(f"🤖 Đang tạo {n} clip AI cho #{cid} (có thể 5–15 phút)…"),
                 next_step={"action": "generate", "id": cid})


# ====================================================================== publish

def publishers() -> list[TikTokPublisher]:
    if not (S.tiktok_client_key and S.tiktok_client_secret):
        return []
    accounts = (S["tiktok"].get("accounts") or ["default"])
    return [TikTokPublisher(S.tiktok_client_key, S.tiktok_client_secret, S.tiktok_redirect_uri, DB_, a)
            for a in accounts]


PUBLISH_KEY = "publish:{}"
TT_DONE = {"SEND_TO_USER_INBOX": "📥 đã vào <b>hộp thư TikTok</b> — mở app TikTok → <b>Hộp thư</b> (biểu tượng tin "
                                "nhắn) → thông báo bản nháp → hoàn tất đăng",
           "PUBLISH_COMPLETE": "✅ <b>đã đăng</b> lên TikTok"}
TT_HINTS = {"spam_risk_too_many_pending_share": "hộp thư TikTok đang có quá nhiều bản nháp chưa đăng (tối đa 5 trong "
                                                "24 giờ) — mở app đăng hoặc xoá bớt rồi đăng lại",
            "spam_risk_user_banned_from_posting": "tài khoản đang bị TikTok hạn chế đăng",
            "access_token_invalid": "phiên đăng nhập TikTok đã hết — gõ /tiktok để kết nối lại",
            "unaudited_client_can_only_post_to_private_accounts": "app chưa qua kiểm duyệt: chỉ đăng được khi tài "
                                                                  "khoản TikTok để ở chế độ riêng tư",
            "url_ownership_unverified": "tên miền chưa được xác minh với TikTok",
            "privacy_level_option_mismatch": "chế độ riêng tư không hợp lệ với tài khoản này",
            "file_format_check_failed": "định dạng video không hợp lệ",
            "duration_check_failed": "độ dài video không hợp lệ",
            "frame_rate_check_failed": "tốc độ khung hình không hợp lệ",
            "picture_size_check_failed": "kích thước video không hợp lệ",
            "internal": "lỗi phía TikTok — thử đăng lại sau ít phút"}


def tt_status_text(st: dict) -> tuple[str, str]:
    """TikTok publish status → (state: ok | fail | wait, Vietnamese text)."""
    code = str(st.get("status") or "")
    if code in TT_DONE:
        return "ok", TT_DONE[code]
    if code == "FAILED":
        why = str(st.get("fail_reason") or "")
        return "fail", f"❌ TikTok báo lỗi <code>{esc(why)}</code>" + (f" — {esc(TT_HINTS[why])}" if why in TT_HINTS else "")
    return "wait", f"⏳ TikTok đang xử lý (<code>{esc(code or 'PROCESSING')}</code>) — bấm 🔎 Kiểm tra sau ít phút"


def tt_wait(p: TikTokPublisher, pid: str, wait: float) -> tuple[str, str]:
    deadline, state, text = time.time() + wait, "wait", ""
    while True:
        try:
            state, text = tt_status_text(p.status(pid))
        except Exception as e:
            state, text = "wait", f"⏳ Chưa đọc được trạng thái ({esc(str(e)[:150])}) — bấm 🔎 Kiểm tra sau ít phút"
        if state != "wait" or time.time() >= deadline:
            return state, text
        time.sleep(min(5.0, max(0.0, deadline - time.time())))


def publish_buttons(cid: int) -> dict:
    return kb([("🔁 Đăng lại TikTok", f"rp:{cid}"), ("🔎 Kiểm tra trạng thái", f"ps:{cid}")])


def publish(cid: int, message_id: int | None, again: bool = False) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        allowed = ("video_review", "posted", "post_failed") if again else ("video_review",)
        if not item or item["status"] not in allowed or not item.get("video_path"):
            return reply(clear_buttons(message_id), msg(f"Video #{cid} không còn chờ đăng."))
        DB_.update_content(cid, status="publishing")
    pubs = [p for p in publishers() if p.connected()]
    if not pubs:
        with LOCK:
            DB_.update_content(cid, status="post_failed")
        return reply(clear_buttons(message_id),
                     msg("⚠️ Chưa kết nối tài khoản TikTok nào. Gõ /tiktok để kết nối, rồi bấm Đăng lại.",
                         kb([("🔁 Đăng lại TikTok", f"rp:{cid}")])))
    tk = S["tiktok"]
    wait = float(tk.get("status_wait_sec", 30))
    results, sent, failed, ids = [], 0, 0, []
    for p in pubs:
        try:
            if tk["post_mode"] == "direct":
                pid = p.direct_post(Path(item["video_path"]), item["caption"], tk["privacy_level"],
                                    cover_ms=int(float(S.raw.get("video", {}).get("thumbnail_at", 0.5)) * 1000))
            else:
                pid = p.upload_to_inbox(Path(item["video_path"]))
            ids.append({"account": p.account, "publish_id": pid, "mode": tk["post_mode"], "ts": now_ts()})
            state, text = tt_wait(p, pid, wait)
            failed += state == "fail"
            sent += state != "fail"
            results.append(f"• {esc(p.account)}: {text}")
        except Exception as e:
            log.exception("publish %s", p.account)
            failed += 1
            why = str(e)
            hint = next((h for k, h in TT_HINTS.items() if k in why), "")
            results.append(f"• {esc(p.account)}: ❌ {esc(why[:300])}" + (f"\n   → {esc(hint)}" if hint else ""))
    with LOCK:
        if ids:
            DB_.kv_set(PUBLISH_KEY.format(cid), {"posts": ids})
        DB_.update_content(cid, status="posted" if sent else "post_failed")
    note = ("\n\n📲 Chế độ hộp nháp: mở app TikTok → Hộp thư → hoàn tất đăng (chọn ảnh bìa ở giây đầu). Caption để "
            f"dán:\n<code>{esc(item['caption'])}</code>") if tk["post_mode"] != "direct" and sent else ""
    head = "✅" if sent and not failed else ("⚠️" if sent else "❌")
    return reply(clear_buttons(message_id), msg(f"{head} <b>Đăng video #{cid}</b>\n" + "\n".join(results) + note
                                                + "\n\nKhông thấy video trong TikTok? Bấm <b>🔎 Kiểm tra trạng thái</b> "
                                                  "hoặc <b>🔁 Đăng lại TikTok</b>.", publish_buttons(cid)))


def publish_status(cid: int) -> dict:
    with LOCK:
        posts = (DB_.kv_get(PUBLISH_KEY.format(cid)) or {}).get("posts") or []
    if not posts:
        return reply(msg(f"Video #{cid} chưa được gửi lên TikTok lần nào.", kb([("🔁 Đăng lại TikTok", f"rp:{cid}")])))
    by = {p.account: p for p in publishers()}
    lines = []
    for post in posts:
        p = by.get(post["account"])
        if not p:
            lines.append(f"• {esc(post['account'])}: không còn trong cấu hình")
            continue
        lines.append(f"• {esc(post['account'])}: {tt_wait(p, post['publish_id'], 0)[1]}")
    return reply(msg(f"🔎 <b>Trạng thái đăng video #{cid}</b>\n" + "\n".join(lines), publish_buttons(cid)))


# ====================================================================== commands

APP_VERSION = "21/12/2026 · Lời răn dạy đọc bằng giọng Google Chirp 3 HD; 🧭 tiến độ 7 bước sau mỗi lần duyệt"


def status_text() -> str:
    with LOCK:
        lp = latest_plan()
        rows = DB_.conn.execute("SELECT status, COUNT(*) n FROM content GROUP BY status").fetchall()
        waiting = DB_.conn.execute("SELECT id, status FROM content WHERE status IN "
                                   "('script_review','music_review','font_review','image_review','voice_review','awaiting_clips','rendering',"
                                   "'video_review','post_failed') ORDER BY id").fetchall()
        rem = remaining_days()
    lines = ["📊 <b>Tình trạng</b>", f"🔖 Phiên bản: <code>{esc(APP_VERSION)}</code>", ""]
    lines.append(f"Kế hoạch: #KH{lp['id']} ({lp['status']}), còn {rem} ý tưởng chưa viết" if lp else "Kế hoạch: chưa có")
    today = dt.datetime.now(TZ).date()
    lines.append(f"Mỗi video: {scenes_count()} cảnh (≈ {scenes_count() * CLIP_SEC}s, /socanh để đổi)")
    lines.append(f"Tần suất: {freq_label(freq_on(today)['days'])} · kịch bản tới: "
                 + ", ".join(d.strftime("%d/%m") for d in next_due_days(today, 3)) + " (/tansuat để đổi)")
    names = {"script_review": "chờ duyệt kịch bản", "music_review": "chờ duyệt nhạc nền", "font_review": "chờ duyệt chữ",
             "image_review": "chờ duyệt ảnh nền", "voice_review": "chờ duyệt giọng đọc",
             "awaiting_clips": "chờ clip",
             "rendering": "đang ghép",
             "video_review": "chờ duyệt video", "post_failed": "đăng TikTok lỗi (bấm 🔁 Đăng lại)"}
    for w in waiting:
        lines.append(f"• #{w['id']}: {names.get(w['status'], w['status'])}")
    lines.append("Thống kê: " + ", ".join(f"{r['status']}={r['n']}" for r in rows) if rows else "Chưa có video.")
    pubs = publishers()
    lines.append("TikTok: " + (", ".join(f"{p.account} {'✅' if p.connected() else '❌'}" for p in pubs)
                               if pubs else "chưa cấu hình TIKTOK_CLIENT_KEY"))
    n_music = len(music_tracks())
    lines.append(f"Nhạc nền: {n_music} bài" + ("" if n_music else " — gửi file mp3 vào đây để thêm (/nhac)"))
    return "\n".join(lines)


def budget_text() -> str:
    with LOCK:
        rep = BUDGET.report()
        month = BUDGET.month()
    lines = [f"💰 <b>Chi phí tháng {month}</b>", ""]
    for r in rep:
        lines.append(f"• {esc(r['label'])}: đã dùng <b>${r['spent']:.2f}</b> / hạn mức ${r['free'] + r['approved']:.2f} "
                     f"(miễn phí ${r['free']:.2f} + đã duyệt ${r['approved']:.2f})")
    lines += ["", "Giọng đọc chủ đề 1, 2 (edge-tts), ghép video (FFmpeg), clip Google Flow, Telegram, n8n: $0.",
              google_usage_line() + " — vượt mức Google tính $30 / 1 triệu ký tự vào thẻ đã liên kết."]
    return "\n".join(lines)


def tiktok_links() -> dict:
    pubs = publishers()
    if not pubs:
        return reply(msg("Chưa có TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET trong file .env (xem HUONG_DAN.md, bước 9)."))
    lines = ["🔗 <b>Kết nối TikTok</b>", "Mở link bằng Safari, đăng nhập <b>đúng tài khoản</b> rồi bấm Cho phép. "
             "Kết nối tài khoản tiếp theo thì đăng xuất TikTok trên Safari trước.", ""]
    states = DB_.kv_get("tiktok_states") or {}
    for p in pubs:
        nonce = secrets.token_urlsafe(12)
        states[nonce] = {"account": p.account, "ts": now_ts()}
        lines.append(f"• {esc(p.account)} {'(đã kết nối ✅)' if p.connected() else ''}\n{esc(p.authorize_url(nonce))}")
    with LOCK:
        DB_.kv_set("tiktok_states", {k: v for k, v in states.items() if v["ts"] > now_ts() - 3600})
    return reply(msg("\n".join(lines)))


def plan_cmd() -> dict:
    cast = cast_items()
    names = ", ".join(c["name"] for c in cast)
    missing = [c["name"] for c in cast if not CAST.image_path(c)]
    tip = (f"\n\n💡 Chưa có ảnh mẫu cho: {esc(', '.join(missing))} — gõ /nhanvat để thêm (giúp clip giống mặt hơn)."
           if missing else "")
    return reply(msg(f"⏳ Đang lập kế hoạch 30 ngày với gia đình cố định ({esc(names)}) (2–5 phút)…{tip}"),
                 next_step={"action": "plan"})


def characters(text: str = "") -> dict:
    cast = cast_items()
    if re.search(r"\b2\b|hiện đại|hien dai", text.partition(" ")[2]):
        head = ("🏙 <b>Nhân vật phiên bản hiện đại – chủ đề 2 Gia đình</b>\nCùng tên, cùng giọng với bản gốc; vai, ngoại "
                "hình, trang phục và cách nói theo cuộc sống ngày nay.\n\n"
                "📷 <b>Ảnh mẫu:</b> gửi ảnh với chú thích <code>2 Bà</code> (hoặc <code>Bà hiện đại</code>), hoặc "
                "<b>Trả lời</b> thẻ bằng ảnh.\n✏️ <b>Sửa:</b> <b>Trả lời</b> thẻ, gõ <code>Vai: …</code> / "
                "<code>Ngoại hình: …</code> / <code>Cách nói: …</code>\n🔁 Bản gốc (chủ đề 1): /nhanvat")
        return reply(msg(head), *[modern_card_msg(c) for c in cast])
    bible = fix_bible(((active_plan() or latest_plan() or {}).get("data") or {}).get("bible") or {})
    err = CAST.broken()
    head = ["👨‍👩‍👧‍👦 <b>6 nhân vật cố định của kênh</b> — dùng nguyên văn trong mọi kịch bản và prompt clip.", "",
            "Cách chỉnh (chỉ cần làm 1 lần, áp dụng mãi):",
            "📷 <b>Ảnh mẫu:</b> gửi ảnh vào đây, chú thích là tên nhân vật (vd <code>Ông</code>, "
            "<code>Bé Na</code>) — hoặc <b>Trả lời</b> thẻ nhân vật bằng ảnh.",
            "✏️ <b>Sửa mô tả:</b> <b>Trả lời</b> thẻ nhân vật, gõ <code>Tên: …</code> / <code>Ngoại hình: …</code> / "
            "<code>Giọng: …</code> / <code>Cách nói: …</code>",
            "🔄 <b>Thay ảnh:</b> bấm <b>📷 Thay ảnh</b> dưới thẻ rồi gửi ảnh mới.",
            "➕ <b>Thêm nhân vật:</b> gửi ảnh, chú thích <code>Tên - vai</code> → bấm <b>➕ Nhân vật mới</b>; hoặc gõ "
            "<code>/themnv Cô Lan - cô giáo chủ nhiệm</code>. Nhân vật thêm có nút xoá.",
            "🎙 <b>Giọng:</b> /giong để nghe và chọn giọng từng người.",
            "🏙 <b>Phiên bản hiện đại (chủ đề 2):</b> /nhanvat 2",
            "🗂 Hoặc sửa file <code>/opt/tiktok-agent/data/nhan_vat.yaml</code> bằng nano."]
    if err:
        head += ["", f"⚠️ File nhan_vat.yaml đang lỗi cú pháp nên bot dùng nhân vật mặc định: <i>{esc(err)}</i>"]
    return reply(msg("\n".join(head)), *[card_msg(i, c, bible) for i, c in enumerate(cast)])


def resend_prompts(text: str = "") -> dict:
    """/clip → every prompt of the video waiting for clips; /clip 2 → only scene 2 (also /clip 2 3)."""
    with LOCK:
        r = DB_.conn.execute("SELECT id FROM content WHERE status='awaiting_clips' ORDER BY id DESC LIMIT 1").fetchone()
    if not r:
        return reply(msg("Không có video nào đang chờ clip."))
    want = [int(x) for x in re.findall(r"\d+", text.partition(" ")[2])]
    if not want:
        return reply(prompt_messages(r["id"]))
    cid = r["id"]
    mode = clip_mode(cid)
    if mode is None:
        return reply(manual_choice_msg(cid))
    item, m = DB_.get_content(cid), manual().load(cid)
    bible, n = content_bible(item), len(m["shots"])
    sc = item["script"]["scenes"]
    if mode == "extend":
        out = [extend_msg(cid, k - 1, n, item["script"], bible) if k > 1 else
               scene_prompt_msg(cid, 0, n, sc[0], m["shots"][0]["prompt"], ingredients_note(bible, sc[0], 0),
                                label="Đoạn 1 (prompt đầy đủ)") for k in want if 1 <= k <= n]
    else:
        out = [scene_prompt_msg(cid, k - 1, n, sc[k - 1], m["shots"][k - 1]["prompt"],
                                ingredients_note(bible, sc[k - 1], k - 1)) for k in want if 1 <= k <= n]
    return reply(*out) if out else reply(msg(f"Video #{cid} chỉ có {'đoạn' if mode == 'extend' else 'cảnh'} 1–{n}."))


# ====================================================================== HTTP layer

def _auth(token: str) -> None:
    if not WORKER_TOKEN or not secrets.compare_digest(token or "", WORKER_TOKEN):
        raise HTTPException(401, "bad worker token")


# Endpoints are plain `def` on purpose: FastAPI runs them in a thread pool, so a long Claude call or
# render never blocks other requests (and edge-tts can start its own event loop).
BODY = Body(default={})
TOKEN = Header(default="", alias="X-Worker-Token")


def _tg_guard(body: dict) -> dict | None:
    """Return a reply that stops processing, or None if the Telegram update is from the owner."""
    if WEBHOOK_SECRET and not secrets.compare_digest(str(body.get("secret", "")), WEBHOOK_SECRET):
        log.warning("Bỏ qua yêu cầu không đến từ Telegram (sai secret)")
        return reply()
    chat = body.get("chat_id")
    if not CHAT:
        if chat and str(body.get("text", "")).startswith("/"):
            return reply(msg(f"Chat ID của bạn là <code>{chat}</code>.\nĐiền vào TELEGRAM_CHAT_ID trong file .env "
                             "rồi chạy lại lệnh cài (xem HUONG_DAN.md).", chat=chat))
        return reply()
    if str(chat) != str(CHAT):
        log.warning("Bỏ qua tin nhắn từ chat lạ %s", chat)
        return reply()
    return None


CURRENT_STEP: contextvars.ContextVar[dict | None] = contextvars.ContextVar("current_step", default=None)
RETRY_KEY = "retry_steps"   # {"next": n, "items": {n: the /continue step to run again}}


def tts_down_msg(e: "video.TTSUnavailable") -> dict:
    """edge-tts still failing after ~4 minutes of backoff: say so plainly, keep what was read, offer the same step
    again (the phrases already read are cached, so a retry only asks for the rest)."""
    done = (f" — đã đọc xong <b>{e.done}/{e.total}</b> vế" if e.total else "")
    text = (f"⚠️ Dịch vụ giọng {esc(getattr(e, 'service', 'Microsoft'))} đang trục trặc tạm thời" + done
            + ", bấm <b>🔄 Thử lại</b> sau vài phút (bot giữ phần đã đọc).")
    buttons = _retry_kb()
    if not buttons:
        return msg(text.replace("bấm <b>🔄 Thử lại</b>", "bấm lại nút vừa rồi"))
    return msg(text, buttons)


def _retry_kb() -> dict | None:
    step = CURRENT_STEP.get()
    if not step:
        return None
    with LOCK:
        kv = DB_.kv_get(RETRY_KEY) or {}
        n = int(kv.get("next", 1))
        items = {k: v for k, v in (kv.get("items") or {}).items() if int(k) > n - 20}
        items[str(n)] = step
        DB_.kv_set(RETRY_KEY, {"next": n + 1, "items": items})
    return kb([("🔄 Thử lại", f"rt:{n}")])


def google_refused_msg(e: Exception) -> dict:
    return msg(f"⚠️ {esc(str(e))}\nSửa xong thì bấm <b>🔄 Thử lại</b> (bot giữ phần đã đọc).", _retry_kb())


def retry_step(n: int, mid: int | None) -> dict:
    with LOCK:
        step = ((DB_.kv_get(RETRY_KEY) or {}).get("items") or {}).get(str(n))
    if not step:
        return reply(clear_buttons(mid), msg("Bước này không còn để thử lại."))
    return reply(clear_buttons(mid), msg("⏳ Đang thử lại (chỉ đọc phần còn thiếu)…"), next_step=step)


def _safe(fn, *args) -> dict:
    try:
        return fn(*args)
    except BudgetNeeded as b:
        return reply(budget_msg(b.request))
    except video.TTSUnavailable as e:
        log.warning("%s TTS không phản hồi sau khi chờ: %s (%s/%s vế)", e.service, e.cause, e.done, e.total)
        return reply(tts_down_msg(e))
    except googletts.GoogleTTSError as e:
        log.warning("Google TTS từ chối: %s", e)
        return reply(google_refused_msg(e))
    except HTTPException:
        raise
    except Exception as e:
        log.exception("handler error")
        return reply(msg(f"⚠️ Lỗi: {esc(str(e)[:500])}"))


try:
    _migrate_cast()
except Exception as _e:  # never block startup over old photos
    log.warning("Không chuyển được ảnh nhân vật cũ: %s", _e)


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.post("/tg/command")
def tg_command(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    cmd = str(body.get("text", "")).split()[0].split("@")[0].lower()
    table = {"/kehoach": plan_cmd,
             "/kichban": lambda: kichban_cmd(str(body.get("text", ""))),
              "/trangthai": lambda: reply(msg(status_text())), "/ngansach": lambda: reply(msg(budget_text())),
             "/nhanvat": lambda: characters(str(body.get("text", ""))), "/tiktok": tiktok_links, "/nhac": lambda: reply(music_list()),
             "/phongcach": lambda: style_cmd(str(body.get("text", ""))),
             "/drive": drive_cmd, "/giong": lambda: voice_cmd_text(str(body.get("text", ""))),
             "/giongdoc": lambda: khuon_cmd(str(body.get("text", ""))),
             "/giongmau": samples_cmd,
             "/themnv": lambda: add_cast_cmd(str(body.get("text", ""))),
             "/clip": lambda: resend_prompts(str(body.get("text", ""))),
             "/tansuat": lambda: frequency_cmd(str(body.get("text", ""))),
             "/socanh": lambda: scenes_cmd(str(body.get("text", ""))),
             "/doithu": lambda: channels_cmd(str(body.get("text", "")), "competitors"),
             "/kenhmau": lambda: channels_cmd(str(body.get("text", "")), "reference"),
             "/font": lambda: font_cmd(str(body.get("text", "")))}
    return _safe(table.get(cmd, lambda: reply(msg(HELP))))


@app.post("/tg/button")
def tg_button(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    action, _, arg = str(body.get("data", "")).partition(":")
    mid = body.get("message_id")
    if action == "bo":  # approve a budget request with the amount the owner picked
        try:
            rid, cents = (int(x) for x in arg.split("_"))
        except ValueError:
            return reply()
        if not 0 < cents <= 100_000:
            return reply()
        return _safe(_budget_decision, rid, True, mid, cents / 100)
    try:
        n = int(arg)
    except ValueError:
        return reply()
    handlers = {
        "pa": lambda: approve_plan(n, mid),
        "pr": lambda: _redo_plan(n, None, mid),
        "sa": lambda: approve_script(n, mid),
        "sr": lambda: reply(clear_buttons(mid), msg("⏳ Đang viết kịch bản với chủ đề hoàn toàn mới…"),
                            next_step={"action": "rewrite", "id": n}),
        "sx": lambda: _set_status(n, "script_review", "script_rejected", mid,
                                  f"❌ Đã bỏ kịch bản #{n}. Gõ /kichban để viết kịch bản ngày tiếp theo."),
        "pg": lambda: request_paid(n, mid),
        "ma": lambda: approve_music(n, mid),
        "fa": lambda: approve_fonts(n, mid),
        "ff": lambda: cycle_font(n, mid),
        "fg": lambda: cycle_font(n, mid),
        "mu": lambda: use_newest_music(n, mid),
        "cm": lambda: choose_manual(n, mid, "independent"),
        "ce": lambda: choose_manual(n, mid, "extend"),
        "tp": lambda: choose_topic(n, mid),
        "ld": lambda: choose_duration(n, mid),
        "lk": lambda: choose_length(n, mid),
        "ia": lambda: approve_wisdom_image(n, mid),
        "ir": lambda: reply(clear_buttons(mid), msg("⏳ Đang tạo ảnh khác…"), next_step={"action": "wimage", "id": n}),
        "ip": lambda: reply(clear_buttons(mid), msg("⏳ Đang lấy ảnh Pixabay…"),
                            next_step={"action": "wimage", "id": n, "source": "pixabay"}),
        "ig": lambda: reply(manual_image_msg(n)),
        "ix": lambda: reply(clear_buttons(mid), image_review_msg(n)),
        "wf": lambda: cycle_wisdom_font(n, mid),
        "sb": lambda: cycle_sub(n, mid),
        "na": lambda: approve_wisdom_voice(n, mid),
        "nv": lambda: reply(clear_buttons(mid), msg("⏳ Đang đọc thử giọng khác…"),
                            next_step={"action": "wvoice", "id": n, "preset": "next"}),
        "nm": lambda: reply(clear_buttons(mid), msg("⏳ Đang đổi nhạc…"),
                            next_step={"action": "wmusicstep", "id": n, "music": "next"}),
        "mn": lambda: reply(clear_buttons(mid), msg("⏳ Đang bỏ nhạc…"),
                            next_step={"action": "wmusicstep", "id": n, "music": "none"}),
        "md": lambda: reply(describe_music_prompt(n)),
        "vd": lambda: reply(describe_voice_prompt(n)),
        "id": lambda: reply(describe_image_prompt(n)),
        "we": lambda: reply(script_edit_msg(n)),
        "ab": lambda: toggle_auto(n, mid),
        "ml": lambda: reply(music_choices_msg(n)),
        "mp": lambda: reply(upload_music_prompt(n)),
        "mc": lambda: choose_track(n, mid),
        "fd": lambda: describe_font_prompt(n),
        "wm": lambda: approve_wisdom_music(n, mid),
        "va": lambda: publish(n, mid),
        "rp": lambda: publish(n, mid, again=True),
        "ps": lambda: publish_status(n),
        "vc": lambda: reset_clips(n, mid),
        "vx": lambda: _set_status(n, "video_review", "video_rejected", mid, f"❌ Đã bỏ video #{n}."),
        "rr": lambda: _retry_render(n, mid),
        "ba": lambda: _budget_decision(n, True, mid),
        "bx": lambda: _budget_decision(n, False, mid),
        "mx": lambda: delete_music(n, mid),
        "cs": lambda: choose_photo_slot(n, mid),
        "cp": lambda: ask_photo_for(n, mid),
        "cn": lambda: new_from_photo(mid),
        "cd": lambda: delete_cast_char(n, mid, False),
        "cy": lambda: delete_cast_char(n, mid, True),
        "nop": lambda: reply(clear_buttons(mid)),
        "gm": lambda: set_voice_mode(n, mid),
        "kd": lambda: khuon_button(n, mid),
        "vo": lambda: reply(voice_options_msg(n)),
        "vp": lambda: pick_voice_option(n, mid),
        "vl": lambda: set_voice_layer(n, mid),
        "vt": lambda: reply(msg("⏳ Đang đọc thử…"), next_step={"action": "vtry", "id": n}),
        "vu": lambda: use_voice_draft(n, mid),
        "vz": lambda: reply(voice_fallback_msg(n)),
        "vs": lambda: samples_cmd(),
        "rt": lambda: retry_step(n, mid),
        "gk": lambda: consent_sample(n, mid),
        "gn": lambda: delete_sample(n, mid, cancelled=True),
        "gu": lambda: use_sample(n, mid),
        "gx": lambda: delete_sample(n, mid),
        "gp": lambda: voice_sample(n),
        "gv": lambda: cycle_voice(n, mid),
        "ge": lambda: ask_voice_edit(n),
        "gr": lambda: reset_voice_refs(mid),
        "tf": lambda: set_frequency(n, mid),
        "sn": lambda: set_scenes(n, mid),
        "pn": lambda: replan_for_channels(mid),
        "am": lambda: reply(msg("⏳ Đang đổi nhạc…"), next_step={"action": "audio", "id": n, "what": "music"}),
        "av": lambda: reply(msg("⏳ Đang đổi giọng đọc…"), next_step={"action": "audio", "id": n, "what": "voice"}),
        "dc": lambda: drive_check(mid),
        "fp": lambda: reply(msg("⏳ Đang viết lại prompt cho đúng chính sách Google…"),
                            next_step={"action": "fixprompt", "id": n}),
        "ds": lambda: reply(clear_buttons(mid), msg(("📤 Đồng bộ Google Drive:" + sync_drive()) if DRIVE else "")),
        "dx": lambda: (DRIVE.disconnect() if DRIVE else None) or reply(clear_buttons(mid),
                                                                        msg("🔌 Đã ngắt kết nối Google Drive.")),
        "pk": lambda: reply(clear_buttons(mid), msg("⏳ Đang quét đối thủ và lập kế hoạch 30 ngày (2–5 phút)…"),
                            next_step={"action": "plan"}),
        "cx": lambda: delete_cast_image(n, mid),
    }
    return _safe(handlers.get(action, reply))


def _set_status(cid: int, expect: str, new: str, mid: int | None, text: str) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != expect:
            return reply(clear_buttons(mid), msg(f"#{cid} không còn ở bước này."))
        DB_.update_content(cid, status=new)
    return reply(clear_buttons(mid), msg(text))


def _retry_render(cid: int, mid: int | None) -> dict:
    with LOCK:
        item = DB_.get_content(cid)
        if not item or item["status"] != "failed" or not (manual().load(cid) or is_wisdom(item["script"])):
            return reply(clear_buttons(mid), msg(f"#{cid} không thể ghép lại lúc này."))
        DB_.update_content(cid, status="rendering")
    return reply(clear_buttons(mid), msg(f"⏳ Ghép lại video #{cid}…"), next_step={"action": "render", "id": cid})


def _redo_plan(pid: int, feedback: str | None, mid: int | None) -> dict:
    with LOCK:
        p = get_plan(pid)
    if not p or p["status"] != "review":
        return reply(clear_buttons(mid), msg(f"Kế hoạch #KH{pid} không còn chờ duyệt."))
    return reply(clear_buttons(mid), msg("🔄 Đang lập lại kế hoạch (1–3 phút)…"),
                 next_step={"action": "plan_redo", "id": pid, "feedback": feedback})


def _budget_decision(rid: int, approve: bool, mid: int | None, amount: float | None = None) -> dict:
    with LOCK:
        req = BUDGET.decide(rid, approve, amount)
    if not req:
        return reply(clear_buttons(mid))
    if req["status"] == "rejected":
        resume = json.loads(req["resume"]) if req["resume"] else {}
        extra = []
        if resume.get("action") == "paid" and resume.get("id"):
            with LOCK:
                it = DB_.get_content(int(resume["id"]))
            if it and it["status"] == "awaiting_clips":
                extra = [msg("Không tạo tự động. Bạn tạo tay miễn phí trên Google Flow nhé:"),
                         *prompt_messages(int(resume["id"]))]
        return reply(clear_buttons(mid), msg(f"❌ Đã từ chối ngân sách #NS{rid}. Không phát sinh chi phí."), *extra)
    if req["status"] != "approved":
        return reply(clear_buttons(mid))
    resume = json.loads(req["resume"]) if req["resume"] else None
    return reply(clear_buttons(mid), msg(f"✅ Đã duyệt ${req['amount_usd']:.2f} cho {esc(LABELS.get(req['service'], req['service']))} "
                                         f"tháng {req['month']}."), next_step=resume)


@app.post("/tg/text")
def tg_text(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    ref, text = body.get("reply_to_text") or "", str(body.get("text", "")).strip()
    if m := re.search(r"\[GIONG:([\w-]+)\]", ref):
        return _safe(apply_voice, m.group(1), text)
    if m := re.search(r"\[SUA:(\d+)\]", ref):
        cid = int(m.group(1))
        it = DB_.get_content(cid)
        if it and is_wisdom(it["script"]):
            return _safe(apply_wisdom_edit, cid, text)
        return reply(msg("⏳ Đang đọc kịch bản bạn nhập (≈ 30 giây)…"),
                     next_step={"action": "ownscript", "id": cid, "text": text})
    if m := re.search(r"\[ANH:(\d+)\]", ref):
        return reply(msg("⏳ Đang tạo ảnh nền theo mô tả của bạn…"),
                     next_step={"action": "wimage", "id": int(m.group(1)), "extra": text})
    if m := re.search(r"\[CHU:(\d+)(?::(\d))?\]", ref):
        role = fonts.ROLES[int(m.group(2))] if m.group(2) and int(m.group(2)) < len(fonts.ROLES) else None
        return reply(msg("⏳ Đang chọn font & kiểu phụ đề theo mô tả…"),
                     next_step={"action": "wstyle", "id": int(m.group(1)), "text": text, "role": role})
    if m := re.search(r"\[NHAC:(\d+)\]", ref):
        return reply(msg("⏳ Đang chọn nhạc theo mô tả…"),
                     next_step={"action": "wmusic", "id": int(m.group(1)), "text": text})
    if m := re.search(r"\[GIONGDOC:(\d+)\]", ref):
        return reply(msg("⏳ Đang chỉnh giọng đọc theo yêu cầu…"),
                     next_step={"action": "wvoice", "id": int(m.group(1)), "text": text})
    if m := re.search(r"\[NV2:([\w-]+)\]", ref):
        return _safe(edit_modern, m.group(1), text)
    if m := re.search(r"\[NV:([\w-]+)\]", ref):
        return _safe(edit_cast, m.group(1), text)
    if not ref and (pv := _safe(pending_voice_text, text)) and pv.get("messages"):
        return pv
    if m := re.search(r"🔁 #(\d+) · Đoạn (\d+)/\d+ – kéo dài", ref):
        return reply(msg("⏳ Đang sửa prompt kéo dài theo mô tả…"),
                     next_step={"action": "revprompt", "id": int(m.group(1)) * 100 + int(m.group(2)) - 1, "text": text,
                                "ext": True})
    if m := (re.search(r"🎬 #(\d+) · Cảnh (\d+)/\d+", ref) or re.search(r"🎬 #(\d+) · Đoạn (1) \(prompt", ref)):
        return reply(msg("⏳ Đang sửa prompt theo mô tả…"),
                     next_step={"action": "revprompt", "id": int(m.group(1)) * 100 + int(m.group(2)) - 1, "text": text})
    if m := re.search(r"#KH(\d+)", ref):
        return _safe(_redo_plan, int(m.group(1)), text, None)
    if m := re.search(r"Kịch bản #(\d+)", ref):
        return reply(msg("⏳ Đang sửa kịch bản theo góp ý…"),
                     next_step={"action": "rewrite", "id": int(m.group(1)), "feedback": text})
    return reply(msg("Để góp ý, hãy <b>Trả lời (Reply)</b> đúng tin nhắn kịch bản/kế hoạch.\n\n" + HELP))


@app.post("/tg/clip")
def tg_clip(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    return _safe(receive_clip, body)


@app.post("/tg/audio")
def tg_audio(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    return _safe(receive_audio, body)


@app.post("/tg/other")
def tg_other(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    what = esc(" ".join(x for x in (str(body.get("kind") or ""), str(body.get("file_name") or ""),
                                     str(body.get("mime_type") or "")) if x))
    return reply(msg(f"🤔 Bot chưa dùng được file này ({what}).\n\n"
                     "• Nhạc nền: gửi file <b>mp3 / m4a</b> (dưới 20 MB)\n"
                     "• Clip cảnh: gửi <b>video mp4</b>, trả lời đúng tin \"Cảnh N\"\n"
                     "• Nhân vật: gửi <b>ảnh</b> kèm chú thích tên – vai"))


@app.post("/tg/photo")
def tg_photo(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    if (stop := _tg_guard(body)) is not None:
        return stop
    return _safe(receive_photo, body)


@app.post("/scheduled/plan")
def scheduled_plan(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    with LOCK:
        lp = latest_plan()
        need = not (lp and lp["status"] == "review") and remaining_days() <= 2
    return _safe(create_plan) if need else reply()


@app.post("/scheduled/daily")
def scheduled_daily(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    return _safe(next_script, True)


@app.post("/continue")
def cont(body: dict = BODY, x_worker_token: str = TOKEN) -> dict:
    _auth(x_worker_token)
    CURRENT_STEP.set({k: v for k, v in body.items() if k not in ("secret", "token")})
    action, n = body.get("action"), body.get("id")
    if action == "render":
        return _safe(do_render, int(n))
    if action == "generate":
        return _safe(do_render, int(n), True)
    if action == "plan":
        return _safe(create_plan)
    if action == "plan_channels":
        return _safe(create_plan, str(body.get("feedback") or "")[:2000] or None)
    if action == "plan_redo":
        p = get_plan(int(n))
        return _safe(create_plan, body.get("feedback") or "Làm một kế hoạch khác hẳn.", p["data"] if p else None)
    if action == "script":
        return _safe(next_script, False, body.get("topic"), int(body["sec"]) if body.get("sec") else None,
                     int(body["scenes"]) if body.get("scenes") else None)
    if action == "wimage":
        return _safe(wisdom_image, int(n), str(body.get("extra") or "")[:1500], str(body.get("source") or "auto"))
    if action == "wvoice":
        return _safe(wisdom_voice_step, int(n), body.get("preset"), body.get("music"), body.get("text"),
                     bool(body.get("draft")))
    if action == "vtry":
        return _safe(voice_try, int(n))
    if action == "kdsample":
        return _safe(khuon_sample)
    if action == "vsample":
        return _safe(setup_sample, int(n))
    if action == "wmusicstep":
        return _safe(wisdom_music_step, int(n), body.get("music"))
    if action == "ownscript":
        return _safe(own_dialogue_script, int(n), str(body.get("text") or "")[:6000])
    if action == "revprompt":
        return _safe(revise_scene_prompt, int(n), str(body.get("text") or "")[:1500], bool(body.get("ext")))
    if action == "wmusic":
        return _safe(music_text, int(n), str(body.get("text") or "")[:1000])
    if action == "wstyle":
        return _safe(wisdom_style_text, int(n), str(body.get("text") or "")[:1000], body.get("role"))
    if action == "rewrite":
        return _safe(rewrite_script, int(n), body.get("feedback"))
    if action == "fixprompt":
        return _safe(fix_prompt, int(n))
    if action == "audio":
        return _safe(change_audio, int(n), body.get("what") or "music")
    if action == "photo":
        return _safe(describe_photo, body.get("path") or "", body.get("caption") or "", body.get("key") or "")
    if action == "paid":
        return _safe(request_paid, int(n), None)
    if action == "newcast":
        return _safe(create_cast, str(body.get("name") or "")[:40], str(body.get("role") or "")[:200])
    return reply()


@app.get("/files")
def files(path: str, x_worker_token: str = TOKEN):
    _auth(x_worker_token)
    p = (DATA / path).resolve()
    if not p.is_relative_to(DATA) or not p.is_file():
        raise HTTPException(404)
    return FileResponse(p)


@app.get("/tiktok/callback", response_class=HTMLResponse)
def tiktok_callback(code: str = "", state: str = "", error: str = "") -> str:
    def page(t: str) -> str:
        return (f"<meta name=viewport content='width=device-width'><body style='font:18px sans-serif;padding:24px'>"
                f"{t}</body>")
    if error or not code:
        return page(f"❌ TikTok báo lỗi: {esc(error or 'thiếu code')}")
    with LOCK:
        states = DB_.kv_get("tiktok_states") or {}
        st = states.pop(state, None)
        DB_.kv_set("tiktok_states", states)
    if not st:
        return page("❌ Link đã hết hạn. Gõ /tiktok trên Telegram để lấy link mới.")
    pub = next((p for p in publishers() if p.account == st["account"]), None)
    if not pub:
        return page("❌ Không tìm thấy tài khoản trong config.yaml.")
    try:
        pub.exchange_code(code)
    except Exception as e:
        return page(f"❌ Kết nối lỗi: {esc(str(e)[:300])}")
    return page(f"✅ Đã kết nối TikTok cho <b>{esc(st['account'])}</b>. Bạn có thể đóng trang này.")
