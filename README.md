# 🇭🇷 Croatia News Bot

Telegram-бот, який щогодини вдень збирає новини хорватських медіа (з фокусом на Задар) з RSS, відсіює зайве й дублікати за допомогою Gemini, перекладає відібране українською та публікує в Telegram-канал для української діаспори в Хорватії.

Репозиторій: <https://github.com/sergeygavrilyk/croatia-news-bot> (публічний, гілка `main`). Бот-близнюк: [Moldova-news-bot](https://github.com/sergeygavrilyk/Moldova-news-bot).

---

## Як це працює (коротко)

```
cron-job.org ──(HTTP POST, щогодини вдень)──▶ GitHub Actions: news_bot_run.yml
                                                │
                                                ├─ python news_bot.py
                                                │    1. scrape_feeds()    → нові статті в news_backlog.json
                                                │       (вік ≤ 12 год, стоп-слова, спорт/реклама, повний текст зі сторінки)
   RSS: 023.hr · Slobodna Dalmacija ·           │    2. process_backlog() → до 25 кандидатів (40)* → Gemini-редактор (JSON)
        Zadarski list ─────────────────────────▶│       → до 3 новин (12)* → переклад частинами по 3 → перевірка → Telegram
   Google Gemini (AI Studio) ◀──────────────────│    3. finally: analytics.json, звіт адміну в Telegram
   Telegram Bot API ◀───────────────────────────│
                                                └─ git commit + push файлів стану
                                                   (posted_news.txt, posted_titles.txt, news_backlog.json, analytics.json, rejected_news.json, model_stats.json, published_posts.json)
```
\* У дужках — під час надолуження: після запусків із «☁️ Gemini недоступний» партія +3 за кожен такий запуск поспіль, до 12 (R-27).

Детально — у [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Стек
Python 3.11 · `feedparser` · `cloudscraper` + `beautifulsoup4` (повний текст статей) · `google-genai` (Gemini, структуровані JSON-відповіді через `pydantic`) · `tenacity` (повтори) · `requests` (Telegram Bot API) · GitHub Actions · cron-job.org.

## Структура папки

| Файл | Що це |
|---|---|
| `news_bot.py` | Увесь бот |
| `feeds.json` | RSS-джерела (`name`, `url`, `category`) |
| `posted_news.txt`, `posted_titles.txt` | Історія опублікованого (URL і заголовки, до 1000 рядків) — **пише бот** |
| `news_backlog.json` | Черга новин — **пише бот** |
| `analytics.json` | Статистика 100 останніх запусків — **пише бот** |
| `model_stats.json` | Денні підсумки по моделях Gemini за 90 днів (виклики, 503/504/квоти, опубліковані й відхилені переклади) — **пише бот** |
| `published_posts.json` | Опубліковані пости за 7 днів разом з оригіналом, для перевірки якості — **пише бот** |
| `quality_check.py` | Відбір постів для перевірки якості: підозрілі + 5 випадкових (лише читає файли, без мережі) |
| `requirements.txt` | Залежності |
| `.github/workflows/news_bot_run.yml` | Запуск у хмарі + коміт стану |
| `check_models.py`, `ping_gemini.py`, `test_rss.py` | Ручні утиліти |
| `CLAUDE.md`, `project_state.md`, `docs/` | Документація й правила роботи (див. нижче) |
| `.env.example` | Шаблон змінних середовища |

## Змінні середовища

| Змінна | Обов'язкова | Що це |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | так | Токен бота від @BotFather |
| `TELEGRAM_CHANNEL_ID` | так | Канал для публікацій |
| `GEMINI_API_KEY` | так | Ключ Google AI Studio |
| `ADMIN_CHAT_ID` | ні | Чат для звітів і алертів |

Локально — у файлі `.env` (шаблон `.env.example`). У GitHub — Settings → Environments → `production` (для `main`) і `staging` (для інших гілок).

## Робота з локальною папкою (Windows)

```powershell
cd "$env:USERPROFILE\Desktop\PythonProjects"
git pull                      # бот комітить стан щогодини — завжди спершу pull
python -m venv .venv; .\.venv\Scripts\activate
pip install -r requirements.txt
python check_models.py        # які моделі доступні для ключа
python test_rss.py            # чи відповідають RSS-адреси
```

⚠️ `python news_bot.py` локально з робочим `.env` **публікує в справжній канал** і змінює файли стану — а наступний запуск у хмарі їх перезапише своїми. Для перевірок — тестовий режим: `$env:DRY_RUN=1; python news_bot.py` (див. «Типові операції»).

## Щоденний контроль (2 хвилини)
1. Адмін-чат: після кожного запуску з публікаціями приходить «📊 Звіт Croatia News Bot»; `⚠️ ALARM` — щось пішло не так.
2. GitHub → Actions: запуски зелені; після кожного є коміт «Update news history and backlog state».
3. Якщо запуск червоний — відкрити лог кроку «Run News Bot» і записати причину в `project_state.md` (§7).

## Типові операції
- **Додати/прибрати джерело** — змінити `feeds.json` (рішення власника). Перевірити адресу: `python test_rss.py` (оновіть список у скрипті) або відкрити RSS у браузері.
- **Змінити модель Gemini** — без правки коду: GitHub → **Settings → Secrets and variables → Actions → Variables** → `GEMINI_FILTER_MODELS` або `GEMINI_TRANSLATE_MODELS`, назви через кому в порядку пріоритету (видалити змінну = повернути значення за замовчуванням з `news_bot.py`, див. `docs/ARCHITECTURE.md` §3). Спершу `python check_models.py` (показує лише, що модель існує), потім тестовий запуск. У звіті адміну рядок «🤖 Моделі» покаже, яка модель відповіла; «⛽ Квоту вичерпано» щодня — сигнал додати резервну модель.
- **Замінити секрет** — @BotFather / AI Studio → GitHub Environments → локальний `.env`.
- **Зупинити бота** — вимкнути задачу в cron-job.org (workflow сам не стартує).
- **Тестовий запуск (`DRY_RUN`)** — перевірити зміну (промпт, модель, джерело) без публікації в канал і без зміни файлів стану: GitHub → **Actions → Croatia News Automator → Run workflow** → обрати гілку (зазвичай гілку PR) → поставити галочку **«Тестовий запуск»** → Run. В адмін-чат прийдуть до 3 готових постів з позначкою «🧪 ТЕСТ» і звіт «ТЕСТОВИЙ ЗАПУСК» (з причинами відхилень). RSS, фільтр і переклад — справжні, тож витрачається 1 запит до моделі фільтра і 1 до моделі перекладу; не запускати десятки разів на день. Локально: `$env:DRY_RUN=1; python news_bot.py` (потрібен `ADMIN_CHAT_ID` у `.env`).

- **Перевірити іншу модель фільтра** — тестовий запуск на `main`: галочка **«Тестовий запуск»** + поле **«моделі фільтра»** (наприклад, `gemma-4-31b-it`). Робочих запусків це не змінює.
- **Тижневий звіт** — приходить в адмін-чат сам, з першим запуском понеділка. Отримати зараз: **Actions → Croatia News Automator → Run workflow** → галочка **«Лише тижневий звіт»** → Run (новини не збираються, стан не змінюється).

### Перевірка якості постів
Після `git pull`: `python quality_check.py --days 2`. Друкує підозрілі пости (мова, числа, 🇺🇦, хештеги, довжина) і 5 випадкових — з оригіналом і перекладом поруч, заголовки всіх постів (для пошуку дублів) і відхилене фільтром про Задар. Підозра — ще не помилка: висновок робить людина або Claude.

## Перевірки коду (тести)

```powershell
pip install -r requirements-dev.txt
ruff check .
pytest -q
```

Тести в `tests/` нічого не публікують і не звертаються до Gemini, Telegram чи сайтів (усе підмінено). На GitHub ті самі перевірки запускає workflow **«Tests»** на кожен Pull Request.

## Документація і правила
- [CLAUDE.md](CLAUDE.md) — короткий контекст для AI-асистента.
- [project_state.md](project_state.md) — **живий журнал**: стан, питання, задачі, тех. борг, ідеї, рішення, журнал змін.
- [docs/AI_RULES.md](docs/AI_RULES.md) — правила роботи AI-агента (що можна самому, що — лише з погодження).
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — як влаштований один запуск, константи, CI.
- [docs/AUDIT.md](docs/AUDIT.md) — знахідки аудиту й пріоритети.

Зміни — лише через гілку й Pull Request; мерж у `main` після погодження власника.
