"""Google Cloud Text-to-Speech, Chirp 3: HD voices — the reading voice of topic 3 (Lời răn dạy).

REST v1 `text:synthesize` with an API key (env GOOGLE_TTS_API_KEY, sent in the X-goog-api-key header so it never
appears in a logged URL). Chirp 3: HD has no pitch control and no word timings: the reading template reads it phrase
by phrase and does pitch / emphasis afterwards (khuondoc). Transient failures (HTTP 429 / 5xx, network) are retried
with the shared backoff (video.tts_retry → TTSUnavailable); everything else is a GoogleTTSError with a hint.
"""
from __future__ import annotations

import base64
import logging
import os
from pathlib import Path

import httpx

from .video import TTSTransient, tts_retry

log = logging.getLogger(__name__)

API = "https://texttospeech.googleapis.com/v1"
LANG = "vi-VN"
DEFAULT = "Charon"
USAGE_HOOK = None  # worker: called with the number of characters sent (monthly counter, free tier 1M)
_post = httpx.post  # tests replace it


class GoogleTTSError(RuntimeError):
    """Google refused the request (no / wrong key, API not enabled, billing, unknown voice): retrying will not help
    until the setup is fixed."""


def key() -> str:
    return os.getenv("GOOGLE_TTS_API_KEY", "").strip()


def available() -> bool:
    return bool(key())


def voices() -> dict[str, str]:
    """Chirp 3: HD voice names → character (Vietnamese). Same 30 names as Gemini TTS."""
    from .wisdom import GEMINI_VOICES
    return GEMINI_VOICES


def voice_name(name: str) -> str:
    return f"{LANG}-Chirp3-HD-{name if name in voices() else DEFAULT}"


SETUP = ("Cần khoá Google Cloud Text-to-Speech: thêm GOOGLE_TTS_API_KEY vào file .env trên VPS rồi chạy lệnh cập "
         "nhật (xem HUONG_DAN.md → Giọng Google).")


def _hint(status: int, message: str) -> str:
    m = message.lower()
    if status in (400, 401, 403) and ("api key not valid" in m or "api_key_invalid" in m or "api key expired" in m):
        why = "khoá GOOGLE_TTS_API_KEY không đúng"
    elif status == 403 and ("billing" in m):
        why = "dự án Google Cloud chưa bật thanh toán (billing) — Text-to-Speech cần bật dù vẫn trong mức miễn phí"
    elif status == 403 and ("has not been used" in m or "disabled" in m or "not enabled" in m):
        why = "chưa bật Cloud Text-to-Speech API trong dự án Google Cloud"
    elif status == 403 and ("restrict" in m or "blocked" in m):
        why = "khoá đang bị giới hạn, chưa cho phép Cloud Text-to-Speech API"
    elif status == 400 and "voice" in m:
        why = "Google không có giọng này cho tiếng Việt"
    else:
        why = f"HTTP {status}"
    return f"Google TTS từ chối ({why}): {message[:200]}"


def synth(text: str, name: str, out: Path, rate: float = 1.0) -> Path:
    """One request → `out` (WAV, 24 kHz). rate = speakingRate (0.25–4, 1 = normal)."""
    if not available():
        raise GoogleTTSError(SETUP)
    cfg = {"audioEncoding": "LINEAR16", "sampleRateHertz": 24000, "speakingRate": round(max(0.25, min(4.0, rate)), 3)}
    body = {"input": {"text": text}, "voice": {"languageCode": LANG, "name": voice_name(name)}, "audioConfig": cfg}

    def call() -> Path:
        r = _post(f"{API}/text:synthesize", json=body, timeout=60,
                       headers={"X-goog-api-key": key(), "Content-Type": "application/json"})
        if r.status_code == 429 or r.status_code >= 500:
            raise TTSTransient(f"HTTP {r.status_code}")
        if r.status_code >= 400:
            try:
                message = str(r.json().get("error", {}).get("message") or r.text)
            except ValueError:
                message = r.text
            if r.status_code == 400 and "speaking" in message.lower() and "speakingRate" in cfg:
                cfg.pop("speakingRate")  # the voice does not take a rate: the template's pace fit does it instead
                log.warning("Google TTS: bỏ speakingRate (%s)", message[:120])
                return call()
            raise GoogleTTSError(_hint(r.status_code, message))
        data = base64.b64decode(r.json()["audioContent"])
        if not data:
            raise TTSTransient("empty audio")
        out.write_bytes(data)
        if USAGE_HOOK:
            USAGE_HOOK(len(text))
        return out
    return tts_retry(call, "Google TTS", service="Google")
