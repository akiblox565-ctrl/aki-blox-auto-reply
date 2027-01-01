import os
import time
from datetime import datetime, timezone
import threading
import sqlite3
import logging
import requests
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
    return conn

def was_replied(comment_id):
    with db() as conn:
        return conn.execute("SELECT 1 FROM replied WHERE comment_id=?", (comment_id,)).fetchone() is not None

def mark_replied(comment_id):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO replied VALUES (?, ?)", (comment_id, int(time.time())))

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
        f"📊 {data['title']} — kanal statistikasi\\n\\n"
        f"👥 Obunachilar: {subscriber_text}\\n"
        f"👁 Jami ko‘rishlar: {data['total_views']:,}\\n".replace(",", " ")
        + f"🎞 Ochiq videolar: {data['video_count']:,}\\n".replace(",", " ")
        + f"🆕 Oxirgi video: {data['latest_title'][:180]}\\n"
        + f"▶️ Oxirgi video ko‘rishlari: {data['latest_views']:,}".replace(",", " ")
    )
    if data["country"]:
        message += f"\\n🌍 Kanal mamlakati: {data['country']}"
    else:
        message += "\\n🌍 Kanal mamlakati: ko‘rsatilmagan"
    if monetization:
        remaining = max(0, 1000 - data["subscribers"])
        message += (
            "\\n\\n🎯 Reklama monetizatsiyasi mezonlari:\\n"
            "• 1 000 obunachi va 4 000 haqiqiy ochiq video tomosha soati (12 oy), yoki\\n"
            "• 1 000 obunachi va 10 mln haqiqiy Shorts ko‘rish (90 kun).\\n"
            f"📌 1 000 obunachigacha: {remaining:,} ta qolgan.".replace(",", " ")
            + "\\n⏱ Haqiqiy soat va Shorts mezonlarini YouTube Studio → Earn bo‘limidan ko‘ring; Data API ularni aniq bermaydi."
        )
        if data["country"].upper() == "UZ":
            message += (
                "\\n⚠️ Kanal mamlakati UZ bo‘lsa, YouTube Partner Program hozirgi rasmiy qo‘llab-quvvatlanadigan "
                "davlatlar ro‘yxatida yo‘q. Shuning uchun bu raqamlar bajarilsa ham, hozircha YPP ochilmaydi."
            )
        elif not data["country"]:
            message += "\\n⚠️ Kanal mamlakati sozlanmagan yoki API'dan ko‘rinmadi; YPP mavjudligini Earn bo‘limida tekshiring."
    message += "\\n\\n_Eslatma: YouTube API obunachilar sonini qisqartirib/yaqinlashtirib ko‘rsatishi mumkin._"
    return message[:3900]


def make_reply(comment, video_title):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY sozlanmagan.")
    prompt = (
        "You are the casual comment assistant for the AKI BLOX YouTube channel. "
        "First identify the main language of the viewer comment. If it is Uzbek "
        "(Latin or Cyrillic, including mixed comments where Uzbek is the main language), "
        "return exactly SKIP and do not write a reply. Do not translate Uzbek comments. "
        "For all other languages, reply in the same language as the viewer. "
        "Use natural everyday internet/street-style wording where it fits: relaxed, "
        "friendly and conversational, never forced, insulting, vulgar or disrespectful. "
        "Write one short, specific reply and include one fresh, relevant, fun follow-up "
        "question that encourages conversation. Vary the question naturally; do not reuse "
        "generic templates. Never ask for personal information. Do not claim to be the "
        "channel owner, include links, hashtags or repetitive promotion. If the comment "
        "is abusive, spam, contains personal data, or is unsafe, return exactly SKIP. "
        "Maximum 220 characters.\\n"
        f"Video title: {video_title[:180]}\\nViewer comment: {comment[:1000]}"
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    response = requests.post(
        url,
        params={"key": api_key},
        json={"contents": [{"parts": [{"text": prompt}]}],
              "generationConfig": {"temperature": 0.8, "maxOutputTokens": 160}},
        timeout=30
    )
    response.raise_for_status()
    data = response.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    if text.upper() == "SKIP":
        return None
    return text[:500]

def process_comments():
    youtube = youtube_client()
    owner_channel_id = channel_id(youtube)
    result = youtube.commentThreads().list(
        part="snippet,replies",
        allThreadsRelatedToChannelId=owner_channel_id,
        maxResults=100,
        order="time"
    ).execute()
    sent = 0
    for thread in result.get("items", []):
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
        if age_seconds < MIN_COMMENT_AGE_SECONDS:
            continue
        text = (snippet.get("textDisplay") or snippet.get("textOriginal") or "").strip()
        video_id = snippet.get("videoId")
        if not text or not video_id:
            continue
        video = youtube.videos().list(part="snippet", id=video_id).execute()
        items = video.get("items", [])
        title = items[0]["snippet"]["title"] if items else "AKI BLOX video"
        reply = make_reply(text, title)
        if not reply:
            mark_replied(comment_id)
            continue
        youtube.comments().insert(
            part="snippet",
            body={"snippet": {"parentId": comment_id, "textOriginal": reply}}
        ).execute()
        mark_replied(comment_id)
        sent += 1
        log.info("Replied to comment %s", comment_id)
        # Notify the channel owner in Telegram after YouTube confirms the reply.
        admin_chat_id = os.getenv("TELEGRAM_ADMIN_ID", "")
        if admin_chat_id:
            author = snippet.get("authorDisplayName", "YouTube foydalanuvchisi")
            notice = (
                "✅ AKI BLOX — yangi javob yuborildi\n\n"
                f"🎬 Video: {title[:180]}\n"
                f"👤 Muallif: {author[:100]}\n"
                f"💬 Izoh: {text[:900]}\n"
                f"🤖 Bot javobi: {reply[:900]}"
            )
            send_telegram(admin_chat_id, notice[:3900])
        time.sleep(2)
    return sent

def send_telegram(chat_id, text):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15
        ).raise_for_status()
    except Exception:
        log.exception("Telegram message failed")

def telegram_loop():
    global telegram_offset, auto_enabled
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
                msg = update.get("message", {})
                chat_id = str(msg.get("chat", {}).get("id", ""))
                command = (msg.get("text") or "").strip().split()[0].lower() if msg.get("text") else ""
                admin_id = os.getenv("TELEGRAM_ADMIN_ID", "")
                if command == "/id":
                    send_telegram(chat_id, f"Telegram chat ID: {chat_id}\\nRender sozlamasidagi TELEGRAM_ADMIN_ID qiymati shu.")
                    continue
                if not admin_id or chat_id != admin_id:
                    send_telegram(chat_id, "Bot boshqaruvi faqat egasi uchun. Avval /id buyrug‘i bilan ID oling va Render’da TELEGRAM_ADMIN_ID qilib saqlang.")
                    continue
                if command in ["/start", "/help"]:
                    send_telegram(chat_id, "AKI BLOX bot\\n/status — holat\\n/stats — obunachi va oxirgi video statistikasi\\n/monetizatsiya — monetizatsiya mezonlari\\n/pause — avtomatik javobni to‘xtatish\\n/resume — davom ettirish\\n/check — izohlarni hozir tekshirish")
                elif command == "/status":
                    with state_lock:
                        enabled = auto_enabled
                    send_telegram(chat_id, f"Avto-javob: {'YOQILGAN' if enabled else 'O‘CHIRILGAN'}")
                elif command == "/pause":
                    with state_lock:
                        auto_enabled = False
                    send_telegram(chat_id, "Avtomatik javob vaqtincha to‘xtatildi.")
                elif command == "/resume":
                    with state_lock:
                        auto_enabled = True
                    send_telegram(chat_id, "Avtomatik javob yoqildi.")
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
                elif command == "/check":
                    try:
                        count = process_comments()
                        send_telegram(chat_id, f"Tekshiruv tugadi. Yangi javoblar: {count}")
                    except Exception as exc:
                        send_telegram(chat_id, f"Tekshiruv xatosi: {str(exc)[:300]}")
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
