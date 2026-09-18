# بازار دیجیتال

[دامنه و قرارداد محصول](docs/PRODUCT_SCOPE.fa.md) · [ممیزی تازه و راه‌اندازی](docs/BASELINE_AUDIT.fa.md) · [برنامهٔ اجرایی و اولویت‌ها](docs/EXECUTION_PLAN.fa.md) · [گزارش مرحلهٔ ۳: کیفیت استخراج](docs/EXTRACTION_QUALITY.fa.md) · [بخش ۴: میز بررسی اپراتور](docs/OPERATOR_REVIEW.fa.md)

[پایش کرالر و پشتیبان‌گیری با آزمون بازیابی](OPERATIONS.fa.md)

[بخش ۵: بررسی مجموعهٔ مشترک، شواهد و کاهش دامنه](docs/REFERENCE_SET_REVIEW.fa.md): ۱۲ جفت نامزد و سه کنترل روی ۲۶ صفحه بررسی شدند؛ پذیرش انسانی مجموعه هنوز باز است. ابزار `scripts/prepare_reference_review.py` پروندهٔ فقط‌خواندنی و قابل تکرار تهیه می‌کند.

[گزارش اصلاحات کاتالوگ، کرالر و آزمون‌های نهایی](REMEDIATION.fa.md)

[مشکلات جدی باقی‌مانده و معیار آمادگی انتشار](PRODUCTION_GAPS.fa.md)

[کشف و خزش خودکار فروشگاه‌های گوشی بدون معرفی دستی](AUTO_CRAWLING.fa.md): اجرای `scripts/dev.ps1` اکنون زمان‌بند کشف و خزش را نیز راه می‌اندازد. برای اجرای مستقل از `manage.py auto_crawl` استفاده کنید.

[نتیجهٔ تست‌ها و حدود اعتبارسنجی](VALIDATION.fa.md) · [اتصال واقعی فروشگاه‌ها و نتیجهٔ تطبیق](LIVE_CRAWLING.fa.md)

[گزارش ممیزی دوم و بازطراحی رابط](AUDIT_REDESIGN.fa.md)

[ممیزی پوشش کرال و دریافت تمام محصولات](CRAWLING_COVERAGE.fa.md)

سامانهٔ مقایسهٔ قیمت کالاهای دیجیتال با Django، رابط فارسی راست‌به‌چپ، تاریخچهٔ قیمت و بررسی انسانی تطبیق کالاها. تکنولایف و فرنا با آداپتور اختصاصی به نسخهٔ محلی متصل شده‌اند؛ قیمت و عکس از صفحهٔ عمومی فروشگاه دریافت می‌شود. حالت پیش‌فرض فقط کالاها و فروشندگان واقعی را منتشر می‌کند؛ داده‌های آزمایشی حتی با پرچم فعال در صفحات عمومی و API دیده نمی‌شوند. سرویس مدل زبانی خارجی فعال نشده است.

راهنمای تاریخی [دموی آزمایشی](DEMO.fa.md) فقط برای محیط آزمایش جداگانه است؛ برای اجرای عادی سایت از مسیر زیر استفاده کنید.

## اجرای سریع در ویندوز

دستورها را در پوشهٔ `digital-market` اجرا کنید. Python 3.12 یا 3.13 پشتیبانی می‌شود. محیط `.venv` در نسخهٔ آمادهٔ این پوشه نصب شده است. در صورت نیاز به ساخت دوبارهٔ آن، نسخهٔ همراه uv در `../.tools/uv/uv.exe` قرار دارد:

```powershell
& '..\.tools\uv\uv.exe' sync --frozen
```

اگر پروژه را مستقل از پوشهٔ والد دریافت کرده‌اید، ابتدا uv را نصب و همین دستور را با `uv sync --frozen` اجرا کنید. دریافت اولیهٔ Python و وابستگی‌ها به اینترنت نیاز دارد؛ محیط نصب‌شده برای اجرای محلی به نصب دوباره نیاز ندارد.

```powershell
& '.\.venv\Scripts\python.exe' manage.py migrate
& '.\.venv\Scripts\python.exe' manage.py activate_live
& '.\.venv\Scripts\python.exe' manage.py runserver 127.0.0.1:8000
```

سایت در `http://127.0.0.1:8000/` در دسترس است. اجرای آمادهٔ همان مراحل:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\dev.ps1
```

اسکریپت آماده، دسته‌ها را بدون ساخت محصول و قیمت فرضی ایجاد می‌کند و محصولات، فروشگاه‌ها و منابع نمونهٔ قبلی را غیرفعال می‌کند. دادهٔ واقعی و سوابق تاریخی حفظ می‌شوند. در اجرای عادی هیچ داده، حساب یا مدل مصنوعی ساخته نمی‌شود. وضعیت مدل با `matcher_status` بررسی می‌شود؛ مدل غایب، ناسازگار یا مصنوعی با هشدار روشن، مانع اجرای سایت و مسیر قواعد/بررسی انسانی نیست. برای تغییر درگاه از `-Port 8001`، برای صرف‌نظر از بررسی مدل از `-SkipTraining` و برای شروع‌نکردن کرالر از `-SkipAutoCrawl` استفاده کنید. توقف سرور با `Ctrl+C` انجام می‌شود.

برای حساب مدیریت از `manage.py createsuperuser` استفاده کنید. مسیر ورود `/accounts/login/` و میز عملیات `/operations/` است. حالت آزمایشی صرفاً با درخواست صریح `scripts/dev.ps1 -Demo` در پایگاه دادهٔ آزمایش جداگانه فعال می‌شود؛ فرمان مستقل `seed_demo` نیز به `DJANGO_DEBUG=1` و `CATALOG_DEMO_ENABLED=1` نیاز دارد. این حالت برای سایت اصلی نیست. اطلاعات قبلی عمداً با `activate_live` دوباره فعال نمی‌شوند.

## مسیرهای قابل استفاده

| مسیر | کاربرد |
| --- | --- |
| `/` و `/search/` | جست‌وجو، دسته‌بندی و فیلتر قیمت/مشخصات |
| `/category/phone/` | نمونهٔ صفحهٔ دسته؛ نام دسته‌های دیگر در `catalog/profiles.py` است |
| `/product/<id>/` | پیشنهادها، مشخصات، نمودار تاریخچه و گزارش مشکل |
| `/compare/?ids=1,2` | مقایسهٔ کالاهای انتخاب‌شده؛ شناسه‌ها را با کالاهای موجود جایگزین کنید |
| `/store/<slug>/` | اطلاعات و پیشنهادهای فروشگاه |
| `/operations/` | بررسی تطبیق، تأیید، رد، بازگردانی تصمیم و رسیدگی به گزارش؛ ویژهٔ کارکنان |
| `/operations/review/<id>/` | شاهد نسخه، جست‌وجوی همهٔ نامزدهای مجاز، اختلاف مشخصات و تصمیم با علت/ارجاع؛ کمبود شاهد جدا از رد تطبیق |
| `/operations/decisions/<id>/` | جزئیات تصمیم ثبت‌شده و بازگردانی مستند آخرین تصمیم مجاز |
| `/admin/` | مدیریت منابع و مشاهدهٔ داده‌های داخلی |
| `/api/search/?q=Samsung` | خروجی JSON جست‌وجوی کالاهای واقعی |
| `/api/products/<id>/` و `/api/products/<id>/history/` | جزئیات و تاریخچهٔ JSON |
| `/api/health/` | بررسی سلامت سرویس |

دسته‌ها: موبایل، تلویزیون، لپ‌تاپ، تبلت، مانیتور، هدفون/ایرباد، ساعت هوشمند، کنسول، دوربین و مودم/روتر.

## ورود داده و تطبیق

برای کشف و دریافت منابع واقعی در یک نصب تازه، پس از ساخت دسته‌ها:

```powershell
& '.\.venv\Scripts\python.exe' manage.py configure_live --auto-catalog --per-category 30
& '.\.venv\Scripts\python.exe' manage.py crawl
& '.\.venv\Scripts\python.exe' manage.py match_pending --no-llm --limit 10000
& '.\.venv\Scripts\python.exe' scripts/report_live.py
```

انتخاب اولیه ۳۰ لینک در هر دسته است؛ فرنا در دستهٔ تلویزیون فقط پنج لینک در صفحهٔ انتخاب‌شده داشت. سقف هر منبع با `--per-category` تا ۵۰۰ قابل تغییر است. این عدد محدودیت مدل داده یا تعداد کل محصولات برنامه نیست. در حالت پیش‌فرض، `configure_live` کشف اولیه را تازه می‌کند و زمان‌بندی همان لینک‌های پیکربندی‌شده را بازخوانی می‌کند. برای کشف مجدد محصول در هر نوبت کرال، گزینهٔ زیر را فعال کنید؛ در نسخهٔ محلی فعلی برای دستهٔ گوشی هر دو فروشگاه فعال شده است:

```powershell
& '.\.venv\Scripts\python.exe' manage.py configure_live --category phone --auto-catalog --refresh-catalog --catalog-pages 2 --catalog-products 90
```

این حالت لینک‌های قبلی را حفظ و لینک‌های کارت محصول را از صفحهٔ دسته اضافه می‌کند. سقف دریافت و محدودیت robots.txt رعایت و محدودیت پوشش ثبت می‌شود؛ دریافت موفق در این سقف به معنی پوشش کل فروشگاه نیست. خطای واقعی شبکه یا استخراج همچنان شکست محسوب می‌شود.

گزینهٔ `--auto-catalog` تطبیق برابریِ هویت ساختاریافته را برای این دو آداپتور فعال می‌کند؛ این تصمیم با روش `catalog` ثبت می‌شود، نه پیش‌بینی ML. اطلاعات ناکافی یا بسته‌های مبهم به بررسی ارجاع داده می‌شوند. عکس واقعی نمایش داده می‌شود، اما هنوز ویژگی تصویری وارد مدل تطبیق نمی‌شود.

`Source` در پنل مدیریت شامل فروشگاه، نشانی مبنا، نوع آداپتور و تنظیمات است. آداپتور `inline`/`import` رکوردهای صریح را می‌خواند. آداپتور `jsonld` از URLهای صریح یا کشف لینک با صفحه‌بندی و sitemap در محدودهٔ تنظیم‌شده استفاده می‌کند. گزارش پوشش، اجرای کامل در این محدوده را از ادعای دریافت تمام محصولات فروشگاه جدا می‌کند. نمونهٔ کامل تنظیمات و قرارداد رکورد در [راهنمای ورود داده](ingestion/README.md) و [CONTRACT.md](CONTRACT.md) آمده است.

```powershell
& '.\.venv\Scripts\python.exe' manage.py crawl --source live-technolife-phone --dry-run
& '.\.venv\Scripts\python.exe' manage.py crawl --source live-technolife-phone
& '.\.venv\Scripts\python.exe' manage.py match_pending --no-llm --limit 100
```

`--dry-run` هیچ مدل پایگاه داده‌ای را تغییر نمی‌دهد و تطبیق یا API مدل را اجرا نمی‌کند. برای آداپتور JSON-LD، دریافت و اعتبارسنجی صفحه همچنان انجام می‌شود. فراخوانی `crawl` به‌تنهایی تطبیق را اجرا نمی‌کند؛ فرمان بعدی یا worker زمان‌بندی‌شده آن مرحله را انجام می‌دهد. شکست منبع ثبت می‌شود و قیمت قبلی را پاک نمی‌کند.

قیمت‌ها با واحد صریح ریال/تومان و محاسبهٔ Decimal وارد می‌شوند. قیمت قسطی، توافقی، ناموجود یا بدون مبلغ معتبر در حداقل قیمت نقدی وارد نمی‌شود. رنگ، وضعیت کالا، رجیستری و گارانتی شرایط پیشنهادند؛ ظرفیت، RAM، CPU/GPU، مدل و بسته‌بندی بر اساس دسته بخشی از هویت فنی‌اند. استفادهٔ دوباره از شناسهٔ منبع برای کالای متفاوت، نسخهٔ تازه می‌سازد و تاریخچهٔ کالای قبلی را جابه‌جا نمی‌کند.

## مدل تطبیق و ارزیابی

```powershell
& '.\.venv\Scripts\python.exe' manage.py train_matcher --synthetic
& '.\.venv\Scripts\python.exe' manage.py evaluate_matcher
```

آموزش بالا فقط برای نمایش مسیر کامل آموزش/ذخیره/ارزیابی است؛ امتیاز آن نشان‌دهندهٔ دقت روی فروشگاه‌های واقعی نیست. مدل مصنوعی اجازهٔ تطبیق خودکار دادهٔ غیرنمایشی ندارد. برای دادهٔ برچسب‌خوردهٔ واقعی:

```powershell
& '.\.venv\Scripts\python.exe' manage.py train_matcher --dataset data/labeled_pairs.jsonl
& '.\.venv\Scripts\python.exe' manage.py evaluate_matcher --dataset data/unseen_pairs.jsonl
# پس از جمع‌آوری برچسب‌های انسانی کافی:
& '.\.venv\Scripts\python.exe' manage.py train_matcher --database-labels
```

خروجی پیش‌فرض `data/matching_model.joblib` است. گزینهٔ `--output` در آموزش و `--model` در ارزیابی مسیر دیگری می‌پذیرند. قالب JSON/JSONL، جداسازی خانواده‌ها میان آموزش و ارزیابی، ویژگی‌های مدل و تصمیم‌های برگشت‌پذیر در [راهنمای تطبیق](matching/README.md) توضیح داده شده‌اند. تنها artifact تولیدشده از آموزش مورد اعتماد را بارگذاری کنید.

جست‌وجوی فعلی سه حالت واژگانی، برداری و ترکیبی دارد. حالت برداری از TF-IDF روی n-gramهای کاراکتری و شباهت کسینوسی استفاده می‌کند؛ embedding ازپیش‌آموزش‌دیده یا pgvector پیاده‌سازی نشده است. بازیابی و مرتب‌سازی فعلی برای این نمونهٔ کوچک در حافظه انجام می‌شود. مدل تطبیق نیز Logistic Regression کالیبره‌شده روی ویژگی‌های جفت کالا است.

اتصال LLM اختیاری است. در اجرای محلی متغیرهای `LLM_BASE_URL`، `LLM_API_KEY` و `LLM_MODEL` را در محیط فرایند تنظیم کنید. `.env` به‌صورت خودکار توسط Django خوانده نمی‌شود. نبود کلید یا خطای ارائه‌دهنده، موارد مبهم را به بررسی انسانی می‌فرستد. پیشنهاد مدل زبانی به‌طور پیش‌فرض نیاز به تأیید کارکنان دارد؛ هیچ کلیدی داخل مخزن قرار ندارد.

## Docker: پایگاه PostgreSQL و کارهای پس‌زمینه

پیش‌نیاز این مسیر Docker Engine/Desktop با Compose v2 و امکان دریافت imageها و بسته‌های Python است. ابتدا secretهای محلی را بسازید؛ اسکریپت فایل موجود را بازنویسی نمی‌کند:

```powershell
& '.\.venv\Scripts\python.exe' scripts/init_env.py
docker compose config --quiet
docker compose up --build -d
docker compose exec web python manage.py seed_demo --demo-user
docker compose exec web python manage.py train_matcher --synthetic
docker compose exec web python manage.py evaluate_matcher
```

Compose فایل `.env` را می‌خواند. مقدارهای پیش‌فرض برای دموی محلی با `DEBUG=1` و دسترسی فقط از `127.0.0.1:8000` هستند. رمز تولیدشدهٔ اپراتور این بار داخل volume برنامه، در `/app/data/demo-credentials.txt` قرار دارد؛ برای مشاهدهٔ محلی آن از `docker compose exec web cat data/demo-credentials.txt` استفاده کنید.

سرویس `web` migration و collectstatic را اجرا و سپس Waitress را راه‌اندازی می‌کند. `worker` کارهای Celery و `beat` زمان‌بندی را اجرا می‌کنند؛ PostgreSQL و Redis روی میزبان پورت عمومی ندارند. مدل و فایل‌های برنامه در volume مشترک، دیتابیس و Redis در volumeهای جدا نگهداری می‌شوند. تنها یک نمونهٔ beat اجرا کنید.

```powershell
docker compose ps
docker compose logs --tail=100 web worker beat
docker compose exec web python manage.py crawl --source demo-aria --dry-run
docker compose down
```

`down` دادهٔ volumeها را نگه می‌دارد. برای نگهداری واقعی، پشتیبان‌گیری و بازیابی PostgreSQL و artifact مدل باید جداگانه طراحی و آزموده شوند. تصویر و Compose در این محیط اجرا نشده‌اند، چون Docker در دسترس نبود؛ اجرای این مسیر و رفتار PostgreSQL/Redis باید در محیط مقصد بررسی شوند. برای انتشار عمومی، تنظیمات `DEBUG=0`، دامنه‌های مجاز، HTTPS و پراکسی مورد اعتماد، secretهای اختصاصی، محدودیت‌های دسترسی و پایش را برای مقصد تنظیم کنید؛ Compose ارائه‌شده پیکربندی دموی محلی است.

## آزمون و ساختار

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\check.ps1
```

این اسکریپت system check، تطابق مدل و migration، Ruff و pytest را اجرا می‌کند. اجرای جداگانه:

```powershell
& '.\.venv\Scripts\python.exe' -m pytest -q
& '.\.venv\Scripts\python.exe' -m ruff check .
& '.\.venv\Scripts\python.exe' manage.py makemigrations --check --dry-run
```

آزمون‌ها از سرویس‌های HTTP/LLM واقعی استفاده نمی‌کنند. گردش CI در `.github/workflows/ci.yml` دو job مستقل برای SQLite و PostgreSQL 16 دارد؛ job دوم migration و همهٔ آزمون‌ها را روی یک سرویس موقت PostgreSQL اجرا می‌کند. این گردش هیچ استقراری انجام نمی‌دهد و اجرای CI در این محیط محلی انجام نشده است. اجرای زندهٔ دو فروشگاه در گزارش اتصال واقعی ثبت شده است. دقت مدل روی برچسب‌های واقعی، آزمون بار هم‌زمان و انتشار عمومی هنوز نیاز به اعتبارسنجی مستقل دارند.

| پوشه | مسئولیت |
| --- | --- |
| `catalog/` | مدل‌ها، مشخصات هویتی دسته‌ها، قیمت، جست‌وجو و دادهٔ نمونه |
| `ingestion/` | آداپتورها، HTTP محدودشده، snapshot، نسخه‌بندی و زمان‌بندی crawl |
| `matching/` | بازیابی نامزد، مدل، اتصال اختیاری LLM و تصمیم‌های انسانی |
| `web/`, `templates/`, `static/` | رابط فارسی، دسترسی کارکنان و API خواندنی |
| `tests/` | آزمون‌های سرویس‌ها و مسیرهای وب |
| `scripts/` | اجرای محلی، بررسی پروژه و آغاز فرایندهای کانتینر |

کد پروژهٔ مرجع دانشگاهی در پوشهٔ والد صرفاً مبنای شناخت ساختار crawler بوده است؛ برنامهٔ بازار دیجیتال به آن import یا وابستگی اجرایی ندارد.


## تست واقعی مرورگر

Playwright جزو وابستگی‌های توسعه است. برای محیط جدید، Chromium را نصب کنید و سپس تست‌های مستقل مرورگر را اجرا کنید. این تست‌ها از دیتابیس تست و سرور موقت خودشان استفاده می‌کنند:

```powershell
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path (Resolve-Path '..').Path '.tools\browsers'
& '.\.venv\Scripts\python.exe' -m playwright install chromium --only-shell
$env:RUN_BROWSER_TESTS = '1'
& '.\.venv\Scripts\python.exe' -m pytest --cov=catalog --cov=ingestion --cov=matching --cov=web --cov-report=html -q
```

برای اجرای فقط تست‌های مرورگر از `-m pytest tests/test_browser.py -q` استفاده کنید. بدون متغیر `RUN_BROWSER_TESTS=1` این ۹ تست عمداً skip می‌شوند؛ نتیجهٔ ۲۹۸ تست گزارش‌شده شامل اجرای آن‌هاست.

فرمان `manage.py matcher_status` وضعیت فایل مدل مورداعتماد محلی را بدون آموزش، ارزیابی کیفیت یا نوشتن دیتابیس گزارش می‌کند. مقدار `live_ml_eligible` فقط عبور از کنترل سازگاری artifact و نوع داده است؛ تأیید دقت مدل نیست. مدل ناسازگار خودکار بازآموزی نمی‌شود و اجرای live با هشدار ادامه می‌یابد. گزینهٔ `-ForceDemoTraining` فقط همراه `-Demo` آموزش مصنوعی را درخواست می‌کند؛ `-SkipTraining` بررسی مدل و آموزش حالت Demo را کنار می‌گذارد. نتیجهٔ تازهٔ آزمون‌ها و محدودیت‌های مقصد در [ممیزی گام دوم](docs/BASELINE_AUDIT.fa.md) ثبت شده است.
