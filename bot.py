# -*- coding: utf-8 -*-
"""
MAHDI AI - Bale bot starter
Features: chat model switching, image generation, video generation,
SQLite daily quotas, paid-plan expiry, and admin subscription grants.

Install:
    py -m pip install requests

Before running, fill in BALE_TOKEN, ONEXAI_API_KEY and ADMIN_ID below.
Model IDs and availability/pricing can change; verify them against 1xAi /v1/models.
"""

import base64
import datetime as dt
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

import requests

# ------------------------- CONFIG -------------------------

BALE_TOKEN = "your bale bot token"
ONEXAI_API_KEY = "your 1xai token"
ADMIN_ID = 1053803803
ADMIN_USERNAME = "mahdi_kazemi9393"  # Without the @ sign

# Payment settings: use these only with a parent/guardian's approval.
PREMIUM_DAYS = 30
PAYMENT_CARD_NUMBER = "6063731287829468"
PAYMENT_CARD_HOLDER = "مهدی کاظمی"
PREMIUM_PRICE_TOMAN = 365000

BALE_API = f"https://tapi.bale.ai/bot{BALE_TOKEN}"
API_BASE = "https://1xai.ir/v1"
DB_FILE = "mahdi_ai.sqlite3"

# These are example model IDs. Replace them if the provider changes availability.
CHAT_MODELS = {
    # Example IDs shown in 1xAi documentation; verify availability in your account.
    "GPT": "gpt-5-mini",
    "Claude": "claude-haiku-4.5",
    "Gemini": "gemini-3.7-flash",
    "DeepSeek": "DeepSeek-v3",
    "Grok": "grok-4.20",
}
DEFAULT_CHAT_MODEL = "DeepSeek"

# Only these models are available to free users.
FREE_CHAT_MODELS = {"GPT", "DeepSeek"}
PREMIUM_CHAT_MODELS = {"Claude", "Gemini", "Grok"}

# Use a currently available image-output model from /images/models.
IMAGE_MODELS = {
    "GPT Image": "gpt-image-2",
}
DEFAULT_IMAGE_MODEL = "GPT Image"

# 1xAi documents Muse Video models on /video/generations.
VIDEO_MODELS = {
    "Muse Video": "muse-video",
    "Muse Video 20s": "muse-video-20s",
}
DEFAULT_VIDEO_MODEL = "Muse Video"

# Voice chat models on 1xAi. Verify availability and pricing in your account.
AUDIO_TRANSCRIPTION_MODEL = "gpt-4o-transcribe"
AUDIO_SPEECH_MODEL = "gpt-4o-mini-tts"
AUDIO_SPEECH_VOICE = "alloy"
MAX_VOICE_SECONDS = 60
MAX_VOICE_BYTES = 25 * 1024 * 1024

FREE_DAILY_MESSAGES = 12
FREE_DAILY_IMAGES = 1
FREE_DAILY_VIDEOS = 0
PAID_DAILY_MESSAGES = 75
PAID_DAILY_IMAGES = 3
PAID_DAILY_VIDEOS = 1

HTTP = requests.Session()


# ------------------------- DATABASE -------------------------

def db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                plan TEXT NOT NULL DEFAULT 'free',
                expires_at TEXT,
                chat_model TEXT NOT NULL DEFAULT 'GPT',
                image_model TEXT NOT NULL DEFAULT 'GPT Image',
                video_model TEXT NOT NULL DEFAULT 'Muse Video',
                day TEXT,
                messages INTEGER NOT NULL DEFAULT 0,
                images INTEGER NOT NULL DEFAULT 0,
                videos INTEGER NOT NULL DEFAULT 0,
                video_last_at TEXT
            )
        """)
        # Migrate databases created by older versions of MAHDI AI.
        user_columns = {row["name"] for row in c.execute("PRAGMA table_info(users)")}
        if "video_last_at" not in user_columns:
            c.execute("ALTER TABLE users ADD COLUMN video_last_at TEXT")
        c.execute("""
            CREATE TABLE IF NOT EXISTS history (
                user_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS payment_requests (
                request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tracking_code TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            )
        """)


def get_user(uid):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (uid,))
        row = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        today = dt.date.today().isoformat()
        if row["day"] != today:
            c.execute("""
                UPDATE users SET day=?, messages=0, images=0, videos=0
                WHERE user_id=?
            """, (today, uid))
            row = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        if row["plan"] == "premium" and row["expires_at"]:
            if dt.datetime.fromisoformat(row["expires_at"]) <= dt.datetime.now():
                c.execute(
                    "UPDATE users SET plan='free', expires_at=NULL, chat_model=? WHERE user_id=?",
                    (DEFAULT_CHAT_MODEL, uid)
                )
                row = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()

        # Older databases may still have a premium-only model selected on a free account.
        if row["plan"] != "premium" and row["chat_model"] in PREMIUM_CHAT_MODELS:
            c.execute(
                "UPDATE users SET chat_model=? WHERE user_id=?",
                (DEFAULT_CHAT_MODEL, uid)
            )
            row = c.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()

        user = dict(row)
        # Keep older local databases compatible with the current model menu.
        if user["video_model"] not in VIDEO_MODELS:
            user["video_model"] = DEFAULT_VIDEO_MODEL
            c.execute("UPDATE users SET video_model=? WHERE user_id=?",
                      (DEFAULT_VIDEO_MODEL, uid))
        if user["image_model"] not in IMAGE_MODELS:
            user["image_model"] = DEFAULT_IMAGE_MODEL
            c.execute("UPDATE users SET image_model=? WHERE user_id=?",
                      (DEFAULT_IMAGE_MODEL, uid))
        if user["chat_model"] not in CHAT_MODELS:
            user["chat_model"] = DEFAULT_CHAT_MODEL
            c.execute("UPDATE users SET chat_model=? WHERE user_id=?",
                      (DEFAULT_CHAT_MODEL, uid))
        return user


def limits(user):
    if user["plan"] == "premium":
        return PAID_DAILY_MESSAGES, PAID_DAILY_IMAGES, PAID_DAILY_VIDEOS
    return FREE_DAILY_MESSAGES, FREE_DAILY_IMAGES, FREE_DAILY_VIDEOS


VIDEO_COOLDOWN = dt.timedelta(days=3)


def video_cooldown_remaining(uid):
    """Return remaining cooldown, or zero when the user may create a video."""
    user = get_user(uid)
    if user["plan"] != "premium":
        return VIDEO_COOLDOWN
    last_at = user.get("video_last_at")
    if not last_at:
        return dt.timedelta(0)
    try:
        last_time = dt.datetime.fromisoformat(last_at)
    except (TypeError, ValueError):
        return dt.timedelta(0)
    remaining = VIDEO_COOLDOWN - (dt.datetime.now() - last_time)
    return max(remaining, dt.timedelta(0))


def record_video_success(uid):
    """Start the three-day cooldown only after a video is successfully delivered."""
    now = dt.datetime.now().isoformat(timespec="seconds")
    with db() as c:
        c.execute(
            "UPDATE users SET video_last_at=?, videos=videos+1 WHERE user_id=?",
            (now, uid)
        )


def format_duration(value):
    total_seconds = max(0, int(value.total_seconds()))
    days, remainder = divmod(total_seconds, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    parts = []
    if days:
        parts.append(f"{days} روز")
    if hours:
        parts.append(f"{hours} ساعت")
    if minutes and not days:
        parts.append(f"{minutes} دقیقه")
    return " و ".join(parts) or "کمتر از یک دقیقه"


def can_use(uid, kind):
    user = get_user(uid)
    if kind == "video":
        return user["plan"] == "premium" and video_cooldown_remaining(uid).total_seconds() <= 0
    caps = limits(user)
    idx = {"message": 0, "image": 1}[kind]
    used = {"message": user["messages"], "image": user["images"]}[kind]
    return used < caps[idx]


def add_usage(uid, kind):
    col = {"message": "messages", "image": "images", "video": "videos"}[kind]
    with db() as c:
        c.execute(f"UPDATE users SET {col}={col}+1 WHERE user_id=?", (uid,))


def set_user_value(uid, column, value):
    allowed = {"chat_model", "image_model", "video_model"}
    if column not in allowed:
        return
    with db() as c:
        c.execute(f"UPDATE users SET {column}=? WHERE user_id=?", (value, uid))


def history_get(uid):
    with db() as c:
        rows = c.execute(
            "SELECT role,content FROM history WHERE user_id=? ORDER BY rowid DESC LIMIT 12",
            (uid,)
        ).fetchall()
    return [dict(x) for x in reversed(rows)]


def history_add(uid, role, content):
    with db() as c:
        c.execute(
            "INSERT INTO history(user_id,role,content) VALUES (?,?,?)",
            (uid, role, content)
        )
        c.execute("""
            DELETE FROM history WHERE user_id=? AND rowid NOT IN
            (SELECT rowid FROM history WHERE user_id=? ORDER BY rowid DESC LIMIT 12)
        """, (uid, uid))


def history_clear(uid):
    with db() as c:
        c.execute("DELETE FROM history WHERE user_id=?", (uid,))


def create_payment_request(uid, tracking_code):
    with db() as c:
        cur = c.execute(
            "INSERT INTO payment_requests(user_id, tracking_code, created_at) VALUES (?, ?, ?)",
            (uid, tracking_code, dt.datetime.now().isoformat(timespec="seconds"))
        )
        return cur.lastrowid


def pending_payment_requests():
    with db() as c:
        return c.execute(
            "SELECT request_id, user_id, tracking_code, created_at "
            "FROM payment_requests WHERE status='pending' ORDER BY request_id"
        ).fetchall()


def review_payment_request(request_id, decision):
    """Atomically review one pending request and activate premium on approval."""
    if decision not in ("approved", "rejected"):
        raise ValueError("Invalid payment decision")

    with db() as c:
        row = c.execute(
            "SELECT user_id FROM payment_requests "
            "WHERE request_id=? AND status='pending'",
            (request_id,)
        ).fetchone()
        if row is None:
            return None

        uid = int(row["user_id"])
        cur = c.execute(
            "UPDATE payment_requests SET status=? "
            "WHERE request_id=? AND status='pending'",
            (decision, request_id)
        )
        if cur.rowcount != 1:
            return None

        if decision == "approved":
            expiry = (
                dt.datetime.now() + dt.timedelta(days=PREMIUM_DAYS)
            ).isoformat(timespec="seconds")
            c.execute(
                "UPDATE users SET plan='premium', expires_at=? WHERE user_id=?",
                (expiry, uid)
            )
        return uid


def payment_review_keyboard(request_id):
    return {
        "inline_keyboard": [[
            {"text": "✅ تأیید پرداخت", "callback_data": f"pay_ok_{request_id}"},
            {"text": "❌ رد پرداخت", "callback_data": f"pay_no_{request_id}"}
        ]]
    }


def handle_callback_query(callback):
    callback_id = callback.get("id")
    actor_id = callback.get("from", {}).get("id")
    data = callback.get("data", "")

    if actor_id != ADMIN_ID:
        if callback_id:
            try:
                bale_call("answerCallbackQuery", {
                    "callback_query_id": callback_id,
                    "text": "اجازه انجام این کار را نداری.",
                    "show_alert": True
                })
            except Exception:
                pass
        return

    if not (data.startswith("pay_ok_") or data.startswith("pay_no_")):
        return

    try:
        request_id = int(data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        return

    decision = "approved" if data.startswith("pay_ok_") else "rejected"
    uid = review_payment_request(request_id, decision)

    if callback_id:
        message = (
            "پرداخت تأیید و اشتراک فعال شد."
            if decision == "approved"
            else "درخواست پرداخت رد شد."
        ) if uid is not None else "این درخواست قبلاً بررسی شده یا وجود ندارد."
        try:
            bale_call("answerCallbackQuery", {
                "callback_query_id": callback_id,
                "text": message,
                "show_alert": True
            })
        except Exception as e:
            print("CALLBACK ANSWER ERROR:", repr(e))

    msg = callback.get("message", {})
    admin_chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    if admin_chat_id and message_id:
        try:
            bale_call("editMessageReplyMarkup", {
                "chat_id": admin_chat_id,
                "message_id": message_id,
                "reply_markup": json.dumps({"inline_keyboard": []}, ensure_ascii=False)
            })
        except Exception as e:
            print("REMOVE PAYMENT BUTTONS ERROR:", repr(e))

    if uid is None:
        return

    if decision == "approved":
        send_text(
            uid,
            f"پرداختت تأیید شد و اشتراک ویژه برای {PREMIUM_DAYS} روز فعال شد. 🎉",
            main_keyboard()
        )
        if admin_chat_id:
            send_text(admin_chat_id, f"✅ درخواست شماره {request_id} برای کاربر {uid} تأیید شد.")
    else:
        send_text(
            uid,
            "درخواست پرداختت تأیید نشد. اگر فکر می‌کنی اشتباهی رخ داده، با پشتیبانی تماس بگیر.",
            main_keyboard()
        )
        if admin_chat_id:
            send_text(admin_chat_id, f"❌ درخواست شماره {request_id} برای کاربر {uid} رد شد.")


# ------------------------- BALE API -------------------------

def bale_call(method, payload=None, files=None, timeout=60):
    url = f"{BALE_API}/{method}"
    response = HTTP.post(url, data=payload, files=files, timeout=timeout)
    try:
        result = response.json()
    except Exception:
        raise RuntimeError(f"Bale returned HTTP {response.status_code}")
    if not response.ok or not result.get("ok", False):
        raise RuntimeError(f"Bale API error: {result}")
    return result


def send_text(chat_id, text, keyboard=None):
    data = {"chat_id": chat_id, "text": text}
    if keyboard:
        data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
    return bale_call("sendMessage", data)


def send_photo(chat_id, photo_url, caption="تصویر آماده شد 🎨"):
    return bale_call("sendPhoto", {
        "chat_id": chat_id, "photo": photo_url, "caption": caption
    })


def send_video_file(chat_id, path, caption="ویدیوی شما آماده شد 🎬"):
    with open(path, "rb") as f:
        return bale_call(
            "sendVideo",
            {"chat_id": str(chat_id), "caption": caption},
            files={"video": (Path(path).name, f, "video/mp4")},
            timeout=180
        )


def download_bale_file(file_id):
    """Download a voice file from Bale using getFile."""
    info = bale_call("getFile", {"file_id": file_id}).get("result", {})
    file_path = info.get("file_path")
    if not file_path:
        raise RuntimeError(f"مسیر فایل صوتی از بله دریافت نشد: {info}")
    url = f"https://tapi.bale.ai/file/bot{BALE_TOKEN}/{file_path}"
    response = HTTP.get(url, timeout=120)
    if not response.ok:
        raise RuntimeError(f"دریافت ویس از بله ناموفق بود: HTTP {response.status_code}")
    if len(response.content) > MAX_VOICE_BYTES:
        raise RuntimeError("حجم ویس بیشتر از حد مجاز است.")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=Path(file_path).suffix or ".ogg")
    tmp.write(response.content)
    tmp.close()
    return tmp.name


def transcribe_voice(path):
    """Convert an incoming voice recording to text with 1xAi."""
    url = f"{API_BASE}/audio/transcriptions"
    headers = {"Authorization": f"Bearer {ONEXAI_API_KEY}"}
    with open(path, "rb") as audio:
        response = HTTP.post(
            url,
            headers=headers,
            data={"model": AUDIO_TRANSCRIPTION_MODEL},
            files={"file": (Path(path).name, audio, "audio/ogg")},
            timeout=180
        )
    if not response.ok:
        raise RuntimeError(
            f"Audio transcription API HTTP {response.status_code}: {response.text[:600]}"
        )
    transcript = response.json().get("text", "").strip()
    if not transcript:
        raise RuntimeError("متن قابل تشخیصی از ویس دریافت نشد.")
    return transcript


def synthesize_voice(text):
    """Convert the assistant's reply to OGG/Opus audio for Bale voice messages."""
    response = HTTP.post(
        f"{API_BASE}/audio/speech",
        headers=api_headers(),
        json={
            "model": AUDIO_SPEECH_MODEL,
            "voice": AUDIO_SPEECH_VOICE,
            "input": text[:12000],
            "response_format": "opus"
        },
        timeout=240
    )
    if not response.ok:
        raise RuntimeError(
            f"Audio speech API HTTP {response.status_code}: {response.text[:600]}"
        )
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".ogg")
    tmp.write(response.content)
    tmp.close()
    return tmp.name


def send_voice_file(chat_id, path, caption=None):
    payload = {"chat_id": str(chat_id)}
    if caption:
        payload["caption"] = caption
    with open(path, "rb") as audio:
        return bale_call(
            "sendVoice",
            payload,
            files={"voice": (Path(path).name, audio, "audio/ogg")},
            timeout=180
        )


def main_keyboard():
    return {
        "keyboard": [
            [{"text": "💬 گفت‌وگو"}, {"text": "🧠 تغییر مدل"}],
            [{"text": "🎨 ساخت تصویر"}, {"text": "🎬 ساخت ویدیو"}],
            [{"text": "👤 حساب من"}, {"text": "🧹 پاک کردن حافظه"}],
            [{"text": "💎 اشتراک"}, {"text": "🏠 منوی اصلی"}],
        ],
        "resize_keyboard": True
    }


def model_keyboard(kind):
    names = {
        "chat": list(CHAT_MODELS.keys()),
        "image": list(IMAGE_MODELS.keys()),
        "video": list(VIDEO_MODELS.keys()),
    }[kind]
    rows = [[{"text": n}] for n in names]
    rows.append([{"text": "⬅️ بازگشت"}])
    return {"keyboard": rows, "resize_keyboard": True}


# ------------------------- 1xAI: CHAT / IMAGE / VIDEO -------------------------

def api_headers():
    return {
        "Authorization": f"Bearer {ONEXAI_API_KEY}",
        "Content-Type": "application/json",
    }


def ask_ai(uid, prompt, model_id):
    messages = [{"role": "system", "content":
                 "You are a helpful assistant. Reply in the user's language."}]
    messages.extend(history_get(uid))
    messages.append({"role": "user", "content": prompt})
    r = HTTP.post(
        f"{API_BASE}/chat/completions",
        headers=api_headers(),
        json={"model": model_id, "messages": messages, "temperature": 0.7},
        timeout=120
    )
    if not r.ok:
        raise RuntimeError(f"Chat API HTTP {r.status_code}: {r.text[:700]}")
    answer = r.json()["choices"][0]["message"]["content"]
    if not isinstance(answer, str):
        answer = json.dumps(answer, ensure_ascii=False)
    history_add(uid, "user", prompt)
    history_add(uid, "assistant", answer)
    return answer


def generate_image(prompt, model_id):
    r = HTTP.post(
        f"{API_BASE}/images/generations",
        headers=api_headers(),
        json={"model": model_id, "prompt": prompt, "size": "1024x1024"},
        timeout=240
    )
    if not r.ok:
        raise RuntimeError(f"Image API HTTP {r.status_code}: {r.text[:700]}")
    data = r.json().get("data", [])
    if not data:
        raise RuntimeError("مدل تصویری خروجی نداد.")
    item = data[0]
    if item.get("url"):
        return item["url"]
    if item.get("b64_json"):
        raw = base64.b64decode(item["b64_json"])
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".png")
        tmp.write(raw)
        tmp.close()
        return tmp.name
    raise RuntimeError("فرمت تصویر برگشتی شناخته نشد.")


def generate_video_job(prompt, model_id):
    r = HTTP.post(
        f"{API_BASE}/video/generations",
        headers=api_headers(),
        json={"model": model_id, "prompt": prompt},
        timeout=90
    )
    if not r.ok:
        raise RuntimeError(f"Video API HTTP {r.status_code}: {r.text[:700]}")
    return r.json()


def wait_and_download_video(job, max_wait=1800):
    job_id = job.get("task_id") or job.get("id")
    if not job_id:
        raise RuntimeError(f"شناسهٔ کار ویدیو در پاسخ وجود ندارد: {job}")

    deadline = time.time() + max_wait
    while time.time() < deadline:
        r = HTTP.get(f"{API_BASE}/video/generations/{job_id}",
                     headers={"Authorization": f"Bearer {ONEXAI_API_KEY}"}, timeout=60)
        if not r.ok:
            raise RuntimeError(f"Video status HTTP {r.status_code}: {r.text[:500]}")
        status_data = r.json()
        status = status_data.get("status_normalized")
        if status == "succeeded":
            break
        if status == "failed":
            raise RuntimeError(f"ساخت ویدیو ناموفق بود: {status_data}")
        time.sleep(10)
    else:
        raise TimeoutError("ساخت ویدیو بیش از زمان مجاز طول کشید.")

    content_url = f"{API_BASE}/video/generations/{job_id}/content"
    video = HTTP.get(content_url,
                     headers={"Authorization": f"Bearer {ONEXAI_API_KEY}"}, timeout=180)
    if not video.ok:
        raise RuntimeError(f"دریافت ویدیو ناموفق بود: HTTP {video.status_code}: {video.text[:300]}")
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".mp4")
    tmp.write(video.content)
    tmp.close()
    return tmp.name


# ------------------------- BOT LOGIC -------------------------

user_modes = {}  # uid -> "chat", "image_prompt", "video_prompt", "choose_chat", ...


def send_home(chat_id):
    send_text(
        chat_id,
        "سلام! به MAHDI AI خوش اومدی 🤖\nاز دکمه‌های زیر استفاده کن.",
        main_keyboard()
    )


def handle_message(message):
    global ADMIN_ID
    sender = message.get("from", {})
    uid = sender.get("id")
    sender_username = (sender.get("username") or "").lstrip("@").lower()
    if uid and sender_username == ADMIN_USERNAME.lower():
        ADMIN_ID = uid
        print(f"Admin account detected: {ADMIN_USERNAME} (numeric ID: {ADMIN_ID})")
    chat_id = message.get("chat", {}).get("id")
    text_in = (message.get("text") or "").strip()
    caption_in = (message.get("caption") or "").strip()
    voice = message.get("voice")
    photos = message.get("photo") or []
    if not uid or not chat_id or (not text_in and not caption_in and not voice and not photos):
        return

    if text_in == "/id":
        send_text(chat_id, f"شناسه عددی شما: {uid}")
        return

    user = get_user(uid)
    mode = user_modes.get(uid)

    if text_in in ("/start", "🏠 منوی اصلی"):
        user_modes.pop(uid, None)
        send_home(chat_id)
        return

    if text_in == "🧠 تغییر مدل":
        send_text(chat_id, "کدام دسته از مدل‌ها را می‌خواهی تغییر بدهی؟",
                  {"keyboard": [[{"text": "💬 مدل چت"}],
                                [{"text": "🎨 مدل تصویر"}],
                                [{"text": "🎬 مدل ویدیو"}],
                                [{"text": "⬅️ بازگشت"}]], "resize_keyboard": True})
        user_modes[uid] = "choose_category"
        return

    if text_in == "💬 مدل چت":
        user_modes[uid] = "choose_chat"
        send_text(chat_id, "مدل چت را انتخاب کن:", model_keyboard("chat"))
        return
    if text_in == "🎨 مدل تصویر":
        user_modes[uid] = "choose_image"
        send_text(chat_id, "مدل تصویرساز را انتخاب کن:", model_keyboard("image"))
        return
    if text_in == "🎬 مدل ویدیو":
        user_modes[uid] = "choose_video"
        send_text(chat_id, "مدل ویدیو را انتخاب کن:", model_keyboard("video"))
        return

    if mode == "choose_category" and text_in == "⬅️ بازگشت":
        user_modes.pop(uid, None)
        send_home(chat_id)
        return
    if mode == "choose_chat" and text_in in CHAT_MODELS:
        # Claude, Gemini and Grok require an active premium subscription.
        if text_in in PREMIUM_CHAT_MODELS and user["plan"] != "premium":
            send_text(
                chat_id,
                "🔒 شما اشتراک پریمیوم ندارید.\n"
                "برای استفاده از مدل‌های Claude، Gemini و Grok باید اشتراک پریمیوم بخرید. 💎\n"
                "برای خرید اشتراک، دکمهٔ «💎 اشتراک» را بزنید.\n"
                "مدل‌های ChatGPT و DeepSeek برای کاربران رایگان فعال هستند.",
                main_keyboard()
            )
            return

        set_user_value(uid, "chat_model", text_in)
        user_modes.pop(uid, None)
        send_text(chat_id, f"مدل چت روی {text_in} تنظیم شد ✅", main_keyboard())
        return
    if mode == "choose_image" and text_in in IMAGE_MODELS:
        set_user_value(uid, "image_model", text_in)
        user_modes.pop(uid, None)
        send_text(chat_id, f"مدل تصویر روی {text_in} تنظیم شد ✅", main_keyboard())
        return
    if mode == "choose_video" and text_in in VIDEO_MODELS:
        set_user_value(uid, "video_model", text_in)
        user_modes.pop(uid, None)
        send_text(chat_id, f"مدل ویدیو روی {text_in} تنظیم شد ✅", main_keyboard())
        return

    if text_in == "💬 گفت‌وگو":
        user_modes[uid] = "chat"
        send_text(chat_id, f"پیامت را بفرست. مدل فعلی: {user['chat_model']}", main_keyboard())
        return
    if text_in == "🎨 ساخت تصویر":
        if not can_use(uid, "image"):
            send_text(chat_id, "سهمیه ساخت تصویر امروزت تمام شده یا نیاز به اشتراک ویژه داری.")
            return
        user_modes[uid] = "image_prompt"
        send_text(chat_id, "توضیحات تصویر را بفرست. ساخت تصویر ممکن است هزینهٔ جداگانه داشته باشد.")
        return
    if text_in == "🎬 ساخت ویدیو":
        user = get_user(uid)
        if user["plan"] != "premium":
            send_text(chat_id, "🔒 ساخت ویدیو مخصوص کاربران پریمیوم است؛ برای فعال‌سازی اشتراک دکمهٔ 💎 اشتراک را بزن.", main_keyboard())
            return
        remaining = video_cooldown_remaining(uid)
        if remaining.total_seconds() > 0:
            send_text(
                chat_id,
                "⏳ سهمیه ساخت ویدیوی شما هنوز در دوره انتظار است.\n"
                f"زمان باقی‌مانده: {format_duration(remaining)}\n"
                "کاربران پریمیوم هر ۳ روز یک‌بار می‌توانند یک ویدیو بسازند.",
                main_keyboard()
            )
            return
        user_modes[uid] = "video_prompt"
        send_text(chat_id, "توضیحات ویدیوی موردنظرت را بفرست.\nسهمیه پریمیوم: هر ۳ روز یک ویدیو.")
        return
    if text_in == "🧹 پاک کردن حافظه":
        history_clear(uid)
        send_text(chat_id, "حافظه گفت‌وگو پاک شد ✅", main_keyboard())
        return
    if text_in == "👤 حساب من":
        u = get_user(uid)
        m, i, v = limits(u)
        exp = u["expires_at"] or "ندارد"
        if u["plan"] == "premium":
            remaining = video_cooldown_remaining(uid)
            video_status = (
                f"آماده ساخت (هر ۳ روز یک ویدیو)"
                if remaining.total_seconds() <= 0
                else f"ویدیوی بعدی تا {format_duration(remaining)} دیگر"
            )
        else:
            video_status = "فقط ویژه پریمیوم"
        send_text(chat_id,
            f"شناسه: {uid}\nپلن: {u['plan']}\nانقضا: {exp}\n"
            f"مدل چت: {u['chat_model']}\n"
            f"مصرف امروز: چت {u['messages']}/{m} | تصویر {u['images']}/{i}\n"
            f"وضعیت ویدیو: {video_status}",
            main_keyboard())
        return
    if text_in == "💎 اشتراک":
        configured = bool(
            PAYMENT_CARD_NUMBER
            and PAYMENT_CARD_HOLDER
            and PREMIUM_PRICE_TOMAN
        )

        if not configured:
            send_text(
                chat_id,
                "خرید اشتراک هنوز توسط مدیر تنظیم نشده است.",
                main_keyboard()
            )
            return

        user_modes[uid] = "payment_ref"
        send_text(
            chat_id,
            f"💎 بسته ویژه ۳۰ روزه MAHDI AI\n\n"
            f"مبلغ: {PREMIUM_PRICE_TOMAN} تومان\n"
            f"به نام: {PAYMENT_CARD_HOLDER}\n"
            f"شماره کارت: {PAYMENT_CARD_NUMBER}\n\n"
            "پس از پرداخت، عکس رسید را بفرست.\n"
            "می‌توانی توضیحات یا کد پیگیری را هم در کپشن عکس بنویسی.\n"
            "اگر عکس نداری، کد پیگیری را جداگانه بفرست.\n\n"
            "رمز کارت، CVV2 و رمز یک‌بارمصرف را هرگز ارسال نکن.\n"
            "اشتراک پس از بررسی مدیر فعال می‌شود.\n"
            "برای لغو، کلمه «لغو» را بفرست."
        )
        return

    if text_in == "⬅️ بازگشت":
        user_modes.pop(uid, None)
        send_home(chat_id)
        return

    # Admin command: /grant USER_ID DAYS
    if uid == ADMIN_ID and text_in.startswith("/grant "):
        try:
            _, target, days = text_in.split()
            target, days = int(target), int(days)
            expiry = (dt.datetime.now() + dt.timedelta(days=days)).isoformat(timespec="seconds")
            get_user(target)
            with db() as c:
                c.execute("UPDATE users SET plan='premium', expires_at=? WHERE user_id=?",
                          (expiry, target))
            send_text(chat_id, f"اشتراک ویژه برای {target} به مدت {days} روز فعال شد.")
        except Exception:
            send_text(chat_id, "فرمت درست: /grant USER_ID DAYS")
        return

    # Admin payment review commands.
    if uid == ADMIN_ID and text_in == "/pending":
        rows = pending_payment_requests()
        if not rows:
            send_text(chat_id, "درخواست پرداختِ در انتظار بررسی وجود ندارد.")
        else:
            lines = ["درخواست‌های پرداخت در انتظار بررسی:"]
            for row in rows:
                lines.append(
                    f"#{row['request_id']} | کاربر: {row['user_id']} | "
                    f"کد پیگیری: {row['tracking_code']} | {row['created_at']}"
                )
            lines.append("برای فعال‌سازی: /approve USER_ID DAYS")
            send_text(chat_id, "\n".join(lines))
        return

    if uid == ADMIN_ID and text_in.startswith("/approve "):
        try:
            _, target, days = text_in.split()
            target, days = int(target), int(days)
            if days < 1 or days > 365:
                raise ValueError("days out of range")
            get_user(target)
            expiry = (dt.datetime.now() + dt.timedelta(days=days)).isoformat(timespec="seconds")
            with db() as c:
                c.execute(
                    "UPDATE users SET plan='premium', expires_at=? WHERE user_id=?",
                    (expiry, target)
                )
                c.execute(
                    "UPDATE payment_requests SET status='approved' "
                    "WHERE user_id=? AND status='pending'",
                    (target,)
                )
            send_text(chat_id, f"اشتراک کاربر {target} به مدت {days} روز فعال شد.")
            send_text(target, f"پرداخت بررسی شد؛ اشتراک ویژه برای {days} روز فعال شد. 🎉")
        except Exception:
            send_text(chat_id, "فرمت درست: /approve USER_ID DAYS")
        return

    if uid == ADMIN_ID and text_in.startswith("/reject "):
        try:
            _, target = text_in.split()
            target = int(target)
            with db() as c:
                c.execute(
                    "UPDATE payment_requests SET status='rejected' "
                    "WHERE user_id=? AND status='pending'",
                    (target,)
                )
            send_text(chat_id, f"درخواست‌های در انتظار کاربر {target} رد شدند.")
            send_text(target, "درخواست پرداخت تأیید نشد. اگر اشتباهی رخ داده، با پشتیبانی تماس بگیر.")
        except Exception:
            send_text(chat_id, "فرمت درست: /reject USER_ID")
        return

    # Cancel an unfinished payment submission.
    if mode == "payment_ref" and text_in == "لغو":
        user_modes.pop(uid, None)
        send_text(chat_id, "درخواست پرداخت لغو شد.", main_keyboard())
        return

    # Photo receipt with optional explanatory caption.
    if mode == "payment_ref" and photos:
        photo_file_id = photos[-1].get("file_id")
        if not photo_file_id:
            send_text(chat_id, "عکس رسید دریافت نشد؛ لطفاً دوباره ارسالش کن.")
            return

        proof_text = caption_in or "رسید تصویری (بدون توضیح یا کد پیگیری)"
        request_id = create_payment_request(uid, proof_text[:500])
        user_modes.pop(uid, None)
        try:
            if ADMIN_ID:
                admin_caption = (
                    "💎 رسید تصویری اشتراک MAHDI AI\n"
                    f"شماره درخواست: {request_id}\n"
                    f"شناسه کاربر: {uid}\n"
                    f"مبلغ: {PREMIUM_PRICE_TOMAN} تومان\n"
                    f"مدت اشتراک: {PREMIUM_DAYS} روز\n"
                    f"توضیح/کد پیگیری: {proof_text[:500]}\n"
                    f"زمان ثبت: {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    "پس از بررسی رسید، یکی از دکمه‌ها را بزن:"
                )
                bale_call("sendPhoto", {
                    "chat_id": str(ADMIN_ID),
                    "photo": photo_file_id,
                    "caption": admin_caption,
                    "reply_markup": json.dumps(payment_review_keyboard(request_id), ensure_ascii=False)
                })
            send_text(
                chat_id,
                f"عکس رسید ثبت شد؛ شماره درخواست: {request_id}. پس از بررسی مدیر نتیجه اعلام می‌شود.",
                main_keyboard()
            )
        except Exception as e:
            user_modes[uid] = "payment_ref"
            print("ADMIN PAYMENT PHOTO NOTIFICATION ERROR:", repr(e))
            send_text(
                chat_id,
                "ارسال رسید برای مدیر ناموفق بود. لطفاً دوباره عکس رسید را بفرست یا کد پیگیری را ارسال کن."
            )
        return

    # Text-only tracking code is also accepted.
    if mode == "payment_ref" and (text_in or caption_in):
        tracking_code = (text_in or caption_in).strip()
        if len(tracking_code) < 4 or len(tracking_code) > 500:
            send_text(chat_id, "متن یا کد پیگیری معتبر را بفرست؛ اطلاعات محرمانه کارت را ارسال نکن.")
            return
        request_id = create_payment_request(uid, tracking_code)
        user_modes.pop(uid, None)
        send_text(
            chat_id,
            f"درخواست پرداخت ثبت شد؛ شماره درخواست: {request_id}. پس از بررسی مدیر نتیجه اعلام می‌شود.",
            main_keyboard()
        )
        if ADMIN_ID:
            try:
                send_text(
                    ADMIN_ID,
                    "💎 درخواست اشتراک جدید MAHDI AI\n"
                    f"شماره درخواست: {request_id}\n"
                    f"شناسه کاربر: {uid}\n"
                    f"مبلغ: {PREMIUM_PRICE_TOMAN} تومان\n"
                    f"مدت اشتراک: {PREMIUM_DAYS} روز\n"
                    f"متن/کد پیگیری: {tracking_code}\n"
                    f"زمان ثبت: {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
                    "پس از بررسی پرداخت، یکی از دکمه‌ها را بزن:",
                    payment_review_keyboard(request_id)
                )
            except Exception as e:
                print("ADMIN PAYMENT NOTIFICATION ERROR:", repr(e))
                send_text(chat_id, "درخواستت ثبت شد، اما ارسال اعلان به مدیر با خطا روبه‌رو شد. لطفاً بعداً پیگیری کن.")
        return

    # State-driven prompt handling
    if mode == "image_prompt":
        try:
            send_text(chat_id, "در حال ساخت تصویر... ممکن است کمی طول بکشد.")
            image_result = generate_image(text_in, IMAGE_MODELS[user["image_model"]])
            add_usage(uid, "image")
            if image_result.startswith("http"):
                send_photo(chat_id, image_result)
            else:
                with open(image_result, "rb") as f:
                    bale_call("sendPhoto", {"chat_id": str(chat_id)},
                              files={"photo": ("generated.png", f, "image/png")})
                os.unlink(image_result)
        except Exception as e:
            send_text(chat_id, f"خطا در ساخت تصویر:\n{e}")
        finally:
            user_modes.pop(uid, None)
        return

    if mode == "video_prompt":
        video_path = None
        try:
            user = get_user(uid)
            remaining = video_cooldown_remaining(uid)
            if user["plan"] != "premium":
                send_text(chat_id, "🔒 ساخت ویدیو فقط برای کاربران پریمیوم فعال است.", main_keyboard())
                return
            if remaining.total_seconds() > 0:
                send_text(
                    chat_id,
                    "⏳ هنوز زمان ساخت ویدیوی بعدی نرسیده است.\n"
                    f"زمان باقی‌مانده: {format_duration(remaining)}",
                    main_keyboard()
                )
                return
            send_text(chat_id, "درخواست ویدیو ثبت شد؛ ساخت آن ممکن است چند دقیقه طول بکشد.")
            job = generate_video_job(text_in, VIDEO_MODELS[user["video_model"]])
            video_path = wait_and_download_video(job)
            send_video_file(chat_id, video_path)
            record_video_success(uid)
        except Exception as e:
            send_text(chat_id, f"خطا در ساخت ویدیو:\n{e}")
        finally:
            if video_path and os.path.exists(video_path):
                try:
                    os.unlink(video_path)
                except OSError:
                    pass
            user_modes.pop(uid, None)
        return

    # Premium voice chat: voice input always receives a voice reply.
    if voice:
        user = get_user(uid)
        if user["plan"] != "premium":
            send_text(
                chat_id,
                "🔒 گفت‌وگوی صوتی مخصوص کاربران پریمیوم است. برای فعال‌سازی، اشتراک تهیه کن. 💎",
                main_keyboard()
            )
            return

        # Bale may provide duration in seconds or milliseconds, depending on
        # the voice payload/client. Normalize millisecond values before checking.
        raw_duration = voice.get("duration") or 0
        try:
            duration = float(raw_duration)
        except (TypeError, ValueError):
            duration = 0

        if duration > 1000:
            duration /= 1000.0

        if duration > MAX_VOICE_SECONDS:
            send_text(chat_id, f"مدت ویس نباید بیشتر از {MAX_VOICE_SECONDS} ثانیه باشد.")
            return

        if not can_use(uid, "message"):
            send_text(chat_id, "سهمیه پیام روزانه‌ات تمام شده. فردا دوباره امتحان کن.")
            return

        voice_path = None
        reply_path = None
        try:
            send_text(chat_id, "ویست دریافت شد؛ دارم گوش می‌دهم... 🎧")
            voice_path = download_bale_file(voice.get("file_id"))
            transcript = transcribe_voice(voice_path)
            answer = ask_ai(uid, transcript, CHAT_MODELS[user["chat_model"]])
            add_usage(uid, "message")
            reply_path = synthesize_voice(answer)
            send_voice_file(chat_id, reply_path)
        except Exception as e:
            send_text(
                chat_id,
                "در پردازش گفت‌وگوی صوتی خطا رخ داد. "
                f"جزئیات: {e}\n\nاگر پاسخ صوتی ساخته نشد، دوباره تلاش کن."
            )
        finally:
            for temp_path in (voice_path, reply_path):
                if temp_path and os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
        return

    # Default: treat ordinary text as chat.
    # Re-check here as well, so an expired/free account cannot keep using a premium model.
    user = get_user(uid)
    if user["plan"] != "premium" and user["chat_model"] in PREMIUM_CHAT_MODELS:
        set_user_value(uid, "chat_model", DEFAULT_CHAT_MODEL)
        user = get_user(uid)
        send_text(
            chat_id,
            "🔒 این مدل مخصوص کاربران پریمیوم است و اشتراک شما فعال نیست.\n"
            "مدل به DeepSeek تغییر کرد. برای استفاده از Claude، Gemini و Grok "
            "اشتراک پریمیوم بخرید. 💎",
            main_keyboard()
        )
        return

    if not can_use(uid, "message"):
        send_text(chat_id, "سهمیه پیام روزانه‌ات تمام شده. فردا دوباره امتحان کن یا اشتراک ویژه بگیر.")
        return
    try:
        send_text(chat_id, "در حال فکر کردن... ⏳")
        answer = ask_ai(uid, text_in, CHAT_MODELS[user["chat_model"]])
        add_usage(uid, "message")
        send_text(chat_id, answer, main_keyboard())
    except Exception as e:
        send_text(chat_id, f"خطای هوش مصنوعی:\n{e}")


def main():
    if "PASTE_YOUR_" in BALE_TOKEN or "PASTE_YOUR_" in ONEXAI_API_KEY:
        print("ابتدا BALE_TOKEN و ONEXAI_API_KEY را در ابتدای فایل وارد کن.")
        return
    if ADMIN_ID == 0:
        print("ADMIN_ID را با شناسه عددی خودت جایگزین کن.")
        return

    init_db()
    print("MAHDI AI BOT STARTED - 1xAi")
    offset = 0

    while True:
        try:
            r = HTTP.get(
                f"{BALE_API}/getUpdates",
                params={"offset": offset, "timeout": 25},
                timeout=35
            )
            r.raise_for_status()
            updates = r.json().get("result", [])
            for update in updates:
                offset = update["update_id"] + 1
                if "message" in update:
                    try:
                        handle_message(update["message"])
                    except Exception as e:
                        print("MESSAGE ERROR:", repr(e))
                elif "callback_query" in update:
                    try:
                        handle_callback_query(update["callback_query"])
                    except Exception as e:
                        print("CALLBACK ERROR:", repr(e))
        except KeyboardInterrupt:
            print("Bot stopped.")
            break
        except Exception as e:
            print("POLLING ERROR:", repr(e))
            time.sleep(4)


if __name__ == "__main__":
    main()
