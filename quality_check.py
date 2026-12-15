"""Відбір опублікованих постів для перевірки якості (T-38, R-32). Без мережі, без Gemini, без секретів.

Читає published_posts.json і analytics.json (лише читання) і друкує короткий звіт:
  1. підозрілі пости (прості перевірки нижче) — оригінал і переклад повністю;
  2. кілька випадкових постів без підозр — оригінал і переклад повністю;
  3. заголовки всіх постів за період — щоб побачити дублі;
  4. новини зі словом «Zadar» у заголовку, які фільтр відхилив.
Висновки робить людина або Claude: підозра — ще не помилка.

Запуск: python quality_check.py [--days 2] [--sample 5]
"""
import argparse
import html
import json
import random
import re
import sys
import time

PUBLISHED_FILE = "published_posts.json"
ANALYTICS_FILE = "analytics.json"
SAMPLE_SIZE = 5
# Ті самі числа, що вже діють у боті: правило 10 промпту перекладу і STOP_WORDS_DESCRIPTION_CHARS.
MAX_CHARS_WITH_PHOTO = 800
MAX_CHARS_TEXT = 2500
LEAD_CHARS = 300
MIN_CYRILLIC_SHARE = 0.5
# Правило 9 промпту перекладу (R-31); збіг зі списком у промпті перевіряє тест.
ALLOWED_TOPIC_HASHTAGS = (
    "#Економіка", "#Суспільство", "#Закон", "#Політика", "#Кримінал", "#Культура", "#Транспорт",
    "#Погода", "#Україна", "#ТимчасовийЗахист",
)
UKRAINE_RE = re.compile(r"ukraj|kijev|kyiv", re.I)
PROTECTION_RE = re.compile(r"privremen\w*\s+zaštit|2001/55", re.I)
# Не відбір, а вже відомі правильні причини: їх у звіті про Задар не показуємо.
EXPECTED_REJECTIONS = ("Вже публікувалось", "Дубль", "Спорт", "Реклама")


def plain(value: str) -> str:
    return re.sub(r"[ \t\xa0 ]+", " ", html.unescape(re.sub(r"<[^>]+>", "", value or ""))).strip()


def cyrillic_share(text: str) -> float:
    """Share of Cyrillic among letters; links and hashtags do not count."""
    letters = [ch for ch in re.sub(r"https?://\S+|#\w+", "", text) if ch.isalpha()]
    return sum("Ѐ" <= ch <= "ӿ" for ch in letters) / len(letters) if letters else 0.0


def numbers(text: str) -> set[str]:
    """Numbers in one notation: 2.389.680,15 and 2 389 680,15 -> 2389680,15; 10:00 -> 10."""
    text = re.sub(r"(?<!\d)(\d{1,3}(?:[. \xa0 ]\d{3})+)(?!\d)", lambda m: re.sub(r"\D", "", m.group(1)), text)
    found = set()
    for raw in re.findall(r"\d+(?:[.,]\d+)?", re.sub(r"(\d)[:.]00(?!\d)", r"\1", text)):
        whole, _, fraction = raw.replace(".", ",").partition(",")
        fraction = fraction.rstrip("0")
        found.add((whole.lstrip("0") or "0") + (f",{fraction}" if fraction else ""))
    return found


def suspicions(post: dict) -> list[str]:
    title, content = plain(post.get("title", "")), plain(post.get("content", ""))
    source_title, source_text = plain(post.get("original_title", "")), plain(post.get("original_text", ""))
    source = f"{source_title} {source_text}"
    hashtags = re.findall(r"#\w+", post.get("hashtags", ""))
    found = []

    if cyrillic_share(f"{title} {content}") < MIN_CYRILLIC_SHARE:
        found.append("мова: менше половини літер — кирилиця")
    elif title and not re.search(r"[Ѐ-ӿ]", title):
        found.append("мова: заголовок без кирилиці")

    # One-digit numbers are often words in the original («dva» -> «2»), so they are not compared.
    extra = sorted(n for n in numbers(f"{title} {content}") - numbers(source) if len(n) > 1)
    if extra:
        found.append("числа, яких немає в оригіналі: " + "; ".join(extra))

    lead_about_ukraine = bool(UKRAINE_RE.search(f"{source_title} {source_text[:LEAD_CHARS]}"))
    if "🇺🇦" in title and not lead_about_ukraine:
        found.append("🇺🇦 у заголовку, а на початку оригіналу України немає")
    if "🇺🇦" not in title and UKRAINE_RE.search(source_title):
        found.append("Україна в заголовку оригіналу, а 🇺🇦 немає")

    unknown = [tag for tag in hashtags[1:] if tag not in ALLOWED_TOPIC_HASHTAGS]
    if unknown:
        found.append("хештег не зі списку: " + " ".join(unknown))
    if "#Україна" in hashtags and not UKRAINE_RE.search(source):
        found.append("#Україна, а в оригіналі України немає")
    if "#ТимчасовийЗахист" in hashtags and not PROTECTION_RE.search(source):
        found.append("#ТимчасовийЗахист, а в оригіналі його немає")

    limit = MAX_CHARS_WITH_PHOTO if post.get("type") == "image" else MAX_CHARS_TEXT
    length = len(title) + len(content) + len(post.get("hashtags", "")) + 4
    if length > limit:
        found.append(f"довжина {length}, ліміт {limit}")
    return found


def rejected_about_zadar(runs: list[dict], since: float) -> list[str]:
    result = {}
    for run in runs:
        if (run.get("timestamp") or "") < time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(since)):
            continue
        for line in (run.get("funnel") or {}).get("rejection_reasons_list") or []:
            title, _, reason = line.partition("→")
            if re.search(r"zadar|zadr", title, re.I) and not reason.strip().startswith(EXPECTED_REJECTIONS):
                result[title.strip(" •")] = reason.split("|")[0].strip()
    return [f"{title} → {reason}" for title, reason in result.items()]


def load_list(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return []
    data = json.loads(text) if text.strip() else []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def format_post(post: dict, reasons: list[str]) -> str:
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(post.get("timestamp", 0)))
    lines = [f"### {when} · {post.get('source')} · {post.get('model')} · {post.get('url')}"]
    lines += [f"⚠️ {reason}" for reason in reasons]
    lines += [f"ОРИГІНАЛ: {plain(post.get('original_title', ''))}", plain(post.get("original_text", "")),
              f"ПОСТ: {plain(post.get('title', ''))}", plain(post.get("content", "")), post.get("hashtags", "")]
    return "\n".join(lines)


def build_report(posts: list[dict], runs: list[dict], days: float, sample: int, now: float) -> str:
    since = now - days * 24 * 60 * 60
    posts = [post for post in posts if float(post.get("timestamp", 0)) >= since]
    if not posts:
        return f"За останні {days:g} дн. постів у {PUBLISHED_FILE} немає."
    checked = [(post, suspicions(post)) for post in posts]
    flagged = [(post, reasons) for post, reasons in checked if reasons]
    clean = [post for post, reasons in checked if not reasons]
    chosen = random.sample(clean, min(sample, len(clean)))

    models = {}
    for post, reasons in checked:
        total, bad = models.get(post.get("model"), (0, 0))
        models[post.get("model")] = (total + 1, bad + bool(reasons))
    parts = [f"# Пости за {days:g} дн.: {len(posts)}; підозрілих {len(flagged)}; випадкових {len(chosen)}",
             "Моделі (усього / підозрілих): " + ", ".join(f"{m} {t}/{b}" for m, (t, b) in sorted(models.items()))]
    parts += ["## Підозрілі"] + ([format_post(post, reasons) for post, reasons in flagged] or ["немає"])
    parts += ["## Випадкові"] + ([format_post(post, []) for post in chosen] or ["немає"])
    parts += ["## Заголовки всіх постів (шукати дублі)", "\n".join(
        f"- {time.strftime('%d.%m %H:%M', time.gmtime(post.get('timestamp', 0)))} {post.get('source')}: "
        f"{plain(post.get('original_title', ''))}" for post in posts)]
    parts += ["## Відхилене фільтром про Задар", "\n".join(rejected_about_zadar(runs, since)) or "немає"]
    return "\n\n".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description="Відбір постів для перевірки якості")
    parser.add_argument("--days", type=float, default=2)
    parser.add_argument("--sample", type=int, default=SAMPLE_SIZE)
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Windows console
    print(build_report(load_list(PUBLISHED_FILE), load_list(ANALYTICS_FILE), args.days, args.sample, time.time()))


if __name__ == "__main__":
    main()
