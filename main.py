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
    report = {}            # chat_id -> مواردی که نرفتن
    sent_at = {}           # chat_id -> زمان آخرین ارسال
    last = {}              # chat_id -> آخرین پیجی که لیستش اومده
    busy = set()           # چت‌های در حال دانلود
    stop = set()           # چت‌هایی که توقف زدن


S = State()
NUMS_RE = re.compile(r"^\s*\d+(?:[\s,،\-]+\d+)*\s*$")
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


def explain(e):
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
def ig_login(sessionid):
    """با کوکی sessionid وارد می‌شه و سشن رو روی دیسک نگه می‌داره."""
    cl = Client()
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
        cl = Client()
        cl.load_settings(SESSION_FILE) # لود سشن ذخیره شده
        # تست اینکه سشن هنوز معتبر است یا نه
        cl.get_timeline_feed() 
        S.client, S.user = cl, user
        return user
    except Exception as e:
        if not S.last_error:
            S.last_error = f"سشنی ذخیره نشده یا منقضی شده ({type(e).__name__})"
    return None


def get_highlights(username):
    """گرفتن لیست هایلایت‌های یک یوزرنیم"""
    user_id = S.client.user_id_from_username(username)
    return S.client.user_highlights(user_id)


def get_highlight_medias(highlight_pk):
    """گرفتن مدیاهای داخل یک هایلایت (عکس/ویدیو)"""
    # در instagrapi معمولاً هایلایت‌ها شامل لیست مدیا هستند
    # متد highlight_info ممکن است مدیاها را برگرداند
    hl_info = S.client.highlight_info(highlight_pk)
    medias = []
    # hl_info.items یا hl_info.media ممکن است لیست مدیا باشد
    # بسته به نسخه، باید بررسی کنیم
    # برای اطمینان از highlight_medias استفاده می‌کنیم اگر موجود باشد
    # اما در مستندات highlight_info فقط اطلاعات کلی را می‌دهد
    # روش مطمئن: استفاده از highlight_medias اگر وجود دارد
    if hasattr(S.client, 'highlight_medias'):
        medias = S.client.highlight_medias(highlight_pk)
    else:
        # اگر متد مستقیم نبود، شاید از طریق highlight_info و سپس media
        # برای سادگی، فرض می‌کنیم highlight_info لیست مدیا دارد
        # (در نسخه‌های جدید اینطور است)
        if hasattr(hl_info, 'items'):
            medias = hl_info.items
        elif hasattr(hl_info, 'media'):
            medias = hl_info.media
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
    btns = [Btn(f"{i + 1}. {(h.title or 'بدون عنوان')[:18]} ({counts[i]})", callback_data=f"hl:{name}:{i}")
            for i, h in enumerate(hls)]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([Btn(f"📥 همه‌ی هایلایت‌ها ({len(hls)})", callback_data=f"hl:{name}:all")])
    rows.append([Btn("📊 شمارش عکس/فیلم", callback_data=f"cnt:{name}")])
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
                    medias = await asyncio.to_thread(get_highlight_medias, pk)  # لینک تازه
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


async def post_init(app):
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
    app.add_handler(CommandHandler("setsession", setsession))
    app.add_handler(CallbackQueryHandler(run_pick, pattern=r"^hl:", block=False))
    app.add_handler(CallbackQueryHandler(exclusive(on_retry), pattern=r"^retry$", block=False))
    app.add_handler(CallbackQueryHandler(exclusive(on_count), pattern=r"^cnt:", block=False))
    app.add_handler(CallbackQueryHandler(on_stop, pattern=r"^stop$"))
    app.add_handler(MessageHandler(filters.Regex(NUMS_RE), on_numbers, block=False))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
