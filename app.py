import os
import time
from datetime import datetime, timezone
import threading
import sqlite3
import logging
import requests
import json
import re
import difflib
from flask import Flask, redirect, request, session, render_template_string
from google_auth_oauthlib.flow import Flow
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("aki-blox-bot")

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY")
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]
DB_PATH = os.getenv("DB_PATH", "/tmp/aki_blox_bot.sqlite3")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "120"))
MIN_COMMENT_AGE_SECONDS = int(os.getenv("MIN_COMMENT_AGE_SECONDS", "43200"))  # 12 hours
MAX_REPLIES_PER_CYCLE = int(os.getenv("MAX_REPLIES_PER_CYCLE", "3"))
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

state_lock = threading.Lock()
auto_enabled = os.getenv("AUTO_REPLY_ENABLED", "false").lower() == "true"
telegram_offset = 0

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS replied (comment_id TEXT PRIMARY KEY, replied_at INTEGER)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reply_feedback ("
        "comment_id TEXT PRIMARY KEY, reply_text TEXT NOT NULL, "
        "rating INTEGER, updated_at INTEGER NOT NULL)"
    )
    return conn

def was_replied(comment_id):
    with db() as conn:
        return conn.execute("SELECT 1 FROM replied WHERE comment_id=?", (comment_id,)).fetchone() is not None

def mark_replied(comment_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO replied VALUES (?, ?)", (comment_id, int(time.time())))

def save_pending_feedback(comment_id, reply_text):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO reply_feedback (comment_id, reply_text, rating, updated_at) "
            "VALUES (?, ?, NULL, ?)",
            (comment_id, reply_text[:500], int(time.time()))
        )

def save_feedback(comment_id, rating):
    with db() as conn:
        conn.execute(
            "UPDATE reply_feedback SET rating=?, updated_at=? WHERE comment_id=?",
            (rating, int(time.time()), comment_id)
        )

def feedback_guidance():
    with db() as conn:
        rows = conn.execute(
            "SELECT rating, reply_text FROM reply_feedback "
            "WHERE rating IS NOT NULL ORDER BY updated_at DESC LIMIT 50"
        ).fetchall()
    if not rows:
        return "There is no owner rating feedback yet. Use your best natural conversational style."
    good = [reply for rating, reply in rows if rating >= 4 and reply]
    poor = [reply for rating, reply in rows if rating <= 2 and reply]
    parts = ["The channel owner rates your replies from 1 to 5. Use this feedback to improve future style."]
    if good:
        parts.append("HIGH-RATED reply style examples to learn from (do not copy verbatim): " +
                     " | ".join(reply[:160] for reply in good[:3]))
    if poor:
        parts.append("LOW-RATED reply examples/styles to avoid: " +
                     " | ".join(reply[:160] for reply in poor[:3]))
    average = sum(rating for rating, _ in rows) / len(rows)
    parts.append(f"Recent owner rating average: {average:.1f}/5 across {len(rows)} rated replies.")
    return " ".join(parts)


def oauth_flow():
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
    redirect_uri = os.getenv("GOOGLE_REDIRECT_URI")
    if not all([client_id, client_secret, redirect_uri]):
        raise RuntimeError("GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET va GOOGLE_REDIRECT_URI kerak.")
    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [redirect_uri]
        }
    }
    return Flow.from_client_config(client_config, scopes=SCOPES, redirect_uri=redirect_uri)

def youtube_client():
    refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN")
    if not refresh_token:
        raise RuntimeError("Avval /auth/start orqali YouTube hisobini ulang.")
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.getenv("GOOGLE_CLIENT_ID"),
        client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
        scopes=SCOPES
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)

def channel_id(youtube):
    result = youtube.channels().list(part="id", mine=True).execute()
    items = result.get("items", [])
    if not items:
        raise RuntimeError("Ulangan Google hisobida YouTube kanali topilmadi.")
    return items[0]["id"]

def get_channel_overview(youtube):
    result = youtube.channels().list(
        part="snippet,statistics,contentDetails",
        mine=True
    ).execute()
    items = result.get("items", [])
    if not items:
        raise RuntimeError("Ulangan YouTube kanal ma'lumotlari topilmadi.")
    channel = items[0]
    snippet = channel.get("snippet", {})
    stats = channel.get("statistics", {})
    uploads_id = channel.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    latest_title = "Hali video topilmadi"
    latest_views = 0
    latest_date = ""
    if uploads_id:
        playlist = youtube.playlistItems().list(
            part="snippet,contentDetails",
            playlistId=uploads_id,
            maxResults=1
        ).execute()
        entries = playlist.get("items", [])
        if entries:
            video_id = entries[0].get("contentDetails", {}).get("videoId")
            latest_title = entries[0].get("snippet", {}).get("title", latest_title)
            latest_date = entries[0].get("snippet", {}).get("publishedAt", "")
            if video_id:
                video_data = youtube.videos().list(
                    part="statistics,snippet",
                    id=video_id
                ).execute()
                videos = video_data.get("items", [])
                if videos:
                    video = videos[0]
                    latest_title = video.get("snippet", {}).get("title", latest_title)
                    latest_views = int(video.get("statistics", {}).get("viewCount", 0))
    return {
        "title": snippet.get("title", "AKI BLOX"),
        "country": snippet.get("country", ""),
        "subscribers": int(stats.get("subscriberCount", 0)),
        "total_views": int(stats.get("viewCount", 0)),
        "video_count": int(stats.get("videoCount", 0)),
        "hidden_subscribers": bool(stats.get("hiddenSubscriberCount", False)),
        "latest_title": latest_title,
        "latest_views": latest_views,
        "latest_date": latest_date,
    }


def channel_stats_message(monetization=False):
    youtube = youtube_client()
    data = get_channel_overview(youtube)
    subscriber_text = "Yashirilgan" if data["hidden_subscribers"] else f"~{data['subscribers']:,}".replace(",", " ")
    message = (
        f"📊 {data['title']} — kanal statistikasi\n\n"
        f"👥 Obunachilar: {subscriber_text}\n"
        f"👁 Jami ko‘rishlar: {data['total_views']:,}\n".replace(",", " ")
        + f"🎞 Ochiq videolar: {data['video_count']:,}\n".replace(",", " ")
        + f"🆕 Oxirgi video: {data['latest_title'][:180]}\n"
        + f"▶️ Oxirgi video ko‘rishlari: {data['latest_views']:,}".replace(",", " ")
    )
    if data["country"]:
        message += f"\n🌍 Kanal mamlakati: {data['country']}"
    else:
        message += "\n🌍 Kanal mamlakati: ko‘rsatilmagan"
    if monetization:
        remaining = max(0, 1000 - data["subscribers"])
        message += (
            "\n\n🎯 Reklama monetizatsiyasi mezonlari:\n"
            "• 1 000 obunachi va 4 000 haqiqiy ochiq video tomosha soati (12 oy), yoki\n"
            "• 1 000 obunachi va 10 mln haqiqiy Shorts ko‘rish (90 kun).\n"
            f"📌 1 000 obunachigacha: {remaining:,} ta qolgan.".replace(",", " ")
            + "\n⏱ Haqiqiy soat va Shorts mezonlarini YouTube Studio → Earn bo‘limidan ko‘ring; Data API ularni aniq bermaydi."
        )
        if data["country"].upper() == "UZ":
            message += (
                "\n⚠️ Kanal mamlakati UZ bo‘lsa, YouTube Partner Program hozirgi rasmiy qo‘llab-quvvatlanadigan "
                "davlatlar ro‘yxatida yo‘q. Shuning uchun bu raqamlar bajarilsa ham, hozircha YPP ochilmaydi."
            )
        elif not data["country"]:
            message += "\n⚠️ Kanal mamlakati sozlanmagan yoki API'dan ko‘rinmadi; YPP mavjudligini Earn bo‘limida tekshiring."
    message += "\n\n_Eslatma: YouTube API obunachilar sonini qisqartirib/yaqinlashtirib ko‘rsatishi mumkin._"
    return message[:3900]


def make_reply(comment, video_title):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY sozlanmagan.")
    guidance = feedback_guidance()
    prompt = (
        "You are the casual comment assistant for the AKI BLOX YouTube channel. "
        "Identify the main language of the viewer comment. Do NOT reply to comments written in Uzbek (Latin or Cyrillic) or Russian. "
        "For comments written in any other confidently identified language, reply in that same language. Never infer nationality or location; use comment language only. "
        "If the language cannot be identified confidently, DO NOT skip: reply exactly in English with this sentence: Have you liked or subscribed? "
        "For confidently identified languages other than Uzbek and Russian, write one short, natural reply in that same language. "
        "For a confidently identified allowed language, write one short, natural reply in that same language. "
        "If using the unknown-language fallback, output ONLY the exact English sentence stated above, with no added question or extra words. "
        "Use casual street-style internet slang in the comment language: relaxed, friendly, short and natural, like a real young creator chatting with viewers. Avoid formal or robotic wording, but never use insults, vulgarity or disrespect. "
        "Keep replies clean and suitable for a public YouTube channel: no profanity, slurs, harassment, threats, sexual content, links, hashtags or excessive emojis. "
        "Vary wording and sentence openings; do not reuse canned phrases or make multiple replies sound nearly identical. Never pressure viewers to like or subscribe. "
        "Add a short casual engagement question to some replies, alternating naturally between asking whether the viewer liked the video and whether they subscribed; do not add it to every reply. Most replies should still directly react to the comment. " 
        "CRITICAL: Whenever you ask about liking or subscribing, write that question in the EXACT same language as the viewer comment, using natural casual wording/slang for that language. Never switch the engagement question to English unless the viewer comment is in English. "
        "Never ask for personal information. Do not claim to be the channel owner, include "
        "links, hashtags or repetitive promotion. Skip abusive, spam, personal-data or unsafe "
        "comments by returning {\"skip\": true}. "
        "Also translate the viewer's comment into natural Uzbek and translate your reply "
        "into natural Uzbek. Do not change the meaning. "
        "Return ONLY valid JSON with exactly these keys: "
        "{\"skip\": false, \"reply\": \"...\", \"comment_uz\": \"...\", \"reply_uz\": \"...\"}. "
        "Keep reply under 220 characters; each translation under 900 characters. "
        "No Markdown fences or extra explanation.\n"
        f"Owner feedback: {guidance}\n"
        f"Video title: {video_title[:180]}\nViewer comment: {comment[:1000]}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    response = requests.post(
        url,
        params={"key": api_key},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"temperature": 0.8, "maxOutputTokens": 500}},
        timeout=40
    )
    response.raise_for_status()
    data = response.json()
    raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    raw = raw.replace(chr(96) * 3 + "json", "").replace(chr(96) * 3, "").strip()
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        log.warning("Gemini returned invalid JSON for a comment; skipping safely.")
        return None
    if result.get("skip") is True:
        return None
    reply = str(result.get("reply", "")).strip()
    comment_uz = str(result.get("comment_uz", "")).strip()
    reply_uz = str(result.get("reply_uz", "")).strip()
    if not reply or not comment_uz or not reply_uz:
        log.warning("Gemini reply or Uzbek translation is missing; skipping safely.")
        return None
    # Skip promotional or near-duplicate replies to reduce repetitive-comment spam.
    if re.search(r"(https?://|www\\.|#[\\w]+)", reply, flags=re.IGNORECASE):
        log.info("Skipping generated reply containing a link or hashtag.")
        return None
    normalized = re.sub(r"[^\\w\\s]", "", reply.casefold())
    normalized = re.sub(r"\\s+", " ", normalized).strip()
    if normalized:
        with db() as conn:
            recent = conn.execute(
                "SELECT reply_text FROM reply_feedback ORDER BY updated_at DESC LIMIT 30"
            ).fetchall()
        for (old_reply,) in recent:
            old_normalized = re.sub(r"[^\\w\\s]", "", (old_reply or "").casefold())
            old_normalized = re.sub(r"\\s+", " ", old_normalized).strip()
            if old_normalized and difflib.SequenceMatcher(None, normalized, old_normalized).ratio() >= 0.88:
                log.info("Skipping near-duplicate generated reply.")
                return None
    return {
        "reply": reply[:220],
        "comment_uz": comment_uz[:900],
        "reply_uz": reply_uz[:900]
    }

def process_comments():
    youtube = youtube_client()
    owner_channel_id = channel_id(youtube)
    sent = 0
    page_token = None

    # Walk through the channel's comment history, not just the newest 100.
    # Up to MAX_REPLIES_PER_CYCLE are posted per poll to respect API limits.
    while sent < MAX_REPLIES_PER_CYCLE:
        request_args = {
            "part": "snippet,replies",
            "allThreadsRelatedToChannelId": owner_channel_id,
            "maxResults": 100,
            "order": "time"
        }
        if page_token:
            request_args["pageToken"] = page_token
        result = youtube.commentThreads().list(**request_args).execute()
        threads = result.get("items", [])

        for thread in threads:
            if sent >= MAX_REPLIES_PER_CYCLE:
                break
            top = thread["snippet"]["topLevelComment"]
            comment_id = top["id"]
            snippet = top.get("snippet", {})
            author_channel = snippet.get("authorChannelId", {}).get("value")
            if author_channel == owner_channel_id or was_replied(comment_id):
                continue
            replies = thread.get("replies", {}).get("comments", [])
            if any(r.get("snippet", {}).get("authorChannelId", {}).get("value") == owner_channel_id for r in replies):
                mark_replied(comment_id)
                continue

            published_at = snippet.get("publishedAt")
            try:
                published_time = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
                age_seconds = (datetime.now(timezone.utc) - published_time).total_seconds()
            except (TypeError, ValueError, AttributeError):
                log.warning("Skipping comment %s: publishedAt is unavailable or invalid", comment_id)
                continue

            # Preserve the 12-hour rule for every comment, including historical backlog.
            if age_seconds < MIN_COMMENT_AGE_SECONDS:
                continue

            comment_text = (snippet.get("textDisplay") or snippet.get("textOriginal") or "").strip()
            video_id = snippet.get("videoId")
            if not comment_text or not video_id:
                continue
            video = youtube.videos().list(part="snippet", id=video_id).execute()
            items = video.get("items", [])
            title = items[0]["snippet"]["title"] if items else "AKI BLOX video"

            result_data = make_reply(comment_text, title)
            if not result_data:
                # Language/quality filter decided not to reply; don't repeatedly re-check it.
                mark_replied(comment_id)
                continue

            reply = result_data["reply"]
            youtube.comments().insert(
                part="snippet",
                body={"snippet": {"parentId": comment_id, "textOriginal": reply}}
            ).execute()
            mark_replied(comment_id)
            save_pending_feedback(comment_id, reply)
            sent += 1
            log.info("Replied to comment %s", comment_id)

            admin_chat_id = os.getenv("TELEGRAM_ADMIN_ID", "")
            if admin_chat_id:
                author = snippet.get("authorDisplayName", "YouTube foydalanuvchisi")
                notice = (
                    "✅ AKI BLOX — YouTube’da javob yuborildi\n\n"
                    f"🎬 Video: {title[:150]}\n"
                    f"👤 Muallif: {author[:80]}\n\n"
                    f"💬 Asl izoh:\n{comment_text[:650]}\n\n"
                    f"🇺🇿 Izohning o‘zbekcha tarjimasi:\n{result_data['comment_uz'][:700]}\n\n"
                    f"🤖 Bot yuborgan javob (izoh yozilgan tilda):\n{reply[:500]}\n\n"
                    f"🇺🇿 Javobning o‘zbekcha tarjimasi:\n{result_data['reply_uz'][:700]}\n\n"
                    "⭐ Javob sifatini 1 dan 5 gacha baholang:"
                )
                rating_markup = {
                    "inline_keyboard": [[
                        {"text": "1 ⭐", "callback_data": f"rate:{comment_id}:1"},
                        {"text": "2 ⭐", "callback_data": f"rate:{comment_id}:2"},
                        {"text": "3 ⭐", "callback_data": f"rate:{comment_id}:3"},
                        {"text": "4 ⭐", "callback_data": f"rate:{comment_id}:4"},
                        {"text": "5 ⭐", "callback_data": f"rate:{comment_id}:5"}
                    ]]
                }
                send_telegram(admin_chat_id, notice[:3900], reply_markup=rating_markup)
            time.sleep(2)

        page_token = result.get("nextPageToken")
        if not page_token or sent >= MAX_REPLIES_PER_CYCLE:
            break

    return sent

def main_keyboard():
    return {
        "keyboard": [
            [{"text": "📊 Statistika"}, {"text": "💰 Monetizatsiya"}],
            [{"text": "🟢 Holat"}, {"text": "▶️ Davom etish"}, {"text": "⏸ To‘xtatish"}],
            [{"text": "🔍 Izohlarni tekshirish"}, {"text": "⭐ Javob baholari"}],
            [{"text": "🧾 So‘nggi javoblar"}, {"text": "📅 Bugungi natija"}],
            [{"text": "❓ Yordam"}]
        ],
        "is_persistent": True,
        "resize_keyboard": True,
        "one_time_keyboard": False,
        "input_field_placeholder": "AKI BLOX botini boshqarish..."
    }

def send_telegram(chat_id, text, reply_markup=None, include_main_keyboard=True):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        return
    if reply_markup is None and include_main_keyboard:
        reply_markup = main_keyboard()
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=15
        ).raise_for_status()
    except Exception:
        log.exception("Telegram message failed")

def answer_callback(callback_id, text):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            json={"callback_query_id": callback_id, "text": text[:180]},
            timeout=10
        ).raise_for_status()
    except Exception:
        log.exception("Telegram callback answer failed")

def feedback_stats_message():
    with db() as conn:
        rows = conn.execute(
            "SELECT rating, COUNT(*) FROM reply_feedback "
            "WHERE rating IS NOT NULL GROUP BY rating ORDER BY rating"
        ).fetchall()
    if not rows:
        return "⭐ Hali baholangan javob yo‘q. Har bir javob ostidagi 1–5 tugmasidan foydalaning."
    counts = {int(rating): count for rating, count in rows}
    total = sum(counts.values())
    average = sum(rating * count for rating, count in counts.items()) / total
    lines = ["⭐ AKI BLOX javoblari bahosi", f"📊 O‘rtacha: {average:.1f}/5", f"🧾 Baholangan javoblar: {total}"]
    for rating in range(5, 0, -1):
        lines.append(f"{rating} ⭐: {counts.get(rating, 0)} ta")
    lines.append("4–5 baholar keyingi javob uslubiga namuna bo‘ladi; 1–2 baholar esa chetlab o‘tiladi.")
    return "\n".join(lines)

def recent_replies_message():
    with db() as conn:
        rows = conn.execute(
            "SELECT reply_text, updated_at, rating FROM reply_feedback "
            "ORDER BY updated_at DESC LIMIT 10"
        ).fetchall()
    if not rows:
        return "🧾 Hali bot yuborgan javoblar ro‘yxati yo‘q."
    lines = ["🧾 AKI BLOX — so‘nggi 10 ta javob"]
    for i, (reply, stamp, rating) in enumerate(rows, 1):
        when = datetime.fromtimestamp(stamp, timezone.utc).strftime("%d.%m %H:%M UTC")
        score = f" | {rating}/5 ⭐" if rating is not None else " | baholanmagan"
        lines.append(f"{i}. [{when}]{score}\n{reply[:220]}")
    return "\n\n".join(lines)[:3900]


def today_activity_message():
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    with db() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM reply_feedback WHERE updated_at >= ?",
            (int(start.timestamp()),)
        ).fetchone()[0]
        rated = conn.execute(
            "SELECT COUNT(*) FROM reply_feedback WHERE updated_at >= ? AND rating IS NOT NULL",
            (int(start.timestamp()),)
        ).fetchone()[0]
    return (
        "📅 Bugungi bot faoliyati (UTC bo‘yicha)\\n\\n"
        f"✅ Yuborilgan javoblar: {count}\\n"
        f"⭐ Baholangan javoblar: {rated}\\n"
        f"⏳ Har bir siklda ko‘pi bilan {MAX_REPLIES_PER_CYCLE} ta javob yuboriladi."
    )


def telegram_loop():
    global telegram_offset, auto_enabled
    button_commands = {
        "📊 Statistika": "/stats",
        "💰 Monetizatsiya": "/monetizatsiya",
        "🟢 Holat": "/status",
        "▶️ Davom etish": "/resume",
        "⏸ To‘xtatish": "/pause",
        "🔍 Izohlarni tekshirish": "/check",
        "⭐ Javob baholari": "/baholar",
        "🧾 So‘nggi javoblar": "/last10",
        "📅 Bugungi natija": "/today",
        "❓ Yordam": "/help"
    }
    while True:
        token = os.getenv("TELEGRAM_BOT_TOKEN")
        if not token:
            time.sleep(15)
            continue
        try:
            data = requests.get(
                f"https://api.telegram.org/bot{token}/getUpdates",
                params={"timeout": 25, "offset": telegram_offset},
                timeout=35
            ).json()
            for update in data.get("result", []):
                telegram_offset = update["update_id"] + 1
                admin_id = os.getenv("TELEGRAM_ADMIN_ID", "")

                callback = update.get("callback_query")
                if callback:
                    callback_message = callback.get("message") or {}
                    callback_chat_id = str(callback_message.get("chat", {}).get("id", ""))
                    callback_data = str(callback.get("data", ""))
                    if not admin_id or callback_chat_id != admin_id:
                        answer_callback(callback.get("id", ""), "Bu baholash faqat kanal egasi uchun.")
                        continue
                    parts = callback_data.split(":")
                    if len(parts) == 3 and parts[0] == "rate":
                        comment_id = parts[1]
                        try:
                            rating = int(parts[2])
                        except ValueError:
                            rating = 0
                        if 1 <= rating <= 5:
                            save_feedback(comment_id, rating)
                            answer_callback(callback.get("id", ""), f"Baholash saqlandi: {rating}/5")
                            send_telegram(
                                callback_chat_id,
                                f"✅ Bahoyingiz saqlandi: {rating}/5. Keyingi javoblar shu fikrga moslashtiriladi."
                            )
                        else:
                            answer_callback(callback.get("id", ""), "Noto‘g‘ri baho.")
                    else:
                        answer_callback(callback.get("id", ""), "Noma’lum tugma.")
                    continue

                msg = update.get("message", {})
                chat_id = str(msg.get("chat", {}).get("id", ""))
                raw_text = (msg.get("text") or "").strip()
                command = button_commands.get(
                    raw_text,
                    raw_text.split()[0].lower() if raw_text else ""
                )
                if command == "/id":
                    send_telegram(
                        chat_id,
                        f"Telegram chat ID: {chat_id}\nRender sozlamasidagi TELEGRAM_ADMIN_ID qiymati shu.",
                        include_main_keyboard=False
                    )
                    continue
                if not admin_id or chat_id != admin_id:
                    send_telegram(
                        chat_id,
                        "Bot boshqaruvi faqat egasi uchun. Avval /id buyrug‘i bilan ID oling va Render’da TELEGRAM_ADMIN_ID qilib saqlang.",
                        include_main_keyboard=False
                    )
                    continue
                if command in ["/start", "/help"]:
                    send_telegram(
                        chat_id,
                        "AKI BLOX boshqaruv paneli tayyor.\nPastdagi tugmalar orqali statistika, monetizatsiya, holat va izohlarni boshqaring.\nHar bir javob tarjimasi bilan keladi; 1–5 orqali baholang."
                    )
                elif command == "/status":
                    with state_lock:
                        enabled = auto_enabled
                    send_telegram(chat_id, f"Avto-javob: {'YOQILGAN' if enabled else 'O‘CHIRILGAN'}")
                elif command == "/pause":
                    with state_lock:
                        auto_enabled = False
                    send_telegram(chat_id, "⏸ Avtomatik javob vaqtincha to‘xtatildi.")
                elif command == "/resume":
                    with state_lock:
                        auto_enabled = True
                    send_telegram(chat_id, "▶️ Avtomatik javob yoqildi.")
                elif command == "/stats":
                    try:
                        send_telegram(chat_id, channel_stats_message(False))
                    except Exception as exc:
                        send_telegram(chat_id, f"Statistika xatosi: {str(exc)[:300]}")
                elif command in ["/monetizatsiya", "/money"]:
                    try:
                        send_telegram(chat_id, channel_stats_message(True))
                    except Exception as exc:
                        send_telegram(chat_id, f"Monetizatsiya statistikasi xatosi: {str(exc)[:300]}")
                elif command == "/baholar":
                    send_telegram(chat_id, feedback_stats_message())
                elif command == "/last10":
                    send_telegram(chat_id, recent_replies_message())
                elif command == "/today":
                    send_telegram(chat_id, today_activity_message())
                elif command == "/check":
                    try:
                        count = process_comments()
                        send_telegram(chat_id, f"Tekshiruv tugadi. Yangi javoblar: {count}")
                    except Exception as exc:
                        send_telegram(chat_id, f"Tekshiruv xatosi: {str(exc)[:300]}")
                else:
                    send_telegram(chat_id, "Buyruq topilmadi. Pastdagi menyu tugmalaridan birini tanlang yoki /help yuboring.")
        except Exception:
            log.exception("Telegram polling error")
            time.sleep(5)

def comment_loop():
    while True:
        time.sleep(POLL_SECONDS)
        with state_lock:
            enabled = auto_enabled
        if not enabled:
            continue
        try:
            count = process_comments()
            log.info("Cycle complete: %s replies", count)
        except Exception:
            log.exception("Comment scan failed")

@app.get("/")
def home():
    with state_lock:
        enabled = auto_enabled
    return (
        "<h2>AKI BLOX Auto Reply</h2>"
        f"<p>Status: {'ON' if enabled else 'OFF'}</p>"
        "<p><a href='/auth/start'>YouTube hisobini ulash</a></p>"
        "<p>/health — server holati</p>"
    )

@app.get("/health")
def health():
    return {"ok": True, "service": "AKI BLOX Auto Reply"}

@app.get("/auth/start")
def auth_start():
    try:
        flow = oauth_flow()
        url, state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent"
        )
        session["oauth_state"] = state
        return redirect(url)
    except Exception as exc:
        return f"OAuth sozlamasi xatosi: {str(exc)}", 400

@app.get("/auth/callback")
def auth_callback():
    try:
        expected_state = session.pop("oauth_state", None)
        returned_state = request.args.get("state")
        if not expected_state or not returned_state or returned_state != expected_state:
            return "OAuth state tekshiruvi muvaffaqiyatsiz. /auth/start orqali qayta boshlang.", 400
        flow = oauth_flow()
        flow.fetch_token(authorization_response=request.url)
        credentials = flow.credentials
        refresh = credentials.refresh_token
        if not refresh:
            return "Refresh token olinmadi. Render env sozlamalarini va OAuth ruxsatini tekshiring; keyin qayta urinib ko‘ring.", 400
        return render_template_string("""
        <h2>YouTube ulanish muvaffaqiyatli!</h2>
        <p>Quyidagi refresh tokenni Render → Environment bo‘limida
        YOUTUBE_REFRESH_TOKEN nomli secret qiymatiga kiriting.
        Uni hech kimga yubormang va GitHub'ga joylamang.</p>
        <textarea rows="5" style="width:95%" readonly>{{ token }}</textarea>
        <p>Tokenni Render'ga saqlaganingizdan keyin servisni qayta ishga tushiring.</p>
        """, token=refresh)
    except Exception as exc:
        log.exception("OAuth callback failed")
        return f"YouTube ulashda xato: {str(exc)[:500]}", 400

def start_threads():
    threading.Thread(target=telegram_loop, daemon=True).start()
    threading.Thread(target=comment_loop, daemon=True).start()

# Gunicorn imports this module, so start the background pollers on import.
# Render is configured with one worker to avoid duplicate polling loops.
start_threads()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
