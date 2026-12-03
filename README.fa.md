# WatchSync روی سرور — watch.darkfamily.ir

تماشای هماهنگ ویدیو با دوستان: ساخت اتاق، لینک اشتراک، صف ویدیو، چت، واکنشها،
 هماهنگی پخش (play/pause/seek/سرعت)، پشتیبانی از YouTube، MP4/WebM/M3U8
 و تقریباً ۱۸۰۰ سایت دیگر از طریق yt-dlp.

| مورد | مقدار |
|---|---|
| دامنه | `watch.darkfamily.ir` (رکورد A از قبل به `5.57.37.113` اشاره میکند) |
| مسیر روی سرور | `/opt/watchsync` |
| پروکسی | همان Caddy کانتینر `filemanager-caddy-1` (شبکه `filemanager_default`) |
| منبع | `github.com/Houdini99/WatchSync` (نسخه v3، Rust + React) |

## ساختار

```
/opt/watchsync
├── docker-compose.yml      # ۴ کانتینر: server, resolver, bgutil, client
├── .env                    # دامنه، تنظیمات و مشخصات حریم خصوصی
├── Caddyfile.snippet       # بلاکی که به Caddyfile فایلمنیجر اضافه میشود
├── setup.sh                # نصب/ساخت ایمیجها/بالا آوردن/پروکسی
├── resolver-patch.py       # پچ YouTube (android/MP4) + پشتیبانی Aparat از API
├── backend-patch.py        # پچ پخش YouTube از طریق HLSproxy سرور
├── backup.sh               # بکاپ دیتابیس SQLite
├── update.sh               # بروزرسانی
├── src/                    # سورس WatchSync (clone)
└── bgutil/                 # سورس PO-token provider نسخه 1.2.2 (clone)
```

فقط کانتینر `watchsync-client` به شبکه `filemanager_default` متصل است؛
server/resolver/bgutil روی شبکه خصوصی `watchsync-internal`اند و هیچ پورتی روی هاست باز نمیکنند.

## نصب (یکبار)

پوشه `watchsync` را به `/opt/watchsync` کپی کنید، سپس:

```bash
cd /opt/watchsync
chmod +x *.sh
./setup.sh
```

اسکریپت این کارها را میکند:

1. سورس WatchSync و bgutil را clone میکند.
2. مشخصات `CONTROLLER_NAME` / `CONTROLLER_EMAIL` را در صفحه `/privacy` میگذارد.
3. ایمیجهای base را به آینه `public.ecr.aws/docker/library/...` تغییر میدهد
   (چون Docker Hub روی سرور گاهی با خطای unauthorized روبهرو میشود).
4. سه ایمیج WatchSync + ایمیج bgutil را میسازد (اولین بار چند دقیقه).
5. استک را بالا میآورد.
6. بلاک `watch.darkfamily.ir` را به `/opt/filemanager/Caddyfile` اضافه، validate و reload میکند.

بعد از اتمام: `https://watch.darkfamily.ir` — گواهی SSL را Caddy بهصورت خودکار میگیرد.

> قطعات HLS روی **دیسک** نوشته می‌شوند (`/opt/watchsync/streams` که به `/dev/shm/streams`
> کانتینر bind می‌شود)، نه روی RAM. قبلاً یک tmpfs ۵۱۲ مگی بود که وسط فیلم‌های بلند پر
> می‌شد؛ آن‌وقت ffmpeg قطعه‌های خالی می‌نوشت و پخش همهٔ بیننده‌ها می‌ایستاد.
> سقف هر اتاق با `STREAM_MAX_BYTES` (پیش‌فرض ۴ گیگ) کنترل می‌شود. برای هر اتاق فقط
> **یک** ffmpeg اجرا می‌شود و ۱۰ بیننده همان یک نسخه را از nginx می‌گیرند، پس تعداد
> بیننده‌ها CPU و دیسک را چند برابر نمی‌کند. فضای آزاد را با `df -h /` ببینید.

## دستورهای روزمره

```bash
cd /opt/watchsync
docker compose ps
docker compose logs -f watchsync-server
docker compose logs -f watchsync-client
docker compose restart watchsync-client
docker compose down
docker compose up -d
./backup.sh
./update.sh
```

اگر Caddyfile تغییر کرد و reload نشد:

```bash
cd /opt/filemanager
docker compose exec -T caddy caddy validate --config /etc/caddy/Caddyfile
docker compose exec -T caddy caddy reload --config /etc/caddy/Caddyfile
```

## نحوه استفاده

- در صفحه اصلی **Create a Room** بزنید؛ لینک `/r/xxxx` را با دوستانتان بهاشتراک بگذارید.
- اولین نفر میزبان (host) است: میتواند کنترلها را قفل کند، کاربری را اخراج/بن کند یا میزبانی را واگذار کند.
- برای اتاق دائمی مثل `/r/movie-night` ثبتنام کنید (فقط نام کاربری + رمز، بدون ایمیل).
- ویدیو YouTube بچسبانید یا فایل مستقیم `.mp4/.webm/.m3u8` — بقیه کارها روی سرور انجام میشود.
- لینکهای Vimeo/Twitch/Reddit و… توسط resolver پشتیبانی میشوند (best-effort).

## کتابخانه فیلم و سریال (اتصال به فایل‌منیجر)

پوشهٔ ۲ گیگابایتی **«فیلم و سریال»** در `files.darkfamily.ir` حالا داخل WatchSync هم دیده می‌شود:

- در صفحهٔ اصلی، بخش **Media library** فایل‌های ویدیویی همان پوشه را فهرست می‌کند
  (زیرپوشه‌ها هم پشتیبانی می‌شوند). روی **▶ Watch** بزنید: یک اتاق ساخته می‌شود و
  همان فایل برای همهٔ حاضرین پخش می‌شود.
- فایل‌ها از مسیر `https://watch.darkfamily.ir/media/<path>` سرو می‌شوند
  (فقط خواندنی، بدون لیست‌کردن پوشه). ffmpeg سرور همین URL را می‌خواند و به HLS
  تبدیل می‌کند، بنابراین MKV و کدک‌های غیرمرورگری هم پخش می‌شوند.
- فهرست از `/opt/watchsync/media-site/index.json` می‌آید و کرون هر دقیقه
  (`/etc/cron.d/watchsync-media-index` → `/opt/watchsync/media-index.sh`) آن را
  از `/opt/filemanager/files/media` بازمی‌سازد. یعنی فایل تازه‌آپلودشده حداکثر
  یک دقیقه بعد در کتابخانه ظاهر می‌شود.

فایل‌های تغییر‌یافته نسبت به نسخهٔ قبلی:

```
/opt/watchsync/nginx.conf                  # location /media/ و /media-index.json (mount شده)
/opt/watchsync/docker-compose.yml          # mount پوشهٔ media + nginx.conf + media-site
/opt/watchsync/media-index.sh              # ساخت index.json
/opt/watchsync/media-site/index.json       # خروجی کرون
src/frontend/src/components/MediaLibrary.tsx
src/frontend/src/client.ts                 # مصرف ws_pending_media بعد از join
src/frontend/src/components/Landing.tsx    # نمایش کتابخانه
```

> چون Docker Hub و `public.ecr.aws` روی این سرور بلاک است، بیلد محلی با
> `Dockerfile.local` انجام می‌شود: مرحلهٔ اول از `node:20-alpine` موجود و مرحلهٔ
> دوم از ایمیج فعلی `watchsync-client` استفاده می‌کند. برای بیلد مجدد:
>
> ```bash
> cd /opt/watchsync/src/frontend
> docker build -f Dockerfile.local -t watchsync-client:latest .
> cd /opt/watchsync && docker compose up -d watchsync-client
> ```
>
> برای برگشت: `docker tag watchsync-client:pre-library watchsync-client:latest && docker compose up -d watchsync-client`

## نتایج تست پخش (۲۲ نوامبر ۲۰۲۶)

| منبع | نتیجه |
|---|---|
| YouTube (`watch?v=…`) | ✅ پخش شد؛ resolver از client اندروید و فرمت MP4 مستقیم را استفاده میکند و ffmpeg از طریق `/api/streams` پروکسی میکند. بازدیدکننده نیازی به دسترس مستقیم به YouTube ندارد. |
| Aparat (`aparat.com/v/…`) | ✅ پخش شد (جلوگیری از extractor خراب yt-dlp با API عمومی آپارات). |
| Aparat Sport | ✅ پخش شد؛ یک کلیپ کوتاه و یک خلاصه بازی ۷ دقیقهای هر دو تست شدند. |
| MP4 / HLS مستقیم | ✅ پخش شد (پروکسی سرور؛ resilience در برابر قطعی موقتی network). |
| Filimo / Namava | ⚠️ لینکهای عمومی نمونه (`/m/ymhPo`, `/movie/269010-…`) فقط پیشنمایش/تبلیغ میدهند و API آنها `loginRequired=true` / `type=login` برمیگرداند. بدون حساب و اشتراک، استریمی برای پروکسی وجود ندارد. لینک مستقیم `.m3u8/.mp4`ای که از حساب معتبر خودتان بگیرید قابل پخش است. |

> نکته: سایتهای اشتراکی (Filimo، Namava و…) محتوای DRM/لاگینمحور دارند. WatchSync قصد دور زدن حفاظت آنها را ندارد؛ فقط URLهایی را پخش میکند که سرور بتواند بهصورت قانونی و بدون احراز هویت اضافه دریافت کند.

### زیرنویس داخلی (چسبیده)

- زیرنویس‌های **متنی** داخل MKV/MP4 (SRT/ASS/WebVTT) با `ffprobe` شناسایی و با `ffmpeg` به WebVTT تبدیل می‌شوند و روی پلیر نمایش داده می‌شوند. زبان فارسی/انگلیسی خودکار انتخاب می‌شود.
- اولین انتخاب هر زبان باید کل فایل را بخواند (ممکن است چند دقیقه طول بکشد)؛ فایل با ۱۶ درخواست Range موازی دانلود می‌شود (برای سرورهایی که سرعت هر اتصال را محدود میکنند)، استخراج در پسزمینه انجام میشود و وضعیت آن در نوار وضعیت نشان داده میشود. نتیجه در `/tmp/watchsync-subs` کش میشود و بار بعد فوری است.
- فایلهای خیلی بزرگ (حدود ۱ گیگابایت) برای تولید اولین بخش HLS هم زمان میبرند؛ `STREAM_READY_TIMEOUT_SEC=180` در `.env` تنظیم شده تا پخش قبل از آماده شدن متوقف نشود.
- زیرنویس‌های **تصویری** (PGS/DVD/DVB) پشتیبانی نمی‌شوند (نیاز به OCR دارند).
- اگر زیرنویس داخل تصویر حک شده باشد (hard sub)، چیزی برای استخراج نیست و همان فریم‌ها آن را نشان می‌دهند.

### ویس چت زنده اتاق

- دکمه mic در نوار ابزار اتاق وارد ویس چت میشود؛ با کلیک دوباره از ویس خارج میشوید. صدا مستقیماً بین شرکتکنندگان (WebRTC، mesh) رد و بدل میشود و روی سرور ذخیره یا ضبط نمیشود.
- دکمه جداگانه mute و Push-to-Talk (نگه داشتن Space هنگام میوت بودن) در دسترس است. فقط زمانی که وارد ویس چت شدهاید میکروفون فعال است.
- مرورگرها میکروفون را فقط در HTTPS میدهند؛ سایت `watch.darkfamily.ir` HTTPS است.
- پیشفرض از STUN عمومی استفاده میشود. برای شبکههای پشت NAT سختگیرانه، متغیرهای `VOICE_TURN_URL`, `VOICE_TURN_USERNAME`, `VOICE_TURN_CREDENTIAL` را در `.env` تنظیم و استک را مجدداً بالا بیاورید.
- اتاقهای بزرگ (بیش از حدود 6 نفر همزمان در ویس) برای عملکرد بهتر به SFU نیاز دارند؛ پیادهسازی فعلی محدود است.

## بکاپ و ریاستور

```bash
./backup.sh
# backups/watchsync-data-YYYYmmdd-HHMMSS.tar.gz

# ریاستور
cd /opt/watchsync
docker compose down
rm -rf /var/lib/docker/volumes/watchsync_watchsync-data/_data/*
tar -xzf backups/watchsync-data-....tar.gz -C /var/lib/docker/volumes/watchsync_watchsync-data/
# پوشه استخراجشده data است؛ محتویاتش را به _data منتقل کنید
docker compose up -d
```

برای بکاپ خودکار شبانه:

```bash
(crontab -l 2>/dev/null; echo "0 4 * * * cd /opt/watchsync && ./backup.sh >> /var/log/watchsync-backup.log 2>&1") | crontab -
```

## عیبیدایی

| نشانه | علت / راهحل |
|---|---|
| 502 از Caddy | `docker network inspect filemanager_default` را چک کنید؛ `watchsync-client` باید در آن شبکه باشد |
| چت / WebSocket کار نمیکند | `PUBLIC_ORIGIN` دقیقاً برابر `https://watch.darkfamily.ir` باشد؛ Caddy upgrade را خودکار پشتیبانی میکند |
| ویدیوهای غیر YouTube روی Preparing stream میماند | لاگ `watchsync-server`؛ حجم `watchsync-streams` را بالا ببرید |
| کانتینرها بالا نمیآیند | ترتیب سلامت: bgutil → resolver → server → client؛ لاگ اولی که unhealthy است را ببینید |
| گواهی SSL گرفته نشد | DNS و پورت 80/443؛ لاگ `docker compose -f /opt/filemanager/docker-compose.yml logs caddy` |
| `/privacy`placeholderهای انگلیسی نشان میدهد | `.env` را چک کنید و `./setup.sh` را دوباره بزنید (client image rebuild میشود) |
| bgutil image pull خطای unauthorized داد | `./setup.sh` آنرا از سورس محلی میسازد؛ نیازی به Docker Hub نیست |

## امنیت

- `ALLOW_PRIVATE_URLS=false` پیشفرض است (جلوگیری از SSRF به شبکه داخلی سرور).
- `COOKIE_SECURE=true` و `REGISTRATION_ENABLED=true` است؛ برای بستن ثبتنام، مقدار را `false` کنید.
- مشخصات صفحه `/privacy` را حتماً با نام و ایمیل واقعی خودتان جایگزین کنید.
- لاگ resolver آدرس کامل ویدیوها را ثبت میکند؛ در صورت نگرانی `RESOLVER_LOG=0` بگذارید.
