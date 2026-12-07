import os
import asyncio
import tempfile
import json
from telegram import Update, InputMediaPhoto, InputMediaVideo
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
import instaloader

# --- تنظیمات ---
BOT_TOKEN = os.environ.get("BOT_TOKEN")
IG_USERNAME = os.environ.get("IG_USERNAME")
IG_PASSWORD = os.environ.get("IG_PASSWORD")
IG_COOKIES_JSON = os.environ.get("IG_COOKIES")

DATA_DIR = "/data"
os.makedirs(DATA_DIR, exist_ok=True)
SESSION_FILE = os.path.join(DATA_DIR, "ig_session")

L = instaloader.Instaloader(
    download_video_thumbnails=False,
    download_geotags=False,
    download_comments=False,
    save_metadata=False,
    compress_json=False,
    post_metadata_txt_pattern=""
)

async def init_instaloader():
    if not IG_USERNAME:
        print("⚠️ هشدار: یوزرنیم اینستاگرام تنظیم نشده است.")
        return

    def _login():
        # ۱. اولویت با کوکی‌ها (هوشمندانه هر فرمتی را قبول می‌کند)
        if IG_COOKIES_JSON:
            try:
                raw_cookies = json.loads(IG_COOKIES_JSON)
                cookies_dict = {}
                
                # اگر لیست بود (مثل خروجی افزونه مرورگر)
                if isinstance(raw_cookies, list):
                    for c in raw_cookies:
                        if "name" in c and "value" in c:
                            cookies_dict[c["name"]] = c["value"]
                # اگر از قبل دیکشنری بود
                elif isinstance(raw_cookies, dict):
                    cookies_dict = raw_cookies
                
                if cookies_dict:
                    L.load_session(IG_USERNAME, cookies_dict)
                    print("✅ سشن اینستاگرام با کوکی‌ها با موفقیت لود شد.")
                    return True
                else:
                    print("❌ فرمت کوکی‌ها قابل خواندن نبود.")
            except Exception as e:
                print(f"❌ خطا در لود کوکی‌ها: {e}")

        # ۲. تلاش برای لود سشن قبلی از فایل
        try:
            L.load_session_from_file(IG_USERNAME, SESSION_FILE)
            print("✅ سشن قبلی اینستاگرام با موفقیت لود شد.")
            return True
        except FileNotFoundError:
            print("ℹ️ سشن قبلی پیدا نشد.")
        except Exception as e:
            print(f"⚠️ خطا در لود سشن: {e}")

        # ۳. لاگین با پسورد (اگر کوکی نبود)
        if IG_PASSWORD:
            try:
                L.login(IG_USERNAME, IG_PASSWORD)
                L.save_session_to_file(SESSION_FILE)
                print("✅ لاگین با پسورد موفقیت‌آمیز بود.")
                return True
            except Exception as e:
                print(f"❌ خطای لاگین با پسورد (احتمالا feedback_required): {e}")
        return False

    await asyncio.to_thread(_login)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 سلام!\n"
        "اسم کاربری (Username) یک اکانت اینستاگرام رو برام بفرست (مثلاً `nasa`).\n"
        "من تمام هایلایت‌های (Highlights) اون رو برات دانلود و ارسال می‌کنم."
    )

async def download_highlights(update: Update, context: ContextTypes.DEFAULT_TYPE):
    username = update.message.text.strip().replace("@", "")
    if not username:
        return

    status_msg = await update.message.reply_text(f"🔍 در حال جستجوی هایلایت‌های `{username}`...")

    def _fetch_highlights():
        try:
            profile = instaloader.Profile.from_username(L.context, username)
        except instaloader.exceptions.ProfileNotExistsException:
            return None, "❌ اکانت پیدا نشد."
        except instaloader.exceptions.PrivateProfileNotFollowedException:
            return None, "❌ اکانت خصوصی است و شما آن را دنبال نمی‌کنید."
        except Exception as e:
            return None, f"❌ خطا در دریافت پروفایل: `{e}`"

        highlights = []
        try:
            for highlight in L.get_highlights(profile):
                for item in highlight.get_items():
                    highlights.append(item)
        except Exception as e:
            return None, f"❌ خطا در دریافت هایلایت‌ها: `{e}`"
        
        return highlights, None

    highlights, error_msg = await asyncio.to_thread(_fetch_highlights)

    if error_msg:
        await status_msg.edit_text(error_msg)
        return

    if not highlights:
        await status_msg.edit_text(f"📭 اکانت `{username}` هیچ هایلایت عمومی ندارد.")
        return

    await status_msg.edit_text(f"✅ تعداد **{len(highlights)}** مدیا پیدا شد. در حال دانلود...")

    with tempfile.TemporaryDirectory() as tmpdir:
        media_paths = []

        def _download_items():
            paths = []
            for item in highlights:
                try:
                    L.download_post(item, target=tmpdir)
                except Exception as e:
                    print(f"خطا در دانلود یک آیتم: {e}")
            
            for root, _, files in os.walk(tmpdir):
                for f in files:
                    if f.lower().endswith(('.jpg', '.jpeg', '.mp4')):
                        paths.append(os.path.join(root, f))
            return paths

        media_paths = await asyncio.to_thread(_download_items)

        if not media_paths:
            await status_msg.edit_text("❌ دانلود انجام نشد، فایلی دریافت نشد.")
            return

        await status_msg.edit_text(f"📤 در حال ارسال {len(media_paths)} فایل به تلگرام...")

        chunk_size = 10
        for i in range(0, len(media_paths), chunk_size):
            chunk = media_paths[i:i + chunk_size]
            media_group = []
            open_files = []
            
            for path in chunk:
                f = open(path, "rb")
                open_files.append(f)
                if path.lower().endswith(('.jpg', '.jpeg')):
                    media_group.append(InputMediaPhoto(media=f))
                else:
                    media_group.append(InputMediaVideo(media=f))

            try:
                await update.message.reply_media_group(media=media_group)
                await asyncio.sleep(3) 
            except Exception as e:
                await update.message.reply_text(f"⚠️ خطا در ارسال بخشی از رسانه‌ها: `{e}`")
            finally:
                for f in open_files:
                    f.close()

    await status_msg.edit_text(f"🎉 تمام شد! هایلایت‌های `{username}` ارسال شدند.")

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("فقط کافیه اسم کاربری اینستاگرام رو برام بفرستی. مثلاً: `nasa`")

async def main():
    await init_instaloader()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, download_highlights))

    print("✅ ربات روشن شد و آماده است...")
    
    await app.initialize()
    # drop_pending_updates=True برای حل مشکل Conflict تلگرام
    await app.updater.start_polling(drop_pending_updates=True)
    
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())
