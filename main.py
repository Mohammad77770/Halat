import os
import asyncio
import tempfile
from telegram import Update, InputMediaPhoto, InputMediaVideo
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
import instaloader

# --- تنظیمات ---
BOT_TOKEN = os.environ["BOT_TOKEN"]
# اگر می‌خواهید از اکانت‌های خصوصی هم دانلود کنید، یوزر و پسورد اینستاگرام خود را اینجا بگذارید. برای اکانت‌های عمومی نیاز نیست.
IG_USERNAME = os.environ.get("IG_USERNAME")
IG_PASSWORD = os.environ.get("IG_PASSWORD")

# راه‌اندازی کتابخانه Instaloader
L = instaloader.Instaloader(
    download_video_thumbnails=False,
    download_geotags=False,
    download_comments=False,
    save_metadata=False,
    compress_json=False
)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 سلام!\n"
        "اسم کاربری (Username) یک اکانت اینستاگرام رو برام بفرست (مثلاً `nasa` بدون @).\n"
        "من تمام هایلایت‌های (Highlights) اون رو برات دانلود و ارسال می‌کنم."
    )

async def download_highlights(update: Update, context: ContextTypes.DEFAULT_TYPE):
    username = update.message.text.strip().replace("@", "")
    status_msg = await update.message.reply_text(f"🔍 در حال جستجوی هایلایت‌های `{username}`...")

    # تلاش برای لاگین (اگر اطلاعات داده شده باشد)
    if IG_USERNAME and IG_PASSWORD:
        try:
            L.login(IG_USERNAME, IG_PASSWORD)
        except Exception:
            pass # اگر لاگین نشد، به صورت عمومی تلاش می‌کند

    try:
        profile = instaloader.Profile.from_username(L.context, username)
    except Exception as e:
        await status_msg.edit_text(f"❌ اکانت پیدا نشد یا خصوصی است.\nخطا: `{e}`")
        return

    highlights = []
    try:
        for highlight in L.get_highlights(profile):
            for item in highlight.get_items():
                highlights.append(item)
    except Exception as e:
        await status_msg.edit_text(f"❌ خطا در دریافت هایلایت‌ها: `{e}`")
        return

    if not highlights:
        await status_msg.edit_text(f"📭 اکانت `{username}` هیچ هایلایت عمومی ندارد.")
        return

    await status_msg.edit_text(f"✅ تعداد **{len(highlights)}** مدیا پیدا شد. در حال دانلود و ارسال...")

    # استفاده از پوشه موقت (بعد از اتمام کار خودش پاک میشه)
    with tempfile.TemporaryDirectory() as tmpdir:
        media_paths = []
        for item in highlights:
            try:
                # دانلود به پوشه موقت
                L.download_post(item, target=tmpdir)
                # پیدا کردن فایل‌های دانلود شده
                for root, _, files in os.walk(tmpdir):
                    for f in files:
                        if f.lower().endswith(('.jpg', '.jpeg', '.mp4')):
                            media_paths.append(os.path.join(root, f))
            except Exception:
                continue # اگر یکی دانلود نشد، بقیه رو ادامه بده

        if not media_paths:
            await status_msg.edit_text("❌ دانلود انجام نشد، فایلی دریافت نشد.")
            return

        # تلگرام اجازه نمیده بیشتر از ۱۰ فایل رو یکجا بفرستیم، پس تقسیم میکنیم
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
                await asyncio.sleep(2) # توقف کوتاه برای جلوگیری از بلاک شدن توسط تلگرام
            except Exception as e:
                await update.message.reply_text(f"⚠️ خطا در ارسال بخشی از رسانه‌ها: `{e}`")
            finally:
                for f in open_files:
                    f.close()

    await status_msg.edit_text(f"🎉 تمام شد! هایلایت‌های `{username}` ارسال شدند.")

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("فقط کافیه اسم کاربری اینستاگرام رو برام بفرستی. مثلاً: `nasa`")

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    
    # هر متنی که فرستاده شد (غیر از دستورات) رو به عنوان اسم کاربری در نظر می‌گیره
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, download_highlights))

    print("✅ ربات روشن شد و در حال گوش دادن به پیام‌هاست...")
    app.run_polling()

if __name__ == "__main__":
    main()
