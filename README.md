# mediabot — بوت تليجرام لتحميل الميديا

بوت بيستقبل لينك ويبعتهولك ملف: فيديو MP4، صوت MP3، أو صور.

بيشتغل مع: يوتيوب · إنستجرام · تيك توك · فيسبوك · تويتر · بينتريست (وأي موقع yt-dlp بيعرفه).

## الملفات
- `bot.py` — الويب هوك والتوجيه والردود
- `downloader.py` — التحميل بـ yt-dlp و ffmpeg وضغط الملفات
- `telegram_api.py` — عميل Telegram Bot API
- `texts.py` — كل الرسائل بالعربي
- `start.sh` — تشغيل + تحديث yt-dlp
- `render.yaml` — إعداد النشر على Render

## المتغيرات (Environment)
| المتغير | إلزامي | الوصف |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | أيوه | توكن البوت من BotFather |
| `WEBHOOK_SECRET` | مستحسن | سر التحقق من الويب هوك |
| `WEBHOOK_URL` | اختياري | يتسجل تلقائيًا لو موجود (Render بيوفره) |
| `ALLOWED_USER_IDS` | مستحسن | آي دي المستخدمين المسموح لهم |
| `MAX_UPLOAD_MB` | لا | الافتراضي 48 |
| `MAX_ITEMS` | لا | أقصى عدد عناصر من بوست واحد، الافتراضي 10 |
| `MAX_DURATION_MIN` | لا | أقصى مدة فيديو، الافتراضي 120 دقيقة |
| `YTDLP_COOKIES_FILE` | اختياري | مسار ملف كوكيز لو يوتيوب طلب تسجيل دخول |

## تشغيل محلي
```
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...
uvicorn bot:app --port 8080
```

## اختبارات
```
python tests/run_tests.py      # بدون شبكة
python tests/test_network.py   # تحميل حقيقي محلي
```
