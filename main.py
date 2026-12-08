# -*- coding: utf-8 -*-
"""ربات دانلود هایلایت‌های اینستاگرام (ساده و مرتب)

یوزرنیم یا لینک پیج رو بفرست ← لیست هایلایت‌ها با دکمه ← انتخاب ← دریافت عکس/ویدیوها.
نکته: اینستاگرام برای دیدن هایلایت (حتی پیج‌های عمومی) لاگین می‌خواد؛ پس این بات با
یک «سشن» (کوکی sessionid) یک اکانت اینستاگرام کار می‌کنه. حتماً یک اکانت جدا (نه اکانت اصلی) بساز.
"""
import os, re, json, time, random, asyncio
import httpx
import instaloader
from instaloader.exceptions import (
    InstaloaderException, ProfileNotExistsException, PrivateProfileNotFollowedException,
    LoginRequiredException, TooManyRequestsException)
from telegram import (Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup,
                      InputMediaPhoto, InputMediaVideo)
from telegram.error import TelegramError
from telegram.ext import (ApplicationBuilder, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)


# ---------- تنظیمات (از متغیرهای محیطی) ----------
def _ids(name):
    return {int(x) for x in re.findall(r"\d+", os.environ.get(name, ""))}


TOKEN = os.environ["BOT_TOKEN"]
OWNERS = _ids("OWNER_IDS")              # مالک‌ها: /setsession و /status و هشدارها
ALLOWED = _ids("ALLOWED_IDS")           # خالی = همه می‌تونن استفاده کنن
DATA = os.environ.get("DATA_DIR", "/data" if os.path.isdir("/data") else "./data")
HOURLY_LIMIT = int(os.environ.get("HOURLY_LIMIT", "10"))    # دانلود در ساعت برای هر کاربر (مالک آزاده)
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "80"))          # سقف عکس/ویدیو در هر درخواست
MAX_FILE = 49 * 1024 * 1024                                 # سقف آپلود بات
CACHE_TTL = 600                                             # لیست هایلایت‌ها ۱۰ دقیقه کش می‌شه
SESSION_FILE = os.path.join(DATA, "ig_session")
META_FILE = os.path.join(DATA, "ig_meta.json")
os.makedirs(DATA, exist_ok=True)

RESERVED = {"p", "reel", "reels", "stories", "explore", "tv", "accounts", "direct", "about", "s"}
UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Mobile Safari/537.36")


class State:
    loader = None          # نمونه‌ی لاگین‌شده‌ی Instaloader
    user = ""              # یوزرنیم اکانت اینستاگرام ربات
    last_error = ""
    cache = {}             # username -> (زمان، [Highlight])
    uses = {}              # user_id -> [زمان دانلودها]
    alerts = {}            # کلید -> زمان آخرین هشدار
    lock = None            # فقط یک درخواست هم‌زمان به اینستاگرام
    total = 0


S = State()


# ---------- ابزارها ----------
def parse_username(text):
    """یوزرنیم از متن یا لینک پیج؛ None اگه چیزی پیدا نشد"""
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
    """(مجازه؟، چند دقیقه‌ی دیگه) — محدودیت ساعتی برای کاربرهای غیرمالک"""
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
    """(پیام برای کاربر، آیا باید مالک خبردار بشه؟)"""
    s = str(e).lower()
    if isinstance(e, ProfileNotExistsException):
        return "❌ پیجی با این یوزرنیم پیدا نشد.", False
    if isinstance(e, PrivateProfileNotFollowedException):
        return "🔒 این پیج خصوصیه و اکانت ربات دنبالش نمی‌کنه.", False
    if isinstance(e, LoginRequiredException) or "login_required" in s or "login required" in s:
        return "⚠️ ورود ربات به اینستاگرام منقضی شده؛ مالک باید دوباره سشن بده.", True
    if "checkpoint" in s or "challenge" in s:
        return "⚠️ اینستاگرام برای اکانت ربات تأیید امنیتی خواسته؛ مالک باید حلش کنه.", True
    if isinstance(e, TooManyRequestsException) or "429" in s or "too many" in s or "wait a few minutes" in s:
        return "⏳ اینستاگرام موقتاً درخواست‌ها رو محدود کرده؛ چند دقیقه بعد دوباره امتحان کن.", False
    return "❌ دریافت از اینستاگرام ناموفق بود؛ کمی بعد دوباره امتحان کن.", False


# ---------- اینستاگرام (کدهای blocking؛ با to_thread صدا زده می‌شن) ----------
def make_loader():
    return instaloader.Instaloader(
        quiet=True, max_connection_attempts=1, request_timeout=30, user_agent=UA,
        download_pictures=False, download_videos=False, download_video_thumbnails=False,
        download_geotags=False, download_comments=False, save_metadata=False,
        compress_json=False)


def ig_login(sessionid):
    """با کوکی sessionid وارد می‌شه و سشن رو روی دیسک نگه می‌داره. یوزرنیم اکانت رو برمی‌گردونه"""
    L = make_loader()
    L.context._session.cookies.set("sessionid", sessionid.strip(), domain=".instagram.com")
    user = L.test_login()
    if not user:
        raise ValueError("این sessionid معتبر نیست (منقضی شده یا اشتباهه)")
    L.context.username = user
    L.save_session_to_file(SESSION_FILE)
    json.dump({"user": user}, open(META_FILE, "w"))
    S.loader, S.user, S.last_error = L, user, ""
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
        L = make_loader()
        L.load_session_from_file(user, SESSION_FILE)
        if L.test_login():
            L.context.username = user
            S.loader, S.user = L, user
            return user
        S.last_error = "سشن ذخیره‌شده دیگه معتبر نیست"
    except Exception as e:
        if not S.last_error:
            S.last_error = f"سشنی ذخیره نشده ({type(e).__name__})"
    return None


def get_highlights(username):
    prof = instaloader.Profile.from_username(S.loader.context, username)
    if prof.is_private and not prof.followed_by_viewer:
        raise PrivateProfileNotFollowedException("private")
    return list(S.loader.get_highlights(prof))


def get_items(hl):
    out = []
    for it in hl.get_items():
        out.append({"video": bool(it.is_video), "url": it.video_url if it.is_video else it.url})
    return out


async def fetch_bytes(client, url):
    try:
        async with client.stream("GET", url) as r:
            r.raise_for_status()
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_FILE:
                    return None
            return bytes(buf)
    except Exception as e:
        print("download error", type(e).__name__)
        return None


# ---------- ارسال ----------
async def send_items(bot, chat_id, items, caption):
    """عکس/ویدیوها رو ۱۰تا ۱۰تا به‌صورت آلبوم می‌فرسته. تعداد ارسال‌شده و ناموفق رو برمی‌گردونه"""
    sent = failed = 0
    async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers={"User-Agent": UA}) as client:
        for i in range(0, len(items), 10):
            batch = items[i:i + 10]
            datas = await asyncio.gather(*(fetch_bytes(client, x["url"]) for x in batch))
            media = []
            for x, data in zip(batch, datas):
                if not data:
                    failed += 1
                    continue
                cap = caption if (i == 0 and not media) else None
                media.append(InputMediaVideo(data, caption=cap, supports_streaming=True) if x["video"]
                             else InputMediaPhoto(data, caption=cap))
            if not media:
                continue
            try:
                await bot.send_media_group(chat_id, media, write_timeout=180, read_timeout=60)
                sent += len(media)
            except TelegramError as e:
                print("send group error", e)
                failed += len(media)
            await asyncio.sleep(1)
    return sent, failed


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
    ok = S.loader is not None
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
    try:                                   # پیام حاوی کوکیه؛ از چت پاکش می‌کنیم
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
    if S.loader is None:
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
    btns = [Btn(f"{i + 1}. {(h.title or 'بدون عنوان')[:22]}", callback_data=f"hl:{name}:{i}")
            for i, h in enumerate(hls)]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([Btn(f"📥 همه‌ی هایلایت‌ها ({len(hls)})", callback_data=f"hl:{name}:all")])
    await msg.edit_text(f"✨ @{name} — {len(hls)} هایلایت پیدا شد. کدوم رو بفرستم؟",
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
    if not cached or time.time() - cached[0] > CACHE_TTL * 3 or S.loader is None:
        await q.answer("این لیست قدیمی شده؛ یوزرنیم رو دوباره بفرست.", show_alert=True)
        return
    ok, mins = rate_ok(uid)
    if not ok:
        return await q.answer(f"سقف ساعتی پر شده؛ حدود {mins} دقیقه‌ی دیگه.", show_alert=True)
    hls = cached[1]
    try:
        targets = hls if which == "all" else [hls[int(which)]]
    except (ValueError, IndexError):
        return await q.answer()
    await q.answer("⏳ شروع شد")
    S.uses.setdefault(uid, []).append(time.time())
    chat = q.message.chat_id
    status_msg = await c.bot.send_message(chat, f"⏳ در حال دریافت {len(targets)} هایلایت...")
    total_sent = total_failed = 0
    budget = MAX_ITEMS
    for n, hl in enumerate(targets, 1):
        if budget <= 0:
            break
        try:
            async with S.lock:
                items = await asyncio.to_thread(get_items, hl)
                await asyncio.sleep(random.uniform(1, 2))      # فاصله‌ی کوچیک بین درخواست‌ها
        except Exception as e:
            print("items error", type(e).__name__, e)
            text_, alert = explain(e)
            S.last_error = f"{type(e).__name__}: {str(e)[:120]}"
            if alert:
                await notify_owners(c.bot, f"{text_}\n{S.last_error}", "igerr")
            await status_msg.edit_text(text_)
            return
        items = items[:budget]
        budget -= len(items)
        if not items:
            continue
        await status_msg.edit_text(f"📤 ({n}/{len(targets)}) «{hl.title or 'بدون عنوان'}» — {len(items)} مورد...")
        sent, failed = await send_items(c.bot, chat, items, f"{hl.title or 'بدون عنوان'}\n@{name}")
        total_sent += sent
        total_failed += failed
    S.total += 1
    note = f"✅ تموم شد: {total_sent} مورد فرستاده شد."
    if total_failed:
        note += f"\n⚠️ {total_failed} مورد دانلود/ارسال نشد."
    if budget <= 0 and which == "all":
        note += f"\n(سقف {MAX_ITEMS} مورد در هر درخواست؛ بقیه رو جدا انتخاب کن.)"
    await status_msg.edit_text(note)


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
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^hl:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
    
