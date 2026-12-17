"""Croatia News Bot — hardened version.

Required environment variables:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL_ID, GEMINI_API_KEY
Optional:
  ADMIN_CHAT_ID
  GEMINI_FILTER_MODELS, GEMINI_TRANSLATE_MODELS — model cascades, names separated by commas
    in priority order (GitHub -> Settings -> Secrets and variables -> Actions -> Variables);
    if not set, the defaults below are used.
  ENABLE_BROWSER_FALLBACK=1 — use camoufox/patchright headless browser if cloudscraper and
    curl_cffi hit Cloudflare challenge (set to 0 to disable without code changes).
  DRY_RUN=1 — test run: the full cycle runs (RSS, Gemini filter and translation are real),
    but posts go to ADMIN_CHAT_ID marked "ТЕСТ" and the state files are not changed.
    Requires ADMIN_CHAT_ID; TELEGRAM_CHANNEL_ID is not needed.

Keep feeds.json and the state files in the working directory. The script intentionally
fails closed on invalid editorial-filter responses and preserves unprocessed backlog items.
"""

import atexit
import calendar
import html
import json
import logging
import os
import random
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import cloudscraper
import feedparser
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types
from typing import Literal, get_args
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

try:
    from curl_cffi import requests as cffi_requests
except ImportError:
    cffi_requests = None

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
feedparser.USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

# T-05: тестовий запуск — увесь цикл справжній (RSS, фільтр і переклад Gemini), але пости
# йдуть в адмін-чат з позначкою «ТЕСТ», а файли стану в репозиторії не змінюються.
DRY_RUN = os.getenv("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
DRY_RUN_HEADER = "🧪 <b>ТЕСТ — не опубліковано в каналі</b>\n\n"
DRY_RUN_POST_DELAY_SECONDS = 10

# Антибот-фолбек для HTML сторінок статей (curl_cffi + camoufox/patchright)
ENABLE_BROWSER_FALLBACK = os.getenv("ENABLE_BROWSER_FALLBACK", "1").strip().lower() not in ("0", "false", "no")
BROWSER_FETCH_TIMEOUT_MS = 30_000
BROWSER_CHALLENGE_WAIT_SECONDS = 12

HISTORY_FILE = "posted_news.txt"
TITLES_FILE = "posted_titles.txt"
BACKLOG_FILE = "news_backlog.json"
FEEDS_FILE = "feeds.json"
ANALYTICS_FILE = "analytics.json"
# D-25 / T-21: news the filter rejected. Without this file a rejected article came back from RSS
# every run (up to 12 h) and was judged again — sooner or later the model let it through (duplicates).
REJECTED_FILE = "rejected_news.json"
# T-35: денні підсумки по моделях для аналізу через місяць (analytics.json тримає лише 100 запусків ≈ 9 днів).
MODEL_STATS_FILE = "model_stats.json"
MODEL_STATS_KEEP_DAYS = 90
# T-38 (R-32): опубліковані пости разом з оригіналом — для перевірки якості (quality_check.py).
PUBLISHED_FILE = "published_posts.json"
PUBLISHED_KEEP_DAYS = 7
REJECTED_MEMORY_SECONDS = 24 * 60 * 60

MAX_HISTORY_SIZE = 1000
MAX_AGE_SECONDS = 12 * 60 * 60
BATCH_SIZE = 3
PRE_TRANSLATION_DELAY_SECONDS = 15
POST_PUBLICATION_DELAY_SECONDS = 45
MAX_CANDIDATES_PER_FILTER = 25
# Надолуження (T-34, R-27, як молдовський R-17): за кожен попередній запуск поспіль із «☁️ Gemini
# недоступний» (R-22) партія більша на BATCH_SIZE, але не більше MAX_BATCH_SIZE; фільтр тоді бачить
# CATCH_UP_CANDIDATES_PER_FILTER кандидатів замість MAX_CANDIDATES_PER_FILTER.
MAX_BATCH_SIZE = 12
CATCH_UP_CANDIDATES_PER_FILTER = 40
# Переклад частинами: один запит до Gemini на TRANSLATE_CHUNK_SIZE новин (як у молдовському боті).
TRANSLATE_CHUNK_SIZE = 3
# Після стількох секунд від старту запуску нові частини перекладу й нові пости не беремо —
# решта лишається в беклозі (workflow: timeout-minutes 20).
RUN_TIME_BUDGET_SECONDS = 13 * 60
RUN_STARTED: float | None = None  # час старту запуску; задає main()
# Друге коло каскаду (T-47, R-37, рішення власника 17.12.2026): усі моделі недоступні (503 / 504 / таймаут /
# квота) → пауза й ще один прохід тим самим каскадом. Один раз за запуск (фільтр або переклад) і лише в межах
# RUN_TIME_BUDGET_SECONDS: якщо пауза вже не вміщається — без другого кола.
SECOND_PASS_PAUSE_SECONDS = 3 * 60
SECOND_PASS_USED = False  # у цьому запуску друге коло вже було
MAX_TRANSLATION_FAILURES = 5
# L5 (CODE_REVIEW): фільтру достатньо заголовка й початку опису; переклад отримує повний текст
FILTER_DESCRIPTION_CHARS = 600
RETRY_COOLDOWN_SECONDS = 60 * 60

# --- Моделі Gemini (T-04): окремий каскад для фільтра й перекладу, як у молдовському боті ---
# На безкоштовному тарифі в кожної моделі своя денна квота (flash-моделі ~20 запитів/добу,
# lite-моделі ~500), тому моделі використовуються по черзі: перша, що відповіла, — і далі.
# Змінити без правки коду: GitHub -> Settings -> Secrets and variables -> Actions -> Variables
# (GEMINI_FILTER_MODELS / GEMINI_TRANSLATE_MODELS, назви через кому в порядку пріоритету).
# Значення за замовчуванням — як у молдовському боті (перевірено там реальними запитами 30.10.2026):
#   фільтр — gemini-3-flash-preview (окрема flash-модель, не перетинається з моделями перекладу),
#            lite-моделі як резерв; переклад — flash-моделі, lite лише останній резерв
#            (lite помітно гірше перекладає).
# НЕ використовувати gemini-3.5-flash і gemini-3.7-flash: зняті з обігу 08.10.2026 і переадресовуються
# на 3.6-flash / 3.8-flash (фактично витрачають їхню квоту).
# 31.10.2026 (T-21, рішення власника): між preview і lite — gemini-3.6-flash. preview того дня
# відповідала 503 у кожному запуску, і весь відбір робила lite, яка пропускала дублі. 3.6-flash
# ділить денну квоту з перекладом — при 429 каскад перейде до lite (і «пам'ять» нижче).
# 15.12.2026 (T-40, R-33): останнім резервом — gemma-4-31b-it. У тестовому запуску вона відібрала ті самі
# 8 новин, що й робочий фільтр; відповідь на 16 кандидатів — 62 с.
# 15.12.2026 (T-42, R-34, рішення власника): новий порядок — Gemma 4 перша; gemini-3-flash-preview і
# gemini-3.1-flash-lite у фільтрі більше не використовуються (коментарі вище — історія попередніх каскадів).
DEFAULT_FILTER_MODELS = ("gemma-4-31b-it,gemini-4-hydrogen,gemini-3.8-flash,gemini-3.5-flash-lite,"
                         "gemini-3.6-flash")
# T-35 (11.12, рішення власника): Gemma 4 31B — перша (окрема квота, ~1500 запитів/добу), Gemini 4 Hydrogen —
# третя, lite — остання (11.12 lite переписала два пости хорватською замість перекладу, D-38).
# T-42 (15.12, R-34, рішення власника): Hydrogen — друга, повернуто 3.8-flash (третя), 3.6-flash — четверта.
DEFAULT_TRANSLATE_MODELS = ("gemma-4-31b-it,gemini-4-hydrogen,gemini-3.8-flash,gemini-3.6-flash,"
                            "gemini-3.5-flash-lite")
# Таймаут одного запиту: модель, що «зависла», не блокує запуск — каскад перейде до наступної.
# 90 с: звичайна відповідь — 5–40 с; 30.10 увечері перевантажені моделі мовчали по 3 хв (504).
GEMINI_TIMEOUT_MS = 90_000
# Таймаут запитів до Telegram API: sendPhoto за URL — Telegram сам завантажує картинку з сайту,
# це буває довше 15 с (30.10 усі запити по 10–15 с падали за таймаутом). Як у молдовському боті.
TELEGRAM_TIMEOUT_SECONDS = 60
# Джерело, яке не віддає записів (помилка або порожня стрічка) стільки запусків поспіль, —
# алерт адміну; коли знову запрацює — повідомлення «знову працює» (як D-01 у молдовському боті).
SOURCE_ALERT_AFTER_RUNS = 3


def parse_models(env_name: str, default: str) -> list[str]:
    raw = os.getenv(env_name) or default
    return [model.strip() for model in raw.split(",") if model.strip()]


FILTER_MODELS = parse_models("GEMINI_FILTER_MODELS", DEFAULT_FILTER_MODELS)
TRANSLATE_MODELS = parse_models("GEMINI_TRANSLATE_MODELS", DEFAULT_TRANSLATE_MODELS)
# Моделі, чия квота (429) вичерпана в цьому запуску, — до кінця запуску більше не викликаються.
EXHAUSTED_MODELS: set[str] = set()
# «Пам'ять» про недоступні моделі (T-21, R-19): модель, яка в останніх MODEL_DEMOTE_AFTER_RUNS
# запусках, де її пробували (за MODEL_MEMORY_LOOKBACK_SECONDS), не відповіла жодного разу
# (503 / таймаут / квота), іде в кінець каскаду і лишається там, доки з її останньої спроби не мине
# MODEL_PROBE_INTERVAL_SECONDS — тоді одна пробна спроба на звичному місці. Раніше (до 03.11)
# відкладена модель не пробувалась, старі невдачі випадали з 3-годинного вікна, і вже через запуск
# вона знову була першою (03.11: preview відкладалась лише в 3 з 9 запусків). 503 теж списують
# денну квоту (2.11: 429 у 3.6-flash після 21 виклику, з них лише 5 успішних).
# Дані — з analytics.json (model_attempts).
MODEL_DEMOTE_AFTER_RUNS = 2
MODEL_MEMORY_LOOKBACK_SECONDS = 24 * 60 * 60
# «Раз на 3 години»: остання спроба о 09:01 → відкладена о 10:01 і 11:01, пробна спроба о 12:01.
# Мінус 10 хв — запас на «плаваючий» старт запусків (cron-job.org + черга GitHub Actions).
MODEL_PROBE_INTERVAL_SECONDS = 3 * 60 * 60 - 10 * 60
MODEL_FAILURE_OUTCOMES = {"unavailable", "deadline", "timeout", "quota"}
# Денний бюджет моделі, що стоїть в обох каскадах (D-14; з 15.12, R-34, — gemini-4-hydrogen,
# gemini-3.8-flash і gemini-3.6-flash, кожна рахується окремо): її free tier
# (20 запитів/добу) — спільний для фільтра й перекладу. Lite-моделі (500 запитів/добу — AI Studio,
# 31.10) під бюджет не потрапляють (`has_small_daily_quota()`). Рішення власника 31.10 (R-16): квоту береже
# фільтр — переклад відкладає таку модель у кінець свого каскаду, коли за добу вже зроблено
# SHARED_MODEL_TRANSLATE_BUDGET її викликів (8 = ~20 − 11 запусків фільтра − 1 запас).
# Рахуються всі виклики моделі, крім відмов «location» (D-13): 503 теж списують квоту
# (2.11: 429 після 21 виклику, з них лише 5 успішних).
SHARED_MODEL_TRANSLATE_BUDGET = 8
# Денні квоти Gemini API скидаються опівночі за тихоокеанським часом.
QUOTA_RESET_TZ = "America/Los_Angeles"
client = None  # Created inside main(), after environment validation.


# ---------------------------------------------------------------------------
# Structured model responses
# ---------------------------------------------------------------------------
# R-12 (owner, 31.10.2026): a fixed list of rejection categories instead of free text.
RejectionCategory = Literal[
    "Дубль", "Вже публікувалось", "Спорт", "Реклама",
    "Побут інших міст", "Геоблок", "Світовий шум", "Не за тематикою",
]
REJECTION_CATEGORIES = get_args(RejectionCategory)
UPDATE_PREFIX = "🔄 [ОНОВЛЕНО]: "


class RejectedItem(BaseModel):
    id: int
    entities_found: list[str] = Field(
        description="3-5 ключових фігурантів, компаній, цифр або локацій"
    )
    reason: RejectionCategory = Field(
        description="Рівно одна категорія з фіксованого переліку"
    )
    detail: str = Field(
        default="",
        description="Коротке пояснення до 10 слів (місто чи подія) або порожній рядок",
    )


class RootEvent(BaseModel):
    id: int
    root_event: str = Field(description="Корінь новини у форматі «ХТО — ЩО — ДЕ»")


class NewsFilterResponse(BaseModel):
    # T-36 (R-30): first in the answer — the model writes the root event before deciding.
    # Optional: a response without it is still valid.
    roots: list[RootEvent] = Field(
        default_factory=list,
        description="Корінь кожного кандидата (КРОК 1), заповнюється першим",
    )
    keep: list[int]
    rejected: list[RejectedItem]
    updates: list[int] = Field(
        default_factory=list,
        description="ID з keep, які є суттєвим оновленням події з HISTORY",
    )


class TranslatedNews(BaseModel):
    id: int = Field(description="Числовий ID статті з масиву кандидатів")
    title: str = Field(description="Перекладений заголовок без HTML-тегів")
    content: str = Field(description="Основний текст новини з дозволеним HTML-форматуванням")
    hashtags: str = Field(description="2-3 хештеги одним рядком")


class TranslationResponse(BaseModel):
    translations: list[TranslatedNews]


class TranslationIdMismatch(ValueError):
    """Gemini returned translation IDs that do not match the batch and cannot be mapped back."""


class GeminiUnavailable(RuntimeError):
    """R-22: жодна модель каскаду не відповіла через недоступність Gemini (503 / 504 / таймаут /
    вичерпана квота) — збій на боці Google, а не бота. Новини лишаються в беклозі, лічильник невдач
    перекладу не росте, запуск зелений; алерт — коли так 3 запуски поспіль."""


class GeminiRegionUnavailable(GeminiUnavailable):
    """D-13: 400 FAILED_PRECONDITION «User location is not supported» — Gemini API не обслуговує
    регіон цього раннера GitHub. Усі моделі відповідають однаково, тож каскад зупиняється,
    новини лишаються в беклозі до наступного запуску, а запуск не вважається збоєм."""


class TelegramAPIError(RuntimeError):
    def __init__(self, error_code: int, description: str, retry_after: int | None = None):
        super().__init__(f"Telegram API Error {error_code}: {description}")
        self.error_code = error_code
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# General utilities
# ---------------------------------------------------------------------------
def normalize_url(url: str) -> str:
    """Normalize article URLs while preserving parameters that may identify an article."""
    try:
        parsed = urlparse(str(url).strip())
        tracking_names = {
            "fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid"
        }
        filtered_params = []
        for key, value in parse_qsl(parsed.query, keep_blank_values=True):
            key_lower = key.lower()
            if key_lower.startswith("utm_") or key_lower in tracking_names:
                continue
            filtered_params.append((key, value))

        # Fragments do not identify a different server-side article.
        return urlunparse((
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            urlencode(filtered_params, doseq=True),
            "",
        ))
    except Exception:
        return str(url)


def atomic_write_text(filename: str, content: str) -> None:
    temp_file = f"{filename}.tmp"
    try:
        with open(temp_file, "w", encoding="utf-8", newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, filename)
    except Exception:
        try:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        except OSError:
            pass
        raise


def trim_history(filename: str, max_lines: int = MAX_HISTORY_SIZE) -> None:
    try:
        if os.path.exists(filename):
            with open(filename, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > max_lines:
                atomic_write_text(filename, "".join(lines[-max_lines:]))
    except Exception:
        logging.exception("Помилка обрізки файлу історії %s", filename)


def normalize_backlog_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Елемент беклогу має бути JSON-об'єктом")
    required = ("url", "title", "description")
    if any(not isinstance(item.get(key), str) or not item[key].strip() for key in required):
        raise ValueError("Елемент беклогу не містить валідних url/title/description")
    item["url"] = normalize_url(item["url"])
    item.setdefault("image_urls", [])
    item.setdefault("source", "Джерело")
    item.setdefault("timestamp", time.time())
    if not isinstance(item["image_urls"], list):
        item["image_urls"] = [item["image_urls"]] if item["image_urls"] else []
    return item


def load_history(filename: str, is_urls: bool = False) -> list[str]:
    if not os.path.exists(filename):
        return []
    with open(filename, "r", encoding="utf-8") as f:
        items = [line.strip() for line in f if line.strip()]
    if is_urls:
        # Also normalize older history entries, not only new RSS URLs.
        return list(dict.fromkeys(normalize_url(item) for item in items))
    return items


def save_to_history(history_list: list[str], new_item: str, filename: str) -> list[str]:
    if filename == HISTORY_FILE:
        new_item = normalize_url(new_item)
    updated = (history_list + [str(new_item)])[-MAX_HISTORY_SIZE:]
    atomic_write_text(filename, "".join(f"{item}\n" for item in updated))
    return updated


def _read_backlog_file(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"{path} має містити JSON-масив")
    return [normalize_backlog_item(item) for item in data]


def load_backlog() -> list[dict]:
    if not os.path.exists(BACKLOG_FILE):
        return []
    try:
        return _read_backlog_file(BACKLOG_FILE)
    except Exception as primary_error:
        logging.error("Не вдалося прочитати беклог: %s", primary_error)
        bak_file = f"{BACKLOG_FILE}.bak"
        if os.path.exists(bak_file):
            try:
                recovered = _read_backlog_file(bak_file)
                logging.warning("Беклог відновлено з резервної копії %s", bak_file)
                return recovered
            except Exception as backup_error:
                logging.exception("Резервна копія беклогу також пошкоджена: %s", backup_error)
        # Do not silently turn a corrupt queue into an empty queue.
        raise RuntimeError("Беклог пошкоджений, резервну копію прочитати не вдалося") from primary_error


def save_backlog(backlog: list[dict]) -> None:
    normalized = [normalize_backlog_item(dict(item)) for item in backlog]
    temp_file = f"{BACKLOG_FILE}.tmp"
    bak_file = f"{BACKLOG_FILE}.bak"

    # Do not overwrite a good backup with a malformed current file.
    if os.path.exists(BACKLOG_FILE):
        try:
            _read_backlog_file(BACKLOG_FILE)
            shutil.copy2(BACKLOG_FILE, bak_file)
        except Exception as backup_error:
            logging.warning("Не оновлюємо резервну копію з некоректного беклогу: %s", backup_error)

    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(normalized, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, BACKLOG_FILE)
    except Exception:
        try:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        except OSError:
            pass
        logging.exception("Помилка збереження беклогу")
        raise


def load_analytics() -> list:
    if not os.path.exists(ANALYTICS_FILE):
        return []
    try:
        with open(ANALYTICS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, json.JSONDecodeError, TypeError):
        logging.exception("Не вдалося прочитати аналітику; буде створено новий файл")
        return []


def load_model_stats() -> dict:
    if not os.path.exists(MODEL_STATS_FILE) or os.path.getsize(MODEL_STATS_FILE) == 0:
        return {}
    try:
        with open(MODEL_STATS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError):
        logging.exception("Не вдалося прочитати %s; статистика моделей починається заново", MODEL_STATS_FILE)
        return {}


def add_run_to_model_stats(data: dict, stats: dict) -> dict:
    """T-35: adds one run to the daily per-model totals and keeps the last MODEL_STATS_KEEP_DAYS days.

    Format: {"YYYY-MM-DD" (UTC): {"runs": N, "tasks": {"filter"|"translate": {model: {"calls": N,
    "<outcome>": N, "published": N, "rejected": {"<reason>": N}}}}}}. Outcomes — as in model_attempts
    (ok, unavailable, deadline, quota, timeout, location, bad_response, error)."""
    day = str(stats.get("timestamp") or time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()))[:10]
    totals = data.setdefault(day, {"runs": 0, "tasks": {}})
    totals["runs"] = totals.get("runs", 0) + 1
    tasks = totals.setdefault("tasks", {})

    def entry(task: str, model: str) -> dict:
        return tasks.setdefault(task, {}).setdefault(model, {"calls": 0})

    for attempt in stats.get("model_attempts") or []:
        model_entry = entry(attempt.get("task") or "unknown", attempt.get("model") or "unknown")
        outcome = attempt.get("outcome") or "error"
        model_entry["calls"] = model_entry.get("calls", 0) + 1
        model_entry[outcome] = model_entry.get(outcome, 0) + 1
    for model, count in (stats.get("published_by_model") or {}).items():
        model_entry = entry("translate", model)
        model_entry["published"] = model_entry.get("published", 0) + count
    for model, reasons in (stats.get("translation_rejected_by_model") or {}).items():
        rejected = entry("translate", model).setdefault("rejected", {})
        for reason, count in reasons.items():
            rejected[reason] = rejected.get(reason, 0) + count

    for old_day in sorted(data)[:-MODEL_STATS_KEEP_DAYS]:
        data.pop(old_day, None)
    return data


def save_model_stats(stats: dict) -> None:
    data = add_run_to_model_stats(load_model_stats(), stats)
    temp_file = f"{MODEL_STATS_FILE}.tmp"
    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, MODEL_STATS_FILE)
    except Exception:
        if os.path.exists(temp_file):
            os.remove(temp_file)
        raise


def load_published_posts() -> list[dict]:
    if not os.path.exists(PUBLISHED_FILE) or os.path.getsize(PUBLISHED_FILE) == 0:
        return []  # the workflow «touch»-es the file before the first commit
    try:
        with open(PUBLISHED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        logging.exception("Не вдалося прочитати %s; архів постів починається заново", PUBLISHED_FILE)
        return []
    return [post for post in data if isinstance(post, dict)] if isinstance(data, list) else []


def remember_published(item: dict, translation: dict, model: str | None, pub_type: str,
                       now: float | None = None) -> None:
    """T-38 (R-32): keeps the published post next to the text the translator got, for PUBLISHED_KEEP_DAYS days.

    Only for the quality check: the bot itself never reads this file to select or translate news."""
    now = time.time() if now is None else now
    posts = [post for post in load_published_posts()
             if now - float(post.get("timestamp", 0)) <= PUBLISHED_KEEP_DAYS * 24 * 60 * 60]
    posts.append({
        "timestamp": int(now),
        "url": item["url"],
        "source": item.get("source", ""),
        "model": model or "unknown",
        "type": pub_type,  # image | text — as Telegram accepted it
        "is_update": bool(item.get("is_update")),
        "original_title": item.get("title", ""),
        "original_text": item.get("description", ""),
        "title": translation["title"],
        "content": translation["content"],
        "hashtags": translation["hashtags"],
    })
    temp_file = f"{PUBLISHED_FILE}.tmp"
    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(posts, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, PUBLISHED_FILE)
    except Exception:
        if os.path.exists(temp_file):
            os.remove(temp_file)
        raise


def _count_translation_result(stats: dict | None, model: str | None, rejected_reason: str | None = None) -> None:
    """T-35: published or rejected translation by the model that made it (for model_stats.json)."""
    if stats is None:
        return
    model = model or "unknown"
    if rejected_reason is None:
        by_model = stats.setdefault("published_by_model", {})
        by_model[model] = by_model.get(model, 0) + 1
        return
    reasons = stats.setdefault("translation_rejected_by_model", {}).setdefault(model, {})
    reasons[rejected_reason] = reasons.get(rejected_reason, 0) + 1


def save_analytics(stats: dict) -> None:
    history = load_analytics()
    history.append(stats)
    temp_file = f"{ANALYTICS_FILE}.tmp"
    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(history[-100:], f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, ANALYTICS_FILE)
    except Exception:
        try:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        except OSError:
            pass
        logging.exception("Помилка збереження аналітики")
        raise


def load_rejected(now: float | None = None) -> list[dict]:
    """D-25: rejected news of the last REJECTED_MEMORY_SECONDS ({url, title, timestamp})."""
    if not os.path.exists(REJECTED_FILE) or os.path.getsize(REJECTED_FILE) == 0:
        return []  # the workflow «touch»-es the file before the first commit
    now = time.time() if now is None else now
    try:
        with open(REJECTED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        logging.exception("Не вдалося прочитати %s; пам'ять відхилених починається заново", REJECTED_FILE)
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data
            if isinstance(item, dict) and item.get("url")
            and now - float(item.get("timestamp", 0)) <= REJECTED_MEMORY_SECONDS]


def remember_rejected(articles: list[dict], now: float | None = None) -> None:
    """D-25: remember what the filter rejected so the scraper does not bring it back."""
    if not articles:
        return
    now = time.time() if now is None else now
    memory = load_rejected(now)
    known = {item["url"] for item in memory}
    for article in articles:
        if article["url"] not in known:
            entry = {"url": article["url"], "title": article.get("title", ""), "timestamp": now}
            if article.get("root_event"):
                entry["root_event"] = article["root_event"]  # T-36 (R-30): optional field
            memory.append(entry)
            known.add(article["url"])
    temp_file = f"{REJECTED_FILE}.tmp"
    try:
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(memory, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_file, REJECTED_FILE)
    except Exception:
        try:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        except OSError:
            pass
        logging.exception("Помилка збереження %s", REJECTED_FILE)
        raise


def _run_epoch(run: dict) -> float | None:
    try:
        return time.mktime(time.strptime(str(run.get("timestamp")), "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return None


def demoted_models(runs: list[dict], task: str, now: float | None = None) -> set[str]:
    """T-21, R-19: models that did not answer at all (503 / timeout / quota) in each of the last
    MODEL_DEMOTE_AFTER_RUNS runs where they were tried for this task (within the lookback), and
    whose last try was less than MODEL_PROBE_INTERVAL_SECONDS ago. Runs where the model was not
    tried (it was demoted, or an earlier model answered) do not break the streak; a run with only
    a «location» refusal (D-13) is not counted at all."""
    now = time.time() if now is None else now
    per_model: dict[str, list[tuple[float, bool]]] = {}
    for run in sorted(runs, key=lambda r: _run_epoch(r) or 0):
        started = _run_epoch(run)
        if started is None or now - started > MODEL_MEMORY_LOOKBACK_SECONDS:
            continue
        outcomes: dict[str, set[str]] = {}
        for attempt in run.get("model_attempts") or []:
            if isinstance(attempt, dict) and attempt.get("task") == task and attempt.get("model"):
                outcomes.setdefault(attempt["model"], set()).add(attempt.get("outcome"))
        for model, seen in outcomes.items():
            if seen <= {"location"}:
                continue
            per_model.setdefault(model, []).append(
                (started, "ok" not in seen and bool(seen & MODEL_FAILURE_OUTCOMES))
            )
    demoted = set()
    for model, tried in per_model.items():
        last = tried[-MODEL_DEMOTE_AFTER_RUNS:]
        if (len(last) == MODEL_DEMOTE_AFTER_RUNS and all(failed for _, failed in last)
                and now - last[-1][0] < MODEL_PROBE_INTERVAL_SECONDS):
            demoted.add(model)
    return demoted


def reorder_cascade(cascade: list[str], demoted: set[str]) -> list[str]:
    """Demoted models go to the end (in their original order); the cascade never gets shorter."""
    return [m for m in cascade if m not in demoted] + [m for m in cascade if m in demoted]


def apply_model_memory(stats: dict | None, runs: list[dict], now: float | None = None) -> None:
    global FILTER_MODELS, TRANSLATE_MODELS
    demoted_all = []
    for task, cascade in (("filter", FILTER_MODELS), ("translate", TRANSLATE_MODELS)):
        demoted = demoted_models(runs, task, now) & set(cascade)
        if not demoted:
            continue
        reordered = reorder_cascade(cascade, demoted)
        if task == "filter":
            FILTER_MODELS = reordered
        else:
            TRANSLATE_MODELS = reordered
        demoted_all += [f"{task}: {m}" for m in cascade if m in demoted]
        logging.warning("Моделі %s відкладено в кінець каскаду (%s): %s",
                        ", ".join(sorted(demoted)), task, ", ".join(reordered))
    if stats is not None:
        stats["demoted_models"] = demoted_all


# R-22: алерт адміну, коли Gemini недоступний стільки запусків поспіль (менше — лише рядок у звіті).
GEMINI_UNAVAILABLE_ALERT_AFTER_RUNS = 3


def gemini_unavailable_streak(runs: list[dict]) -> int:
    """How many of the latest runs in a row had «Gemini unavailable» (R-22)."""
    streak = 0
    for run in reversed(runs):
        if not run.get("gemini_unavailable"):
            break
        streak += 1
    return streak


def choose_batch_size(runs: list[dict]) -> int:
    """T-34 (R-27): BATCH_SIZE + BATCH_SIZE for every latest run in a row with «Gemini unavailable»,
    but not more than MAX_BATCH_SIZE. Such a run publishes nothing (R-22)."""
    return min(MAX_BATCH_SIZE, BATCH_SIZE * (1 + gemini_unavailable_streak(runs)))


def time_budget_left() -> bool:
    """T-34: False once the run has been going for RUN_TIME_BUDGET_SECONDS (no limit outside main())."""
    return RUN_STARTED is None or time.time() - RUN_STARTED <= RUN_TIME_BUDGET_SECONDS


def quota_day_start(now: float | None = None) -> float:
    """Epoch of the last midnight in QUOTA_RESET_TZ — when Gemini daily quotas reset."""
    now = time.time() if now is None else now
    try:
        tz = ZoneInfo(QUOTA_RESET_TZ)
    except Exception:  # no tz database on the machine — Pacific standard time is close enough
        tz = timezone(timedelta(hours=-8))
    local = datetime.fromtimestamp(now, tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _counted_calls(attempts, model: str) -> int:
    return sum(1 for attempt in attempts or []
               if isinstance(attempt, dict) and attempt.get("model") == model
               and attempt.get("outcome") != "location")


def model_calls_today(runs: list[dict], model: str, now: float | None = None) -> int:
    """Calls of `model` (any task) in the runs of the current quota day (D-14)."""
    start = quota_day_start(now)
    return sum(_counted_calls(run.get("model_attempts"), model)
               for run in runs if (_run_epoch(run) or 0) >= start)


def has_small_daily_quota(model: str) -> bool:
    """Free tier (AI Studio, 31.10): Flash models — 20 requests/day, Flash Lite — 500.

    Gemma is in both cascades since T-40 and has a separate, much larger quota: without this exception
    the R-16 budget would push it to the end of the translation cascade after 8 calls (like D-26)."""
    return not any(name in model.lower() for name in ("lite", "gemma"))


def translate_cascade_with_budget(stats: dict | None, runs: list[dict],
                                  now: float | None = None) -> list[str]:
    """R-16: a model that is in both cascades goes to the end of the translation cascade once
    SHARED_MODEL_TRANSLATE_BUDGET of its calls were made today (earlier runs + this run)."""
    current = (stats or {}).get("model_attempts")
    over = {model for model in TRANSLATE_MODELS if model in FILTER_MODELS
            and has_small_daily_quota(model)
            and model_calls_today(runs, model, now) + _counted_calls(current, model)
            >= SHARED_MODEL_TRANSLATE_BUDGET}
    if not over:
        return list(TRANSLATE_MODELS)
    reordered = reorder_cascade(TRANSLATE_MODELS, over)
    if stats is not None:
        stats["translate_budget_deferred"] = sorted(over)
    logging.warning("Денний бюджет перекладу (%s викликів) вичерпано для %s — квоту береже фільтр; "
                    "каскад перекладу: %s", SHARED_MODEL_TRANSLATE_BUDGET, ", ".join(sorted(over)),
                    ", ".join(reordered))
    return reordered


def send_alert_to_admin(message: str) -> None:
    if not ADMIN_CHAT_ID or not TELEGRAM_BOT_TOKEN:
        return
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            api_url,
            data={"chat_id": ADMIN_CHAT_ID,
                  "text": f"{'🧪 DRY_RUN — ' if DRY_RUN else ''}⚠️ ALARM: {message}"[:4000]},
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            logging.error("Помилка відправки алерта в Telegram: %s", resp.text[:1000])
    except Exception:
        logging.exception("Збій з'єднання під час надсилання алерта адміністратору")


def _rule_breakdown(funnel: dict, key: str = "rejected_by_rule") -> str:
    """« (foto 5, sport 3, КАПС у заголовку 1)» — which code rule (or, with
    key="rejected_by_reason", which filter category) rejected how many articles."""
    by_rule = funnel.get(key) or {}
    if not by_rule:
        return ""
    parts = sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0]))
    return " (" + ", ".join(f"{rule} {count}" for rule, count in parts) + ")"


def _source_errors_line(stats: dict) -> str:
    return "; ".join(f"{name} ({error[:80]})" for name, error in (stats.get("source_errors") or {}).items())


def check_source_health(stats: dict, history: list[dict]) -> list[str]:
    """Alerts for sources that have failed SOURCE_ALERT_AFTER_RUNS runs in a row (sent once, on the
    N-th failed run) and for sources that work again after such a streak. `history` — earlier runs
    from analytics.json (oldest first). Returns the alert texts."""
    def failed(run: dict) -> set[str]:
        return set((run.get("source_errors") or {}).keys())

    failed_now = failed(stats)
    alerts = []
    for name in sorted(failed_now):
        streak = 1
        for run in reversed(history):
            if name not in failed(run):
                break
            streak += 1
        if streak == SOURCE_ALERT_AFTER_RUNS:
            alerts.append(f"🔴 Джерело не працює {streak} запуски поспіль: {name}. "
                          f"Остання помилка: {stats['source_errors'][name][:200]}")
    if history:
        working_now = set((stats.get("funnel", {}).get("scraped_by_source") or {}).keys())
        for name in sorted(failed(history[-1]) & working_now):
            streak = 0
            for run in reversed(history):
                if name not in failed(run):
                    break
                streak += 1
            if streak >= SOURCE_ALERT_AFTER_RUNS:
                alerts.append(f"✅ Джерело знову працює: {name} (після {streak} невдалих запусків)")
    return alerts


def _second_pass_line(stats: dict) -> str:
    """T-47: «🔁 Друге коло (фільтр, пауза 3 хв): допомогло ✅»; empty when there was no second pass."""
    second = stats.get("second_pass")
    if not second:
        return ""
    task = "фільтр" if second.get("task") == "filter" else "переклад"
    return (f"\n🔁 Друге коло ({task}, пауза {SECOND_PASS_PAUSE_SECONDS // 60} хв): "
            f"{'допомогло ✅' if second.get('ok') else 'не допомогло'}")


def _short_model(name: str | None) -> str:
    return (name or "—").replace("gemini-", "")


def _models_line(stats: dict) -> str:
    """«фільтр — 3-flash-preview | переклад — 3.8-flash»: which model actually answered."""
    by_task = stats.get("models_by_task") or {}
    return (f"фільтр — {_short_model(by_task.get('filter'))} | "
            f"переклад — {_short_model(by_task.get('translate'))}")


def _model_attempts_summary(stats: dict) -> str:
    """«3-flash-preview ✅ | 3.8-flash 503×2 | 3.6-flash ✅» — every model call of the run."""
    marks = {"ok": "✅", **OUTCOME_MARKS}
    counts: dict[tuple[str, str], int] = {}
    for attempt in stats.get("model_attempts", []):
        key = (_short_model(attempt.get("model")), attempt.get("outcome", "error"))
        counts[key] = counts.get(key, 0) + 1
    return " | ".join(
        f"{model} {marks.get(outcome, outcome)}" + (f"×{n}" if n > 1 else "")
        for (model, outcome), n in counts.items()
    )


def send_analytics_to_admin(stats: dict) -> None:
    if not ADMIN_CHAT_ID or not TELEGRAM_BOT_TOKEN:
        logging.warning("ADMIN_CHAT_ID або TELEGRAM_BOT_TOKEN не налаштовано")
        return

    funnel = stats["funnel"]
    backlog_stats = stats["backlog"]
    published = stats["published"]
    scraped_src = ", ".join(f"{k}: {v}" for k, v in funnel.get("scraped_by_source", {}).items()) or "Немає"
    backlog_src = ", ".join(f"{k}: {v}" for k, v in backlog_stats["sources"].items()) or "Порожньо"
    pub_src = ", ".join(f"{k}: {v}" for k, v in published["sources"].items()) or "Немає"
    reasons = "\n".join(funnel.get("rejection_reasons_list", [])) or "Немає деталей"
    # Екрануємо можливі HTML-символи з причин відхилення
    reasons = html.escape(reasons)

    # Escape model/source-derived values before using Telegram HTML parse mode.
    message = (
        "📊 <b>Звіт Croatia News Bot</b>\n\n"
        + ("🧪 <b>ТЕСТОВИЙ ЗАПУСК (DRY_RUN)</b> — у канал нічого не опубліковано, "
           "файли стану не змінено\n\n" if DRY_RUN else "") +
        f"⏱ Час виконання: {stats['execution_time']} сек\n"
        f"⚠️ Помилок: {stats['errors_count']} | Невдалих викликів Gemini: {stats['gemini_retries']}\n\n"
        + ("🌍 <b>Gemini API недоступний з регіону раннера GitHub</b> (400 «location») — "
           "новини лишились у беклозі до наступного запуску\n\n" if stats.get("gemini_region_blocked") else "")
        + ("☁️ <b>Gemini недоступний</b> (усі моделі 503 / 504 / квота) — "
           "новини лишились у беклозі до наступного запуску\n\n" if stats.get("gemini_unavailable") else "") +
        "🔍 <b>Воронка:</b>\n"
        f"▪️ Переглянуто RSS-записів: {funnel['scraped_total']}\n"
        f"▪️ За джерелами: {html.escape(scraped_src)}\n"
        + (f"🔴 Недоступні джерела: {html.escape(_source_errors_line(stats))}\n"
           if stats.get("source_errors") else "") +
        f"▪️ Уже відомі/застарілі: {funnel['already_seen']}"
        + (f" (з них відхилені фільтром раніше: {funnel['already_rejected']})" if funnel.get("already_rejected") else "")
        + "\n"
        f"▪️ Відсіяно кодом: {funnel['rejected_by_keywords']}{html.escape(_rule_breakdown(funnel))}\n"
        f"▪️ Відхилено Gemini: {funnel['duplicates_removed_by_ai']}{html.escape(_rule_breakdown(funnel, 'rejected_by_reason'))}\n"
        + (f"▪️ Позначено як оновлення: {funnel['updates_marked']}\n" if funnel.get("updates_marked") else "")
        + (f"▪️ Gemini не класифікував (лишились у черзі): {funnel['unclassified_by_ai']}\n"
           if funnel.get("unclassified_by_ai") else "")
        + "\n"
        "❌ <b>Причини відхилення:</b>\n"
        f"{reasons[:2500]}\n\n"
        f"📥 <b>Беклог: {backlog_stats['total_size']}</b>\n"
        f"▪️ {html.escape(backlog_src)}\n\n"
        f"✅ <b>{'Підготовлено (тест, не опубліковано)' if DRY_RUN else 'Опубліковано'}: {published['total']}</b>\n"
        f"▪️ Із фото: {published['with_images']} (з них зі сторінки статті: {published.get('og_images_found', 0)}) | Текстом: {published['text_only']}\n"
        f"▪️ Український пріоритет: {published['ukraine_priority']}\n"
        f"▪️ Джерела: {html.escape(pub_src)}\n\n"
        f"🤖 <b>Моделі:</b> {html.escape(_models_line(stats))}"
        + (f"\n⛽ Квоту вичерпано: {html.escape(', '.join(stats['exhausted_models']))}"
           if stats.get("exhausted_models") else "")
        + (f"\n🧾 Спроби: {html.escape(_model_attempts_summary(stats))}"
           if stats.get("model_attempts") else "")
        + _second_pass_line(stats)
        + (f"\n⏬ Відкладено в кінець каскаду (не відповідали 2 запуски поспіль; пробна спроба — раз на 3 год): "
           f"{html.escape(', '.join(stats['demoted_models']))}"
           if stats.get("demoted_models") else "")
        + (f"\n💰 Переклад: {html.escape(', '.join(_short_model(m) for m in stats['translate_budget_deferred']))} "
           f"— у кінці каскаду, денну квоту береже фільтр (бюджет перекладу {SHARED_MODEL_TRANSLATE_BUDGET} викликів)"
           if stats.get("translate_budget_deferred") else "")
        + (f"\n⏩ Надолуження: партія до {stats['batch_size']} новин, фільтр — до "
           f"{stats.get('filter_candidates_limit', CATCH_UP_CANDIDATES_PER_FILTER)} кандидатів "
           f"(попередні запуски — Gemini недоступний)"
           if stats.get("batch_size", BATCH_SIZE) > BATCH_SIZE else "")
        + (f"\n⏸ Переклад відкладено (Gemini недоступний посеред партії): "
           f"{stats['translation_deferred']} новин лишились у черзі"
           if stats.get("translation_deferred") else "")
        + (f"\n⏱ Запуск довше {RUN_TIME_BUDGET_SECONDS // 60} хв: {stats['time_budget_deferred']} новин "
           f"лишились у черзі до наступного запуску"
           if stats.get("time_budget_deferred") else "")
        + (f"\n🔤 Переклад відхилено, буде повторено: "
           f"{html.escape('; '.join(stats['translation_rejected']))}"
           if stats.get("translation_rejected") else "")
    )
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            api_url,
            data={"chat_id": ADMIN_CHAT_ID, "text": message[:4000], "parse_mode": "HTML"},
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            logging.error("Не вдалося надіслати аналітику: %s", resp.text[:1000])
    except Exception:
        logging.exception("Збій під час надсилання аналітики")


def get_rss_feeds() -> list[dict]:
    if not os.path.exists(FEEDS_FILE):
        raise FileNotFoundError(f"Не знайдено {FEEDS_FILE}")
    with open(FEEDS_FILE, "r", encoding="utf-8") as f:
        feeds = json.load(f)
    if not isinstance(feeds, list):
        raise ValueError(f"{FEEDS_FILE} має містити JSON-масив")
    return feeds


def get_source_name(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        return host.capitalize() or "Джерело"
    except Exception:
        return "Джерело"


# ---------------------------------------------------------------------------
# Anti-bot HTML fetching cascade: cloudscraper -> curl_cffi -> camoufox/patchright
# ---------------------------------------------------------------------------
_PAGE_HTML_CACHE: dict[str, str] = {}
_CFFI_MISSING_LOGGED = False


def _is_cloudflare_challenge(html_text: str, status_code: int = 200, headers=None) -> bool:
    if headers:
        mitigated = headers.get("cf-mitigated") or headers.get("Cf-Mitigated") or ""
        if "challenge" in str(mitigated).lower():
            return True
    if status_code in (403, 429, 503):
        return True
    if not html_text:
        return True
    # Cloudflare challenge pages are small; skip marker check on full article documents.
    if len(html_text) > 50_000:
        return False
    sample = html_text[:15_000].lower()
    markers = (
        "just a moment...",
        "cf-browser-verification",
        "cdn-cgi/challenge-platform",
        "challenges.cloudflare.com",
        "enable javascript and cookies to continue",
        "attention required! | cloudflare",
    )
    return any(marker in sample for marker in markers)


def _fetch_html_via_curl_cffi(url: str, timeout: int = 15) -> str | None:
    """Fallback #1 (п. 4): TLS-відбиток Chrome через curl_cffi без запуску браузера."""
    global _CFFI_MISSING_LOGGED
    if cffi_requests is None:
        if not _CFFI_MISSING_LOGGED:
            logging.info("curl_cffi не встановлено — пропускаємо TLS-фолбек")
            _CFFI_MISSING_LOGGED = True
        return None
    try:
        resp = cffi_requests.get(
            url,
            impersonate="chrome",
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "hr-HR,hr;q=0.9,en-US;q=0.8,en;q=0.7",
            },
            timeout=timeout,
        )
        if resp.status_code != 200 or _is_cloudflare_challenge(resp.text, resp.status_code, resp.headers):
            logging.warning("curl_cffi отримав HTTP %s / challenge для %s", resp.status_code, url)
            return None
        logging.info("Сторінку отримано через curl_cffi: %s", url)
        return resp.text
    except Exception as exc:
        logging.warning("curl_cffi не вдався для %s: %s", url, exc)
        return None


class _AntidetectBrowser:
    """Fallback #2 (п. 3): ледачий антидетект-браузер (camoufox або patchright).

    Запускається лише коли cloudscraper і curl_cffi не пройшли Cloudflare; тримає один
    контекст на запуск, щоб cf_clearance cookies працювали для всіх наступних статей.
    """

    def __init__(self) -> None:
        self._engine: str | None = None
        self._cm = None
        self._pw = None
        self._browser = None
        self._context = None
        self._unavailable = False

    def _ensure_context(self):
        if self._context is not None:
            return self._context
        if self._unavailable or not ENABLE_BROWSER_FALLBACK:
            return None

        # 1) Спроба запустити Camoufox (patched Firefox)
        try:
            from camoufox.sync_api import Camoufox

            cm = Camoufox(headless=True)
            browser = cm.__enter__()
            context = (
                browser.new_context(locale="hr-HR", viewport={"width": 1366, "height": 768})
                if hasattr(browser, "new_context")
                else browser
            )
            self._cm = cm
            self._browser = browser
            self._context = context
            self._engine = "camoufox"
            logging.info("Запущено антидетект-браузер Camoufox для обходу Cloudflare")
            return self._context
        except ImportError:
            pass
        except Exception as exc:
            logging.warning("Не вдалося запустити Camoufox (%s); пробуємо Patchright", exc)
            self.close()

        # 2) Спроба запустити Patchright (patched Chromium)
        try:
            from patchright.sync_api import sync_playwright

            pw = sync_playwright().start()
            browser = pw.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            context = browser.new_context(
                locale="hr-HR",
                viewport={"width": 1366, "height": 768},
            )
            self._pw = pw
            self._browser = browser
            self._context = context
            self._engine = "patchright"
            logging.info("Запущено антидетект-браузер Patchright для обходу Cloudflare")
            return self._context
        except ImportError:
            logging.warning("Ні camoufox, ні patchright не встановлені — браузерний фолбек недоступний")
        except Exception as exc:
            logging.warning("Не вдалося запустити Patchright: %s", exc)
            self.close()

        self._unavailable = True
        return None

    def fetch_html(self, url: str) -> str | None:
        if not ENABLE_BROWSER_FALLBACK or self._unavailable:
            return None
        if not time_budget_left():
            logging.warning("Пропускаємо браузерний фолбек для %s — вичерпано часовий бюджет запуску", url)
            return None

        context = self._ensure_context()
        if context is None:
            return None

        page = None
        try:
            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=BROWSER_FETCH_TIMEOUT_MS)
            status = response.status if response is not None else 200
            deadline = time.time() + BROWSER_CHALLENGE_WAIT_SECONDS
            html_text = ""

            while True:
                try:
                    html_text = page.content()
                except Exception:
                    # Під час редиректу після проходження JS-челенджу DOM тимчасово недоступний.
                    html_text = ""

                if html_text and len(html_text) > 1000 and not _is_cloudflare_challenge(html_text, status_code=200):
                    break
                if time.time() >= deadline:
                    break
                page.wait_for_timeout(1000)

            if not html_text or _is_cloudflare_challenge(html_text, status_code=200):
                logging.warning("Браузер (%s) не пройшов Cloudflare challenge для %s (HTTP %s)",
                                self._engine, url, status)
                return None

            logging.info("Сторінку отримано через %s: %s", self._engine, url)
            return html_text
        except Exception as exc:
            logging.warning("Помилка браузерного фолбеку (%s) для %s: %s", self._engine, url, exc)
            return None
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass

    def close(self) -> None:
        try:
            if self._context is not None and self._context is not self._browser:
                self._context.close()
        except Exception:
            pass
        try:
            if self._cm is not None:
                self._cm.__exit__(None, None, None)
            elif self._browser is not None:
                self._browser.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:
            pass
        self._context = None
        self._browser = None
        self._cm = None
        self._pw = None
        self._engine = None


_BROWSER_SESSION = _AntidetectBrowser()


def close_browser_session() -> None:
    _BROWSER_SESSION.close()
    _PAGE_HTML_CACHE.clear()


atexit.register(close_browser_session)


def fetch_page_html(url: str, scraper=None, timeout: int = 10) -> str | None:
    """Fetch article HTML with fallback cascade: cloudscraper -> curl_cffi -> camoufox/patchright."""
    cache_key = normalize_url(url)
    if cache_key in _PAGE_HTML_CACHE:
        return _PAGE_HTML_CACHE[cache_key]

    blocked = False
    if scraper is not None:
        try:
            resp = scraper.get(url, timeout=timeout)
            if resp.status_code == 200 and not _is_cloudflare_challenge(resp.text, resp.status_code, resp.headers):
                _PAGE_HTML_CACHE[cache_key] = resp.text
                return resp.text
            if _is_cloudflare_challenge(resp.text, resp.status_code, resp.headers):
                blocked = True
                logging.warning("HTTP %s (Cloudflare/challenge) під час завантаження %s — переходимо до фолбеку",
                                resp.status_code, url)
            else:
                logging.warning("HTTP %s під час завантаження статті %s", resp.status_code, url)
                return None
        except Exception as exc:
            blocked = True
            logging.warning("cloudscraper не зміг завантажити %s (%s) — переходимо до фолбеку", url, exc)
    else:
        blocked = True

    if blocked:
        html_text = _fetch_html_via_curl_cffi(url, timeout=max(timeout, 15))
        if html_text:
            _PAGE_HTML_CACHE[cache_key] = html_text
            return html_text

        html_text = _BROWSER_SESSION.fetch_html(url)
        if html_text:
            _PAGE_HTML_CACHE[cache_key] = html_text
            return html_text

    return None


# --- Фото зі сторінки статті (og:image), якщо в RSS картинки немає (як у молдовському боті) ---
_OG_META_RE = re.compile(
    r"<meta\b[^>]*?\b(?:property|name)\s*=\s*[\"'](?:og:image|og:image:url|twitter:image)[\"'][^>]*>", re.I)
_CONTENT_RE = re.compile(r"\bcontent\s*=\s*[\"']([^\"']+)[\"']", re.I)
UNSUPPORTED_IMAGE_FORMATS = (".webp", ".avif", ".svg")  # Telegram їх не приймає як фото


def find_og_image(page_html: str, page_url: str) -> str | None:
    """Main article image from meta og:image / twitter:image; skips unsupported formats and logos."""
    for tag in _OG_META_RE.findall((page_html or "")[:300000]):
        match = _CONTENT_RE.search(tag)
        if not match:
            continue
        url = urljoin(page_url, html.unescape(match.group(1).strip()))
        if not url.lower().startswith(("http://", "https://")):
            continue
        path = urlparse(url).path.lower()
        if path.endswith(UNSUPPORTED_IMAGE_FORMATS) or "logo" in path:
            continue
        return url
    return None


def fetch_og_image(scraper, page_url: str, timeout: int = 10) -> str | None:
    try:
        page_html = fetch_page_html(page_url, scraper=scraper, timeout=timeout)
        if not page_html:
            return None
        return find_og_image(page_html, page_url)
    except Exception as exc:
        logging.warning("og:image не отримано для %s: %s", page_url, exc)
        return None


def add_og_images(batch: list[dict], stats: dict | None) -> None:
    """Before translation (the photo changes the length limit): a photo from the article page
    for batch articles without a picture in RSS. Saved in the backlog item, so it is fetched once."""
    scraper = None
    for item in batch:
        if item.get("image_urls"):
            continue
        try:
            scraper = scraper or cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "mobile": False})
        except Exception:
            logging.exception("og:image: не вдалося створити scraper — публікуємо без фото зі сторінки")
            return
        og_image = fetch_og_image(scraper, item["url"])
        if not og_image:
            continue
        item["image_urls"] = [og_image]
        if stats is not None:
            stats["published"]["og_images_found"] = stats["published"].get("og_images_found", 0) + 1
        logging.info("Фото зі сторінки статті: %s -> %s", item["url"], og_image)


def extract_image_urls(entry) -> list[str]:
    urls = []
    unsupported = {".webp", ".avif", ".svg"}

    for media in entry.get("media_content", []) or []:
        url = media.get("url")
        if url and url not in urls and urlparse(url).path.lower().endswith(tuple(unsupported)) is False:
            urls.append(url)

    for enclosure in entry.get("enclosures", []) or []:
        if (enclosure.get("type", "").lower().startswith("image/")):
            url = enclosure.get("href") or enclosure.get("url")
            if url and url not in urls and urlparse(url).path.lower().endswith(tuple(unsupported)) is False:
                urls.append(url)

    return urls[:10]


# ---------------------------------------------------------------------------
# Article extraction and deterministic quality checks
# ---------------------------------------------------------------------------
def fetch_full_article_text(url: str, scraper) -> str | None:
    """Extract article paragraphs without deleting every div in the article body."""
    try:
        page_html = fetch_page_html(url, scraper=scraper, timeout=10)
        if not page_html:
            return None

        soup = BeautifulSoup(page_html, "html.parser")
        article_body = None
        host = urlparse(url).netloc.lower()

        if "slobodnadalmacija.hr" in host:
            article_body = soup.select_one(".itemFullText, .article-content")
        elif "zadarskilist.hr" in host or "novilist.hr" in host:  # статті Zadarski list — на novilist.hr
            article_body = soup.select_one(".article-body, article .content")
        elif "023.hr" in host:
            article_body = soup.select_one(".td-post-content")

        if article_body is None:
            article_body = soup.find("article") or soup.find("main")
        if article_body is None:
            article_body = soup.body
        if article_body is None:
            return None

        for unwanted in article_body.select(
            "script, style, nav, footer, aside, "
            ".related-news, .related, .recommendations, .ads, .ad, "
            ".comments, .social-share, .breadcrumb, .newsletter, .author-box"
        ):
            unwanted.decompose()

        paragraphs = []
        seen_paragraphs = set()
        for paragraph in article_body.find_all("p"):
            text = paragraph.get_text(" ", strip=True)
            if len(text) > 30 and text not in seen_paragraphs:
                paragraphs.append(text)
                seen_paragraphs.add(text)

        full_text = " ".join(paragraphs).strip()
        return full_text[:3500] if full_text else None
    except Exception:
        logging.exception("Не вдалося завантажити повний текст %s", url)
        return None


# R-11 (власник, 31.10.2026): «sport»/«спорт» — лише іменники (sport, sporta, sportaš…); прикметники
# sportska/sportsko («sportska dvorana», «sportsko igralište», «спортивний майданчик») більше не відсіюються
# кодом — спортивні новини все одно відкидає фільтр Gemini (КРОК 4.1).
SPORTS_PATTERN = re.compile(
    r"\b(?:sport(?:a|u|om|ovi|ova|ovima|aš\w*)?|šport(?:a|u|om|aš\w*)?|nogomet\w*|fudbal\w*|football\w*|"
    r"košark\w*|tenis\w*|utakmic\w*|meč\w*|turnir\w*|derbi\w*|"
    r"igrač\w*|igrači|футбол\w*|баскетбол\w*|спорт(?:у|ом|і)?|теніс\w*|"
    r"матч\w*|турнір\w*|спортсмен\w*)\b",
    re.IGNORECASE | re.UNICODE,
)
# R-11: лише явні рекламні позначки. Раніше oglas\w* ловив «oglasio se» (= «висловився»),
# promo\w* — «promocija knjige»; рекламу без позначок відкидає фільтр Gemini (КРОК 4.2).
AD_PATTERN = re.compile(
    r"\b(?:oglas|oglasi|mali\s+oglasi|sponzor\w*|promo|pr\s+članak|horoskop\w*|native\s+oglas\w*|"
    r"plaćeni\s+oglas\w*|nagradna\s+igra)\b",
    re.IGNORECASE | re.UNICODE,
)

# Keep every explicit exclusion from the original bot. These complement, rather than
# replace, the more general sport/ad patterns above.
LEGACY_UNWANTED_KEYWORDS = [
    "oglasi", "sponzorirani", "promo", "redikul", "horoskop", "plaćeni oglas",
    "nagradna igra", "native", "pr vijesti", "sport", "nogomet",
    "košarka", "tenis", "utakmica", "hnl", "liga prvaka", "derbi", "trener",
    "igrači", "kk zadar", "nk zadar", "prvenstvo", "turnir", "polufinale",
]  # R-11: прибрано "foto", "video" (позначки медіа в заголовках) і "bodovi" (штрафні бали водіїв)

def plain_text(value: str) -> str:
    return BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)


# R-21 (03.11): стоп-слова шукаються в заголовку, адресі й лише на початку опису (лід), а не в усьому
# тексті статті (до 3500 символів): 31.10–03.11 у 54 з 59 відсіяних новин слово було лише в тексті
# («Upravni odjel za kulturu i sport», «sportska dvorana»…), серед них новини Задару. Спорт і далі
# ловлять адреса /sport/, теги RSS і КРОК 4.1 промпту фільтра.
STOP_WORDS_DESCRIPTION_CHARS = 300


def quality_rejection_reason(title: str, description: str, url: str) -> str | None:
    """Why the code rejects an article (None = keep). Same rules and order as before;
    the reason only feeds the admin report («Відсіяно кодом: … (foto 5, sport 3)»)."""
    lowered_url = url.lower()
    unwanted_url_categories = ("/sport/", "/lifestyle/", "/magazin/")
    for category in unwanted_url_categories:
        if category in lowered_url:
            return f"URL {category}"

    text_to_check = f"{title} {plain_text(description)} {url}"
    stop_word_text = f"{title} {plain_text(description)[:STOP_WORDS_DESCRIPTION_CHARS]} {url}"
    for pattern in (SPORTS_PATTERN, AD_PATTERN):
        match = pattern.search(stop_word_text)
        if match:
            return match.group(0).casefold()
    normalized_text = stop_word_text.casefold()
    for keyword in LEGACY_UNWANTED_KEYWORDS:
        if re.search(rf"\b{re.escape(keyword.casefold())}\b", normalized_text, re.IGNORECASE | re.UNICODE):
            return keyword.casefold()
    if len(title.strip()) < 15 or len(text_to_check.strip()) < 20:
        return "короткий текст"
    if "!!!" in title or "???" in title:
        return "!!!/???"

    letters = [char for char in title if char.isalpha()]
    if letters and sum(char.isupper() for char in letters) / len(letters) > 0.4:
        return "КАПС у заголовку"
    return None


def is_quality_article(title: str, description: str, url: str) -> bool:
    return quality_rejection_reason(title, description, url) is None


CODE_REJECTION_EXAMPLES_LIMIT = 20  # скільки відсіяних кодом заголовків зберігати в analytics.json за запуск


def _count_code_rejection(stats: dict | None, reason: str, title: str = "") -> None:
    logging.info("Відсіяно кодом [%s]: %s", reason, title)
    if stats is not None:
        stats["funnel"]["rejected_by_keywords"] += 1
        by_rule = stats["funnel"].setdefault("rejected_by_rule", {})
        by_rule[reason] = by_rule.get(reason, 0) + 1
        examples = stats["funnel"].setdefault("rejected_by_code_examples", [])
        if len(examples) < CODE_REJECTION_EXAMPLES_LIMIT:
            examples.append(f"[{reason}] {title[:100]}")


# ---------------------------------------------------------------------------
# Gemini requests with structured response validation and controlled retries
# ---------------------------------------------------------------------------
def _exception_status_code(exc: Exception) -> int | None:
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    return None


def is_slow_gemini_failure(exc: Exception) -> bool:
    """Timeout or 504 DEADLINE_EXCEEDED: the model was silent for a long time — no retry on it."""
    if _exception_status_code(exc) == 504:
        return True
    text = str(exc).lower()
    return ("deadline" in text or "timed out" in text or "timeout" in text
            or "timeout" in type(exc).__name__.lower())


def is_transient_gemini_error(exc: Exception) -> bool:
    code = _exception_status_code(exc)
    if code == 429 or (code is not None and code >= 500):
        return True
    msg = str(exc).lower()
    return any(term in msg for term in (
        "timeout", "timed out", "temporarily unavailable", "connection reset",
        "connection error", "resource exhausted", "rate limit", "internal error",
        "service unavailable", "bad gateway", "deadline exceeded",
    ))


def is_location_error(exc: Exception) -> bool:
    """D-13: 400 FAILED_PRECONDITION «User location is not supported for the API use»."""
    return "location is not supported" in str(exc).lower()


def is_quota_error(exc: Exception) -> bool:
    return _exception_status_code(exc) == 429 or "RESOURCE_EXHAUSTED" in str(exc)


def classify_model_error(exc: Exception) -> str:
    """Type of a failed model call for the admin report:
    location | quota | deadline | unavailable | timeout | bad_response | error.
    «deadline» — 504 DEADLINE_EXCEEDED: the model kept us waiting and then refused (02.12: a run took
    100 s instead of 10 s, and the report showed it as an ordinary «503»)."""
    code = _exception_status_code(exc)
    text = str(exc).lower()
    if is_location_error(exc):
        return "location"
    if is_quota_error(exc):
        return "quota"
    if code == 504 or "deadline_exceeded" in text or "deadline exceeded" in text:
        return "deadline"
    if (code is not None and code >= 500) or "unavailable" in text or "high demand" in text:
        return "unavailable"
    if "timeout" in type(exc).__name__.lower() or "timed out" in text or "timeout" in text \
            or "deadline exceeded" in text:
        return "timeout"
    if isinstance(exc, ValueError):  # empty answer, invalid JSON / schema, ID mismatch
        return "bad_response"
    return "error"


def _record_model_attempt(stats: dict | None, task: str, model: str, outcome: str) -> None:
    if stats is not None:
        stats.setdefault("model_attempts", []).append({"task": task, "model": model, "outcome": outcome})


def _remap_translation_ids(ids: list[int], expected_ids: set[int],
                           id_aliases: dict[int, int] | None) -> list[int] | None:
    """Map wrong translation IDs back to batch IDs when it is unambiguous; otherwise None.

    Seen in production: the model returned the article number from the source URL
    (e.g. 1587601) instead of the batch ID 0.
    """
    if len(ids) != len(expected_ids):
        return None
    if len(expected_ids) == 1:
        # One article in the batch and one translation back: it can only be this article.
        return [next(iter(expected_ids))]
    aliases = id_aliases or {}
    mapped = [item_id if item_id in expected_ids else aliases.get(item_id) for item_id in ids]
    if None in mapped or len(set(mapped)) != len(mapped) or set(mapped) != expected_ids:
        return None
    return mapped


def _url_number_aliases(batch: list[dict]) -> dict[int, int]:
    """Numbers (>= 100) from article URL paths/queries that belong to exactly one batch article."""
    owners: dict[int, set[int]] = {}
    for idx, item in enumerate(batch):
        parsed = urlparse(str(item.get("url", "")))
        for number in {int(n) for n in re.findall(r"\d+", f"{parsed.path}?{parsed.query}")}:
            if number >= 100:
                owners.setdefault(number, set()).add(idx)
    return {number: next(iter(idxs)) for number, idxs in owners.items() if len(idxs) == 1}


def second_pass_allowed(cascade: list[str]) -> bool:
    """T-47 (R-37): one second pass per run, only if a model with quota is left and the pause still fits
    into RUN_TIME_BUDGET_SECONDS."""
    if SECOND_PASS_USED or all(model in EXHAUSTED_MODELS for model in cascade):
        return False
    return RUN_STARTED is None or \
        time.time() - RUN_STARTED + SECOND_PASS_PAUSE_SECONDS <= RUN_TIME_BUDGET_SECONDS


def _generate_structured_response(prompt: str, schema, stats: dict | None, operation: str,
                                  models: list[str] | None = None, task: str = "filter", **options):
    """The model cascade plus the second pass (T-47, R-37): when every model is unavailable, wait
    SECOND_PASS_PAUSE_SECONDS and go through the same cascade once more."""
    global SECOND_PASS_USED
    cascade = models if models is not None else FILTER_MODELS
    try:
        return _run_model_cascade(prompt, schema, stats, operation, models=cascade, task=task, **options)
    except GeminiRegionUnavailable:
        raise  # D-13: the runner's region does not change during the run
    except GeminiUnavailable as exc:
        if not second_pass_allowed(cascade):
            raise
        SECOND_PASS_USED = True
        logging.warning("%s — пауза %s с і друге коло каскаду", exc, SECOND_PASS_PAUSE_SECONDS)
    if stats is not None:
        stats["second_pass"] = {"task": task, "ok": False}
    time.sleep(SECOND_PASS_PAUSE_SECONDS)
    result = _run_model_cascade(prompt, schema, stats, operation, models=cascade, task=task, **options)
    if stats is not None:
        stats["second_pass"]["ok"] = True
    logging.info("%s: друге коло каскаду допомогло", operation)
    return result


def _run_model_cascade(prompt: str, schema, stats: dict | None, operation: str,
                       expected_ids: set[int] | None = None,
                       temperature: float = 0.0,
                       id_aliases: dict[int, int] | None = None,
                       models: list[str] | None = None,
                       task: str = "filter",
                       system_instruction: str | None = None):
    if client is None:
        raise RuntimeError("Gemini-клієнт не ініціалізований")

    cascade = models if models is not None else FILTER_MODELS
    available = [model for model in cascade if model not in EXHAUSTED_MODELS]
    if not available:
        raise GeminiUnavailable(
            f"{operation}: квоту вичерпано для всіх моделей каскаду ({', '.join(cascade)})"
        )

    # T-36 (R-30): only the filter passes rules as system_instruction; translation does not
    # (R-31: its rules stay in the prompt). Gemma 4 accepts system_instruction — checked 15.12 (T-40).
    extra_config = {"system_instruction": system_instruction} if system_instruction else {}

    last_error = None
    outcomes: list[str] = []
    outcomes_by_model: dict[str, set[str]] = {}
    for model_name in available:
        if SECOND_PASS_USED and not time_budget_left():
            # T-47: after the 3-minute pause the remaining models could run past the job limit (20 min).
            raise GeminiUnavailable(
                f"{operation}: Gemini недоступний — запуск триває понад {RUN_TIME_BUDGET_SECONDS // 60} хв, "
                f"решту моделей не пробуємо"
            ) from last_error
        # Retry a transient failure once per model; otherwise move to fallback model.
        # Exhausted quota (429) is not retried: the model is skipped until the end of the run.
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=temperature,  # Повернено жорстку температуру для зменшення галюцинацій
                        response_mime_type="application/json",
                        response_schema=schema,
                        safety_settings=[
                            types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_NONE"),
                            types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE"),
                            types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_NONE"),
                            types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_NONE"),
                        ],
                        **extra_config,
                    ),
                )
                if not response or not getattr(response, "text", None):
                    raise ValueError(f"Gemini повернув порожню відповідь ({model_name})")

                parsed = schema.model_validate_json(response.text)
                if expected_ids is not None:
                    ids = [item.id for item in parsed.translations]
                    if len(ids) != len(set(ids)) or set(ids) != expected_ids:
                        remapped = _remap_translation_ids(ids, expected_ids, id_aliases)
                        if remapped is None:
                            if len(ids) != len(set(ids)):
                                raise TranslationIdMismatch("Gemini повернув повторювані ID перекладів")
                            raise TranslationIdMismatch(
                                f"Невідповідність ID перекладів: очікували {sorted(expected_ids)}, "
                                f"отримали {sorted(ids)}"
                            )
                        for item, new_id in zip(parsed.translations, remapped):
                            item.id = new_id
                        logging.warning(
                            "%s: модель %s повернула ID %s замість %s; зіставлено однозначно: %s",
                            operation, model_name, ids, sorted(expected_ids), remapped,
                        )

                if stats is not None:
                    stats["models_used"][model_name] = stats["models_used"].get(model_name, 0) + 1
                    stats.setdefault("models_by_task", {})[task] = model_name
                _record_model_attempt(stats, task, model_name, "ok")
                logging.info("Gemini %s: успішна структурована відповідь", model_name)
                return parsed

            except Exception as exc:
                last_error = exc
                outcomes.append(classify_model_error(exc))
                outcomes_by_model.setdefault(model_name, set()).add(outcomes[-1])
                _record_model_attempt(stats, task, model_name, outcomes[-1])
                if stats is not None:
                    stats["gemini_retries"] += 1
                logging.warning(
                    "%s: модель %s, спроба %s не вдалася: %s",
                    operation, model_name, attempt + 1, exc,
                )
                if is_location_error(exc):
                    # D-13: the region of the runner, not the model — the rest of the cascade
                    # would get the same 400, so stop here.
                    raise GeminiRegionUnavailable(
                        f"{operation}: Gemini API недоступний з регіону раннера GitHub ({model_name})"
                    ) from exc
                if is_quota_error(exc):
                    EXHAUSTED_MODELS.add(model_name)
                    logging.warning("%s: квоту моделі %s вичерпано — до кінця запуску не використовуємо",
                                    operation, model_name)
                    break
                # A wrong-ID answer or a network glitch (connection reset) is worth one more try on
                # the same model before the fallback. A 5xx (503 «high demand») is not (R-19): the
                # retry helped 7 times out of 53 (31.10–03.11) and each one costs a request of the
                # daily quota. A timeout / 504 is not either: the model already kept us waiting for
                # up to GEMINI_TIMEOUT_MS. In both cases we go to the next model at once.
                should_retry_same_model = (
                    attempt == 0 and not is_slow_gemini_failure(exc)
                    and classify_model_error(exc) != "unavailable"
                    and (is_transient_gemini_error(exc) or isinstance(exc, TranslationIdMismatch))
                )
                if should_retry_same_model:
                    time.sleep(3)
                    continue
                break
        logging.warning("%s: переходимо до резервної моделі після помилки %s", operation, model_name)

    if outcomes and set(outcomes) <= MODEL_FAILURE_OUTCOMES:
        # R-22: every model was unavailable (503 / 504 / timeout / quota) — Google's side.
        raise GeminiUnavailable(
            f"{operation}: Gemini недоступний — усі моделі каскаду ({', '.join(available)}) "
            f"відповіли 503 / 504 / таймаутом / квотою"
        ) from last_error
    if is_mixed_outage(cascade, outcomes_by_model):
        raise GeminiUnavailable(
            f"{operation}: Gemini недоступний — одна модель дала некоректну відповідь, решта каскаду "
            f"({', '.join(cascade)}) — 503 / 504 / таймаут / квота"
        ) from last_error
    raise RuntimeError(f"Усі моделі Gemini не змогли виконати операцію {operation}") from last_error


def is_mixed_outage(cascade: list[str], outcomes_by_model: dict[str, set[str]]) -> bool:
    """D-41 (R-33): exactly one model gave a bad answer and every other model was unavailable.

    14.12: Gemma returned a bad answer, the other three — 503; the run was red and the three articles got
    a translation failure, though there was no model left to retry with. Two or more models with a bad
    answer are still a real error: then the request or the article is the likely cause. A model missing
    from outcomes_by_model was skipped because its quota had run out — it counts as unavailable."""
    bad = [model for model, outcomes in outcomes_by_model.items() if not outcomes <= MODEL_FAILURE_OUTCOMES]
    return len(bad) == 1 and len(set(cascade)) > 1 \
        and outcomes_by_model[bad[0]] <= MODEL_FAILURE_OUTCOMES | {"bad_response"}


def root_events_by_id(roots: list[RootEvent], candidate_ids: set[int]) -> dict[int, str]:
    """T-36 (R-30): {candidate id: root event}; unknown IDs and empty roots are dropped, first wins."""
    result: dict[int, str] = {}
    for item in roots or []:
        text = " ".join((item.root_event or "").split())
        if item.id in candidate_ids and text and item.id not in result:
            result[item.id] = text
    return result


def call_gemini_json(prompt: str, stats: dict | None = None,
                     system_instruction: str | None = None) -> NewsFilterResponse:
    return _generate_structured_response(prompt, NewsFilterResponse, stats, "фільтрація новин", temperature=0.0,
                                         models=FILTER_MODELS, task="filter",
                                         system_instruction=system_instruction)


HOMOGLYPHS = {
    "ά": "а", "α": "а", "ό": "о", "ο": "о",
    "έ": "е", "ε": "е", "ί": "і", "ι": "і",
    "ή": "и", "η": "и", "ν": "н", "Ν": "Н",
    "ב": "б", "ب": "б", "є́": "є", "і́": "і",
}


def clean_generated_field(value: str) -> str:
    """Restore the original Unicode/ellipsis cleanup, applied to fields, not raw JSON."""
    cleaned = str(value or "").replace("\u0301", "")
    # L7: the single-character ellipsis «…» is cleaned the same way as «...»
    cleaned = cleaned.replace("[...]", ".").replace("[…]", ".").replace("...", ".").replace("…", ".")
    for bad_char, good_char in HOMOGLYPHS.items():
        cleaned = cleaned.replace(bad_char, good_char)
    return cleaned


def generate_news_texts_json(prompt: str, expected_ids: set[int], stats: dict | None = None,
                             id_aliases: dict[int, int] | None = None) -> list[dict]:
    # The original translation operation used temperature=0.1; models — TRANSLATE_MODELS cascade,
    # with the model shared with the filter moved to the end once its daily budget is spent (R-16).
    try:
        cascade = translate_cascade_with_budget(stats, load_analytics())
    except Exception:
        logging.exception("Не вдалося застосувати денний бюджет моделей перекладу")
        cascade = list(TRANSLATE_MODELS)
    result = _generate_structured_response(
        prompt, TranslationResponse, stats, "переклад новин",
        expected_ids=expected_ids, temperature=0.1, id_aliases=id_aliases,
        models=cascade, task="translate",
    )
    translations = [item.model_dump() for item in result.translations]
    for item in translations:
        for key in ("title", "content", "hashtags"):
            item[key] = clean_generated_field(item.get(key, ""))
    return translations


# ---------------------------------------------------------------------------
# Editorial filter: fail closed and validate the entire response partition
# ---------------------------------------------------------------------------
def _shorten_for_filter(text: str, limit: int = FILTER_DESCRIPTION_CHARS) -> str:
    """L5: only the beginning of the description goes to the filter (word boundary)."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit * 0.6 else cut).rstrip(" ,;:") + " …"


def deduplicate_news(articles: list[dict], history_titles: list[str] | None = None,
                     stats: dict | None = None) -> tuple[list[dict], list[dict]]:
    if not articles:
        return [], []

    recent_history = history_titles[-75:] if history_titles else []
    prompt_data = [
        {"id": idx, "title": article["title"],
         "description": _shorten_for_filter(plain_text(article.get("description", "")))}
        for idx, article in enumerate(articles)
    ]
    candidates_log = "\n".join(f"[{item['id']}] {item['title']}" for item in prompt_data)
    logging.info("Кандидати на редакційну фільтрацію (%s):\n%s", len(prompt_data), candidates_log)

    # T-36 (R-30): rules go to system_instruction, data (candidates, history) — to contents.
    system_prompt = """Ти — професійний та прагматичний головний редактор Telegram-каналу для української діаспори, яка проживає в Хорватії (з особливим фокусом на місто Задар). Твоя мета — дати читачам максимально повну та корисну картину дня, відсікаючи інформаційне сміття.

    АЛГОРИТМ ВІДБОРУ (Оцінюй кожну новину за цими кроками у заданому порядку):

    КРОК 1. ІДЕНТИФІКАЦІЯ "КОРЕНЕВОЇ ПОДІЇ":
    Визначай "корінь" кожної новини (головну фізичну подію: ХТО, ЩО і ДЕ) і записуй його в масив "roots".

    КРОК 2. КЛАСТЕРИЗАЦІЯ ДУБЛІВ:
    Якщо кілька новин стосуються однієї кореневої події (навіть якщо це нові деталі чи реакції), збери їх у кластер. Залиш тільки один ID (найбільш загальну і повну статтю). Інші дублікати — відхиляй.

    КРОК 3. ФІЛЬТР ІСТОРІЇ ТА ВАЖЛИВІ ОНОВЛЕННЯ:
    Порівняй кандидатів зі списком <HISTORY>.
- Якщо новина є просто переказом події з HISTORY або містить дрібні, несуттєві коментарі — відхиляй.
- ІНШЕ ДЖЕРЕЛО — ТА САМА ПОДІЯ: якщо в HISTORY вже є новина про ту саму кореневу подію (ті самі ХТО, ЩО і ДЕ), а кандидат — з іншого сайту й з іншим заголовком, це дубль. Відхиляй як «Вже публікувалось».
- Залишай як оновлення лише нові факти або рішення: зросла кількість жертв, затримано підозрюваного, ухвалено закон чи рішення, влада оголосила конкретні заходи (виплати, заборони, евакуацію). Заяви, оцінки й коментарі політиків, партій та експертів без нових рішень — «Вже публікувалось».
- Такі новини-оновлення, крім "keep", додавай також у масив "updates".

    КРОК 4. СТОП-ТЕМИ:
    УВАГА: пункти 4.1, 4.2, 4.3 і 4.5 мають пріоритет над КРОКОМ 5, навіть якщо в новині згадано Задар чи Україну. Пункт 4.4 (геоблок) не стосується подій в Україні та війни в Україні.
1. СПОРТ: Будь-які матчі (зокрема баскетбольний клуб Задар), турніри, результати, дербі, спортсмени, тайми.
2. РЕКЛАМА: Спонсорські матеріали, промо-акції, розіграші.
3. ПОБУТ ЧУЖИХ МІСТ: Ремонти доріг, відключення води, локальні затори, страйки комунальників, дрібні ДТП у Загребі, Спліті, Рієці чи будь-якому іншому місті, ОКРІМ Задара. Виняток — великі концерти й фестивалі загальнонаціонального рівня (див. КРОК 5.2).
4. ІНШІ КРАЇНИ (ГЕОБЛОК): Будь-які події за межами Хорватії та України (навіть масові вбивства, теракти, вибори, катастрофи чи великий кримінал у Польщі, США, Франції тощо), якщо вони прямо не стосуються українських біженців або українців. УВАГА: події В УКРАЇНІ (Київ, фронт, будь-яке українське місто) і події за кордоном, що прямо стосуються війни в Україні (мирні переговори, санкції, допомога Україні), — це НЕ геоблок: оцінюй їх за КРОКОМ 5.3.
5. СВІТОВИЙ ШУМ: Абстрактна наука, поради дієтологів, рецепти, естрада й плітки про знаменитостей, гороскопи.

    КРОК 5. ТЕМАТИКА (ЩО ЗАЛИШИТИ):
1. ЗАДАР (Пріоритет №1): Побут, перекриття вулиць, тарифи, ремонти, відключення світла/води, погода, місцевий кримінал, рішення міста і жупанії, культурні події (концерти, виставки, вистави, фестивалі).
2. ХОРВАТІЯ (Національний рівень): Важливі події всієї країни — великий кримінал, політика, економіка. Межа: великий кримінал, політичні рішення, ціни й закони для всієї країни — залишай, навіть якщо подія в Спліті чи Загребі; ремонт школи, відключення води чи місцевий конфлікт в іншому місті — це КРОК 4.3, відхиляй. Також залишай практичне для всіх жителів Хорватії: нові закони й правила, зарплати, пенсії й виплати, ціни й тарифи, медицина (HZZO), відкликання товарів, шахрайства, штормові попередження й метеоалярм для Далмації — навіть якщо в новині згадане інше місто. Великі концерти й фестивалі загальнонаціонального рівня в будь-якому місті (зірки, зали на кілька тисяч) — залишай; локальні виставки, вистави й презентації інших міст — відхиляй.
3. УКРАЇНА ТА УКРАЇНСЬКІ БІЖЕНЦІ: Головні події в Україні (війна, енергетика, економіка, життя, політика, технології, оборона), рішення ЄС (Директива 2001/55), виплати українським біженцям.

    КРОК 6. ФІНАЛЬНИЙ ФІЛЬТР:
    Якщо новина не підпадає під жодну з категорій КРОКУ 5 — відхиляй її. Ніяких винятків для "цікавих світових новин".
    Якщо сумніваєшся: новину Задару чи Задарської жупанії — залишай; новину з іншого міста чи країни — відхиляй.

ПРИКЛАДИ РІШЕНЬ:
- «Ukrajina istražuje optužbe o zlostavljanju ročnika» → keep (5.3).
- «Crna Gora potpisuje pristupni ugovor s EU» → «Геоблок»: побіжна згадка України новину не рятує.
- Виставка в Кнежевій палаті (Задар) → keep (5.1).
- Студентська погодинна ставка, відкликання товару → keep (5.2, практичне).
- Бійка на Релї з іншого сайту, коли перша новина вже є в HISTORY → «Вже публікувалось».

Поверни результат у форматі валідного JSON-об'єкта з чотирма ключами:
    1. "roots": масив об'єктів для кожного кандидата (КРОК 1), заповнюй його першим:
       - "id": номер новини,
       - "root_event": корінь новини у форматі «ХТО — ЩО — ДЕ».
    2. "keep": масив ID новин, які треба залишити (наприклад, [0, 2]).
    3. "rejected": масив об'єктів для відхилених новин, де кожен містить:
       - "id": номер новини,
       - "entities_found": масив з 3-5 ключових сутностей (фігуранти, компанії, локації) в оригінальному написанні латиницею,
       - "reason": рівно одна категорія з переліку, інших значень не буває:
         "Дубль" — дублікат іншого кандидата (КРОК 2);
         "Вже публікувалось" — подія вже є в HISTORY або це реакція/коментар до неї (КРОК 3);
         "Спорт", "Реклама", "Побут інших міст", "Геоблок", "Світовий шум" — стоп-теми (КРОК 4);
         "Не за тематикою" — не підпадає під жодну тему КРОКУ 5 (КРОК 6),
       - "detail": коротке пояснення українською до 10 слів (наприклад, місто чи подія) або порожній рядок.
    4. "updates": масив ID з "keep", які є суттєвим оновленням події з HISTORY (КРОК 3). Якщо таких немає — [].
Кожен ID з CANDIDATES має бути рівно в одному з масивів "keep" або "rejected" — жодного пропущеного чи повтореного ID.
"""
    prompt = f"""<CANDIDATES>
{json.dumps(prompt_data, ensure_ascii=False, indent=2)}
</CANDIDATES>

<HISTORY>
{json.dumps(recent_history, ensure_ascii=False, indent=2)}
</HISTORY>
"""

    try:
        result = call_gemini_json(prompt, stats, system_instruction=system_prompt)
        candidate_ids = set(range(len(articles)))
        keep_ids = result.keep
        rejected_ids = [item.id for item in result.rejected]

        if len(keep_ids) != len(set(keep_ids)):
            raise ValueError("Gemini повернув повторювані ID у keep")
        if len(rejected_ids) != len(set(rejected_ids)):
            raise ValueError("Gemini повернув повторювані ID у rejected")
        if not set(keep_ids).issubset(candidate_ids) or not set(rejected_ids).issubset(candidate_ids):
            raise ValueError("Gemini повернув ID поза діапазоном кандидатів")
        if set(keep_ids).intersection(rejected_ids):
            raise ValueError("Один ID одночасно присутній у keep та rejected")
        if not keep_ids and not rejected_ids:
            raise ValueError("Gemini не класифікував жодного кандидата; беклог не змінюємо")
        unclassified_ids = candidate_ids - set(keep_ids) - set(rejected_ids)
        if unclassified_ids:
            # L4: not a reason to stop the whole run — these articles simply stay in the backlog
            # (neither kept nor rejected) and go to the filter again next run.
            logging.warning(
                "Gemini не класифікував %s з %s кандидатів — вони лишаються в черзі: %s",
                len(unclassified_ids), len(articles),
                "; ".join(articles[idx]["title"][:70] for idx in sorted(unclassified_ids)),
            )

        # L6 (R-12): the filter sees HISTORY, so it decides what is an update; code adds the prefix.
        update_ids = set(result.updates or [])
        ignored_updates = update_ids - set(keep_ids)
        if ignored_updates:
            logging.warning("Gemini позначив як оновлення ID поза keep — ігноруємо: %s",
                            sorted(ignored_updates))
        update_ids -= ignored_updates
        for idx in keep_ids:
            if idx in update_ids:
                articles[idx]["is_update"] = True
            else:
                articles[idx].pop("is_update", None)

        # T-36 (R-30): root events are informational — a missing or partial "roots" never stops the run.
        root_events = root_events_by_id(result.roots, candidate_ids)
        if len(root_events) < len(candidate_ids):
            logging.info("Gemini повернув корінь для %s з %s кандидатів", len(root_events), len(candidate_ids))
        for idx, root in sorted(root_events.items()):
            logging.info("Корінь [%s]: %s | %s", idx, root, articles[idx]["title"][:70])

        filtered = [articles[idx] for idx in keep_ids]
        rejected = [{**item.model_dump(), "root_event": root_events.get(item.id, "")}
                    for item in result.rejected]
        rejection_log = []
        for rejected_item in result.rejected:
            title = articles[rejected_item.id]["title"]
            entities = ", ".join(rejected_item.entities_found)
            detail = f" ({rejected_item.detail[:80]})" if rejected_item.detail else ""
            rejection_log.append(
                f"• {title[:70]} → {rejected_item.reason}{detail} | Сутності: {entities[:160]}"
            )
        if stats is not None:
            stats["funnel"]["rejection_reasons_list"] = rejection_log
            stats["funnel"]["unclassified_by_ai"] = len(unclassified_ids)
            by_reason = stats["funnel"].setdefault("rejected_by_reason", {})
            for rejected_item in result.rejected:
                by_reason[rejected_item.reason] = by_reason.get(rejected_item.reason, 0) + 1
            stats["funnel"]["updates_marked"] = len(update_ids)
        logging.info("Gemini залишив %s з %s кандидатів", len(filtered), len(articles))
        for rejected_item in result.rejected:
            title = articles[rejected_item.id]["title"]
            entities = ", ".join(rejected_item.entities_found)
            reason = rejected_item.reason
            logging.info(
                "Відхилено Gemini | ID=%s | причина=%s | пояснення=%s | сутності=%s | заголовок=%s",
                rejected_item.id, reason, rejected_item.detail, entities, title,
            )
        for idx in sorted(update_ids):
            logging.info("Позначено як оновлення: %s", articles[idx]["title"])
        return filtered, rejected

    except GeminiUnavailable:
        raise  # D-13, R-22: not a filter failure — the backlog is unchanged, main() keeps the run green
    except Exception as exc:
        logging.exception("Критична помилка редакційної фільтрації; публікацію зупинено")
        send_alert_to_admin(f"Gemini/валідація фільтрації не спрацювала. Беклог збережено. Помилка: {exc}")
        raise RuntimeError("News filtering failed; backlog left unchanged") from exc


# ---------------------------------------------------------------------------
# Translation validation and Telegram delivery
# ---------------------------------------------------------------------------
class AllowedHTMLValidator(HTMLParser):
    ALLOWED = {"b", "i", "u", "s"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.errors = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.ALLOWED:
            self.errors.append(f"Заборонений тег <{tag}>")
            return

        if attrs:
            self.errors.append(f"Тег <{tag}> має атрибути")
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag not in self.ALLOWED:
            self.errors.append(f"Заборонений закривальний тег </{tag}>")
        elif not self.stack or self.stack[-1] != tag:
            self.errors.append(f"Неправильна вкладеність </{tag}>")
        else:
            self.stack.pop()

    def handle_startendtag(self, tag, attrs):
        self.errors.append(f"Непідтримуваний самозакривальний тег <{tag}/>")

    def error(self, message):
        self.errors.append(message)


def normalize_translation_html(content: str) -> str:
    """Normalize common Gemini HTML variants while preserving the allow-list."""
    content = str(content or "")
    content = re.sub(r"(?i)<\s*br\s*/?\s*>", "\n", content)
    content = re.sub(r"(?i)<\s*/?\s*(?:p|div)\b[^>]*>", "\n\n", content)
    content = re.sub(r"(?i)<\s*strong\b[^>]*>", "<b>", content)
    content = re.sub(r"(?i)</\s*strong\s*>", "</b>", content)
    content = re.sub(r"(?i)<\s*em\b[^>]*>", "<i>", content)
    content = re.sub(r"(?i)</\s*em\s*>", "</i>", content)
    content = re.sub(r"(?i)<\s*/?\s*(?:ul|ol)\b[^>]*>", "\n", content)
    content = re.sub(r"(?i)<\s*li\b[^>]*>", "• ", content)
    content = re.sub(r"(?i)</\s*li\s*>", "\n", content)
    content = re.sub(r"(?i)</?\s*span\b[^>]*>", "", content)
    content = re.sub(
        r"(?i)<\s*(b|i|u|s)\b[^>]*>",
        lambda m: f"<{m.group(1).lower()}>", content,
    )
    content = re.sub(
        r"(?i)</\s*(b|i|u|s)\s*>",
        lambda m: f"</{m.group(1).lower()}>", content,
    )
    return re.sub(r"\n{3,}", "\n\n", content).strip()


def html_fragment_is_valid(fragment: str) -> bool:
    parser = AllowedHTMLValidator()
    try:
        parser.feed(fragment or "")
        parser.close()
        if parser.stack:
            parser.errors.append(f"Незакриті теги: {', '.join(parser.stack)}")
        if parser.errors:
            logging.warning("Деталі помилки HTML: %s", "; ".join(parser.errors[:10]))
            return False
        return True
    except Exception as exc:
        logging.warning("HTML-парсер завершився помилкою: %s", exc)
        return False


_HTML_TAG_RE = re.compile(r"<\s*(/?)\s*([A-Za-z][A-Za-z0-9-]*)\b[^<>]*?/?\s*>")
_HTML_BAD_AMP_RE = re.compile(r"&(?!(?:lt|gt|amp|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def sanitize_translation_html(content: str) -> str:
    """T-22 (as sanitize_telegram_html in the Moldovan bot): repair the HTML of a translation
    instead of rejecting it. Allowed tags b, i, u, s (attributes dropped); any other tag is
    removed but its text is kept; stray «<», «>», «&» are escaped; a closing tag without a pair
    is dropped; unclosed tags are closed in the right order. Idempotent."""
    text = _HTML_BAD_AMP_RE.sub("&amp;", str(content or ""))
    out, stack, pos = [], [], 0
    for match in _HTML_TAG_RE.finditer(text):
        out.append(text[pos:match.start()].replace("<", "&lt;").replace(">", "&gt;"))
        pos = match.end()
        closing, name = match.group(1) == "/", match.group(2).lower()
        if name not in AllowedHTMLValidator.ALLOWED:
            continue
        if not closing:
            stack.append(name)
            out.append(f"<{name}>")
        elif name in stack:
            while stack:  # close everything opened inside it as well (correct nesting)
                top = stack.pop()
                out.append(f"</{top}>")
                if top == name:
                    break
    out.append(text[pos:].replace("<", "&lt;").replace(">", "&gt;"))
    out.extend(f"</{tag}>" for tag in reversed(stack))
    return "".join(out).strip()


def record_translation_failure(article: dict, reason: str) -> None:
    failures = int(article.get("translation_failures", 0)) + 1
    article["translation_failures"] = failures
    article["retry_after"] = time.time() + min(RETRY_COOLDOWN_SECONDS * failures, 6 * 60 * 60)
    article["last_translation_error"] = reason[:300]
    logging.warning("Статтю відкладено до повторної спроби (%s/%s): %s", failures,
                    MAX_TRANSLATION_FAILURES, article.get("title", "Без заголовка"))
    if failures >= MAX_TRANSLATION_FAILURES:
        send_alert_to_admin(
            f"Стаття повторно не проходить переклад/валідацію ({failures} спроб): "
            f"{article.get('title', 'Без заголовка')}. Залишена в беклозі."
        )


def _latinize_first_hashtag(hashtags: str) -> str:
    """L1: «#Korčula #Суспільство» -> «#Korcula #Суспільство». Only a Latin first hashtag with
    diacritics is changed; Cyrillic or other tags are left as they are (and fail validation as before)."""
    match = re.search(r"(?<!\w)#[\w]+", hashtags or "", flags=re.UNICODE)
    if not match:
        return hashtags
    tag = match.group(0)
    plain = unicodedata.normalize("NFKD", tag.replace("đ", "d").replace("Đ", "D"))
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    if plain == tag or not re.fullmatch(r"#[A-Za-z][A-Za-z0-9_]*", plain):
        return hashtags
    logging.info("Перший хештег %s -> %s (без діакритики)", tag, plain)
    return hashtags[:match.start()] + plain + hashtags[match.end():]


# R-24 (05.11): літери, дозволені в перекладі, — латиниця й кирилиця (+ апостроф-модифікатор,
# µ, ª/º). Слово іншим алфавітом (4.11 lite написала «із چهارма» — перське «чотири») — переклад
# відхиляється, новина лишається в черзі на повторний переклад. Окремі грецькі/івритські/арабські
# літери-двійники до цього замінює HOMOGLYPHS у clean_generated_field().
ALLOWED_LETTER_PREFIXES = ("LATIN ", "CYRILLIC ", "MODIFIER LETTER ")
ALLOWED_OTHER_LETTERS = {"µ", "ª", "º"}


# T-37 (R-31): the translation prompt has a made-up example (a street «Ante Zelvika» that does not exist
# in Zadar). If the model returns the example as a real translation, strict validation rejects it.
PROMPT_EXAMPLE_MARKERS = ("zelvik", "зелвік", "зельвік", "зелвик", "зельвик")


def prompt_example_leaked(text: str) -> bool:
    """T-37 (R-31): the text contains the made-up example from the translation prompt."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in PROMPT_EXAMPLE_MARKERS)


def foreign_script_words(text: str, limit: int = 3) -> list[str]:
    """Words of the text with letters outside Latin/Cyrillic (R-24), at most `limit`."""
    found = []
    for word in re.findall(r"\S+", text or ""):
        if any(ch.isalpha() and ch not in ALLOWED_OTHER_LETTERS
               and not unicodedata.name(ch, "").startswith(ALLOWED_LETTER_PREFIXES) for ch in word):
            found.append(word)
            if len(found) >= limit:
                break
    return found


def validate_translation_strict(translation: dict, original_article: dict) -> bool:
    title = str(translation.get("title", "")).strip()
    content = normalize_translation_html(translation.get("content", ""))
    translation["content"] = content
    hashtags = str(translation.get("hashtags", "")).strip()

    if not title or not content or not hashtags:
        logging.warning("Переклад %s має порожнє поле", translation.get("id"))
        return False
    if re.search(r"</?\w+[^>]*>", title):
        # T-22: the title is wrapped in <b> by the code — tags from the model are removed, not rejected.
        title = re.sub(r"<[^>]*>", "", title).strip()
        translation["title"] = title
        logging.warning("Заголовок %s містив HTML-теги — прибрано", translation.get("id"))
        if not title:
            return False
    if not html_fragment_is_valid(content):
        # T-22: repair instead of rejecting (an unclosed <b> used to cost a whole article).
        fixed = sanitize_translation_html(content)
        if not fixed or not html_fragment_is_valid(fixed):
            logging.warning("Переклад %s містить некоректний HTML, який не вдалося виправити",
                            translation.get("id"))
            return False
        logging.warning("HTML перекладу %s виправлено автоматично (sanitize_translation_html)",
                        translation.get("id"))
        content = fixed
        translation["content"] = content

    content_plain = plain_text(content)
    foreign = foreign_script_words(f"{title} {content_plain} {hashtags}")
    if foreign:
        translation["rejection_reason"] = f"чужий алфавіт: {' '.join(foreign)}"
        logging.warning("Переклад %s містить слова чужим алфавітом: %s — перекладемо повторно",
                        translation.get("id"), " ".join(foreign))
        return False
    if prompt_example_leaked(f"{title} {content_plain} {hashtags}"):
        translation["rejection_reason"] = "текст зразка з промпту"
        logging.warning("Переклад %s повторює вигаданий зразок з промпту — перекладемо повторно",
                        translation.get("id"))
        return False
    # R-22: like the scraper's stop-words (R-21) — the source title + lead and the translated title +
    # first 300 characters, not the whole article («ministar turizma i sporta», «afera „Sport i glazba“»
    # kept articles stuck in the backlog after the filter had approved them, 04.11).
    lead_chars = STOP_WORDS_DESCRIPTION_CHARS
    source_text = (f"{original_article.get('title', '')} "
                   f"{plain_text(original_article.get('description', ''))[:lead_chars]}")
    sports_text = f"{source_text} {title}\n{content_plain[:lead_chars]} {hashtags}"
    if SPORTS_PATTERN.search(sports_text):
        logging.warning("Статтю %s заблоковано через спортивну тематику", translation.get("id"))
        return False

    if AD_PATTERN.search(source_text):
        logging.warning("Статтю %s заблоковано як імовірну рекламу", translation.get("id"))
        return False

    hashtags = _latinize_first_hashtag(hashtags)
    translation["hashtags"] = hashtags
    hashtag_list = re.findall(r"(?<!\w)#[\w]+", hashtags, flags=re.UNICODE)
    if not 2 <= len(hashtag_list) <= 3:
        logging.warning("Переклад %s має містити 2-3 хештеги", translation.get("id"))
        return False
    # First hashtag is the geographic one and must use Latin script.
    if not re.fullmatch(r"#[A-Za-z][A-Za-z0-9_]*", hashtag_list[0]):
        logging.warning("Перший хештег перекладу %s має бути географічним і латиницею", translation.get("id"))
        return False
    if re.search(r"#(?:sport|спорт|football|nogomet|košarka|футбол|баскетбол)\w*\b", hashtags, re.IGNORECASE):
        logging.warning("Переклад %s має спортивний хештег", translation.get("id"))
        return False

    # L3: a long translation is no longer rejected — send_to_telegram() trims it safely to the
    # Telegram limit (1024 with a photo / 4096), keeps the hashtags and adds «Повні деталі… 👇».
    image_urls = original_article.get("image_urls") or original_article.get("image_url")
    max_visible_chars = 800 if image_urls else 2500
    visible_length = len(title) + 2 + len(content_plain) + 2 + len(hashtags)
    if visible_length > max_visible_chars:
        logging.info(
            "Переклад %s довший за рекомендований (%s символів, ліміт %s) — буде обрізано при відправці",
            translation.get("id"), visible_length, max_visible_chars,
        )
    return True


def _telegram_retry_predicate(exc: Exception) -> bool:
    if isinstance(exc, requests.exceptions.RequestException):
        return True
    if isinstance(exc, TelegramAPIError):
        return exc.error_code == 429 or exc.error_code >= 500
    return False


def _telegram_wait(retry_state) -> float:
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    if isinstance(exc, TelegramAPIError) and exc.retry_after:
        return min(max(float(exc.retry_after), 1.0), 120.0)
    return wait_exponential(multiplier=2, min=3, max=30)(retry_state)


def _response_to_telegram_result(resp):
    try:
        data = resp.json()
    except ValueError as exc:
        raise TelegramAPIError(resp.status_code, f"Некоректна JSON-відповідь: {resp.text[:500]}") from exc

    if resp.status_code != 200 or not data.get("ok"):
        code = data.get("error_code") or resp.status_code
        description = data.get("description", resp.text[:500])
        retry_after = (data.get("parameters") or {}).get("retry_after")
        raise TelegramAPIError(int(code), str(description), retry_after=retry_after)
    return data.get("result")


def handle_telegram_html_error(api_url: str, payload: dict):
    """Retry a malformed HTML message as plain text; verify Telegram's JSON `ok`."""
    logging.warning("Помилка HTML-розмітки Telegram; повторюємо без HTML")

    def strip_html(text: str) -> str:
        # HTML-unescape after stripping tags, so &amp; is rendered as & in plain text.
        return html.unescape(re.sub(r"<[^>]*>", "", str(text)))

    plain_payload = dict(payload)
    if "text" in plain_payload:
        plain_payload["text"] = strip_html(plain_payload["text"])
    if "caption" in plain_payload:
        plain_payload["caption"] = strip_html(plain_payload["caption"])
    if "media" in plain_payload:
        media_objects = json.loads(plain_payload["media"])
        for obj in media_objects:
            if "caption" in obj:
                obj["caption"] = strip_html(obj["caption"])
            obj.pop("parse_mode", None)
        plain_payload["media"] = json.dumps(media_objects, ensure_ascii=False)
    plain_payload.pop("parse_mode", None)

    resp = requests.post(api_url, data=plain_payload, timeout=TELEGRAM_TIMEOUT_SECONDS)
    return _response_to_telegram_result(resp)


@retry(
    stop=stop_after_attempt(4),
    wait=_telegram_wait,
    reraise=True,
    retry=retry_if_exception(_telegram_retry_predicate),
)
def execute_telegram_request(api_url: str, payload: dict):
    resp = requests.post(api_url, data=payload, timeout=TELEGRAM_TIMEOUT_SECONDS)
    try:
        return _response_to_telegram_result(resp)
    except TelegramAPIError as exc:
        if exc.error_code == 400 and "parse entities" in str(exc).lower():
            return handle_telegram_html_error(api_url, payload)
        raise


def _extract_hashtag_suffix(text: str) -> tuple[str, str]:
    """Keep a final hashtag block separate so truncation never removes it."""
    parts = (text or "").strip().split("\n\n")
    if parts:
        last = parts[-1].strip()
        hashtags = re.findall(r"(?<!\w)#[\w]+", last, flags=re.UNICODE)
        if 2 <= len(hashtags) <= 3 and re.fullmatch(r"\s*(?:#[\w]+)(?:\s+#[\w]+){1,2}\s*", last, re.UNICODE):
            return "\n\n".join(parts[:-1]).strip(), last
    return (text or "").strip(), ""


def _truncate_html_visible(fragment: str, max_visible_chars: int) -> str:
    """Truncate a validated small HTML fragment without splitting tags/entities."""
    if max_visible_chars <= 0:
        return ""
    token_pattern = re.compile(r"</?(?:b|i|u|s)\s*>|&(?:#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]+);|[^<]+|<[^>]*>", re.I)
    output = []
    stack = []
    visible = 0
    truncated = False

    for match in token_pattern.finditer(fragment or ""):
        token = match.group(0)
        tag_match = re.fullmatch(r"<(/?)(b|i|u|s)\s*>", token, re.I)
        if tag_match:
            closing, tag = tag_match.group(1), tag_match.group(2).lower()
            if closing:
                output.append(f"</{tag}>")
                if stack and stack[-1] == tag:
                    stack.pop()
            else:
                output.append(f"<{tag}>")
                stack.append(tag)
            continue

        if token.startswith("<") and token.endswith(">"):
            # Caller validates HTML first; do not copy an unknown tag on truncation.
            continue

        decoded = html.unescape(token)
        remaining = max_visible_chars - visible
        if len(decoded) <= remaining:
            output.append(html.escape(decoded, quote=False))
            visible += len(decoded)
        else:
            clipped = decoded[:remaining]
            # Prefer a word boundary to splitting a word.
            last_space = max(clipped.rfind(" "), clipped.rfind("\n"), clipped.rfind("\t"))
            if last_space > max(0, int(len(clipped) * 0.6)):
                clipped = clipped[:last_space]
            output.append(html.escape(clipped, quote=False))
            visible += len(clipped)
            truncated = True
            break

    if truncated:
        while stack:
            output.append(f"</{stack.pop()}>")
    return "".join(output).rstrip()


def _target_chat_id() -> str | None:
    """DRY_RUN: posts go to the admin chat instead of the channel."""
    return ADMIN_CHAT_ID if DRY_RUN else TELEGRAM_CHANNEL_ID


def send_to_telegram(text: str, url: str, source_name: str, image_urls=None) -> tuple[bool, str]:
    image_urls = [] if not image_urls else ([image_urls] if isinstance(image_urls, str) else list(image_urls))
    image_urls = image_urls[:10]

    parsed_url = urlparse(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise ValueError(f"Небезпечне або некоректне посилання на джерело: {url!r}")

    body, hashtag_suffix = _extract_hashtag_suffix(text)
    if DRY_RUN:
        # The header is part of the body, so the Telegram length limits account for it.
        body = DRY_RUN_HEADER + body
    suffix = hashtag_suffix
    safe_url = html.escape(url, quote=True)
    safe_source = html.escape(source_name or "Джерело", quote=True)
    source_line = f'\n\n🔗 Джерело: <a href="{safe_url}">{safe_source}</a>'
    crop_note = "\n\n👉 <i>Повні деталі читайте за посиланням нижче</i> 👇"
    api_url_text = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"

    def compose(candidate_body: str) -> str:
        pieces = [candidate_body.strip()]
        if suffix:
            pieces.append(suffix)
        return "\n\n".join(p for p in pieces if p) + source_line

    max_visible = 1024 if image_urls else 4096
    full_message = compose(body)
    if len(plain_text(full_message)) > max_visible:
        logging.warning("Публікація завелика; безпечно скорочуємо тіло та зберігаємо хештеги")
        tail_visible = len(plain_text((suffix + source_line).strip()))
        crop_visible = len(plain_text(crop_note))
        # Keep room for a divider and the original end-of-message attribution.
        body_budget = max_visible - tail_visible - crop_visible - 4
        if body_budget <= 0:
            raise ValueError("Хештеги й посилання не залишають місця для тексту новини")
        short_body = _truncate_html_visible(body, body_budget)
        body = short_body + crop_note
        full_message = compose(body)
        # Account for small differences introduced by HTML decoding/entities.
        while len(plain_text(full_message)) > max_visible and body_budget > 20:
            body_budget -= len(plain_text(full_message)) - max_visible + 2
            body = _truncate_html_visible(body, body_budget) + crop_note
            full_message = compose(body)
        if len(plain_text(full_message)) > max_visible:
            raise ValueError("Не вдалося скоротити повідомлення до ліміту Telegram")

    if not image_urls:
        try:
            execute_telegram_request(api_url_text, {
                "chat_id": _target_chat_id(),
                "text": full_message,
                "parse_mode": "HTML",
            })
            return True, "text"
        except Exception:
            logging.exception("Не вдалося надіслати текстове повідомлення")
            return False, "error"

    if len(image_urls) == 1:
        api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
        payload = {
            "chat_id": _target_chat_id(),
            "photo": image_urls[0],
            "caption": full_message,
            "parse_mode": "HTML",
        }
        try:
            execute_telegram_request(api_url, payload)
            return True, "image"
        except Exception as exc:
            if not isinstance(exc, TelegramAPIError) or exc.error_code == 429 or exc.error_code >= 500:
                logging.exception("Невизначений результат відправки фото; не робимо текстовий fallback")
                return False, "error"
            logging.warning("Telegram відхилив фото, пробуємо надіслати текстом: %s", exc)
            try:
                execute_telegram_request(api_url_text, {
                    "chat_id": _target_chat_id(),
                    "text": full_message,
                    "parse_mode": "HTML",
                })
                return True, "text"
            except Exception:
                logging.exception("Не вдалося надіслати резервну текстову публікацію")
                return False, "error"

    media = []
    for index, image_url in enumerate(image_urls):
        obj = {"type": "photo", "media": image_url}
        if index == 0:
            obj["caption"] = full_message
            obj["parse_mode"] = "HTML"
        media.append(obj)

    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"
    try:
        execute_telegram_request(api_url, {
            "chat_id": _target_chat_id(),
            "media": json.dumps(media, ensure_ascii=False),
        })
        return True, "image"
    except Exception as exc:
        if not isinstance(exc, TelegramAPIError) or exc.error_code == 429 or exc.error_code >= 500:
            logging.exception("Невизначений результат відправки альбому; не робимо текстовий fallback")
            return False, "error"
        logging.warning("Telegram відхилив альбом, пробуємо текстовий fallback: %s", exc)
        try:
            execute_telegram_request(api_url_text, {
                "chat_id": _target_chat_id(),
                "text": full_message,
                "parse_mode": "HTML",
            })
            return True, "text"
        except Exception:
            logging.exception("Не вдалося надіслати резервну текстову публікацію")
            return False, "error"


# ---------------------------------------------------------------------------
# News selection and backlog processing
# ---------------------------------------------------------------------------
UKRAINE_KEYWORDS = [
    r"\bukrajin", r"\bdijaspor", r"\bzelensk", r"\bzelenšk", r"\bkijev",
    r"\bodesa", r"\bizbjeglic",
    r"\bprivremen\w*\s+zaštit", r"\bdirektiv\w*\s*2001",
]


def is_ukraine_priority(article: dict) -> bool:
    text = (article.get("title", "") + " " + plain_text(article.get("description", ""))).lower()
    return any(re.search(pattern, text) for pattern in UKRAINE_KEYWORDS)


def scrape_feeds(stats: dict | None = None) -> None:
    history_urls = set(load_history(HISTORY_FILE, is_urls=True))
    history_titles = set(load_history(TITLES_FILE))
    backlog = load_backlog()
    current_time = time.time()

    backlog = [item for item in backlog if current_time - float(item.get("timestamp", current_time)) <= MAX_AGE_SECONDS]
    backlog_urls = {item["url"] for item in backlog}
    rejected_memory = load_rejected(current_time)
    rejected_urls = {item["url"] for item in rejected_memory}
    rejected_titles = {item.get("title") for item in rejected_memory if item.get("title")}
    scraper = cloudscraper.create_scraper(browser={"browser": "chrome", "platform": "windows", "mobile": False})
    feeds = get_rss_feeds()
    if not feeds:
        raise RuntimeError("feeds.json порожній: немає RSS-джерел для перевірки")

    for feed_item in feeds:
        feed_url = feed_item.get("url")
        if not feed_url:
            logging.error("Пропущено RSS-конфігурацію без url: %s", feed_item)
            if stats is not None:
                stats["errors_count"] += 1
            continue
        source_name = feed_item.get("name") or get_source_name(feed_url)
        source_count = 0

        try:
            response = scraper.get(
                feed_url,
                headers={"Accept": "application/rss+xml, application/xml, text/xml, */*"},
                timeout=15,
            )
            response.raise_for_status()
            feed = feedparser.parse(response.text)
            # Порожня стрічка (або HTML-сторінка замість RSS) — це збій джерела, а не «нічого нового».
            if not feed.entries:
                raise RuntimeError("порожня стрічка: 0 записів (можливо, сайт віддав сторінку замість RSS)")
        except Exception as exc:
            logging.exception("Помилка доступу/парсингу RSS %s", feed_url)
            if stats is not None:
                stats["errors_count"] += 1
                stats.setdefault("source_errors", {})[source_name] = str(exc)[:200]
            continue

        for entry in feed.entries[:15]:
            if stats is not None:
                stats["funnel"]["scraped_total"] += 1
            source_count += 1
            article_url = normalize_url(entry.get("link", ""))
            title = plain_text(entry.get("title", ""))
            if not article_url or not title:
                continue

            if article_url in history_urls or title in history_titles or article_url in backlog_urls:
                if stats is not None:
                    stats["funnel"]["already_seen"] += 1
                continue
            if article_url in rejected_urls or title in rejected_titles:
                # D-25: already rejected by the filter in the last 24 h — do not judge it again.
                if stats is not None:
                    stats["funnel"]["already_seen"] += 1
                    stats["funnel"]["already_rejected"] = stats["funnel"].get("already_rejected", 0) + 1
                continue

            article_time = time.time()
            published_parsed = entry.get("published_parsed")
            if published_parsed:
                article_time = calendar.timegm(published_parsed)
                if current_time - article_time > MAX_AGE_SECONDS:
                    continue

            entry_tags = [str(tag.get("term", "")).lower() for tag in entry.get("tags", [])]
            blacklist_categories = {"sport", "košarka", "nogomet", "šport", "lifestyle", "zabava", "magazin"}
            blocked_tag = next((tag for tag in entry_tags if tag in blacklist_categories), None)
            if blocked_tag:
                _count_code_rejection(stats, f"тег RSS {blocked_tag}", title)
                continue

            description = entry.get("summary", title)
            contents = entry.get("content", [])
            if contents:
                description = contents[0].get("value", description)
            description = str(description or title)

            if "..." in description[-15:] or "[...]" in description[-15:] or len(plain_text(description)) < 200:
                full_text = fetch_full_article_text(article_url, scraper)
                if full_text:
                    description = full_text

            description_plain = plain_text(description)
            if description_plain.endswith(("...", "[…]", "[...]")):
                match = re.search(r"(.*[.!?])", description_plain)
                if match:
                    description_plain = match.group(1).strip()

            rejection_reason = quality_rejection_reason(title, description_plain, article_url)
            if rejection_reason:
                _count_code_rejection(stats, rejection_reason, title)
                continue

            article = {
                "title": title,
                "description": description_plain,
                "url": article_url,
                "image_urls": extract_image_urls(entry),
                "source": source_name,
                "timestamp": article_time,
            }
            backlog.append(article)
            backlog_urls.add(article_url)

        if stats is not None:
            stats["funnel"]["scraped_by_source"][source_name] = source_count

    save_backlog(backlog)
    logging.info("Після збору RSS беклог містить %s новин", len(backlog))


def _save_postprocessing_backlog(backlog: list[dict], evaluated_urls: set[str],
                                 approved_urls: set[str], sent_urls: set[str]) -> None:
    """Remove only AI-rejected and successfully sent items; preserve all other backlog items."""
    remaining = [
        item for item in backlog
        if item["url"] not in sent_urls
        and (item["url"] not in evaluated_urls or item["url"] in approved_urls)
    ]
    remaining.sort(key=lambda item: item.get("timestamp", 0), reverse=True)
    # Do not truncate to 30: that silently discarded valid pending news.
    save_backlog(remaining)


def _build_translation_prompt(batch: list[dict]) -> str:
    rules = """Ти — досвідчений редактор українського Telegram-каналу для українців у Хорватії.
Переклади кожну статтю українською природно, точно та без доданих фактів.

ГОЛОВНЕ (важливіше за всі правила нижче):
- МОВА: заголовок і content — повністю українською. ЖОДНОГО речення хорватською чи іншою мовою; латиницею лишаються тільки імена, назви й хештеги з правил 5 і 9.
- ТОЧНІСТЬ: зберігай час і впевненість оригіналу — план, проєкт, підозра чи припущення не стають здійсненим фактом. Зберігай посилання на джерела («як пише Jutarnji list», «за даними MUP») і застереження. Не скорочуй цифри, дати й умови.
- ЧИСЛА: значення не змінюй; записуй в українському форматі (2 389 680,15 €; 4 листопада).
- ФОРМАТ: поверни тільки JSON, який відповідає схемі TranslationResponse. У полі id поверни саме ціле числове ID з блока новини. Не повертай URL як ID.
- Перед відповіддю звір з оригіналом: хто саме що сказав чи зробив; чи не зникло заперечення звинувачень; чи немає суду, затримання або іншої події, якої немає в тексті.

ПРАВИЛА ПЕРЕКЛАДУ ТА ФОРМАТУВАННЯ:
1. ГЕОГРАФІЯ: Зберігай оригінальну країну події. Якщо подія сталася в Хорватії — пиши про Хорватію, якщо в іншій країні (світові новини) — так і залишай. "Хорвати" — це місцеві жителі. Ніколи не міняй місцями слова "хорвати"/"Хорватія" та "українці"/"Україна", якщо цього немає в оригінальному тексті.
2. ДЕТАЛІЗАЦІЯ ДОКУМЕНТІВ (ДИРЕКТИВА 2001/55/ЄС): Якщо новина стосується тимчасового захисту, прав українських біженців, виплат чи документів, перекладай її максимально детально. Не скорочуй жодної цифри, дати чи юридичної назви. Для новин про тимчасовий захист при нестачі місця скорочуй пояснення, але не цифри, дати й назви документів. Додай на початок заголовка емодзі 📄.
3. ПРІОРИТЕТ "УКРАЇНА": Якщо Україна, українці, війна в Україні або українські біженці — ГОЛОВНА ТЕМА новини, обов'язково постав емодзі 🇺🇦 на самий початок заголовка та винеси цю інформацію у перший абзац. Якщо Україну лише згадано побіжно (у переліку країн, одним реченням) — НЕ став 🇺🇦 і НЕ змінюй заголовок чи головну тему: головна подія оригіналу лишається в заголовку й першому абзаці, а згадка про Україну — на своєму місці. Якщо підходять і правило 2, і правило 3 — спершу 🇺🇦, потім 📄 (наприклад: «🇺🇦📄 …»).
4. ПРИРОДНІСТЬ МОВИ: Перекладай живою та природною українською мовою. Уникай дослівного перекладу (кальок) — передавай суть фрази, а не перекладай слово за словом. Не вигадуй слів: замість кальки "бізарний" використовуй існуючі аналоги: "дивний", "курйозний", "химерний". Уважно перевіряй орфографію, зокрема апостроф (наприклад: "м'ясо", "комп'ютер").
5. ТОПОНІМИ ТА ІМЕНА: Назви міст (наприклад, Задар, Спліт, Загреб) транслітеруй українською. Хорватські імена, прізвища, назви вулиць, компаній і продуктів (наприклад, Apple, Facebook) залишай оригінальною латиницею без змін, з діакритикою: Ivan Šipić, а не «Іван Шипич». Абревіатури установ — латиницею, з поясненням при першій згадці: HZZO (фонд медичного страхування), MUP (МВС).
6. ЖУРНАЛІСТСЬКИЙ СТИЛЬ (АНТИ-КЛІКБЕЙТ): Пиши у стриманому стилі якісних медіа (як BBC). Не використовуй жовтий клікбейт та штучні епітети (наприклад, "зіркова", "шокуюча", "скандальна", "кривава"). Роби текст легким для читання. Абзаци мають бути короткими (не більше 3-4 речень). Уникай сухого поліцейського сленгу та дослівного перекладу юридичних термінів. Наприклад, "prekršajni odjel" адаптуй як "відділ з адміністративних правопорушень" (а не "проміжний відділ").
7. НІЯКОГО ШІ-КОНТЕКСТУ: Видавай лише готовий текст новини. Жодних вступних фраз, привітань, коментарів чи висновків від себе. Зберігай абсолютну журналістську об'єктивність.
8. АКЦЕНТИ: Заголовок — без HTML. У content дозволені тільки HTML-теги <b>, <i>, <u>, <s>; теги мають бути коректно закриті. Не використовуй Markdown. Виділяй жирним ключові суми штрафів, дати, імена посадовців і назви законів.
9. ХЕШТЕГИ: Повертай їх ТІЛЬКИ в окремому полі "hashtags". КАТЕГОРИЧНО ЗАБОРОНЕНО писати хештеги всередині текстового поля "content"!
    ПРАВИЛО ГЕОГРАФІЇ: Перший хештег — це географія, і він має бути тільки один, латиницею без діакритики. Якщо ти знаєш місто — пиши тільки його (наприклад, #Zadar, #Split, #Korcula, #SeverinNaKupi). Якщо точне місто невідоме — пиши тільки назву країни (наприклад, #Hrvatska). Якщо подія в іншій країні — ця країна латиницею (наприклад, #CrnaGora, #Ukrajina, #Srbija), а не #Hrvatska. Не став хештег країни (наприклад, #Хорватія чи #Hrvatska), якщо ти вже поставив хештег конкретного міста.
    ТЕМАТИЧНІ ХЕШТЕГИ: Після географічного — 1–2 тематичні хештеги тільки з цього списку: #Економіка, #Суспільство, #Закон, #Політика, #Кримінал, #Культура, #Транспорт, #Погода, #Україна, #ТимчасовийЗахист. #ТимчасовийЗахист і #Україна — лише якщо в самому тексті новини про це йдеться.
10. ДОВЖИНА: якщо є фото, видимий текст перекладу (заголовок, тіло й хештеги) має бути не довшим за 800 символів. Без фото — не довшим за 2500 символів. Якщо текст довший, стисни головну суть без втрати важливих фактів, цифр або дат. Не обрізай речення на півслові; якщо вихідний текст обірваний або закінчується на три крапки / [...], прибери незавершене речення і не вигадуй продовження. Для розширених текстів використовуй марковані списки із символом •, щоб інформацію було зручно читати.

ПРИКЛАД ФОРМАТУ (вигадана новина — лише приклад формату, не перекладай її і не повертай у відповіді):
Вхід:
=== НОВИНА ID 0 ===
Має картинку: Так
Заголовок оригіналу: Od ponedjeljka zatvorena Ulica Ante Zelvika zbog radova
Текст оригіналу: Grad Zadar najavio je da će od ponedjeljka, 15. prosinca, Ulica Ante Zelvika biti zatvorena za promet do 20. prosinca. Obilazak je organiziran preko Puta Zelvikovih vrtova, a autobusi Liburnije voze izmijenjenom trasom.
Відповідь:
{"translations": [{"id": 0, "title": "У Задарі з понеділка закриють вулицю Ante Zelvika", "content": "Місто Задар повідомило, що з понеділка, <b>15 грудня</b>, вулицю Ante Zelvika закриють для руху до <b>20 грудня</b> через ремонтні роботи.\\n\\n• об'їзд — вулицею Put Zelvikovih vrtova\\n• автобуси Liburnija курсують зміненим маршрутом", "hashtags": "#Zadar #Транспорт"}]}
"""
    chunks = [rules, "\nНОВИНИ ДЛЯ ПЕРЕКЛАДУ:\n"]
    for idx, item in enumerate(batch):
        images = item.get("image_urls", []) or ([item["image_url"]] if item.get("image_url") else [])
        chunks.append(
            f"\n=== НОВИНА ID {idx} ===\n"
            f"Має картинку: {'Так' if images else 'Ні'}\n"
            f"Джерело: {item.get('source', 'Джерело')}\n"
            f"URL (лише контекст, не ID): {item['url']}\n"
            f"Заголовок оригіналу: {item['title']}\n"
            f"Текст оригіналу: {item['description']}\n"
        )
    return "".join(chunks)


def send_dry_run_filter_report(candidates: list[dict], approved: list[dict],
                               rejected_items: list[dict], stats: dict | None,
                               batch_size: int = BATCH_SIZE) -> None:
    """DRY_RUN: what the filter kept, rejected (with reasons) and did not classify — to judge
    prompt or model changes. Sent to the admin chat only in a test run."""
    if not ADMIN_CHAT_ID or not TELEGRAM_BOT_TOKEN:
        return
    def esc(value) -> str:
        return html.escape(str(value or ""), quote=False)

    model = ((stats or {}).get("models_by_task") or {}).get("filter")
    lines = [f"🧪 <b>ТЕСТ: фільтр Gemini</b> ({esc(_short_model(model))})", "",
             f"✅ <b>Залишено {len(approved)}</b> (у пости підуть перші {batch_size}):"]
    for number, item in enumerate(approved, 1):
        mark = "🔄 " if item.get("is_update") else ""
        lines.append(f"{number}. {mark}{esc(item['title'][:110])} <i>({esc(item.get('source'))})</i>")
    lines += ["", "✖ <b>Відкинуто:</b>"]
    rejected_idx = set()
    for rejected in rejected_items:
        rejected_idx.add(rejected["id"])
        detail = f" — {esc(rejected.get('detail'))}" if rejected.get("detail") else ""
        lines.append(f"• [{esc(rejected.get('reason'))}] {esc(candidates[rejected['id']]['title'][:100])}{detail}")
    approved_urls = {item["url"] for item in approved}
    unclassified = [item for idx, item in enumerate(candidates)
                    if idx not in rejected_idx and item["url"] not in approved_urls]
    code_rejected = ((stats or {}).get("funnel") or {}).get("rejected_by_code_examples") or []
    if code_rejected:
        lines += ["", "🚫 <b>Відсіяно кодом (до Gemini):</b>"]
        lines += [f"• {esc(example)}" for example in code_rejected]
    if unclassified:
        lines += ["", "❔ <b>Не класифіковано (лишились у черзі):</b>"]
        lines += [f"• {esc(item['title'][:100])}" for item in unclassified]
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": ADMIN_CHAT_ID, "text": "\n".join(lines)[:4000], "parse_mode": "HTML"},
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            logging.error("Не вдалося надіслати звіт фільтра: %s", resp.text[:500])
    except Exception:
        logging.exception("Збій під час надсилання звіту фільтра")


def process_backlog(stats: dict | None = None) -> None:
    backlog = load_backlog()
    # A successful Telegram post may already be in history even if a later state write
    # failed. Remove such entries before selecting candidates to avoid reposting them.
    posted_urls = set(load_history(HISTORY_FILE, is_urls=True))
    unposted_backlog = [item for item in backlog if item["url"] not in posted_urls]
    if len(unposted_backlog) != len(backlog):
        backlog = unposted_backlog
        save_backlog(backlog)
    if not backlog:
        return

    now = time.time()
    ready_backlog = [item for item in backlog if float(item.get("retry_after", 0)) <= now]
    if not ready_backlog:
        logging.info("Усі новини беклогу очікують часу повторної спроби")
        return

    ready_backlog.sort(key=lambda item: item.get("timestamp", 0), reverse=True)
    all_feeds = get_rss_feeds()
    all_sources = list(dict.fromkeys(
        feed.get("name") or get_source_name(feed.get("url", "")) for feed in all_feeds
    ))
    backlog_sources = list(dict.fromkeys(item.get("source", "Джерело") for item in ready_backlog))
    all_sources = sorted(set(all_sources).union(backlog_sources))
    if not all_sources:
        raise RuntimeError("Немає жодного джерела для обробки беклогу")

    # T-34 (R-27): after runs with «Gemini unavailable» — a bigger batch and a wider filter window.
    try:
        batch_size = choose_batch_size(load_analytics())
    except Exception:
        logging.exception("Не вдалося визначити розмір партії; беремо звичайний")
        batch_size = BATCH_SIZE
    max_candidates = CATCH_UP_CANDIDATES_PER_FILTER if batch_size > BATCH_SIZE else MAX_CANDIDATES_PER_FILTER
    if stats is not None:
        stats["batch_size"] = batch_size
        stats["filter_candidates_limit"] = max_candidates
    if batch_size > BATCH_SIZE:
        logging.info("⏩ Надолуження: попередні запуски — Gemini недоступний; партія до %s новин, "
                     "фільтр — до %s кандидатів", batch_size, max_candidates)

    ordered_sources = all_sources.copy()
    random.shuffle(ordered_sources)
    candidate_batch = []
    used_urls = set()

    # Ukraine-priority stories are first, but the candidate window remains bounded.
    for item in ready_backlog:
        if is_ukraine_priority(item) and item["url"] not in used_urls:
            candidate_batch.append(item)
            used_urls.add(item["url"])
            if len(candidate_batch) >= max_candidates:
                break

    # Fill remaining slots with round-robin source selection.
    while len(candidate_batch) < max_candidates:
        added_this_round = False
        for source in ordered_sources:
            if len(candidate_batch) >= max_candidates:
                break
            next_item = next((
                item for item in ready_backlog
                if item.get("source", "Джерело") == source and item["url"] not in used_urls
            ), None)
            if next_item is not None:
                candidate_batch.append(next_item)
                used_urls.add(next_item["url"])
                added_this_round = True
        if not added_this_round:
            break

    if not candidate_batch:
        return

    evaluated_urls = {item["url"] for item in candidate_batch}
    history_titles = load_history(TITLES_FILE)

    # If filtering fails or its output is inconsistent, this raises before the backlog is altered.
    approved_articles, rejected_items = deduplicate_news(candidate_batch, history_titles, stats)
    approved_urls = {item["url"] for item in approved_articles}
    rejected_urls = {candidate_batch[item["id"]]["url"] for item in rejected_items}
    # L4: articles the filter did not classify are not "evaluated" — they stay in the backlog.
    evaluated_urls = approved_urls | rejected_urls
    if stats is not None:
        stats["funnel"]["duplicates_removed_by_ai"] += len(rejected_urls)
    try:
        remember_rejected([{**candidate_batch[item["id"]], "root_event": item.get("root_event", "")}
                           for item in rejected_items])
    except Exception:
        # Not critical: without the memory the article may be judged again next run.
        logging.exception("Не вдалося запам'ятати відхилені новини")
    if DRY_RUN:
        send_dry_run_filter_report(candidate_batch, approved_articles, rejected_items, stats, batch_size)

    batch = approved_articles[:batch_size]
    add_og_images(batch, stats)
    sent_urls = set()  # Must exist before any successful Telegram send.

    if not batch:
        _save_postprocessing_backlog(backlog, evaluated_urls, approved_urls, sent_urls)
        return

    logging.info(
        "Для перекладу вибрано %s новин; джерела: %s",
        len(batch), ", ".join(dict.fromkeys(item.get("source", "Джерело") for item in batch)),
    )
    history_urls = load_history(HISTORY_FILE, is_urls=True)
    history_titles = load_history(TITLES_FILE)
    posted_in_run = False

    # T-34: translation in chunks of TRANSLATE_CHUNK_SIZE (one Gemini request per chunk). What is not
    # translated or posted in this run stays in the backlog without a translation failure.
    for start in range(0, len(batch), TRANSLATE_CHUNK_SIZE):
        chunk = batch[start:start + TRANSLATE_CHUNK_SIZE]
        if start > 0 and not time_budget_left():
            _defer_rest(stats, "time_budget_deferred", len(batch) - start)
            break
        prompt = _build_translation_prompt(chunk)
        expected_ids = set(range(len(chunk)))

        try:
            # Restore the original pacing before the translation request.
            time.sleep(PRE_TRANSLATION_DELAY_SECONDS)
            translations = generate_news_texts_json(
                prompt, expected_ids, stats, id_aliases=_url_number_aliases(chunk)
            )
        except GeminiUnavailable:
            # D-13, R-22: the runner's region or Google's outage, not the articles — the translation
            # failure counter is not raised.
            _save_postprocessing_backlog(backlog, evaluated_urls, approved_urls, sent_urls)
            if start == 0:
                raise
            # T-34: part of the batch is already published — the run is not an outage; the rest waits.
            _defer_rest(stats, "translation_deferred", len(batch) - start)
            return
        except Exception as exc:
            for item in chunk:
                record_translation_failure(item, str(exc))
            _save_postprocessing_backlog(backlog, evaluated_urls, approved_urls, sent_urls)
            send_alert_to_admin(f"Переклад Gemini не вдався; погоджені новини залишені в беклозі: {exc}")
            if stats is not None:
                stats["errors_count"] += 1
            raise RuntimeError("Translation failed; approved news preserved for retry") from exc

        translations_by_id = {translation["id"]: translation for translation in translations}
        # T-35: the model that answered this chunk — for the per-model statistics.
        chunk_model = ((stats or {}).get("models_by_task") or {}).get("translate")
        out_of_time = False

        for idx, item in enumerate(chunk):
            translation = translations_by_id.get(idx)
            if translation is None:
                record_translation_failure(item, f"Відсутній переклад із ID {idx}")
                _count_translation_result(stats, chunk_model, "немає перекладу")
                if stats is not None:
                    stats["errors_count"] += 1
                continue

            if not validate_translation_strict(translation, item):
                reason = translation.get("rejection_reason")
                record_translation_failure(
                    item, f"Не пройдено сувору перевірку перекладу ({reason})" if reason
                    else "Не пройдено сувору перевірку перекладу"
                )
                _count_translation_result(stats, chunk_model,
                                          reason.split(":")[0] if reason else "сувора перевірка")
                if stats is not None:
                    stats["errors_count"] += 1
                    if reason:
                        stats.setdefault("translation_rejected", []).append(
                            f"{reason} — {str(item.get('title', ''))[:70]}"
                        )
                continue

            if posted_in_run:
                if not time_budget_left():
                    _defer_rest(stats, "time_budget_deferred", len(batch) - start - idx)
                    out_of_time = True
                    break
                # Pause between posts (Telegram limits); nothing to wait for after the last one (L8).
                time.sleep(DRY_RUN_POST_DELAY_SECONDS if DRY_RUN else POST_PUBLICATION_DELAY_SECONDS)

            title_prefix = UPDATE_PREFIX if item.get("is_update") else ""
            formatted_text = (
                f"<b>{title_prefix}{translation['title']}</b>\n\n"
                f"{translation['content']}\n\n"
                f"{translation['hashtags']}"
            )
            images = item.get("image_urls", []) or ([item["image_url"]] if item.get("image_url") else [])
            success, pub_type = send_to_telegram(
                formatted_text, item["url"], item.get("source", "Джерело"), images
            )

            if not success:
                record_translation_failure(item, "Telegram не підтвердив публікацію")
                if stats is not None:
                    stats["errors_count"] += 1
                continue

            # Telegram confirmed a post. Mark it as sent before state writes so cleanup can
            # avoid leaving it in backlog if a subsequent history write fails.
            sent_urls.add(item["url"])
            posted_in_run = True
            try:
                history_urls = save_to_history(history_urls, item["url"], HISTORY_FILE)
                history_titles = save_to_history(history_titles, item["title"], TITLES_FILE)
            except Exception as exc:
                _save_postprocessing_backlog(backlog, evaluated_urls, approved_urls, sent_urls)
                send_alert_to_admin(
                    f"Повідомлення опубліковано, але історію не вдалося повністю зберегти. "
                    f"Щоб не дублювати пост, URL вилучено з беклогу. Помилка: {exc}"
                )
                raise

            try:
                remember_published(item, translation, chunk_model, pub_type)
            except Exception:
                # T-38: archive for the quality check only — the post is already published and in history.
                logging.exception("Не вдалося зберегти пост у %s", PUBLISHED_FILE)
            _count_translation_result(stats, chunk_model)
            item.pop("translation_failures", None)
            item.pop("retry_after", None)
            item.pop("last_translation_error", None)
            if stats is not None:
                stats["published"]["total"] += 1
                if is_ukraine_priority(item):
                    stats["published"]["ukraine_priority"] += 1
                if pub_type == "image":
                    stats["published"]["with_images"] += 1
                else:
                    stats["published"]["text_only"] += 1
                source = item.get("source", "Джерело")
                stats["published"]["sources"][source] = stats["published"]["sources"].get(source, 0) + 1

        if out_of_time:
            break

    _save_postprocessing_backlog(backlog, evaluated_urls, approved_urls, sent_urls)


def _defer_rest(stats: dict | None, key: str, count: int) -> None:
    """T-34: the rest of the batch stays in the backlog for the next run (no translation failure)."""
    if key == "time_budget_deferred":
        logging.warning("⏱ Запуск триває понад %s хв — решта партії (%s) лишається в беклозі",
                        RUN_TIME_BUDGET_SECONDS // 60, count)
    else:
        logging.warning("☁️ Gemini недоступний посеред партії (503 / 504 / квота / регіон) — решта (%s) "
                        "лишається в беклозі", count)
    if stats is not None:
        stats[key] = count


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def _empty_stats() -> dict:
    return {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "execution_time": 0,
        "funnel": {
            "scraped_total": 0,
            "scraped_by_source": {},
            "already_seen": 0,
            "rejected_by_keywords": 0,
            "rejected_by_rule": {},
            "unclassified_by_ai": 0,
            "duplicates_removed_by_ai": 0,
            "rejection_reasons_list": [],
            "rejected_by_reason": {},
            "updates_marked": 0,
            "already_rejected": 0,
        },
        "backlog": {"total_size": 0, "sources": {}},
        "published": {
            "total": 0,
            "ukraine_priority": 0,
            "with_images": 0,
            "text_only": 0,
            "og_images_found": 0,
            "sources": {},
        },
        "models_used": {},
        "models_by_task": {"filter": None, "translate": None},
        "model_attempts": [],
        "exhausted_models": [],
        "demoted_models": [],
        "second_pass": None,  # T-47: {"task": "filter" | "translate", "ok": bool}
        "translate_budget_deferred": [],
        "gemini_region_blocked": False,
        "gemini_unavailable": False,
        "errors_count": 0,
        "gemini_retries": 0,
    }


def refresh_backlog_stats(stats: dict) -> None:
    current = load_backlog()
    stats["backlog"]["total_size"] = len(current)
    source_counts = {}
    for item in current:
        source = item.get("source", "Невідомо")
        source_counts[source] = source_counts.get(source, 0) + 1
    stats["backlog"]["sources"] = source_counts


def _enter_dry_run_sandbox() -> str:
    """DRY_RUN: work on copies of feeds.json and the state files in a temporary folder.

    All the usual code paths (backlog, history, analytics writes) stay the same, but they
    write to the copies, so the files in the repository are never changed.
    """
    sandbox = tempfile.mkdtemp(prefix="croatia-news-dry-run-")
    for name in (FEEDS_FILE, HISTORY_FILE, TITLES_FILE, BACKLOG_FILE,
                 f"{BACKLOG_FILE}.bak", ANALYTICS_FILE, REJECTED_FILE, MODEL_STATS_FILE, PUBLISHED_FILE):
        if os.path.exists(name):
            shutil.copy2(name, os.path.join(sandbox, name))
    os.chdir(sandbox)
    return sandbox


# ---------------------------------------------------------------------------
# Weekly admin report (I-04, as in the Moldovan bot)
# ---------------------------------------------------------------------------
# Sent by the first run on Monday (UTC) — no separate schedule. Manually: Actions -> Run workflow
# -> «Тижневий звіт» (only the report, no news), or locally: python news_bot.py --weekly-report.
# It only reads analytics.json (the last 100 runs ≈ 9 days at 11 runs a day).
WEEKLY_REPORT_DAYS = 7
OUTCOME_MARKS = {"unavailable": "503", "deadline": "⏱ 504", "quota": "⛽", "timeout": "⏱",
                 "bad_response": "⚠️", "location": "🌍", "error": "❌"}


def weekly_report_due(runs: list[dict], now: float | None = None) -> bool:
    """First run on Monday (UTC): today is Monday and analytics.json has no run from today yet."""
    if DRY_RUN:
        return False
    now = time.time() if now is None else now
    today = time.gmtime(now)
    if today.tm_wday != 0:
        return False
    prefix = time.strftime("%Y-%m-%d", today)
    return not any(str(run.get("timestamp", "")).startswith(prefix) for run in runs)


def _pct(part: float, whole: float) -> str:
    return f"{round(100 * part / whole)}%" if whole else "—"


def _add_counts(target: dict, source: dict | None) -> None:
    for key, value in (source or {}).items():
        if isinstance(value, (int, float)):
            target[key] = target.get(key, 0) + value


def _top(counts: dict, limit: int | None = None, total: int | None = None) -> str:
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return " · ".join(
        f"{html.escape(str(k), quote=False)} {v}" + (f" ({_pct(v, total)})" if total else "")
        for k, v in items
    ) or "—"


def build_weekly_report(runs: list[dict], now: float | None = None,
                        days: int = WEEKLY_REPORT_DAYS, on_demand: bool = False) -> str:
    """HTML report for the last `days` days from analytics.json: runs, posts by source,
    the funnel, rejection reasons, Gemini models, quotas, sources. Reads nothing else."""
    now = time.time() if now is None else now
    since = now - days * 24 * 60 * 60
    week = [run for run in runs if (_run_epoch(run) or 0) >= since]
    esc = lambda value: html.escape(str(value), quote=False)  # noqa: E731

    period = (f"{time.strftime('%d.%m', time.gmtime(since))} – "
              f"{time.strftime('%d.%m.%Y', time.gmtime(now))}")
    lines = [f"📅 <b>Тижневий звіт Croatia News Bot</b>{' — на вимогу' if on_demand else ''}",
             f"<i>{period}, час UTC</i>"]
    if not week:
        return "\n".join(lines + ["", "За цей період в analytics.json немає запусків."])
    first = min(_run_epoch(run) or now for run in week)
    if first - since > 24 * 60 * 60:
        lines.append(f"<i>Перший запуск у даних: {time.strftime('%d.%m %H:%M', time.localtime(first))} "
                     "(простій або analytics.json — лише 100 останніх запусків)</i>")
    lines.append("")

    errors = sum(int(run.get("errors_count") or 0) for run in week)
    with_errors = sum(1 for run in week if run.get("errors_count"))
    avg_time = sum(float(run.get("execution_time") or 0) for run in week) / len(week)
    lines.append(f"🚀 Запусків: {len(week)} | з помилками: {with_errors} (помилок {errors}) | "
                 f"⏱ у сер. {round(avg_time)} с")

    published, by_source, funnel = {}, {}, {}
    by_rule, by_reason = {}, {}
    reason_runs = 0
    for run in week:
        pub = run.get("published") or {}
        _add_counts(published, {k: v for k, v in pub.items() if k != "sources"})
        _add_counts(by_source, pub.get("sources"))
        fun = run.get("funnel") or {}
        _add_counts(funnel, {k: v for k, v in fun.items() if not isinstance(v, (dict, list))})
        _add_counts(by_rule, fun.get("rejected_by_rule"))
        if "rejected_by_reason" in fun:
            reason_runs += 1
            _add_counts(by_reason, fun.get("rejected_by_reason"))

    total = int(published.get("total", 0))
    lines.append("")
    lines.append(f"✅ <b>Опубліковано: {total}</b> (з фото {_pct(published.get('with_images', 0), total)}, "
                 f"з них зі сторінки статті {int(published.get('og_images_found', 0))})")
    lines.append(f"▪️ Український пріоритет: {int(published.get('ukraine_priority', 0))} | "
                 f"позначено «оновлено»: {int(funnel.get('updates_marked', 0))}")
    for name, count in sorted(by_source.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"▪️ {esc(name)} — {count} ({_pct(count, total)})")

    lines.append("")
    lines.append("🔍 <b>Воронка:</b>")
    lines.append(f"▪️ Переглянуто RSS-записів: {int(funnel.get('scraped_total', 0))} | уже відомі/застарілі: "
                 f"{int(funnel.get('already_seen', 0))} (з них відхилені фільтром раніше: "
                 f"{int(funnel.get('already_rejected', 0))})")
    code_total = int(funnel.get("rejected_by_keywords", 0))
    lines.append(f"▪️ Відсіяно кодом: {code_total} — {_top(by_rule, 8)}")
    ai_total = int(funnel.get("duplicates_removed_by_ai", 0))
    lines.append(f"▪️ Відхилено Gemini: {ai_total} | не класифіковано: {int(funnel.get('unclassified_by_ai', 0))}")
    if by_reason:
        note = "" if reason_runs == len(week) else f" (категорії — за {reason_runs} з {len(week)} запусків)"
        lines.append(f"✖ <b>Причини відхилення Gemini</b>{note}:")
        lines.append(_top(by_reason, total=sum(by_reason.values())))

    stats_by: dict[str, dict[str, dict[str, int]]] = {}
    quota_days: dict[str, set[str]] = {}
    attempt_runs = 0
    demoted_runs = 0
    budget_runs = 0
    region_runs = 0
    unavailable_runs = 0
    for run in week:
        if run.get("model_attempts"):
            attempt_runs += 1
        if run.get("demoted_models"):
            demoted_runs += 1
        if run.get("translate_budget_deferred"):
            budget_runs += 1
        if run.get("gemini_region_blocked"):
            region_runs += 1
        if run.get("gemini_unavailable"):
            unavailable_runs += 1
        for attempt in run.get("model_attempts") or []:
            if not isinstance(attempt, dict):
                continue
            model_stats = stats_by.setdefault(attempt.get("task", "?"), {}).setdefault(attempt.get("model", "?"), {})
            outcome = attempt.get("outcome", "error")
            model_stats[outcome] = model_stats.get(outcome, 0) + 1
        for model in run.get("exhausted_models") or []:
            quota_days.setdefault(model, set()).add(str(run.get("timestamp", ""))[:10])
    lines.append("")
    note = "" if attempt_runs == len(week) else f" (дані за {attempt_runs} з {len(week)} запусків)"
    lines.append(f"🤖 <b>Моделі Gemini</b>{note}:")
    if not stats_by:
        lines.append("немає даних")
    for task, title in (("filter", "Фільтр"), ("translate", "Переклад")):
        models = stats_by.get(task)
        if not models:
            continue
        ok_total = sum(m.get("ok", 0) for m in models.values())
        lines.append(f"<b>{title}</b> (успішних {ok_total}):")
        for model, st in sorted(models.items(), key=lambda kv: -sum(kv[1].values())):
            tries = sum(st.values())
            fails = " · ".join(f"{OUTCOME_MARKS.get(o, o)}×{n}"
                               for o, n in sorted(st.items(), key=lambda kv: -kv[1]) if o != "ok")
            lines.append(f"▪️ {esc(_short_model(model))} — виконала {_pct(st.get('ok', 0), ok_total)} | "
                         f"спроб {tries}, вдалих {st.get('ok', 0)} ({_pct(st.get('ok', 0), tries)})"
                         f"{' | ' + fails if fails else ''}")
    if quota_days:
        lines.append("⛽ Вичерпані квоти: " + " · ".join(
            f"{esc(_short_model(m))} — у {len(d)} з {days} днів"
            for m, d in sorted(quota_days.items(), key=lambda kv: -len(kv[1]))))
    elif stats_by:
        lines.append("⛽ Квоти не вичерпувались")
    if demoted_runs:
        lines.append(f"⏬ Модель відкладалась у кінець каскаду в {demoted_runs} запусках")
    if budget_runs:
        lines.append(f"💰 Переклад без спільної з фільтром моделі (денний бюджет): у {budget_runs} запусках")
    if region_runs:
        lines.append(f"🌍 Gemini недоступний з регіону раннера GitHub: {region_runs} запусків")
    if unavailable_runs:
        lines.append(f"☁️ Gemini недоступний (усі моделі 503 / 504 / квота): {unavailable_runs} запусків")

    sources: dict[str, dict[str, int]] = {}
    for run in week:
        for name, count in ((run.get("funnel") or {}).get("scraped_by_source") or {}).items():
            src = sources.setdefault(name, {"runs": 0, "items": 0, "errors": 0})
            src["runs"] += 1
            src["items"] += int(count or 0)
        for name in (run.get("source_errors") or {}):
            sources.setdefault(name, {"runs": 0, "items": 0, "errors": 0})["errors"] += 1
    last_errors = week[-1].get("source_errors") or {}
    lines.append("")
    lines.append(f"📡 <b>Джерела</b> ({len(sources)}):")
    for name, src in sorted(sources.items()):
        mark = "🔴" if name in last_errors else ("🟡" if src["errors"] else "🟢")
        lines.append(f"{mark} {esc(name)} — записів {src['items']}"
                     + (f", помилок у {src['errors']} запусках" if src["errors"] else ""))
    backlog = (week[-1].get("backlog") or {}).get("total_size")
    if backlog is not None:
        lines.append(f"📥 Беклог на останній запуск: {backlog}")
    return "\n".join(lines).strip()


def _send_admin_html(text: str) -> bool:
    if not ADMIN_CHAT_ID or not TELEGRAM_BOT_TOKEN:
        logging.warning("ADMIN_CHAT_ID або TELEGRAM_BOT_TOKEN не налаштовано")
        return False
    if len(text) > 4000:  # cut on a line boundary: lines are self-contained HTML
        text = text[:text.rfind("\n", 0, 3990)] + "\n…"
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": ADMIN_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
        if resp.status_code != 200:
            logging.error("Не вдалося надіслати тижневий звіт: %s", resp.text[:500])
            return False
        return True
    except Exception:
        logging.exception("Збій під час надсилання тижневого звіту")
        return False


def send_weekly_report(on_demand: bool = False) -> bool:
    try:
        report = build_weekly_report(load_analytics(), on_demand=on_demand)
    except Exception:
        logging.exception("Не вдалося сформувати тижневий звіт")
        return False
    logging.info("📅 Тижневий звіт:\n%s", plain_text(report))
    return _send_admin_html(report)


def main() -> None:
    global client, RUN_STARTED
    # Weekly report only (manual run): no news, no posts, no state writes.
    if "--weekly-report" in sys.argv:
        if not TELEGRAM_BOT_TOKEN or not ADMIN_CHAT_ID:
            logging.critical("Для тижневого звіту потрібні TELEGRAM_BOT_TOKEN і ADMIN_CHAT_ID")
            sys.exit(1)
        sys.exit(0 if send_weekly_report(on_demand=True) else 1)
    if DRY_RUN:
        if not all([TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, ADMIN_CHAT_ID]):
            logging.critical("DRY_RUN: потрібні TELEGRAM_BOT_TOKEN, GEMINI_API_KEY і ADMIN_CHAT_ID")
            sys.exit(1)
        sandbox = _enter_dry_run_sandbox()
        logging.warning(
            "🧪 DRY_RUN: тестовий запуск — пости йдуть в адмін-чат, а не в канал; "
            "файли стану — копії в %s (у репозиторії не змінюються)", sandbox,
        )
    elif not all([TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL_ID, GEMINI_API_KEY]):
        logging.critical("Не налаштовані TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL_ID або GEMINI_API_KEY")
        sys.exit(1)

    client = genai.Client(api_key=GEMINI_API_KEY,
                          http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
    logging.info("Моделі фільтра: %s", ", ".join(FILTER_MODELS))
    logging.info("Моделі перекладу: %s", ", ".join(TRANSLATE_MODELS))
    start_time = time.time()
    RUN_STARTED = start_time
    stats = _empty_stats()
    critical_error = False
    try:
        weekly_due = weekly_report_due(load_analytics())  # before this run is written
    except Exception:
        logging.exception("Не вдалося перевірити, чи час тижневого звіту")
        weekly_due = False
    try:
        apply_model_memory(stats, load_analytics())
    except Exception:
        logging.exception("Не вдалося застосувати «пам'ять» про недоступні моделі")
    if stats.get("demoted_models"):
        logging.info("Каскад фільтра на цей запуск: %s", ", ".join(FILTER_MODELS))
        logging.info("Каскад перекладу на цей запуск: %s", ", ".join(TRANSLATE_MODELS))

    try:
        scrape_feeds(stats)
        refresh_backlog_stats(stats)
        process_backlog(stats)
    except GeminiRegionUnavailable as exc:
        # D-13: Gemini API does not serve this GitHub runner's region — not a bot failure.
        stats["gemini_region_blocked"] = True
        logging.warning("%s — новини лишаються в беклозі до наступного запуску", exc)
    except GeminiUnavailable as exc:
        # R-22: all models 503 / 504 / quota — Google's outage, not a bot failure.
        stats["gemini_unavailable"] = True
        logging.warning("%s — новини лишаються в беклозі до наступного запуску", exc)
        try:
            if gemini_unavailable_streak(load_analytics()) + 1 >= GEMINI_UNAVAILABLE_ALERT_AFTER_RUNS:
                send_alert_to_admin(
                    f"Gemini недоступний {GEMINI_UNAVAILABLE_ALERT_AFTER_RUNS} запуски поспіль "
                    f"(усі моделі 503 / 504 / квота). Новини чекають у беклозі. Останнє: {exc}"
                )
        except Exception:
            logging.exception("Не вдалося перевірити серію недоступності Gemini")
    except Exception as exc:
        critical_error = True
        stats["errors_count"] += 1
        logging.exception("Критична помилка в основному циклі бота")
        send_alert_to_admin(f"Скрипт зупинився з помилкою. Беклог має бути збережений: {exc}")
    finally:
        close_browser_session()
        trim_history(HISTORY_FILE, MAX_HISTORY_SIZE)
        trim_history(TITLES_FILE, MAX_HISTORY_SIZE)
        stats["execution_time"] = round(time.time() - start_time, 1)
        try:
            refresh_backlog_stats(stats)
        except Exception:
            critical_error = True
            logging.exception("Не вдалося оновити статистику беклогу")
        stats["exhausted_models"] = sorted(EXHAUSTED_MODELS)
        if not DRY_RUN:  # у тестовому запуску історія не оновлюється, тож і алертів немає
            try:
                for alert in check_source_health(stats, load_analytics()):
                    logging.warning(alert)
                    send_alert_to_admin(alert)
            except Exception:
                logging.exception("Не вдалося перевірити стан джерел")
        try:
            save_analytics(stats)
        except Exception:
            critical_error = True
            logging.exception("Не вдалося зберегти аналітику")
        try:
            save_model_stats(stats)
        except Exception:
            # T-35: statistics only — the run is not marked failed because of it.
            logging.exception("Не вдалося зберегти %s", MODEL_STATS_FILE)
        if (DRY_RUN or stats["published"]["total"] > 0 or stats["errors_count"] > 0
                or stats.get("gemini_region_blocked") or stats.get("gemini_unavailable")):
            send_analytics_to_admin(stats)
        if weekly_due:
            send_weekly_report()  # a failure is only logged: the run itself stays green

    # Non-zero status only for critical failures (the main loop stopped, or state/analytics
    # could not be saved). Partial errors (one article failed validation, one RSS feed or
    # one Telegram post failed) are reported to the admin, but the run stays green.
    if critical_error:
        sys.exit(1)


if __name__ == "__main__":
    main()
