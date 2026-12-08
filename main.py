# -*- coding: utf-8 -*-
"""ربات دانلود هایلایت‌های اینستاگرام (نسخه نهایی، ضد بلاک و با پس‌زمینه)"""

import os, re, json, time, random, asyncio
import httpx
from instagrapi import Client
from instagrapi.exceptions import (
    ClientError, UserNotFound, PrivateError, LoginRequired, ChallengeRequired,
    ClientThrottledError, PleaseWaitFewMinutes
)
from telegram import (Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup,
                      InputMediaPhoto, InputMediaVideo)
from telegram.error import TelegramError, RetryAfter
from telegram.ext import (ApplicationBuilder, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ContextTypes, filters)

# ---------- تنظیمات ----------
def _ids(name):
    return {int(x) for x in re.findall(r"\d+", os.environ.get(name, ""))}

TOKEN = os.environ["BOT_TOKEN"]
OWNERS = _ids("OWNER_IDS")
ALLOWED = _ids("ALLOWED_IDS")
DATA = os.environ.get("DATA_DIR", "/data" if os.path.isdir("/data") else "./data")

HOURLY_LIMIT = int(os.environ.get("HOURLY_LIMIT", "10"))
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "5000")) 
IG_THROTTLE_SLEEP = 1800 # ۳۰ دقیقه صبر اگر اینستاگرام بلاک کند
TG_BATCH_DELAY = (10, 20) # فاصله بین ارسال آلبوم‌های ۱۰ تایی به تلگرام

MAX_FILE = 49 * 1024 * 1024
CACHE_TTL = 600
SESSION_FILE = os.path.join(DATA, "ig_session.json")
META_FILE = os.path.join(DATA, "ig_meta.json")
os.makedirs(DATA, exist_ok=True)

# هدر مرورگر برای جلوگیری از بلاک شدن دانلود توسط اینستاگرام
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.instagram.com/"
}

RESERVED = {"p", "reel", "reels", "stories", "explore", "tv", "accounts", "direct", "about", "s"}

class State:
    client = None          
    user = ""              
    last_error = ""
    cache = {}             
    uses = {}              
    alerts = {}            
    lock = None            
    active_jobs = {}       

S = State()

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
    if uid in OWNERS: return True, 0
    now = time.time()
    lst = [t for t in S.uses.get(uid, []) if now - t < 3600]
    S.uses[uid] = lst
    if len(lst) >= HOURLY_LIMIT:
        return False, int((3600 - (now - lst[0])) // 60) + 1
    return True, 0

async def notify_owners(bot, text, key, cooldown=3600):
    now = time.time()
    if now - S.alerts.get(key, 0) < cooldown: return
    S.alerts[key] = now
    for o in OWNERS:
        try: await bot.send_message(o, "⚠️ " + text)
        except TelegramError: pass

def explain(e):
    s = str(e).lower()
    if isinstance(e, UserNotFound): return "❌ پیجی با این یوزرنیم پیدا نشد.", False
    if isinstance(e, PrivateError): return "🔒 این پیج خصوصیه.", False
    if isinstance(e, (LoginRequired, ChallengeRequired)): return "⚠️ ورود ربات منقضی شده؛ /setsession بزنید.", True
    if isinstance(e, (ClientThrottledError, PleaseWaitFewMinutes)) or "429" in s:
        return f"⏳ اینستاگرام محدودیت گذاشت. ربات {IG_THROTTLE_SLEEP//60} دقیقه صبر می‌کند.", False
    return "❌ خطا در دریافت از اینستاگرام.", False

# ---------- محافظت از اینستاگرام ----------
async def safe_ig_call(func, *args, **kwargs):
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except (ClientThrottledError, PleaseWaitFewMinutes):
        print(f"⚠️ Instagram Throttle! Sleeping {IG_THROTTLE_SLEEP}s...")
        await asyncio.sleep(IG_THROTTLE_SLEEP)
        return await asyncio.to_thread(func, *args, **kwargs)

# ---------- اینستاگرام ----------
def ig_login(sessionid):
    cl = Client()
    cl.delay_range = [5, 15]
    try:
        cl.login_by_sessionid(sessionid.strip())
    except Exception as e:
        raise ValueError(f"ورود ناموفق: {e}")
    user = cl.username
    cl.dump_settings(SESSION_FILE)
    json.dump({"user": user}, open(META_FILE, "w"))
    S.client, S.user, S.last_error = cl, user, ""
    return user

def ig_restore():
    sid = os.environ.get("IG_SESSIONID", "").strip()
    if sid:
        try: return ig_login(sid)
        except Exception as e: S.last_error = f"IG_SESSIONID: {e}"
    try:
        user = json.load(open(META_FILE))["user"]
        cl = Client()
        cl.delay_range = [5, 15]
        cl.load_settings(SESSION_FILE)
        cl.get_timeline_feed() 
        S.client, S.user = cl, user
        return user
    except Exception as e:
        if not S.last_error: S.last_error = f"سشن نامعتبر است"
    return None

# ---------- دانلود و ارسال ----------
async def fetch_bytes(client, url):
    try:
        async with client.stream("GET", url, headers=HEADERS) as r:
            r.raise_for_status()
            buf = bytearray()
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) > MAX_FILE: return None
            return bytes(buf)
    except Exception as e:
        print("download error:", type(e).__name__)
        return None

async def send_media_group_safe(bot, chat_id, batch, caption):
    media, datas = [], []
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        datas = await asyncio.gather(*(fetch_bytes(client, x['url']) for x in batch))
        
    for x, data in zip(batch, datas):
        if not data: continue
        cap = caption if not media else None
        if x['video']: media.append(InputMediaVideo(data, caption=cap, supports_streaming=True))
        else: media.append(InputMediaPhoto(data, caption=cap))
            
    if not media: return 0
    
    # اگر فقط یک فایل بود، به صورت تکی بفرست
    if len(media) == 1:
        try:
            if isinstance(media[0], InputMediaPhoto):
                await bot.send_photo(chat_id, media[0].media, caption=media[0].caption)
            else:
                await bot.send_video(chat_id, media[0].media, caption=media[0].caption)
            return 1
        except TelegramError as e:
            print(f"Send single error: {e}")
            return 0
            
    # اگر چند فایل بود، آلبوم بفرست
    try:
        await bot.send_media_group(chat_id, media, write_timeout=180, read_timeout=60)
        return len(media)
    except RetryAfter as e:
        print(f"Telegram FloodWait: waiting {e.retry_after} seconds")
        await asyncio.sleep(e.retry_after + 2)
        return await send_media_group_safe(bot, chat_id, batch, caption)
    except TelegramError as e:
        print(f"Send group error: {e}")
        return 0

# ---------- کارگر پس‌زمینه ----------
async def download_worker(bot, chat_id, name, highlights):
    status_msg = await bot.send_message(
        chat_id, 
        f"🚀 **شروع دانلود تمام هایلایت‌ها**\nتعداد کل: {len(highlights)} هایلایت\n(به دلیل حجم بالا، این کار ممکن است ساعت‌ها طول بکشد. لطفاً صبور باشید.)",
        parse_mode="Markdown"
    )
    
    total_sent, total_failed = 0, 0
    
    try:
        for i, hl in enumerate(highlights):
            hl_title = hl.title or 'بدون عنوان'
            try:
                # گرفتن مدیاها با متد جدید
                hl_info = await safe_ig_call(S.client.highlight_info, hl.pk)
                medias = hl_info.items
                
                items = []
                for m in medias:
                    if m.media_type == 1: # عکس
                        url = str(m.thumbnail_url)
                        if hasattr(m, 'image_versions2') and m.image_versions2.candidates:
                            url = str(m.image_versions2.candidates[0].url)
                        items.append({"video": False, "url": url})
                    elif m.media_type == 2: # ویدیو
                        items.append({"video": True, "url": str(m.video_url)})
                
                for j in range(0, len(items), 10):
                    batch = items[j:j+10]
                    sent = await send_media_group_safe(bot, chat_id, batch, f"📁 {hl_title} | @{name}")
                    total_sent += sent
                    total_failed += (len(batch) - sent)
                    
                    # آپدیت کردن پیام وضعیت بعد از هر ۱۰ تا
                    try:
                        await status_msg.edit_text(
                            f"⏳ **در حال دانلود...**\n"
                            f"هایلایت {i+1} از {len(highlights)}: `{hl_title}`\n"
                            f"ارسال‌شده در این هایلایت: {j + len(batch)} از {len(items)}\n"
                            f"کل ارسال‌شده تاکنون: {total_sent} مدیا",
                            parse_mode="Markdown"
                        )
                    except Exception:
                        pass 
                        
                    await asyncio.sleep(random.uniform(*TG_BATCH_DELAY))
                
                await asyncio.sleep(random.uniform(15, 30))
                
            except Exception as e:
                print(f"Error in highlight {hl_title}: {e}")
                await asyncio.sleep(60) 
                continue
                
        await status_msg.edit_text(f"✅ **پایان یافت!**\nکل مدیاهای ارسال‌شده: {total_sent}\nناموفق: {total_failed}", parse_mode="Markdown")
        
    except asyncio.CancelledError:
        await status_msg.edit_text("🛑 دانلود متوقف شد.")
    finally:
        if chat_id in S.active_jobs: del S.active_jobs[chat_id]

# ---------- هندلرها ----------
HELP = ("👋 سلام! یوزرنیم پیج اینستاگرام رو بفرست تا هایلایت‌هاش رو بیارم.\n\n"
        "مثال: natgeo یا @natgeo")

async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not allowed(u.effective_user.id): return await u.message.reply_text("دسترسی ندارید.")
    await u.message.reply_text(HELP)

async def myid(u: Update, c: ContextTypes.DEFAULT_TYPE):
    await u.message.reply_text(f"آیدی عددی تو: {u.effective_user.id}")

async def status(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS: return
    ok = S.client is not None
    await u.message.reply_text(
        "📊 وضعیت\n"
        f"اینستاگرام: {'🟢 وارد شده (@' + S.user + ')' if ok else '🔴 وارد نشده'}\n"
        + (f"آخرین خطا: {S.last_error}\n" if S.last_error else ""))

async def setsession(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if u.effective_user.id not in OWNERS: return
    try: await u.message.delete()
    except: pass
    sid = (c.args[0] if c.args else "").replace("sessionid=", "").strip(";")
    if not sid: return await u.message.reply_text("مثال: /setsession sessionid_here")
    try:
        user = await asyncio.to_thread(ig_login, sid)
        await u.message.reply_text(f"✅ وارد شد: @{user}")
    except Exception as e:
        await u.message.reply_text(f"❌ ورود نشد: {e}")

async def on_text(u: Update, c: ContextTypes.DEFAULT_TYPE):
    uid, text = u.effective_user.id, u.message.text or ""
    if not allowed(uid): return await u.message.reply_text("دسترسی ندارید.")
    if is_highlight_link(text): return await u.message.reply_text("لینک مستقیم پشتیبانی نمی‌شه؛ یوزرنیم بفرست.")
    name = parse_username(text)
    if not name: return await u.message.reply_text(HELP)
    if S.client is None:
        await notify_owners(c.bot, "ربات وارد اینستاگرام نیست.", "nologin")
        return await u.message.reply_text("⚠️ ربات وارد اینستاگرام نشده است.")
    
    ok, mins = rate_ok(uid)
    if not ok: return await u.message.reply_text(f"⏳ سقف ساعتی پر شده؛ {mins} دقیقه دیگه تلاش کن.")
    
    msg = await u.message.reply_text(f"🔎 در حال گرفتن لیست هایلایت‌های @{name}...")
    try:
        user_id = await safe_ig_call(S.client.user_id_from_username, name)
        hls = await safe_ig_call(S.client.user_highlights, user_id)
    except Exception as e:
        return await msg.edit_text(explain(e)[0])
        
    if not hls: return await msg.edit_text(f"@{name} هایلایتی ندارد.")
    
    btns = [Btn(f"{i+1}. {(h.title or 'بدون عنوان')[:20]}", callback_data=f"hl:{name}:{i}") for i, h in enumerate(hls)]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([Btn(f"🚀 دانلود همه ({len(hls)})", callback_data=f"hl:{name}:all")])
    
    S.cache[name] = (time.time(), hls)
    await msg.edit_text(f"✨ @{name} — {len(hls)} هایلایت پیدا شد. کدام را می‌خواهید؟", reply_markup=InlineKeyboardMarkup(rows))

async def on_pick(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query
    uid = q.from_user.id
    try: _, name, which = q.data.split(":")
    except: return await q.answer()
    
    ok, mins = rate_ok(uid)
    if not ok: return await q.answer(f"سقف ساعتی پر شده؛ {mins} دقیقه دیگه.", show_alert=True)
    
    if which == "all":
        if uid in S.active_jobs:
            return await q.answer("شما یک دانلود در حال انجام دارید. صبر کنید.", show_alert=True)
        
        cached = S.cache.get(name)
        if not cached: return await q.answer("لیست منقضی شده. دوباره اسم پیج را بفرستید.", show_alert=True)
        
        S.uses.setdefault(uid, []).append(time.time())
        hls = cached[1]
        await q.answer("🚀 فرآیند پس‌زمینه آغاز شد!")
        await q.message.delete()
        S.active_jobs[uid] = True
        asyncio.create_task(download_worker(c.bot, q.message.chat_id, name, hls))
        return

    cached = S.cache.get(name)
    if not cached: return await q.answer("لیست منقضی شده.", show_alert=True)
    
    S.uses.setdefault(uid, []).append(time.time())
    hl = cached[1][int(which)]
    await q.answer("⏳ در حال دریافت...")
    
    try:
        hl_info = await safe_ig_call(S.client.highlight_info, hl.pk)
        medias = hl_info.items
        
        items = []
        for m in medias:
            if m.media_type == 1: 
                url = str(m.thumbnail_url)
                if hasattr(m, 'image_versions2') and m.image_versions2.candidates:
                    url = str(m.image_versions2.candidates[0].url)
                items.append({"video": False, "url": url})
            elif m.media_type == 2: 
                items.append({"video": True, "url": str(m.video_url)})
            
        await q.message.reply_text(f"در حال ارسال {len(items)} مدیا...")
        for j in range(0, len(items), 10):
            await send_media_group_safe(c.bot, q.message.chat_id, items[j:j+10], f"{hl.title}\n@{name}")
            await asyncio.sleep(random.uniform(*TG_BATCH_DELAY))
    except Exception as e:
        await q.message.reply_text(f"خطا: {e}")

async def post_init(app):
    S.lock = asyncio.Lock()
    user = await asyncio.to_thread(ig_restore)
    print("login:", user or S.last_error)
    for o in OWNERS:
        try: await app.bot.send_message(o, "🟢 بات روشن شد.\n" + (f"اینستاگرام: @{user}" if user else "⚠️ وارد نشده."))
        except: pass

def main():
    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("setsession", setsession))
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^hl:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()

if __name__ == "__main__":
    main()
