# -*- coding: utf-8 -*-
"""ربات دانلود هایلایت‌های اینستاگرام (با instagrapi)

یوزرنیم یا لینک پیج رو بفرست ← لیست هایلایت‌ها با دکمه ← انتخاب ← دریافت عکس/ویدیوها.
این نسخه از instagrapi استفاده می‌کند که برای ورود با sessionid و دور زدن محدودیت IPهای سرور مناسب‌تر است.
"""
import os, re, json, time, random, asyncio
from types import SimpleNamespace
import httpx
from instagrapi import Client
from instagrapi.exceptions import (
    ClientError, UserNotFound, PrivateError, LoginRequired, ChallengeRequired,
    ClientThrottledError, MediaNotFound)
from telegram import (Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup,
                      InputMediaPhoto, InputMediaVideo)
from telegram.error import TelegramError, RetryAfter, TimedOut
from telegram.ext import (ApplicationBuilder, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)


# ---------- تنظیمات (از متغیرهای محیطی) ----------
def _ids(name):
    return {int(x) for x in re.findall(r"\d+", os.environ.get(name, ""))}


TOKEN = os.environ["BOT_TOKEN"]
OWNERS = _ids("OWNER_IDS")
ALLOWED = _ids("ALLOWED_IDS")
DATA = os.environ.get("DATA_DIR", "/data" if os.path.isdir("/data") else "./data")
HOURLY_LIMIT = int(os.environ.get("HOURLY_LIMIT", "10"))
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "80"))
MAX_FILE = 49 * 1024 * 1024
CACHE_TTL = 600
BATCH_DELAY = int(os.environ.get("BATCH_DELAY", "30"))  # ثانیه فاصله بین آلبوم‌ها
SESSION_FILE = os.path.join(DATA, "ig_session.json") # instagrapi از json استفاده می‌کند
META_FILE = os.path.join(DATA, "ig_meta.json")
WATCH_FILE = os.path.join(DATA, "watch.json")
STORIES_FILE = os.path.join(DATA, "stories_seen.json")
WATCH_AUTO = os.environ.get("WATCH_AUTO", "0") == "1"            # چک خودکار؛ پیش‌فرض خاموش
IG_DELAY_MIN = float(os.environ.get("IG_DELAY_MIN", "2"))        # فاصله‌ی تصادفی بین درخواست‌ها (ثانیه)
IG_DELAY_MAX = float(os.environ.get("IG_DELAY_MAX", "6"))
IG_DAILY_LIMIT = int(os.environ.get("IG_DAILY_LIMIT", "1200"))   # سقف درخواست در ۲۴ ساعت
IG_PROXY = os.environ.get("IG_PROXY", "").strip()                # اختیاری: http://user:pass@host:port
TZ_OFFSET_MIN = int(os.environ.get("TZ_OFFSET_MIN", "210"))      # ایران = ۲۱۰ دقیقه
WATCH_QUIET = os.environ.get("WATCH_QUIET", "1-7")               # ساعت سکوت /watch؛ خالی = غیرفعال
WATCH_MIN = int(os.environ.get("WATCH_MIN", "1"))   # حداقل دقیقه بین چک‌ها
WATCH_MAX = int(os.environ.get("WATCH_MAX", "8"))   # حداکثر دقیقه
WATCH_EVERY = (WATCH_MIN + WATCH_MAX) * 30           # میانگین به ثانیه (فقط برای نمایش)
HL_EVERY = int(os.environ.get("WATCH_HL_EVERY", "6"))        # هایلایت هر چند دور یک‌بار چک بشه
os.makedirs(DATA, exist_ok=True)

RESERVED = {"p", "reel", "reels", "stories", "explore", "tv", "accounts", "direct", "about", "s"}


class State:
    client = None          # نمونه‌ی لاگین‌شده‌ی Client
    user = ""              # یوزرنیم اکانت اینستاگرام ربات
    last_error = ""
    cache = {}             # username -> (زمان، [Highlight])
    uses = {}              # user_id -> [زمان دانلودها]
    alerts = {}            # کلید -> زمان آخرین هشدار
    lock = None            # فقط یک درخواست هم‌زمان به اینستاگرام
    total = 0
    asrc = {}              # فایل‌های صوتی دریافتی برای تبدیل/تکه‌تکه
    cooldown = 0.0         # تا این زمان هیچ درخواستی به اینستاگرام نمی‌ره
    calls = []             # زمان درخواست‌های ۲۴ ساعت اخیر
    mcache = {}            # کش مدیاهای هایلایت
    uids = {}              # کش یوزرنیم → آیدی
    mode = {}              # chat_id -> video | voice
    small = {}             # chat_id -> فشرده‌سازی ویدیو
    noaudio = {}           # chat_id -> فیلم‌های بی‌صدا که ویس نشدن
    report = {}            # chat_id -> مواردی که نرفتن
    sent_at = {}           # chat_id -> زمان آخرین ارسال
    last = {}              # chat_id -> آخرین پیجی که لیستش اومده
    busy = set()           # چت‌های در حال دانلود
    stop = set()           # چت‌هایی که توقف زدن


S = State()
NUMS_RE = re.compile(r"^\s*\d+(?:[\s,،\-]+\d+)*\s*$")
def _find_ffmpeg():
    import shutil
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = _find_ffmpeg()
DEFAULT_SMALL = os.environ.get("DEFAULT_SMALL", "1") == "1"
print("ffmpeg:", FFMPEG or "NOT FOUND")


def prefs(chat):
    return S.mode.get(chat, "video"), S.small.get(chat, DEFAULT_SMALL)


async def run_ffmpeg(data, args, out_ext):
    """بایت‌های ویدیو رو با ffmpeg تبدیل می‌کنه؛ اگه نشد None."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, "in.mp4"), os.path.join(d, "out" + out_ext)
        with open(src, "wb") as f:
            f.write(data)
        try:
            p = await asyncio.create_subprocess_exec(
                FFMPEG, "-y", "-loglevel", "error", "-i", src, *args, dst,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(p.communicate(), timeout=240)
        except Exception as e:
            print("ffmpeg error", type(e).__name__, e)
            return None
        if p.returncode != 0 or not os.path.exists(dst):
            print("ffmpeg failed:", (err or b"")[-200:].decode("utf-8", "replace"))
            return None
        with open(dst, "rb") as f:
            return f.read()


async def to_voice(data):  # None یعنی صدا نداره یا تبدیل نشد
    return await run_ffmpeg(data, ["-vn", "-c:a", "libopus", "-b:a", "32k", "-ar", "48000",
                                   "-application", "voip", "-f", "ogg"], ".ogg")


async def compress(data):
    out = await run_ffmpeg(data, [
        "-vf", "scale=-2:'min(480,ih)'", "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart"], ".mp4")
    return out if out and len(out) < len(data) else data


STOP_KB = InlineKeyboardMarkup([[Btn("⛔ توقف", callback_data="stop")]])


# ---------- ابزارها ----------
def parse_username(text):
    t = (text or "").strip()
    m = re.search(r"instagram\.com/([A-Za-z0-9._]{1,30})", t)
    if m:
        name = m.group(1)
        return None if name.lower() in RESERVED else name.lower()
    m = re.fullmatch(r"@?([A-Za-z0-9._]{1,30})", t)
    return m.group(1).lower() if m else None


def is_highlight_link(text):
    return "instagram.com/stories/highlights" in (text or "")


def allowed(uid):
    return uid in OWNERS or not ALLOWED or uid in ALLOWED


def rate_ok(uid):
    if uid in OWNERS:
        return True, 0
    now = time.time()
    lst = [t for t in S.uses.get(uid, []) if now - t < 3600]
    S.uses[uid] = lst
    if len(lst) >= HOURLY_LIMIT:
        return False, int((3600 - (now - lst[0])) // 60) + 1
    return True, 0


async def notify_owners(bot, text, key, cooldown=3600):
    now = time.time()
    if now - S.alerts.get(key, 0) < cooldown:
        return
    S.alerts[key] = now
    for o in OWNERS:
        try:
            await bot.send_message(o, "⚠️ " + text)
        except TelegramError as e:
            print("notify error", o, e)


class IGPause(Exception):
    """ربات عمداً درخواست نمی‌فرسته (استراحت یا سقف روزانه)."""


def ig(fn, *a, **kw):
    """همه‌ی درخواست‌های اینستاگرام از اینجا رد می‌شن: سقف روزانه، استراحت بعد از محدودیت، شمارش."""
    now = time.time()
    if S.cooldown > now:
        raise IGPause(f"⏳ اینستاگرام محدودیت داده؛ ربات {int((S.cooldown - now) / 60) + 1} دقیقه‌ی دیگه استراحت می‌کنه.")
    S.calls[:] = [t for t in S.calls if now - t < 86400]
    if len(S.calls) >= IG_DAILY_LIMIT:
        raise IGPause("📵 سقف درخواست روزانه پر شد؛ برای امنیت اکانت تا فردا صبر کن.")
    S.calls.append(now)
    try:
        return fn(*a, **kw)
    except Exception as e:
        t = str(e).lower()
        if isinstance(e, ClientThrottledError) or "429" in t or "too many" in t or "please wait" in t:
            S.cooldown = time.time() + random.uniform(1800, 3600)
            print("throttled: cooldown set")
        raise


def explain(e):
    if isinstance(e, IGPause):
        return str(e), True
    s = str(e).lower()
    if isinstance(e, UserNotFound):
        return "❌ پیجی با این یوزرنیم پیدا نشد.", False
    if isinstance(e, PrivateError):
        return "🔒 این پیج خصوصیه و اکانت ربات دنبالش نمی‌کنه.", False
    if isinstance(e, (LoginRequired, ChallengeRequired)) or "login_required" in s or "challenge" in s:
        return "⚠️ ورود ربات به اینستاگرام منقضی شده یا نیاز به تأیید هویت دارد؛ مالک باید دوباره سشن بده.", True
    # این بخش رو تغییر بده:
    if isinstance(e, ClientThrottledError) or "429" in s or "too many" in s or "please wait" in s:
        return "⏳ اینستاگرام موقتاً درخواست‌ها رو محدود کرده؛ چند دقیقه بعد دوباره امتحان کن.", False
    return "❌ دریافت از اینستاگرام ناموفق بود؛ کمی بعد دوباره امتحان کن.", False


# ---------- اینستاگرام (با instagrapi) ----------
def make_client():
    """کلاینتی با دستگاه ثابت (از سشن ذخیره‌شده)، تأخیر تصادفی و منطقه‌ی یکدست."""
    cl = Client()
    if os.path.exists(SESSION_FILE):
        try:
            cl.load_settings(SESSION_FILE)  # دستگاه قبلی حفظ می‌شه، نه یکی تازه
        except Exception as e:
            print("load_settings error", e)
    cl.delay_range = [IG_DELAY_MIN, IG_DELAY_MAX]
    for name, val in (("set_locale", "fa_IR"), ("set_country", "IR"),
                      ("set_country_code", 98), ("set_timezone_offset", TZ_OFFSET_MIN * 60)):
        try:
            getattr(cl, name)(val)
        except Exception:
            pass
    if IG_PROXY:
        cl.set_proxy(IG_PROXY)
    return cl


def ig_login(sessionid):
    """با کوکی sessionid وارد می‌شه و سشن رو روی دیسک نگه می‌داره."""
    cl = make_client()
    try:
        cl.login_by_sessionid(sessionid.strip())
    except Exception as e:
        # اگر کتابخانه نتوانست با sessionid وارد شود
        raise ValueError(f"ورود با sessionid ناموفق بود: {e}")
    
    user = cl.username
    cl.dump_settings(SESSION_FILE) # ذخیره سشن برای دفعات بعد
    json.dump({"user": user}, open(META_FILE, "w"))
    S.client, S.user, S.last_error = cl, user, ""
    return user


def ig_restore():
    """موقع روشن شدن: اول متغیر IG_SESSIONID، بعد سشن ذخیره‌شده روی دیسک"""
    sid = os.environ.get("IG_SESSIONID", "").strip()
    if sid:
        try:
            return ig_login(sid)
        except Exception as e:
            S.last_error = f"IG_SESSIONID: {e}"
    
    try:
        user = json.load(open(META_FILE))["user"]
        cl = make_client()  # بدون درخواست آزمایشی؛ اگه سشن منقضی باشه همون اولین استفاده معلوم می‌شه
        S.client, S.user = cl, user
        return user
    except Exception as e:
        if not S.last_error:
            S.last_error = f"سشنی ذخیره نشده یا منقضی شده ({type(e).__name__})"
    return None


def get_highlights(username):
    """گرفتن لیست هایلایت‌های یک یوزرنیم"""
    uid = S.uids.get(username)
    if uid is None:
        uid = S.uids[username] = ig(S.client.user_id_from_username, username)
    return ig(S.client.user_highlights, uid)


def get_highlight_medias(highlight_pk, fresh=False):
    """مدیاهای یک هایلایت؛ تا ۳۰ دقیقه کش می‌شه تا شمارش و دانلود دوبار درخواست نفرستن."""
    key = str(highlight_pk)
    hit = S.mcache.get(key)
    if hit and not fresh and time.time() - hit[0] < 1800:
        return hit[1]
    if hasattr(S.client, "highlight_medias"):
        medias = ig(S.client.highlight_medias, highlight_pk)
    else:
        info = ig(S.client.highlight_info, highlight_pk)
        medias = getattr(info, "items", None) or getattr(info, "media", None) or []
    S.mcache[key] = (time.time(), medias)
    if len(S.mcache) > 300:
        S.mcache.pop(min(S.mcache, key=lambda k: S.mcache[k][0]))
    return medias


async def fetch_bytes(client, url):
    for attempt in range(3):
        try:
            async with client.stream("GET", url) as r:
                r.raise_for_status()
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > MAX_FILE:
                        print("download skipped: file too large")
                        return None
                return bytes(buf)
        except Exception as e:
            print("download error", type(e).__name__, e)
            await asyncio.sleep(2 * (attempt + 1))
    return None


# ---------- ارسال ----------
async def tg_send(factory):
    """ارسال با صبر در برابر محدودیت تلگرام. True یعنی موفق."""
    for _ in range(6):
        try:
            await factory()
            return True
        except RetryAfter as e:
            wait = e.retry_after
            await asyncio.sleep(getattr(wait, "total_seconds", lambda: wait)() + 1)
        except TimedOut:
            # ممکنه تلگرام فایل رو گرفته باشه؛ دوباره نمی‌فرستیم که تکراری نشه
            print("send timeout (احتمالاً ارسال شده)")
            return True
        except TelegramError as e:
            print("send error", type(e).__name__, e)
            S.last_error = f"Telegram: {e}"
            return False
    return False


async def pause(chat_id, seconds):
    """صبر قابل توقف."""
    end = time.time() + seconds
    while time.time() < end and chat_id not in S.stop:
        await asyncio.sleep(1)


async def send_group(bot, chat_id, group, caption, bad):
    """group = لیست (آیتم، دیتا). اگر آلبوم رد شد، تک‌تک می‌فرسته."""
    kw = dict(write_timeout=300, read_timeout=120)
    if len(group) > 1:
        media = []
        for x, data in group:
            cap = caption if not media else None
            media.append(InputMediaVideo(data, caption=cap, supports_streaming=True) if x['video']
                         else InputMediaPhoto(data, caption=cap))
        if await tg_send(lambda: bot.send_media_group(chat_id, media, **kw)):
            await asyncio.sleep(3)
            return len(group), 0
    sent = failed = 0
    for x, data in group:
        if x['video']:
            ok = await tg_send(lambda: bot.send_video(
                chat_id, data, caption=caption, supports_streaming=True, **kw))
        else:
            ok = await tg_send(lambda: bot.send_photo(chat_id, data, caption=caption, **kw))
        if not ok:  # مثلاً عکس نامعتبر یا خیلی بزرگ: به صورت فایل
            name = "video.mp4" if x['video'] else "photo.jpg"
            ok = await tg_send(lambda: bot.send_document(
                chat_id, data, filename=name, caption=caption, **kw))
        sent += ok
        failed += not ok
        if not ok:
            bad.append(x)
        await asyncio.sleep(1.5)
    return sent, failed


async def send_items(bot, chat_id, items, caption, bad):
    sent = failed = 0
    group, size = [], 0

    async def flush():
        nonlocal sent, failed, group, size
        if group:
            gap = BATCH_DELAY * random.uniform(1, 1.5)
            await pause(chat_id, S.sent_at.get(chat_id, 0) + gap - time.time())
            if chat_id in S.stop:
                group, size = [], 0
                return
            s, f = await send_group(bot, chat_id, group, caption, bad)
            S.sent_at[chat_id] = time.time()
            sent += s
            failed += f
        group, size = [], 0

    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
        for x in items:  # یکی‌یکی دانلود می‌شه تا رم سرور پر نشه
            if chat_id in S.stop:
                group = []
                break
            data = await fetch_bytes(client, x['url'])
            if not data:
                failed += 1
                bad.append(x)
                continue
            if x['video'] and FFMPEG:
                mode, small = prefs(chat_id)
                if mode == "voice":
                    await flush()
                    voice = await to_voice(data)
                    if voice is None:
                        S.noaudio[chat_id] = S.noaudio.get(chat_id, 0) + 1
                        continue
                    ok = await tg_send(lambda: bot.send_voice(
                        chat_id, voice, caption=caption, write_timeout=300, read_timeout=120))
                    sent += ok
                    failed += not ok
                    if not ok:
                        bad.append(x)
                    await pause(chat_id, 2)
                    continue
                if small:
                    data = await compress(data)
            # حجم کل هر آلبوم باید زیر ۵۰ مگابایت باشه
            if len(group) == 10 or size + len(data) > 45 * 1024 * 1024:
                await flush()
            group.append((x, data))
            size += len(data)
        await flush()
    return sent, failed


def to_items(medias, hl_pk, title, no):
    items = []
    for pos, m in enumerate(medias, 1):
        if m.media_type in (1, 2):
            video = m.media_type == 2
            items.append({"video": video, "url": str(m.video_url if video else m.thumbnail_url),
                          "pk": str(m.pk), "hl": hl_pk, "title": title, "no": no, "pos": pos})
    return items


# ---------- هندلرها ----------
HELP = ("👋 سلام! یوزرنیم یا لینک یک پیج اینستاگرام رو بفرست تا هایلایت‌هاش رو بیارم.\n\n"
        "مثال: natgeo یا @natgeo یا instagram.com/natgeo\n\n"
        "• هایلایت‌ها با دکمه نشون داده می‌شن؛ یکی رو انتخاب کن یا «همه».\n"
        "• پیج‌های خصوصی فقط وقتی کار می‌کنن که اکانت ربات دنبالشون کنه.")


HELP += """

📖 استوری (دستی، هر وقت خودت بزنی):
/story یوزرنیم — استوری‌های فعلی اون پیج؛ فقط تازه‌ها (تکراری نمی‌فرسته)
/watch یوزرنیم — ثبت پیج توی لیست
/check — استوری همه‌ی پیج‌های لیست
/unwatch یوزرنیم — حذف از لیست | /watchlist — لیست"""


HELP += """

🎧 صوت: یه موزیک یا ویس بفرست تا دکمه‌ها بیاد
(تبدیل به ویس/موزیک، تکه‌تکه کردن هر ۱ تا ۳۰ دقیقه)
دلخواه: روی فایل Reply کن، /split 7 یا /split 2.5 voice
حداکثر حجم فایل ورودی ۲۰ مگابایت"""


async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not allowed(u.effective_user.id):
        return await u.message.reply_text("این بات برای همه باز نیست.")
    await u.message.reply_text(HELP)


async def myid(u: Update, c: ContextTypes.DEFAULT_TYPE):
    await u.message.reply_text(f"آیدی عددی تو: {u.effective_user.id}")


async def status(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS:
        return
    ok = S.client is not None
    await u.message.reply_text(
        "📊 وضعیت\n"
        f"اینستاگرام: {'🟢 وارد شده (@' + S.user + ')' if ok else '🔴 وارد نشده'}\n"
        f"درخواست موفق از شروع: {S.total}\n"
        f"کش: {len(S.cache)} پیج\n"
        f"درخواست اینستاگرام در ۲۴ ساعت اخیر: {len(S.calls)} از {IG_DAILY_LIMIT}\n"
        + (f"⏳ استراحت تا {int((S.cooldown - time.time()) / 60) + 1} دقیقه‌ی دیگه\n" if S.cooldown > time.time() else "")
        + (f"آخرین خطا: {S.last_error}\n" if S.last_error else "")
        + ("" if ok else "\nبرای ورود: /setsession مقدار_sessionid"))


async def setsession(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS:
        return
    try:
        await u.message.delete()
    except TelegramError:
        pass
    sid = (c.args[0] if c.args else "").replace("sessionid=", "").strip(";")
    if not sid:
        return await c.bot.send_message(u.effective_chat.id, "مثال: /setsession مقدار_sessionid_اکانت_اینستاگرام")
    try:
        user = await asyncio.to_thread(ig_login, sid)
    except Exception as e:
        return await c.bot.send_message(u.effective_chat.id, f"❌ ورود نشد: {e}")
    await c.bot.send_message(u.effective_chat.id, f"✅ وارد شد: @{user}\n(پیام حاوی کوکی از چت پاک شد)")


def build_rows(chat, name, hls):
    mode, small = prefs(chat)
    counts = [getattr(h, "media_count", 0) or 0 for h in hls]
    rows = [[Btn("🎬 فیلم" + (" ✅" if mode == "video" else ""), callback_data=f"mode:video:{name}"),
             Btn("🎙 ویس" + (" ✅" if mode == "voice" else ""), callback_data=f"mode:voice:{name}")],
            [Btn("📉 کم‌حجم: " + ("روشن ✅" if small else "خاموش"), callback_data=f"mode:small:{name}")]]
    btns = [Btn(f"{i + 1}. {(h.title or 'بدون عنوان')[:18]} ({counts[i]})", callback_data=f"hl:{name}:{i}")
            for i, h in enumerate(hls)]
    rows += [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([Btn(f"📥 همه‌ی هایلایت‌ها ({len(hls)})", callback_data=f"hl:{name}:all")])
    rows.append([Btn("📊 شمارش عکس/فیلم", callback_data=f"cnt:{name}")])
    return rows


async def on_mode(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    if not allowed(q.from_user.id):
        return await q.answer()
    _, what, name = q.data.split(":", 2)
    chat = q.message.chat_id
    cached = S.cache.get(name)
    if not cached:
        return await q.answer("لیست قدیمی شده؛ یوزرنیم رو دوباره بفرست.", show_alert=True)
    if what in ("voice", "small") and not FFMPEG:
        return await q.answer("ffmpeg روی سرور نیست؛ imageio-ffmpeg رو به requirements اضافه کن.", show_alert=True)
    if what == "small":
        S.small[chat] = not prefs(chat)[1]
    else:
        S.mode[chat] = what
    try:
        await q.edit_message_reply_markup(InlineKeyboardMarkup(build_rows(chat, name, cached[1])))
    except TelegramError:
        pass
    await q.answer("✅")


async def on_text(u: Update, c: ContextTypes.DEFAULT_TYPE):
    uid, text = u.effective_user.id, u.message.text or ""
    if not allowed(uid):
        return await u.message.reply_text("این بات برای همه باز نیست.")
    if is_highlight_link(text):
        return await u.message.reply_text("لینک مستقیم هایلایت پشتیبانی نمی‌شه؛ یوزرنیم صاحب پیج رو بفرست.")
    name = parse_username(text)
    if not name:
        return await u.message.reply_text(HELP)
    if S.client is None:
        await notify_owners(c.bot, "ربات به اینستاگرام وارد نیست؛ /setsession بزن.", "nologin")
        return await u.message.reply_text("⚠️ ربات فعلاً به اینستاگرام وصل نیست؛ به مالک خبر دادم.")
    ok, mins = rate_ok(uid)
    if not ok:
        return await u.message.reply_text(f"⏳ سقف ساعتی پر شده؛ حدود {mins} دقیقه‌ی دیگه دوباره بفرست.")
    msg = await u.message.reply_text(f"🔎 در حال گرفتن هایلایت‌های @{name} ...")
    cached = S.cache.get(name)
    try:
        if cached and time.time() - cached[0] < CACHE_TTL:
            hls = cached[1]
        else:
            async with S.lock:
                hls = await asyncio.to_thread(get_highlights, name)
            S.cache[name] = (time.time(), hls)
            S.total += 1
    except Exception as e:
        print("highlights error", type(e).__name__, e)
        text_, alert = explain(e)
        S.last_error = f"{type(e).__name__}: {str(e)[:120]}"
        if alert:
            await notify_owners(c.bot, f"{text_}\n{S.last_error}", "igerr")
        return await msg.edit_text(text_)
    if not hls:
        return await msg.edit_text(f"@{name} هایلایتی نداره.")
    S.last[u.effective_chat.id] = name
    counts = [getattr(h, "media_count", 0) or 0 for h in hls]
    rows = build_rows(u.effective_chat.id, name, hls)
    await msg.edit_text(f"✨ @{name} — {len(hls)} هایلایت پیدا شد.\n🧮 مجموع مدیاها: {sum(counts)}\nکدوم رو بفرستم؟\n(یا شماره‌ها رو بنویس، مثلاً: 1 5 12)",
                        reply_markup=InlineKeyboardMarkup(rows))


async def on_pick(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    uid = q.from_user.id
    if not allowed(uid):
        return await q.answer("اجازه نداری", show_alert=True)
    try:
        _, name, which = q.data.split(":")
    except ValueError:
        return await q.answer()
    cached = S.cache.get(name)
    if not cached or time.time() - cached[0] > CACHE_TTL * 3 or S.client is None:
        await q.answer("این لیست قدیمی شده؛ یوزرنیم رو دوباره بفرست.", show_alert=True)
        return
    ok, mins = rate_ok(uid)
    if not ok:
        return await q.answer(f"سقف ساعتی پر شده؛ حدود {mins} دقیقه‌ی دیگه.", show_alert=True)
    hls = cached[1]
    try:
        targets = hls if which == "all" else [hls[int(i)] for i in which.split(",")]
    except (ValueError, IndexError):
        return await q.answer()
    await q.answer("⏳ شروع شد")
    S.uses.setdefault(uid, []).append(time.time())
    chat = q.message.chat_id
    status_msg = await c.bot.send_message(chat, f"⏳ در حال دریافت {len(targets)} هایلایت...", reply_markup=STOP_KB)
    total_sent = total_failed = 0
    budget = 10**9 if uid in OWNERS else MAX_ITEMS  # مالک سقف نداره
    bad, skipped, short = [], {}, []
    photos = videos = 0
    for n, hl in enumerate(targets, 1):
        if budget <= 0 or chat in S.stop:
            break
        medias = None
        for attempt in range(4):
            try:
                async with S.lock:
                    medias = await asyncio.to_thread(get_highlight_medias, hl.pk)
                    await asyncio.sleep(random.uniform(3, 8))
                break
            except Exception as e:
                print("items error", type(e).__name__, e)
                text_, alert = explain(e)
                S.last_error = f"{type(e).__name__}: {str(e)[:120]}"
                if alert:  # سشن مشکل داره: ادامه دادن فایده نداره
                    await notify_owners(c.bot, f"{text_}\n{S.last_error}", "igerr")
                    await tg_send(lambda: status_msg.edit_text(
                        f"{text_}\nتوقف در هایلایت شماره {hls.index(hl) + 1}"))
                    return
                if attempt == 3 or chat in S.stop:
                    break
                await tg_send(lambda: status_msg.edit_text(
                    "⏳ خطای اینستاگرام؛ ۱۰ دقیقه صبر می‌کنم و دوباره...", reply_markup=STOP_KB))
                await pause(chat, 600)
        if medias is None:
            skipped[hls.index(hl) + 1] = (hl.pk, hl.title)
            await tg_send(lambda: c.bot.send_message(
                chat, f"⚠️ هایلایت شماره {hls.index(hl) + 1} گرفته نشد."))
            continue
        # تبدیل مدیاهای instagrapi به فرمت مورد نیاز برای دانلود
        no = hls.index(hl) + 1
        expected = getattr(hl, "media_count", 0) or 0
        if expected > len(medias):
            short.append((no, expected, len(medias)))
        items = to_items(medias[:budget], hl.pk, hl.title, no)
        videos += sum(x["video"] for x in items)
        photos += sum(not x["video"] for x in items)
        budget -= len(items)
        if not items:
            continue
        await tg_send(lambda: status_msg.edit_text(
            f"📤 ({n}/{len(targets)}) شماره {hls.index(hl) + 1} «{hl.title or 'بدون عنوان'}» — {len(items)} مورد\n"
            f"فرستاده شده تا الان: {total_sent}", reply_markup=STOP_KB))
        sent, failed = await send_items(c.bot, chat, items, f"{hl.title or 'بدون عنوان'}\n@{name}", bad)
        total_sent += sent
        total_failed += failed
    S.total += 1
    note = f"{'⛔ متوقف شد' if chat in S.stop else '✅ تموم شد'}: {total_sent} مورد فرستاده شد."
    if total_failed:
        note += f"\n⚠️ {total_failed} مورد دانلود/ارسال نشد."
    if budget <= 0 and len(targets) > 1:
        note += f"\n(سقف {MAX_ITEMS} مورد در هر درخواست؛ بقیه رو جدا انتخاب کن.)"
    note += f"\n🖼 عکس: {photos} | 🎬 فیلم: {videos}"
    if S.noaudio.get(chat):
        note += f"\n🔇 {S.noaudio[chat]} فیلم صدا نداشت و ویس نشد."
    if short:
        note += "\n\nاینستاگرام کمتر از عدد لیست تحویل داد:\n" + "\n".join(
            f"هایلایت {no}: {got} از {exp}" for no, exp, got in short)
    if skipped:
        note += "\n\nهایلایت‌های گرفته‌نشده: " + " ".join(map(str, skipped))
    if bad:
        note += "\n\nارسال‌نشده‌ها:\n" + "\n".join(
            f"هایلایت {x['no']}، مورد {x['pos']} ({'فیلم' if x['video'] else 'عکس'})" for x in bad)
    S.report[chat] = {"name": name, "bad": bad, "skipped": skipped}
    kb = None
    if bad or skipped:
        kb = InlineKeyboardMarkup([[Btn("🔁 فقط ناموفق‌ها رو بفرست", callback_data="retry")]])
    await tg_send(lambda: status_msg.edit_reply_markup(None))
    await tg_send(lambda: c.bot.send_message(chat, note[:4000], reply_markup=kb))


async def on_retry(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    chat = q.message.chat_id
    rep_ = S.report.get(chat)
    if not allowed(q.from_user.id) or not rep_ or S.client is None:
        return await q.answer("چیزی برای ارسال دوباره نیست.", show_alert=True)
    await q.answer("⏳ شروع شد")
    status_msg = await c.bot.send_message(chat, "🔁 ارسال دوباره‌ی ناموفق‌ها...", reply_markup=STOP_KB)
    want = {}  # hl_pk -> (title, no, مجموعه pk مدیاها یا None یعنی همه)
    for x in rep_["bad"]:
        want.setdefault(x["hl"], (x["title"], x["no"], set()))[2].add(x["pk"])
    for no, (pk, title) in rep_["skipped"].items():
        want[pk] = (title, no, None)
    bad, skipped, total = [], {}, 0
    for pk, (title, no, ids) in want.items():
        items = None
        if chat not in S.stop:
            try:
                async with S.lock:
                    medias = await asyncio.to_thread(get_highlight_medias, pk, True)  # لینک تازه
                    await asyncio.sleep(random.uniform(3, 8))
                items = [x for x in to_items(medias, pk, title, no) if ids is None or x["pk"] in ids]
            except Exception as e:
                print("retry error", type(e).__name__, e)
        if items is None:
            if ids is None:
                skipped[no] = (pk, title)
            else:
                bad += [x for x in rep_["bad"] if x["hl"] == pk]
            continue
        sent, _ = await send_items(c.bot, chat, items, f"{title or 'بدون عنوان'}\n@{rep_['name']}", bad)
        total += sent
    if chat not in S.stop:  # اگه توقف زده بشه، لیست قبلی می‌مونه
        S.report[chat] = {"name": rep_["name"], "bad": bad, "skipped": skipped}
    await tg_send(lambda: status_msg.edit_text(
        f"🔁 {total} مورد فرستاده شد. باقی‌مونده: {len(bad)} مورد، {len(skipped)} هایلایت."))


async def on_count(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    chat = q.message.chat_id
    name = q.data.split(":")[1]
    cached = S.cache.get(name)
    if not allowed(q.from_user.id) or not cached or S.client is None:
        return await q.answer("لیست قدیمی شده؛ یوزرنیم رو دوباره بفرست.", show_alert=True)
    await q.answer("⏳ شروع شد")
    hls = cached[1]
    status_msg = await c.bot.send_message(chat, "📊 در حال شمارش...", reply_markup=STOP_KB)
    photos = videos = 0
    diff = []
    for no, hl in enumerate(hls, 1):
        if chat in S.stop:
            break
        try:
            async with S.lock:
                medias = await asyncio.to_thread(get_highlight_medias, hl.pk)
                await asyncio.sleep(random.uniform(3, 8))
        except Exception as e:
            print("count error", type(e).__name__, e)
            diff.append(f"هایلایت {no}: خوانده نشد")
            continue
        items = to_items(medias, hl.pk, hl.title, no)
        videos += sum(x["video"] for x in items)
        photos += sum(not x["video"] for x in items)
        expected = getattr(hl, "media_count", 0) or 0
        if expected != len(items):
            diff.append(f"هایلایت {no}: {len(items)} از {expected}")
        if no % 10 == 0:
            await tg_send(lambda: status_msg.edit_text(
                f"📊 {no}/{len(hls)} ...", reply_markup=STOP_KB))
    note = (f"📊 @{name}{' (ناقص، متوقف شد)' if chat in S.stop else ''}\n"
            f"🖼 عکس: {photos}\n🎬 فیلم: {videos}\nجمع: {photos + videos}")
    if diff:
        note += "\n\nاختلاف با عدد لیست:\n" + "\n".join(diff)
    await tg_send(lambda: status_msg.edit_text(note[:4000]))


def exclusive(func):
    async def wrapper(u: Update, c: ContextTypes.DEFAULT_TYPE):
        q = u.callback_query
        chat = q.message.chat_id
        if chat in S.busy:
            return await q.answer("یه کار در حال انجامه؛ صبر کن یا توقف بزن.", show_alert=True)
        S.busy.add(chat)
        S.stop.discard(chat)
        S.noaudio[chat] = 0
        try:
            await func(u, c)
        finally:
            S.busy.discard(chat)
            S.stop.discard(chat)
    return wrapper


run_pick = exclusive(on_pick)


async def on_stop(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    chat = q.message.chat_id
    if chat in S.busy:
        S.stop.add(chat)
    await q.answer("⛔ در حال توقف...")


async def on_numbers(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not allowed(u.effective_user.id):
        return await u.message.reply_text("این بات برای همه باز نیست.")
    name = S.last.get(u.effective_chat.id)
    if not name or name not in S.cache:
        return await u.message.reply_text("اول یوزرنیم پیج رو بفرست.")
    total = len(S.cache[name][1])
    nums = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", u.message.text)))
    bad = [n for n in nums if not 1 <= n <= total]
    if bad:
        return await u.message.reply_text(
            f"شماره‌ی نامعتبر: {' '.join(map(str, bad))}\nاز 1 تا {total} بنویس.")

    async def answer(text=None, show_alert=False):
        if show_alert:
            await u.message.reply_text(text)

    query = SimpleNamespace(
        data=f"hl:{name}:{','.join(str(n - 1) for n in nums)}",
        from_user=u.effective_user, message=u.message, answer=answer)
    await run_pick(SimpleNamespace(callback_query=query), c)


# ---------- زیر نظر گرفتن پیج‌ها ----------
W = {}
if os.path.exists(WATCH_FILE):
    try:
        with open(WATCH_FILE, encoding="utf-8") as f:
            W = json.load(f)
    except Exception as e:
        print("watch load error", e)


def watch_save():
    with open(WATCH_FILE, "w", encoding="utf-8") as f:
        json.dump(W, f, ensure_ascii=False)


def expand(medias):
    """آلبوم‌ها رو به تک‌تک عکس/فیلم‌هاشون باز می‌کنه."""
    for m in medias:
        if m.media_type == 8:
            for r in m.resources:
                yield m, r
        else:
            yield m, m


def watch_items(medias, title=None):
    items = []
    for src, m in expand(medias):
        for x in to_items([m], 0, title, 0):
            x["src"] = str(src.pk)
            items.append(x)
    return items


def watch_fetch(uid, with_hl):
    """سه درخواست اینستاگرام پشت سر هم، با فاصله (داخل thread)."""
    stories = ig(S.client.user_stories, uid)
    time.sleep(random.uniform(2, 5))
    posts = ig(S.client.user_medias, uid, 6)
    hls = None
    if with_hl:
        time.sleep(random.uniform(2, 5))
        hls = ig(S.client.user_highlights, uid)
    return stories, posts, hls


async def watch_check(bot, name, e, with_hl, baseline=False):
    async with S.lock:
        stories, posts, hls = await asyncio.to_thread(watch_fetch, e["uid"], with_hl or baseline)
    if baseline:  # اولین بار: هرچی هست رو «دیده‌شده» حساب کن، چیزی نفرست
        e["stories"] = [str(m.pk) for m in stories]
        e["posts"] = [str(m.pk) for m in posts]
        e["hls"] = {str(h.pk): (h.media_count or 0) for h in hls}
        return
    chat, fails = e["chat"], e.setdefault("fails", {})

    async def deliver(kind, items, seen_list):
        bad = []
        if items:
            await send_items(bot, chat, items, kind, bad)
        bad_src = {x["src"] for x in bad}
        for src in dict.fromkeys(x["src"] for x in items):
            if src in bad_src:
                fails[src] = fails.get(src, 0) + 1
                if fails[src] < 3:
                    continue  # دور بعد دوباره امتحان می‌شه
                await tg_send(lambda: bot.send_message(chat, f"⚠️ یه مورد از @{name} بعد از ۳ بار تلاش نرفت و رد شد."))
            seen_list(src)

    new_st = sorted((m for m in stories if str(m.pk) not in e["stories"]), key=lambda m: m.taken_at)
    seen = lambda src: e["stories"].append(src)
    items = watch_items(new_st)
    await deliver(f"📖 استوری جدید @{name}", items, seen)
    for m in new_st:  # استوری بدون عکس/ویدیوی قابل‌دانلود هم دیده‌شده حساب می‌شه
        if str(m.pk) not in e["stories"] and not any(x["src"] == str(m.pk) for x in items):
            e["stories"].append(str(m.pk))
    e["stories"] = e["stories"][-300:]

    new_posts = [m for m in reversed(posts) if str(m.pk) not in e["posts"]]
    items = watch_items(new_posts)
    await deliver(f"🖼 پست جدید @{name}", items, lambda src: e["posts"].append(src))
    for m in new_posts:
        if str(m.pk) not in e["posts"] and not any(x["src"] == str(m.pk) for x in items):
            e["posts"].append(str(m.pk))
    e["posts"] = e["posts"][-100:]

    for h in hls or []:
        pk, cnt = str(h.pk), h.media_count or 0
        old = e["hls"].get(pk)
        if old is not None and cnt <= old:
            e["hls"][pk] = cnt
            continue
        async with S.lock:
            medias = await asyncio.to_thread(get_highlight_medias, h.pk, True)
            await asyncio.sleep(random.uniform(3, 8))
        if old is not None:  # هایلایت قدیمی که مورد جدید گرفته: فقط آخری‌ها
            medias = medias[-(cnt - old):]
        items = watch_items(medias)
        bad = []
        await send_items(bot, chat, items, f"✨ هایلایت «{h.title or 'بدون عنوان'}» @{name}", bad)
        if not bad:
            e["hls"][pk] = cnt
    watch_save()


SEEN = {}  # یوزرنیم -> استوری‌هایی که قبلاً فرستاده شدن
if os.path.exists(STORIES_FILE):
    try:
        with open(STORIES_FILE, encoding="utf-8") as f:
            SEEN = json.load(f)
    except Exception as e:
        print("seen load error", e)
for _n, _e in W.items():  # استوری‌هایی که چک خودکار قبلی فرستاده هم تکراری حساب بشن
    SEEN.setdefault(_n, list(_e.get("stories", [])))


def seen_save():
    with open(STORIES_FILE, "w", encoding="utf-8") as f:
        json.dump(SEEN, f, ensure_ascii=False)


async def story_check(bot, chat, name):
    """استوری‌های فعلی رو می‌گیره و فقط تازه‌ها رو می‌فرسته. خروجی: (موجود، فرستاده‌شده، ناموفق)"""
    async with S.lock:
        uid = S.uids.get(name)
        if uid is None:
            uid = S.uids[name] = await asyncio.to_thread(ig, S.client.user_id_from_username, name)
        stories = await asyncio.to_thread(ig, S.client.user_stories, uid)
    seen = SEEN.setdefault(name, [])
    new = sorted((m for m in stories if str(m.pk) not in seen), key=lambda m: m.taken_at)
    items = watch_items(new)
    bad = []
    if items:
        await send_items(bot, chat, items, f"📖 استوری @{name}", bad)
    bad_src = {x["src"] for x in bad}
    for m in new:
        if str(m.pk) not in bad_src:
            seen.append(str(m.pk))
    SEEN[name] = seen[-500:]
    seen_save()
    return len(stories), len(new) - len(bad_src), len(bad_src)


def story_report(name, total, sent, failed):
    if total == 0:
        return f"@{name}: الان استوری نداره."
    if sent == 0 and failed == 0:
        return f"@{name}: {total} استوری داره، همه‌ش قبلاً فرستاده شده."
    return f"@{name}: ✅ {sent} استوری جدید فرستاده شد (از {total})" + (f"\n⚠️ {failed} مورد نرفت، دوباره بزن." if failed else "")


async def story_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS:
        return
    chat = u.effective_chat.id
    if S.client is None:
        return await u.message.reply_text("اول به اینستاگرام وصل شو: /setsession")
    if chat in S.busy:
        return await u.message.reply_text("یه کار در حال انجامه؛ صبر کن.")
    if c.args:
        names = [parse_username(" ".join(c.args))]
    else:  # /check: همه‌ی پیج‌های لیست
        names = list(W)
    names = [n for n in names if n]
    if not names:
        return await u.message.reply_text("مثال: /story natgeo\nیا پیج‌ها رو با /watch یوزرنیم ثبت کن و /check بزن.")
    msg = await u.message.reply_text("🔎 در حال چک کردن استوری‌ها...")
    S.busy.add(chat)
    lines = []
    try:
        for i, name in enumerate(names):
            try:
                lines.append(story_report(name, *await story_check(c.bot, chat, name)))
            except Exception as ex:
                print("story error", name, type(ex).__name__, ex)
                text_, alert = explain(ex)
                lines.append(f"@{name}: ❌ {text_}")
                if alert:
                    break
            if i < len(names) - 1:
                await asyncio.sleep(random.uniform(5, 15))
    finally:
        S.busy.discard(chat)
    await tg_send(lambda: msg.edit_text("\n".join(lines)[:4000]))


def in_quiet_hours():
    if not WATCH_QUIET:
        return False
    from datetime import datetime, timezone, timedelta
    try:
        start, end = (int(x) for x in WATCH_QUIET.split("-"))
    except ValueError:
        return False
    h = datetime.now(timezone(timedelta(minutes=TZ_OFFSET_MIN))).hour
    return (start <= h < end) if start < end else (h >= start or h < end)


async def watch_loop(app):
    if not WATCH_AUTO:
        return
    await asyncio.sleep(30)
    cycle = 0
    last = 0
    while True:
        if in_quiet_hours():
            await asyncio.sleep(600)
            continue
        cycle += 1
        for name, e in list(W.items()):
            if e.get("manual"):
                continue
            if S.client is None:
                break
            try:
                await watch_check(app.bot, name, e, with_hl=(cycle % HL_EVERY == 0))
            except Exception as ex:
                if isinstance(ex, IGPause):
                    await asyncio.sleep(600)
                    break
                print("watch error", name, type(ex).__name__, ex)
                text_, alert = explain(ex)
                S.last_error = f"watch {name}: {type(ex).__name__}: {str(ex)[:100]}"
                if alert:
                    await notify_owners(app.bot, f"{text_}\n{S.last_error}", "watch")
                    await asyncio.sleep(1800)  # سشن/محدودیت: نیم‌ساعت استراحت
                    break
            await asyncio.sleep(random.uniform(5, 15))
        last = random.choice([m for m in range(WATCH_MIN, WATCH_MAX + 1) if m != last])
        print("next watch check in", last, "min")
        await asyncio.sleep(last * 60)


async def watch_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS:
        return
    name = parse_username(" ".join(c.args)) if c.args else None
    if not name:
        return await u.message.reply_text("مثال: /watch natgeo")
    if S.client is None:
        return await u.message.reply_text("اول به اینستاگرام وصل شو: /setsession")
    if not WATCH_AUTO:  # حالت دستی: فقط توی لیست می‌ره، درخواستی به اینستاگرام نمی‌ره
        W[name] = {"manual": True, "chat": u.effective_chat.id}
        watch_save()
        return await u.message.reply_text(f"✅ @{name} توی لیست ثبت شد. با /check استوری‌هاش رو بگیر.")
    msg = await u.message.reply_text(f"🔎 در حال ثبت @{name} ...")
    try:
        async with S.lock:
            uid = await asyncio.to_thread(ig, S.client.user_id_from_username, name)
        e = {"uid": str(uid), "chat": u.effective_chat.id, "stories": [], "posts": [], "hls": {}}
        await watch_check(c.bot, name, e, with_hl=True, baseline=True)
    except Exception as ex:
        text_, _ = explain(ex)
        return await msg.edit_text(f"❌ {text_}")
    W[name] = e
    watch_save()
    await msg.edit_text(
        f"✅ @{name} زیر نظره.\nاز الان فقط استوری، پست و هایلایت جدید می‌فرسته "
        f"(الان: {len(e['stories'])} استوری، {len(e['posts'])} پست، {len(e['hls'])} هایلایت ثبت شد، ارسال نمی‌شن).\n"
        f"چک با فاصله‌ی تصادفی {WATCH_MIN} تا {WATCH_MAX} دقیقه (بدون تکرار پشت‌سرهم)؛ هایلایت هر {HL_EVERY} دور.")


async def unwatch_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS:
        return
    name = parse_username(" ".join(c.args)) if c.args else None
    if W.pop(name, None):
        watch_save()
        return await u.message.reply_text(f"🛑 @{name} از لیست حذف شد.")
    await u.message.reply_text("این پیج توی لیست نیست.")


async def watchlist_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS:
        return
    await u.message.reply_text(
        "👁 زیر نظر:\n" + "\n".join(f"@{n}" for n in W) if W else "لیست خالیه. /watch یوزرنیم")


# ---------- ابزار صوتی: موزیک ↔ ویس و تکه‌تکه کردن ----------
MAX_PARTS = int(os.environ.get("MAX_PARTS", "60"))
VOICE_ENC = ["-vn", "-ac", "1", "-c:a", "libopus", "-b:a", "48k", "-ar", "48000", "-application", "audio"]
MUSIC_ENC = ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]


def src_from(msg):
    """اطلاعات فایل صوتی یک پیام؛ اگه صوتی نبود None."""
    if msg is None:
        return None
    if msg.voice:
        return {"id": msg.voice.file_id, "kind": "voice", "title": "", "performer": None}
    obj = msg.audio or (msg.document if msg.document and (msg.document.mime_type or "").startswith("audio") else None)
    if not obj:
        return None
    title = getattr(obj, "title", None) or os.path.splitext(getattr(obj, "file_name", None) or "")[0] or "music"
    return {"id": obj.file_id, "kind": "music", "title": title,
            "performer": getattr(obj, "performer", None)}


def audio_kb(mid):
    rows = [[Btn("🎙 تبدیل به ویس", callback_data=f"au:v:{mid}"),
             Btn("🎵 تبدیل به موزیک", callback_data=f"au:m:{mid}")]]
    for group in ((1, 3, 5), (10, 15, 30)):
        rows.append([Btn(f"✂️ هر {n} دقیقه", callback_data=f"au:s{n}:{mid}") for n in group])
    return InlineKeyboardMarkup(rows)


async def convert_audio(data, to):
    enc, ext, fmt = (VOICE_ENC, ".ogg", "ogg") if to == "voice" else (MUSIC_ENC, ".mp3", "mp3")
    return await run_ffmpeg(data, enc + ["-f", fmt], ext)


async def split_audio(data, seconds, to, copy):
    """تکه‌تکه می‌کنه؛ خروجی لیست بایت‌ها. copy=True یعنی بدون انکود دوباره."""
    import tempfile, glob
    ext = ".ogg" if to == "voice" else ".mp3"
    enc = ["-vn", "-c:a", "copy"] if copy else (VOICE_ENC if to == "voice" else MUSIC_ENC)
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "in.bin")
        with open(src, "wb") as f:
            f.write(data)
        p = await asyncio.create_subprocess_exec(
            FFMPEG, "-y", "-loglevel", "error", "-i", src, *enc,
            "-f", "segment", "-segment_time", str(seconds), "-reset_timestamps", "1",
            os.path.join(d, "p_%03d" + ext),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, err = await asyncio.wait_for(p.communicate(), timeout=900)
        except asyncio.TimeoutError:
            p.kill()
            return []
        if p.returncode != 0:
            print("split failed:", (err or b"")[-200:].decode("utf-8", "replace"))
            return []
        out = []
        for path in sorted(glob.glob(os.path.join(d, "p_*" + ext))):
            with open(path, "rb") as f:
                out.append(f.read())
        return out


async def send_audio_out(bot, chat, data, to, src, idx=None, total=None):
    tag = f"({idx}/{total})" if idx else ""
    if to == "voice":
        cap = f"{src['title']} {tag}".strip()[:1000] or None
        return await tg_send(lambda: bot.send_voice(
            chat, data, caption=cap, write_timeout=300, read_timeout=120))
    title = f"{src['title'] or 'voice'} {tag}".strip()
    fname = re.sub(r"[\\/:*?\"<>|]", "_", title) + ".mp3"
    return await tg_send(lambda: bot.send_audio(
        chat, data, title=title[:64], performer=src["performer"], filename=fname,
        write_timeout=300, read_timeout=120))


async def audio_job(bot, chat, src, act, status, seconds=None, force=None):
    """act: v (به ویس) | m (به موزیک) | split"""
    try:
        f = await bot.get_file(src["id"])
        data = bytes(await f.download_as_bytearray())
    except TelegramError as e:
        msg = "فایل بزرگ‌تر از ۲۰ مگابایته؛ ربات تلگرام بیشتر از این نمی‌تونه بگیره." \
            if "too big" in str(e).lower() else f"دریافت فایل نشد: {e}"
        return await tg_send(lambda: status.edit_text("❌ " + msg))
    if act in ("v", "m"):
        to = "voice" if act == "v" else "music"
        out = await convert_audio(data, to)
        if not out:
            return await tg_send(lambda: status.edit_text("❌ تبدیل نشد (فایل صوتی نامعتبر یا ffmpeg مشکل داشت)."))
        ok = await send_audio_out(bot, chat, out, to, src)
        return await tg_send(lambda: status.edit_text("✅ تبدیل شد." if ok else "❌ ارسال نشد."))
    to = force or ("voice" if src["kind"] == "voice" else "music")
    parts = await split_audio(data, seconds, to, copy=(src["kind"] == "voice" and to == "voice"))
    if not parts:
        return await tg_send(lambda: status.edit_text("❌ تکه‌تکه نشد (فایل نامعتبر یا ffmpeg مشکل داشت)."))
    total, sent = len(parts), 0
    for i, part in enumerate(parts[:MAX_PARTS], 1):
        if await send_audio_out(bot, chat, part, to, src, i, total):
            sent += 1
        await asyncio.sleep(1.5)
    note = f"✅ {sent} تکه فرستاده شد."
    if total > MAX_PARTS:
        note += f"\n⚠️ {total} تکه می‌شد؛ فقط {MAX_PARTS} تای اول رفت. دقیقه‌ی بیشتری بزن."
    await tg_send(lambda: status.edit_text(note))


async def on_audio(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not allowed(u.effective_user.id):
        return
    msg = u.message
    src = src_from(msg)
    if not src:
        return
    key = f"{msg.chat_id}:{msg.message_id}"
    S.asrc[key] = src
    if len(S.asrc) > 200:
        S.asrc.pop(next(iter(S.asrc)))
    await msg.reply_text(
        "چیکار کنم؟\nبرای تکه‌های دلخواه، روی همین فایل Reply کن و بنویس:\n/split 7  (هر ۷ دقیقه)\n/split 2.5 voice",
        reply_markup=audio_kb(msg.message_id), reply_to_message_id=msg.message_id)


async def on_audio_action(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    if not allowed(q.from_user.id):
        return await q.answer()
    _, act, mid = q.data.split(":")
    chat = q.message.chat_id
    src = S.asrc.get(f"{chat}:{mid}")
    if not src:
        return await q.answer("پیام قدیمی شده؛ دوباره بفرستش.", show_alert=True)
    if not FFMPEG:
        return await q.answer("ffmpeg روی سرور نیست؛ imageio-ffmpeg رو به requirements اضافه کن.", show_alert=True)
    await q.answer("⏳ شروع شد")
    status = await c.bot.send_message(chat, "⏳ در حال پردازش...")
    if act.startswith("s"):
        await audio_job(c.bot, chat, src, "split", status, seconds=int(act[1:]) * 60)
    else:
        await audio_job(c.bot, chat, src, act, status)


async def split_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not allowed(u.effective_user.id):
        return
    msg = u.message
    src = src_from(msg.reply_to_message)
    if not src or not c.args:
        return await msg.reply_text("روی یه موزیک یا ویس Reply کن و بنویس:\n/split 5\n/split 2.5 voice\n/split 10 music")
    if not FFMPEG:
        return await msg.reply_text("ffmpeg روی سرور نیست؛ imageio-ffmpeg رو به requirements اضافه کن.")
    try:
        seconds = max(5, int(float(c.args[0].replace(",", ".")) * 60))
    except ValueError:
        return await msg.reply_text("دقیقه رو عدد بنویس؛ مثلاً /split 5")
    word = c.args[1].lower() if len(c.args) > 1 else ""
    force = "voice" if word in ("voice", "ویس") else "music" if word in ("music", "موزیک") else None
    chat = msg.chat_id
    if chat in S.busy:
        return await msg.reply_text("یه کار در حال انجامه؛ صبر کن.")
    S.busy.add(chat)
    try:
        status = await msg.reply_text("⏳ در حال پردازش...")
        await audio_job(c.bot, chat, src, "split", status, seconds=seconds, force=force)
    finally:
        S.busy.discard(chat)


async def post_init(app):
    app.bot_data["watch_task"] = asyncio.create_task(watch_loop(app))
    S.lock = asyncio.Lock()
    user = await asyncio.to_thread(ig_restore)
    print("instagram login:", user or f"NO ({S.last_error})")
    for o in OWNERS:
        try:
            await app.bot.send_message(
                o, "🟢 بات روشن شد.\n" + (f"اینستاگرام: @{user}" if user else
                                         "⚠️ اینستاگرام وارد نیست. /setsession مقدار_sessionid"))
        except TelegramError:
            pass


def main():
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("id", myid))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("watch", watch_cmd))
    app.add_handler(CommandHandler("story", story_cmd))
    app.add_handler(CommandHandler("split", split_cmd))
    app.add_handler(CallbackQueryHandler(exclusive(on_audio_action), pattern=r"^au:", block=False))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & (filters.AUDIO | filters.VOICE | filters.Document.AUDIO), on_audio))
    app.add_handler(CommandHandler("check", story_cmd))
    app.add_handler(CommandHandler("unwatch", unwatch_cmd))
    app.add_handler(CommandHandler("watchlist", watchlist_cmd))
    app.add_handler(CommandHandler("setsession", setsession))
    app.add_handler(CallbackQueryHandler(run_pick, pattern=r"^hl:", block=False))
    app.add_handler(CallbackQueryHandler(exclusive(on_retry), pattern=r"^retry$", block=False))
    app.add_handler(CallbackQueryHandler(exclusive(on_count), pattern=r"^cnt:", block=False))
    app.add_handler(CallbackQueryHandler(on_mode, pattern=r"^mode:"))
    app.add_handler(CallbackQueryHandler(on_stop, pattern=r"^stop$"))
    app.add_handler(MessageHandler(filters.Regex(NUMS_RE), on_numbers, block=False))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
