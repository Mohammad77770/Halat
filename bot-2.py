import os
import re
import json
import time
import base64
import random
import asyncio
import logging
import threading
import datetime
from zoneinfo import ZoneInfo
from urllib.parse import unquote, urlparse

import requests
import instaloader
from instaloader import Profile
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo,
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)   # توکن توی لاگ چاپ نشه
log = logging.getLogger("ig-bot")

# ======================= Config =======================
BOT_TOKEN = os.environ["BOT_TOKEN"]
IG_USERNAME = os.getenv("IG_USERNAME", "")              # اختیاری (با /setsession هم تنظیم میشه)
IG_SESSION_B64 = os.getenv("IG_SESSION_B64", "")        # اختیاری
SESSION_PATH = os.getenv("SESSION_PATH", "/data/ig.session" if os.path.isdir("/data") else "/tmp/ig.session")

# --- چک زمان‌بندی‌شده (کم‌خطر) ---
CHECK_MODE = os.getenv("CHECK_MODE", "manual")           # manual (فقط با /check) | scheduled (خودکار)
CHECK_TIMES = os.getenv("CHECK_TIMES", "09:00,21:00")    # ساعت‌های چک (به وقت TZ_NAME)
TZ_NAME = os.getenv("TZ_NAME", "Asia/Tehran")
JITTER_MIN = int(os.getenv("JITTER_MIN", "25"))          # تاخیر تصادفی تا N دقیقه
MIN_GAP_MIN = int(os.getenv("MIN_GAP_MIN", "30"))        # حداقل فاصله‌ی دو چک (دقیقه)
BACKOFF_HOURS = float(os.getenv("BACKOFF_HOURS", "6"))   # توقف بعد از خطای اینستاگرام (دو برابر میشه)
MAX_SEND_PER_RUN = int(os.getenv("MAX_SEND_PER_RUN", "100"))

# --- چی چک بشه؟ (پیش‌فرض فقط استوری؛ پست و هایلایت درخواست‌های بیشتری دارن) ---
WATCH_STORIES = os.getenv("WATCH_STORIES", "1") == "1"
WATCH_POSTS = os.getenv("WATCH_POSTS", "0") == "1"
WATCH_HIGHLIGHTS = os.getenv("WATCH_HIGHLIGHTS", "0") == "1"

MAX_WATCHES = int(os.getenv("MAX_WATCHES", "5"))
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "30"))
COOLDOWN = int(os.getenv("COOLDOWN", "15"))
ALLOWED = {int(x) for x in os.getenv("ALLOWED_IDS", "").replace(" ", "").split(",") if x}
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
STATE_PATH = os.getenv("STATE_PATH", "/data/state.json" if os.path.isdir("/data") else "/tmp/state.json")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
TG_MAX_BYTES = 49 * 1024 * 1024

ig_lock = threading.Lock()   # instaloader thread-safe نیست
run_lock = asyncio.Lock()    # فقط یک چک همزمان


# ======================= State =======================
def load_state():
    try:
        with open(STATE_PATH) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("subs", {})   # username -> [chat_id]
    s.setdefault("seen", {})   # username -> {"stories": [...], "posts": [...], "hl": {...}}
    s.setdefault("uids", {})   # username -> userid (کش؛ درخواست پروفایل تکرار نشه)
    s.setdefault("meta", {})   # last_run, next_run, blocked_until, fail_count, last_error
    return s


def save_state():
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(STATE, f)
    os.replace(tmp, STATE_PATH)


STATE = load_state()


# ======================= Instagram =======================
def new_loader() -> instaloader.Instaloader:
    return instaloader.Instaloader(
        quiet=True, download_pictures=False, download_videos=False,
        save_metadata=False, compress_json=False,
        max_connection_attempts=1,   # بعد از خطا خودکار تکرار نکنه
    )


def load_saved_loader():
    """سشن ذخیره‌شده (از /setsession) یا IG_SESSION_B64. اگه خراب بود None (ربات بالا میاد)."""
    username = STATE.get("ig_username") or IG_USERNAME or "session"
    paths = []
    if os.path.exists(SESSION_PATH):
        paths.append(SESSION_PATH)
    if IG_SESSION_B64:
        try:
            tmp = "/tmp/ig_env.session"
            with open(tmp, "wb") as f:
                f.write(base64.b64decode(IG_SESSION_B64))
            paths.append(tmp)
        except Exception:
            log.warning("IG_SESSION_B64 is not valid base64")
    for path in paths:
        try:
            loader = new_loader()
            loader.load_session_from_file(username, path)
            log.info("Instagram session loaded from %s", path)
            return loader
        except Exception as e:
            log.warning("session file %s unusable: %s", path, type(e).__name__)
    log.warning("No usable Instagram session. Use /setsession in Telegram.")
    return None


def set_loader(new):
    global L
    with ig_lock:
        L = new


L = load_saved_loader()

_IG_ERR_NAMES = ("AbortDownloadException", "ConnectionException", "LoginRequiredException",
                 "QueryReturnedBadRequestException", "TooManyRequestsException", "BadResponseException")
IG_ERRORS = tuple(getattr(instaloader.exceptions, n) for n in _IG_ERR_NAMES
                  if hasattr(instaloader.exceptions, n))
_BaseIGError = getattr(instaloader.exceptions, "ConnectionException", Exception)


class WebApiError(_BaseIGError):
    """خطای API وب اینستاگرام (با کد HTTP و پیام خود اینستاگرام)."""
    def __init__(self, status, detail=""):
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


def describe(e: Exception) -> str:
    return f"{type(e).__name__}: {str(e)[:120]}"


def blocked_remaining() -> float:
    return max(0.0, STATE["meta"].get("blocked_until", 0) - time.time())


def trip_breaker(reason: str) -> float:
    """بعد از هر خطای اینستاگرام، درخواست‌ها برای چند ساعت متوقف میشه (و هر بار طولانی‌تر)."""
    m = STATE["meta"]
    m["fail_count"] = m.get("fail_count", 0) + 1
    hours = BACKOFF_HOURS * (2 ** min(m["fail_count"] - 1, 3))
    m["blocked_until"] = time.time() + hours * 3600
    m["last_error"] = reason
    save_state()
    log.warning("circuit breaker: %s -> blocked %.1fh", reason, hours)
    return hours


def reset_breaker():
    m = STATE["meta"]
    if m.get("fail_count"):
        m["fail_count"] = 0
        save_state()


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m = r // 60
    return f"{h} ساعت و {m} دقیقه" if h else f"{m} دقیقه"


def media(kind, is_video, url, caption="", sid=None):
    return {"kind": kind, "video": bool(is_video), "url": url, "caption": caption, "sid": sid}


WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0 Mobile Safari/537.36",
    "X-IG-App-ID": "936619743392459",
    "X-Requested-With": "XMLHttpRequest",
    "Referer": "https://www.instagram.com/",
    "Accept": "*/*",
}


def web_get(loader, path: str, params=None):
    """درخواست به API وب اینستاگرام با کوکی‌های سشن (بدون query_hash قدیمی)."""
    sess = loader.context._session
    headers = dict(WEB_HEADERS)
    csrf = sess.cookies.get("csrftoken")
    if csrf:
        headers["X-CSRFToken"] = csrf
    return sess.get("https://www.instagram.com" + path, params=params, headers=headers, timeout=30)


def _resp_msg(r) -> str:
    try:
        j = r.json()
        return str(j.get("message") or j.get("error_type") or j.get("status") or "")[:100]
    except Exception:
        return (r.text or "")[:100].replace("\n", " ")


def _html_hint(r) -> str:
    """پاسخ غیر-JSON: چی بوده؟ (ریدایرکت به لاگین / صفحه‌ی چالش / بلاک)"""
    url = str(getattr(r, "url", "") or "")
    path = urlparse(url).path if url else ""
    ctype = str((getattr(r, "headers", {}) or {}).get("Content-Type", "")).split(";")[0]
    if "accounts/login" in path:
        why = "ریدایرکت به صفحه‌ی لاگین (سشن نامعتبر)"
    elif "challenge" in path or "checkpoint" in path:
        why = "صفحه‌ی تایید هویت/چالش"
    else:
        why = "صفحه‌ی HTML به‌جای داده (سشن نامعتبر یا IP سرور بلاک)"
    return f"{why} [{ctype or 'بدون نوع'} {path}]"


def _json_or_raise(r) -> dict:
    if r.status_code != 200:
        raise WebApiError(r.status_code, _resp_msg(r))
    try:
        return r.json()
    except Exception:
        raise WebApiError(200, _html_hint(r))


def reel_items(reel: dict) -> list:
    out = []
    for it in (reel or {}).get("items", []):
        is_video = it.get("media_type") == 2
        if is_video:
            vv = it.get("video_versions") or []
            url = vv[0].get("url") if vv else None
        else:
            cands = (it.get("image_versions2") or {}).get("candidates") or []
            url = cands[0].get("url") if cands else None
        sid = str(it.get("pk") or it.get("id") or "")
        if url and sid:
            out.append(media("story", is_video, url, "", sid))
    return out


def check_session_web(loader, ig_id: int):
    """بررسی سشن با API وب. بازمی‌گردونه: (نتیجه، جزئیات)."""
    try:
        r = web_get(loader, "/api/v1/feed/reels_media/", [("reel_ids", str(ig_id))])
    except Exception as e:
        return "unknown", describe(e)
    if r.status_code == 200:
        try:
            r.json()
            return "ok", "200"
        except Exception:
            hint = _html_hint(r)
            return ("invalid" if "لاگین" in hint else "restricted"), hint
    msg = _resp_msg(r)
    low = (msg + " " + (r.text or "")[:300]).lower()
    detail = f"{r.status_code} {msg}".strip()
    if r.status_code == 401 or "login_required" in low:
        return "invalid", detail
    if r.status_code == 429 or any(k in low for k in ("checkpoint", "challenge", "feedback_required", "consent")):
        return "restricted", detail
    return "unknown", detail

def resolve_uid(username: str) -> int:
    uid = STATE["uids"].get(username)
    if uid:
        return uid
    with ig_lock:
        r = web_get(L, "/api/v1/users/web_profile_info/", [("username", username)])
        if r.status_code == 404:
            raise instaloader.ProfileNotExistsException(username)
        user = (_json_or_raise(r).get("data") or {}).get("user")
        if not user:
            raise instaloader.ProfileNotExistsException(username)
        if user.get("is_private") and not user.get("followed_by_viewer"):
            raise PermissionError("private")
        uid = int(user["id"])
        STATE["uids"][username] = uid
    save_state()
    return uid

def fetch_stories_web(uid_to_name: dict):
    current = {n: [] for n in uid_to_name.values()}
    ids = list(uid_to_name.keys())
    for i in range(0, len(ids), 20):
        chunk = ids[i:i + 20]
        data = _json_or_raise(web_get(L, "/api/v1/feed/reels_media/", [("reel_ids", str(x)) for x in chunk]))
        reels = data.get("reels") or {}
        if not reels and data.get("reels_media"):
            reels = {str(x.get("id")): x for x in data["reels_media"] if isinstance(x, dict)}
        for key, reel in reels.items():
            head = str(key).split("_")[0]
            name = uid_to_name.get(int(head)) if head.isdigit() else None
            if name:
                current[name].extend(reel_items(reel))
    return current

def fetch_stories(usernames):
    """استوری همه‌ی پیج‌ها با کمترین تعداد درخواست."""
    uid_to_name, skipped = {}, []
    for u in usernames:
        try:
            uid_to_name[resolve_uid(u)] = u
        except PermissionError:
            skipped.append(u)
    if not uid_to_name:
        return {u: [] for u in usernames}, skipped
    try:
        with ig_lock:
            return fetch_stories_web(uid_to_name), skipped
    except WebApiError as e:
        if not (e.status == 404 or 500 <= e.status < 600):
            raise                       # خطای اکانت/محدودیت: روش دیگه‌ای امتحان نمی‌کنیم
        log.warning("web stories API unavailable (%s); falling back to instaloader", e)
    current = {u: [] for u in usernames}
    with ig_lock:
        for story in L.get_stories(userids=list(uid_to_name.keys())):
            name = uid_to_name.get(story.owner_id)
            if not name:
                continue
            for it in story.get_items():
                current[name].append(media(
                    "story", it.is_video, it.video_url if it.is_video else it.url, "", str(it.mediaid)))
    return current, skipped


def check_extra(username: str, entry: dict, baseline: bool = False):
    """پست و هایلایت (اختیاری، پیش‌فرض خاموش)."""
    new = []
    with ig_lock:
        profile = Profile.from_username(L.context, username)
        if WATCH_POSTS:
            seen = set(entry["posts"])
            fresh = []
            for i, post in enumerate(profile.get_posts()):
                if i >= 6:
                    break
                if post.shortcode in seen:
                    continue
                cap = (post.caption or "")[:300]
                if post.typename == "GraphSidecar":
                    for n in post.get_sidecar_nodes():
                        fresh.append(media("post", n.is_video, n.video_url if n.is_video else n.display_url, cap))
                else:
                    fresh.append(media("post", post.is_video, post.video_url if post.is_video else post.url, cap))
                entry["posts"].append(post.shortcode)
            if not baseline:
                new.extend(reversed(fresh))
            entry["posts"] = entry["posts"][-30:]
        if WATCH_HIGHLIGHTS:
            for h in L.get_highlights(profile):
                hid = str(h.unique_id)
                prev = entry["hl"].get(hid)
                if baseline:
                    entry["hl"][hid] = h.itemcount
                    continue
                if prev is None or h.itemcount != prev:
                    start = prev or 0
                    if h.itemcount > start:
                        for it in list(h.get_items())[start:]:
                            new.append(media(f"highlight:{h.title}", it.is_video,
                                             it.video_url if it.is_video else it.url))
                    entry["hl"][hid] = h.itemcount
    return new


def download(url: str) -> bytes:
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return r.content


# ---- مرور هایلایت (دستی) ----
def fetch_highlights(username: str):
    uid = resolve_uid(username)
    with ig_lock:
        j = _json_or_raise(web_get(L, f"/api/v1/highlights/{uid}/highlights_tray/"))
    out = []
    for t in j.get("tray", []):
        hid = str(t.get("id", "")).split(":", 1)[-1]
        if hid:
            out.append((hid, t.get("title") or "-", int(t.get("media_count") or 0)))
    return out


def fetch_items(username: str, hid: str):
    with ig_lock:
        j = _json_or_raise(web_get(L, "/api/v1/feed/reels_media/", [("reel_ids", f"highlight:{hid}")]))
    reels = j.get("reels") or {}
    reel = reels.get(f"highlight:{hid}") or next(iter(reels.values()), None)
    return [(m["video"], m["url"]) for m in reel_items(reel)[:MAX_ITEMS]] if reel else []


# ======================= Telegram helpers =======================
def allowed(update: Update) -> bool:
    return not ALLOWED or update.effective_user.id in ALLOWED


def parse_username(text: str) -> str:
    u = text.strip().lstrip("@").lower()
    if "instagram.com/" in u:
        u = u.split("instagram.com/")[1].split("/")[0].split("?")[0]
    return u


async def notify_admin(bot, text: str):
    if ADMIN_ID:
        try:
            await bot.send_message(ADMIN_ID, text)
        except Exception:
            pass


async def send_group(bot, chat_id, group):
    """group: لیست (is_video, bytes, caption)."""
    if len(group) == 1:
        is_video, data, cap = group[0]
        if is_video:
            await bot.send_video(chat_id, data, caption=cap, supports_streaming=True)
        else:
            await bot.send_photo(chat_id, data, caption=cap)
        return
    medias = []
    for is_video, data, cap in group:
        medias.append(InputMediaVideo(data, caption=cap, supports_streaming=True) if is_video
                      else InputMediaPhoto(data, caption=cap))
    await bot.send_media_group(chat_id, medias)


async def deliver(bot, username, chats, items, header):
    """آیتم‌ها رو به‌صورت آلبوم (۱۰ تایی) می‌فرسته. لیست آیتم‌های موفق رو برمی‌گردونه."""
    done = []
    total = len(items)
    for start in range(0, total, 10):
        chunk = items[start:start + 10]
        group, ok_items = [], []
        for it in chunk:
            try:
                data = await asyncio.to_thread(download, it["url"])
            except Exception:
                log.warning("download failed for %s", username)
                continue
            if len(data) > TG_MAX_BYTES:
                ok_items.append(it)   # خیلی بزرگ؛ رد میشه ولی دوباره تلاش نمیشه
                continue
            cap = (header if not group else None)
            if cap and it.get("caption"):
                cap += "\n" + it["caption"]
            group.append((it["video"], data, cap[:1000] if cap else None))
            ok_items.append(it)
            await asyncio.sleep(random.uniform(0.5, 1.5))
        if not group:
            continue
        sent_any = False
        for chat_id in chats:
            try:
                await send_group(bot, chat_id, group)
                sent_any = True
            except Exception:
                log.exception("send failed")
            await asyncio.sleep(1)
        if sent_any:
            done.extend(ok_items)
        await asyncio.sleep(random.uniform(3, 6))
    return done


# ======================= Check logic =======================
async def run_check(bot, only_chat=None, trigger="scheduled"):
    """بازمی‌گردونه: (وضعیت، تعداد_ارسال‌شده)."""
    if L is None:
        return "nosession", 0
    rem = blocked_remaining()
    if rem > 0:
        return "blocked", rem
    async with run_lock:
        users = [u for u, chats in STATE["subs"].items()
                 if chats and (only_chat is None or only_chat in chats)]
        if not users:
            return "empty", 0
        STATE["meta"]["last_run"] = time.time()
        save_state()

        total_sent = 0
        try:
            current = {}
            if WATCH_STORIES:
                current, _ = await asyncio.to_thread(fetch_stories, users)

            budget = MAX_SEND_PER_RUN
            for u in users:
                entry = STATE["seen"].setdefault(u, {"stories": [], "posts": [], "hl": {}})
                new = [m for m in current.get(u, []) if m["sid"] not in entry["stories"]]
                if WATCH_POSTS or WATCH_HIGHLIGHTS:
                    await asyncio.sleep(random.uniform(4, 9))
                    new += await asyncio.to_thread(check_extra, u, entry)
                if not new:
                    continue
                chats = list(STATE["subs"].get(u, []))
                batch = new[:budget]
                header = f"{len(batch)} مورد جدید از @{u}" + (f" (از {len(new)})" if len(new) > len(batch) else "")
                done = await deliver(bot, u, chats, batch, header)
                for it in done:
                    if it.get("sid"):
                        entry["stories"].append(it["sid"])
                entry["stories"] = entry["stories"][-300:]
                total_sent += len(done)
                budget -= len(batch)
                save_state()
                if len(new) > len(batch):
                    for chat_id in chats:
                        try:
                            await bot.send_message(
                                chat_id, f"{len(new) - len(batch)} مورد دیگه از @{u} موند؛ توی چک بعدی میاد.")
                        except Exception:
                            pass
                if budget <= 0:
                    break
                await asyncio.sleep(random.uniform(4, 9))
            reset_breaker()
            return "ok", total_sent
        except IG_ERRORS as e:
            hours = trip_breaker(describe(e))
            await notify_admin(bot, f"اینستاگرام خطا داد ({describe(e)}). درخواست‌ها {hours:.0f} ساعت متوقف شد.")
            return "error", hours


def next_run_time() -> datetime.datetime:
    tz = ZoneInfo(TZ_NAME)
    now = datetime.datetime.now(tz)
    cands = []
    for part in CHECK_TIMES.split(","):
        hh, mm = part.strip().split(":")
        for d in (0, 1):
            c = (now + datetime.timedelta(days=d)).replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
            if c > now + datetime.timedelta(minutes=1):
                cands.append(c)
    return min(cands) + datetime.timedelta(minutes=random.uniform(0, JITTER_MIN))


def schedule_next(job_queue):
    when = next_run_time()
    STATE["meta"]["next_run"] = when.timestamp()
    save_state()
    job_queue.run_once(scheduled_run, when=when)
    log.info("next scheduled check: %s", when.isoformat())


async def scheduled_run(ctx: ContextTypes.DEFAULT_TYPE):
    try:
        await run_check(ctx.bot, None, "scheduled")
    except Exception:
        log.exception("scheduled run failed")
    finally:
        schedule_next(ctx.job_queue)


# ======================= Commands =======================
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    await update.message.reply_text(
        "سلام!\n"
        "/watch username  زیر نظر گرفتن پیج (استوری جدید)\n"
        "/unwatch username  حذف از لیست\n"
        "/list  پیج‌های زیر نظر\n"
        "/check  چک دستی همین الان\n"
        "/status  وضعیت و زمان چک بعدی\n"
        "/setsession  تنظیم یا تعویض سشن اینستاگرام\n\n"
        "یوزرنیم یه پیج رو هم بفرستی هایلایت‌هاش رو نشون میدم."
    )


async def watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    if not ctx.args:
        await update.message.reply_text("مثال: /watch natgeo")
        return
    username = parse_username(ctx.args[0])
    chat_id = update.effective_chat.id
    if not USERNAME_RE.match(username):
        await update.message.reply_text("یوزرنیم معتبر نیست.")
        return
    rem = blocked_remaining()
    if rem > 0:
        await update.message.reply_text(f"اینستاگرام موقتا محدودمون کرده؛ {fmt_dur(rem)} دیگه امتحان کن.")
        return
    mine = [u for u, chats in STATE["subs"].items() if chat_id in chats]
    if username not in mine and len(mine) >= MAX_WATCHES:
        await update.message.reply_text(f"حداکثر {MAX_WATCHES} پیج مجازه. اول یکی رو /unwatch کن.")
        return

    if L is None:
        await update.message.reply_text("سشن اینستاگرام تنظیم نشده. اول /setsession رو بزن.")
        return
    msg = await update.message.reply_text("در حال بررسی پیج...")
    try:
        if username not in STATE["seen"]:
            entry = {"stories": [], "posts": [], "hl": {}}
            if WATCH_STORIES:
                current, skipped = await asyncio.to_thread(fetch_stories, [username])
                if username in skipped:
                    raise PermissionError("private")
                entry["stories"] = [m["sid"] for m in current.get(username, [])]
            else:
                await asyncio.to_thread(resolve_uid, username)
            if WATCH_POSTS or WATCH_HIGHLIGHTS:
                await asyncio.to_thread(check_extra, username, entry, True)
            STATE["seen"][username] = entry
    except PermissionError:
        await msg.edit_text("این پیج خصوصیه و اکانت ربات فالوش نکرده.")
        return
    except instaloader.ProfileNotExistsException:
        await msg.edit_text("این پیج پیدا نشد.")
        return
    except IG_ERRORS as e:
        hours = trip_breaker(describe(e))
        await msg.edit_text(f"اینستاگرام خطا داد ({describe(e)}). برای محافظت از اکانت {hours:.0f} ساعت درخواستی نمی‌فرستم.")
        return
    except Exception as e:
        log.exception("watch failed")
        await msg.edit_text(f"خطا: {type(e).__name__}")
        return

    subs = STATE["subs"].setdefault(username, [])
    if chat_id not in subs:
        subs.append(chat_id)
    save_state()
    when = (f"هر روز حدود ساعت‌های {CHECK_TIMES}" if CHECK_MODE == "scheduled" else "فقط با /check")
    await msg.edit_text(f"@{username} زیر نظر گرفته شد. چک: {when}. استوری‌های فعلی رو نمی‌فرستم، فقط موارد جدید.")


async def unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    if not ctx.args:
        await update.message.reply_text("مثال: /unwatch natgeo")
        return
    username = parse_username(ctx.args[0])
    chat_id = update.effective_chat.id
    subs = STATE["subs"].get(username, [])
    if chat_id in subs:
        subs.remove(chat_id)
        if not subs:
            STATE["subs"].pop(username, None)
            STATE["seen"].pop(username, None)
        save_state()
        await update.message.reply_text(f"@{username} حذف شد.")
    else:
        await update.message.reply_text("این پیج توی لیست تو نیست.")


async def list_watches(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    chat_id = update.effective_chat.id
    mine = [u for u, chats in STATE["subs"].items() if chat_id in chats]
    await update.message.reply_text(
        "پیج‌های زیر نظر:\n" + "\n".join(f"- @{u}" for u in mine) if mine else "لیستت خالیه.")


async def check_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    chat_id = update.effective_chat.id
    last = STATE["meta"].get("last_run", 0)
    wait = MIN_GAP_MIN * 60 - (time.time() - last)
    if wait > 0:
        await update.message.reply_text(
            f"برای محافظت از اکانت، فاصله‌ی دو چک حداقل {MIN_GAP_MIN} دقیقه‌ست. {fmt_dur(wait)} دیگه امتحان کن.")
        return
    if L is None:
        await update.message.reply_text("سشن اینستاگرام تنظیم نشده. اول /setsession رو بزن.")
        return
    msg = await update.message.reply_text("در حال چک...")
    status, val = await run_check(ctx.bot, chat_id, "manual")
    if status == "blocked":
        await msg.edit_text(f"اینستاگرام موقتا محدودمون کرده؛ {fmt_dur(val)} دیگه امتحان کن.")
    elif status == "empty":
        await msg.edit_text("پیجی زیر نظر نداری. با /watch اضافه کن.")
    elif status == "error":
        await msg.edit_text(f"اینستاگرام خطا داد: {STATE['meta'].get('last_error', '')}\n"
                            f"برای محافظت از اکانت {val:.0f} ساعت درخواستی نمی‌فرستم. (/diag برای تشخیص)")
    else:
        await msg.edit_text("چیز جدیدی نبود." if val == 0 else f"تموم شد؛ {val} مورد فرستاده شد.")


async def status_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    m = STATE["meta"]
    tz = ZoneInfo(TZ_NAME)
    fmt = lambda ts: datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M") if ts else "-"
    rem = blocked_remaining()
    lines = [
        f"حالت: {CHECK_MODE} (ساعت‌ها: {CHECK_TIMES})",
        f"آخرین چک: {fmt(m.get('last_run'))}",
        f"چک بعدی: {fmt(m.get('next_run')) if CHECK_MODE == 'scheduled' else 'فقط دستی'}",
        f"چک شامل: استوری={'بله' if WATCH_STORIES else 'خیر'}، پست={'بله' if WATCH_POSTS else 'خیر'}، هایلایت={'بله' if WATCH_HIGHLIGHTS else 'خیر'}",
        f"سشن اینستاگرام: {'تنظیم شده' if L is not None else 'تنظیم نشده (/setsession)'}",
        f"پیج‌های زیر نظر: {len(STATE['subs'])}",
        f"وضعیت اینستاگرام: {'محدود، ' + fmt_dur(rem) + ' دیگه' if rem > 0 else 'عادی'}",
    ]
    if m.get("last_error"):
        lines.append(f"آخرین خطا: {m['last_error']}")
    await update.message.reply_text("\n".join(lines))


# ======================= /setsession =======================
awaiting_session = {}   # user_id -> username


def is_admin(update: Update) -> bool:
    uid = update.effective_user.id
    if ADMIN_ID:
        return uid == ADMIN_ID
    return (not ALLOWED) or uid in ALLOWED


def parse_cookies(text: str) -> dict:
    """JSON کوکی‌ها (Cookie-Editor)، cookies.txt، رشته‌ی sessionid=...، یا خود sessionid."""
    text = text.strip().lstrip("\ufeff")
    cookies = {}
    if text[:1] in ("[", "{"):
        data = json.loads(text)
        if isinstance(data, dict):
            if isinstance(data.get("cookies"), list):
                data = data["cookies"]
            elif isinstance(data.get("authorization_data"), dict):
                cookies.update({k: v for k, v in data["authorization_data"].items() if isinstance(v, str)})
                data = []
            else:
                cookies.update({k: v for k, v in data.items() if isinstance(v, str)})
                data = []
        for c in data if isinstance(data, list) else []:
            if isinstance(c, dict) and "name" in c and "value" in c:
                dom = str(c.get("domain", ""))
                if not dom or "instagram" in dom:
                    cookies[str(c["name"])] = str(c["value"])
    elif "\t" in text:
        for line in text.splitlines():
            line = line.strip().replace("#HttpOnly_", "", 1)
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and "instagram" in parts[0]:
                cookies[parts[5]] = parts[6].strip()
    elif "sessionid=" in text:
        for part in re.split(r"[;\n]", text):
            if "=" in part:
                k, v = part.split("=", 1)
                cookies[k.strip()] = v.strip()
    elif re.fullmatch(r"[\w%.\-]{30,}", text) and ("%3A" in text or ":" in text):
        cookies["sessionid"] = text
    return cookies


async def setsession_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    username = parse_username(ctx.args[0]) if ctx.args else (STATE.get("ig_username") or IG_USERNAME)
    if not username:
        await update.message.reply_text("اول یوزرنیم اکانت اینستاگرام رو بده: /setsession یوزرنیم")
        return
    awaiting_session[update.effective_user.id] = username
    await update.message.reply_text(
        f"اکانت: @{username}\n\n"
        "حالا کوکی‌های اینستاگرام رو بفرست (متن یا فایل):\n"
        "- JSON کوکی‌ها (خروجی افزونه‌ی Cookie-Editor)\n"
        "- یا فایل cookies.txt\n"
        "- یا فقط مقدار sessionid همراه csrftoken (به‌شکل sessionid=...; csrftoken=...)\n\n"
        "پیامت بعد از خوندن پاک میشه. برای انصراف: /cancel"
    )


async def cancel_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if awaiting_session.pop(update.effective_user.id, None):
        await update.message.reply_text("لغو شد.")


async def apply_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str):
    uid = update.effective_user.id
    chat_id = update.effective_chat.id
    username = awaiting_session.pop(uid, None) or STATE.get("ig_username") or IG_USERNAME or "session"
    try:
        cookies = parse_cookies(text)
    except Exception:
        cookies = {}
    try:   # پیام حاوی کوکی پاک بشه
        await update.message.delete()
    except Exception:
        pass
    if not cookies.get("sessionid"):
        await ctx.bot.send_message(chat_id, "sessionid توی متن/فایل پیدا نشد. دوباره /setsession بزن و کوکی‌ها رو بفرست.")
        return
    if not cookies.get("csrftoken"):
        await ctx.bot.send_message(chat_id, "csrftoken هم لازمه (همراه sessionid). کل JSON کوکی‌ها رو بفرست.")
        return
    cookies.setdefault("ds_user_id", unquote(cookies["sessionid"]).split(":")[0])

    msg = await ctx.bot.send_message(chat_id, "در حال بررسی سشن...")
    new = new_loader()
    try:
        new.context.load_session(username, cookies)
        verdict, detail = await asyncio.to_thread(check_session_web, new, int(cookies["ds_user_id"]))
    except Exception as e:
        log.exception("session check failed")
        verdict, detail = "unknown", describe(e)
    if verdict == "invalid":
        await msg.edit_text(f"اینستاگرام این کوکی‌ها رو قبول نکرد ({detail}). کوکی منقضی شده یا اکانت لاگ‌اوت شده. "
                            "دوباره توی مرورگر لاگین کن، کوکی تازه بگیر و /setsession بزن.")
        return
    try:
        new.save_session_to_file(SESSION_PATH)
    except Exception:
        log.exception("could not save session")
    STATE["ig_username"] = username
    STATE["meta"]["blocked_until"] = 0
    STATE["meta"]["fail_count"] = 0
    save_state()
    set_loader(new)
    notes = {
        "ok": "سشن تنظیم شد و کار می‌کنه.",
        "restricted": f"سشن ذخیره شد، ولی اینستاگرام اکانت رو به تایید هویت یا محدودیت انداخته ({detail}). "
                      "اپ اینستاگرام رو با همین اکانت باز کن، اگه «Was this you / This was me» یا کد تایید اومد تاییدش کن، "
                      "چند ساعت صبر کن و بعد /check بزن.",
        "unknown": f"سشن ذخیره شد، ولی تست یه جواب غیرمنتظره داد ({detail}). با /diag بررسی کن.",
    }
    persist = "" if os.path.dirname(SESSION_PATH) == "/data" else "\n(برای اینکه بعد از دیپلوی دوباره سشن پاک نشه، توی Railway یه Volume روی /data وصل کن.)"
    await msg.edit_text(notes[verdict] + persist)


async def diag_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """تشخیص: IP سرور بلاکه؟ سشن معتبره؟ (۳ درخواست)"""
    if not is_admin(update):
        return
    if L is None:
        await update.message.reply_text("سشن تنظیم نشده. /setsession")
        return
    msg = await update.message.reply_text("در حال تست...")
    ig_id = L.context._session.cookies.get("ds_user_id")

    def probe(path, params):
        try:
            r = web_get(L, path, params)
        except Exception as e:
            return "err", describe(e)
        if r.status_code != 200:
            return "http", f"{r.status_code} {_resp_msg(r)}".strip()
        try:
            r.json()
            return "ok", "200 JSON"
        except Exception:
            return "html", _html_hint(r)

    a = await asyncio.to_thread(probe, "/api/v1/users/web_profile_info/", [("username", "instagram")])
    await asyncio.sleep(2)
    b = await asyncio.to_thread(probe, "/api/v1/feed/reels_media/", [("reel_ids", ig_id)])
    await asyncio.sleep(2)
    c = await asyncio.to_thread(probe, f"/api/v1/highlights/{ig_id}/highlights_tray/", None)
    if a[0] == "ok" and b[0] == "ok":
        verdict = "سشن و IP سالمن؛ مشکل از جای دیگه‌ست."
    elif a[0] == "html" and b[0] == "html":
        verdict = "هر دو HTML گرفتن: به احتمال زیاد IP سرور (دیتاسنتر) توسط اینستاگرام بلاکه."
    elif a[0] == "ok" and b[0] != "ok":
        verdict = "IP سرور اوکیه ولی سشن/اکانت قبول نمیشه (کوکی منقضی، یا اکانت به تایید هویت/محدودیت افتاده)."
    else:
        verdict = "نتیجه‌ی مشخصی نیست؛ متن بالا رو بفرست."
    rem = blocked_remaining()
    await msg.edit_text(
        "نتیجه‌ی تست:\n"
        f"1) پروفایل عمومی (بدون نیاز به سشن): {a[1]}\n"
        f"2) استوری با سشن: {b[1]}\n"
        f"3) هایلایت با سشن: {c[1]}\n"
        f"محدودیت داخلی ربات: {'فعال، ' + fmt_dur(rem) + ' دیگه' if rem > 0 else 'ندارد'}\n\n"
        f"برداشت: {verdict}")


async def unblock_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """برداشتن دستی قفل ۶ ساعته (برای تست)."""
    if not is_admin(update):
        return
    STATE["meta"]["blocked_until"] = 0
    STATE["meta"]["fail_count"] = 0
    save_state()
    await update.message.reply_text("قفل برداشته شد. (اگه اینستاگرام هنوز محدودت کرده باشه دوباره خطا میده.)")


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in awaiting_session:
        return
    doc = update.message.document
    if doc.file_size and doc.file_size > 300_000:
        await update.message.reply_text("فایل خیلی بزرگه؛ باید فقط فایل کوکی باشه.")
        return
    f = await doc.get_file()
    data = bytes(await f.download_as_bytearray())
    await apply_session(update, ctx, data.decode("utf-8-sig", errors="ignore"))


# ======================= هایلایت (دستی) =======================
async def on_username(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not allowed(update):
        return
    if update.effective_user.id in awaiting_session:
        await apply_session(update, ctx, update.message.text or "")
        return
    now = time.time()
    if now - ctx.user_data.get("last", 0) < COOLDOWN:
        await update.message.reply_text("یکم صبر کن و بعد دوباره امتحان کن.")
        return
    ctx.user_data["last"] = now
    username = parse_username(update.message.text)
    if not USERNAME_RE.match(username):
        await update.message.reply_text("یوزرنیم معتبر نیست.")
        return
    rem = blocked_remaining()
    if rem > 0:
        await update.message.reply_text(f"اینستاگرام موقتا محدودمون کرده؛ {fmt_dur(rem)} دیگه امتحان کن.")
        return
    if L is None:
        await update.message.reply_text("سشن اینستاگرام تنظیم نشده. اول /setsession رو بزن.")
        return
    msg = await update.message.reply_text("در حال دریافت هایلایت‌ها...")
    try:
        highlights = await asyncio.to_thread(fetch_highlights, username)
    except instaloader.ProfileNotExistsException:
        await msg.edit_text("این پیج پیدا نشد.")
        return
    except IG_ERRORS as e:
        hours = trip_breaker(describe(e))
        await msg.edit_text(f"اینستاگرام خطا داد ({describe(e)}). برای محافظت از اکانت {hours:.0f} ساعت درخواستی نمی‌فرستم.")
        return
    except Exception as e:
        log.exception("fetch_highlights failed")
        await msg.edit_text(f"خطا: {type(e).__name__}")
        return
    if not highlights:
        await msg.edit_text("این پیج هایلایتی نداره (یا خصوصیه).")
        return
    ctx.user_data["username"] = username
    buttons = [[InlineKeyboardButton(f"{t} ({c})", callback_data=f"hl:{h}")] for h, t, c in highlights[:50]]
    await msg.edit_text(f"هایلایت‌های {username}:", reply_markup=InlineKeyboardMarkup(buttons))


async def on_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    username = ctx.user_data.get("username")
    if not username:
        await q.message.reply_text("اول یوزرنیم رو دوباره بفرست.")
        return
    rem = blocked_remaining()
    if rem > 0:
        await q.message.reply_text(f"اینستاگرام موقتا محدودمون کرده؛ {fmt_dur(rem)} دیگه امتحان کن.")
        return
    if L is None:
        await q.message.reply_text("سشن اینستاگرام تنظیم نشده. اول /setsession رو بزن.")
        return
    hid = q.data.split(":", 1)[1]
    status = await q.message.reply_text("در حال دانلود...")
    try:
        items = await asyncio.to_thread(fetch_items, username, hid)
        if not items:
            await status.edit_text("آیتمی پیدا نشد.")
            return
        for i in range(0, len(items), 10):
            group = []
            for is_video, url in items[i:i + 10]:
                data = await asyncio.to_thread(download, url)
                if len(data) <= TG_MAX_BYTES:
                    group.append((is_video, data, None))
                await asyncio.sleep(random.uniform(0.5, 1.5))
            if group:
                await send_group(ctx.bot, q.message.chat_id, group)
            await asyncio.sleep(random.uniform(3, 6))
        await status.edit_text(f"تموم شد ({len(items)} آیتم).")
    except IG_ERRORS as e:
        hours = trip_breaker(describe(e))
        await status.edit_text(f"اینستاگرام خطا داد. {hours:.0f} ساعت درخواستی نمی‌فرستم.")
    except Exception as e:
        log.exception("download failed")
        await status.edit_text(f"خطا: {type(e).__name__}")


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("watch", watch))
    app.add_handler(CommandHandler("unwatch", unwatch))
    app.add_handler(CommandHandler("list", list_watches))
    app.add_handler(CommandHandler("check", check_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("setsession", setsession_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("diag", diag_cmd))
    app.add_handler(CommandHandler("unblock", unblock_cmd))
    app.add_handler(MessageHandler(filters.Document.ALL & filters.ChatType.PRIVATE, on_document))
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^hl:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_username))
    if CHECK_MODE == "scheduled":
        schedule_next(app.job_queue)
    log.info("Bot started | mode=%s times=%s tz=%s | state=%s", CHECK_MODE, CHECK_TIMES, TZ_NAME, STATE_PATH)
    app.run_polling()


if __name__ == "__main__":
    main()
