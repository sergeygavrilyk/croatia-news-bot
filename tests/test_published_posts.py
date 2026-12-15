"""T-38 (R-32): архів опублікованих постів (7 днів) і відбір для перевірки якості."""
import importlib.util
import json
import pathlib
import re

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
NOW = 1_900_000_000
DAY = 24 * 60 * 60


@pytest.fixture
def qc():
    spec = importlib.util.spec_from_file_location("quality_check_under_test", ROOT / "quality_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def article(i=0):
    return {"title": f"Naslov {i}", "description": "Opis vijesti.", "url": f"https://www.novilist.hr/v-{i}/",
            "image_urls": [], "source": "Zadarski list", "timestamp": NOW - i}


TRANSLATION = {"title": "Новина", "content": "Текст.", "hashtags": "#Zadar #Суспільство"}


def post(**changes):
    return {"timestamp": NOW, "url": "https://023.hr/a/", "source": "023", "model": "gemma-4-31b-it", "type": "text",
            "original_title": "Grad Zadar gradi 40 stanova", "original_text": "Cijena je 2.389.680,15 eura, od 18 sati.",
            "title": "Задар будує 40 квартир", "content": "Ціна — <b>2 389 680,15 €</b>, з 18:00.",
            "hashtags": "#Zadar #Економіка", **changes}


# --- бот ---
def test_remember_published_saves_both_texts(bot):
    bot.remember_published(article(), TRANSLATION, "gemma-4-31b-it", "text", now=NOW)
    saved = json.load(open(bot.PUBLISHED_FILE, encoding="utf-8"))
    assert saved == [{"timestamp": NOW, "url": "https://www.novilist.hr/v-0/", "source": "Zadarski list",
                      "model": "gemma-4-31b-it", "type": "text", "is_update": False,
                      "original_title": "Naslov 0", "original_text": "Opis vijesti.", **TRANSLATION}]


def test_keeps_only_7_days(bot):
    assert bot.PUBLISHED_KEEP_DAYS == 7
    for i, age in enumerate((8, 6.9, 0)):
        bot.remember_published(article(i), TRANSLATION, None, "text", now=NOW - age * DAY)
    assert [p["original_title"] for p in bot.load_published_posts()] == ["Naslov 1", "Naslov 2"]


@pytest.mark.parametrize("text", ["", "{не json", "{}"])
def test_empty_or_broken_file_starts_over(bot, text):
    open(bot.PUBLISHED_FILE, "w", encoding="utf-8").write(text)
    assert bot.load_published_posts() == []


def prepare_run(bot, monkeypatch, tmp_path, send):
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(tmp_path / "feeds.json", "w"))
    json.dump([article(0), article(1)], open(tmp_path / "news_backlog.json", "w"))
    monkeypatch.setattr(bot.time, "time", lambda: NOW + 100)
    monkeypatch.setattr(bot, "deduplicate_news", lambda a, h=None, stats=None: (a, []))
    monkeypatch.setattr(bot, "add_og_images", lambda batch, stats=None: None)

    def fake_translate(prompt, ids, stats=None, id_aliases=None):
        stats["models_by_task"]["translate"] = "gemini-4-hydrogen"
        return [{"id": i, **TRANSLATION} for i in ids]

    monkeypatch.setattr(bot, "generate_news_texts_json", fake_translate)
    monkeypatch.setattr(bot, "send_to_telegram", send)


def test_only_confirmed_posts_are_archived(bot, monkeypatch, tmp_path):
    prepare_run(bot, monkeypatch, tmp_path, lambda text, url, *a: (url.endswith("v-0/"), "text"))
    bot.process_backlog(bot._empty_stats())
    assert [(p["url"], p["model"]) for p in bot.load_published_posts()] == [
        ("https://www.novilist.hr/v-0/", "gemini-4-hydrogen")]


def test_archive_failure_does_not_break_publication(bot, monkeypatch, tmp_path):
    prepare_run(bot, monkeypatch, tmp_path, lambda *a: (True, "text"))

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(bot, "remember_published", broken)
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert stats["published"]["total"] == 2 and stats["errors_count"] == 0
    assert len(bot.load_history(bot.HISTORY_FILE)) == 2 and bot.load_backlog() == []


def test_dry_run_sandbox_and_workflow_commit(bot):
    open(bot.PUBLISHED_FILE, "w").write("[]")
    sandbox = bot._enter_dry_run_sandbox()
    assert (pathlib.Path(sandbox) / bot.PUBLISHED_FILE).exists()
    workflow = (ROOT / ".github/workflows/news_bot_run.yml").read_text(encoding="utf-8")
    assert workflow.count("published_posts.json") == 2  # touch + git add


# --- quality_check.py ---
def test_good_post_has_no_suspicions(qc):
    assert qc.suspicions(post()) == []


@pytest.mark.parametrize("changes, expected", [
    ({"title": "Penava traži izlazak", "content": "Predsjednik stranke zatražio je odluku."}, "мова: менше половини"),
    ({"title": "Grad Zadar gradi stanove", "content": "Місто оголосило про будівництво нових квартир."}, "мова: заголовок без кирилиці"),
    ({"content": "Ціна — 2 398 680,15 €."}, "числа, яких немає в оригіналі: 2398680,15"),
    ({"title": "🇺🇦 Задар будує 40 квартир"}, "🇺🇦 у заголовку"),
    ({"original_title": "Ukrajina i 40 stanova"}, "Україна в заголовку оригіналу"),
    ({"hashtags": "#Zadar #Новини"}, "хештег не зі списку: #Новини"),
    ({"hashtags": "#Zadar #Україна"}, "#Україна, а в оригіналі"),
    ({"hashtags": "#Zadar #ТимчасовийЗахист"}, "#ТимчасовийЗахист, а в оригіналі"),
    ({"type": "image", "content": "Текст " * 150}, "довжина"),
])
def test_each_suspicion(qc, changes, expected):
    assert any(reason.startswith(expected) for reason in qc.suspicions(post(**changes)))


def test_numbers_in_different_notations(qc):
    assert qc.numbers("15.000 eura, 1.5 i 10:00, 9.30") == qc.numbers("15 000 €, 1,50 і 10, 09,3")


def test_constants_match_the_bot(qc, bot):
    prompt = bot._build_translation_prompt([article()])
    listed = re.search(r"тематичні хештеги тільки з цього списку: ([^.]+)\.", prompt).group(1)
    assert tuple(listed.split(", ")) == qc.ALLOWED_TOPIC_HASHTAGS
    assert f"за {qc.MAX_CHARS_WITH_PHOTO} символів" in prompt and f"за {qc.MAX_CHARS_TEXT} символів" in prompt
    assert qc.LEAD_CHARS == bot.STOP_WORDS_DESCRIPTION_CHARS
    assert qc.PUBLISHED_FILE == bot.PUBLISHED_FILE and qc.ANALYTICS_FILE == bot.ANALYTICS_FILE
    assert set(qc.EXPECTED_REJECTIONS) <= set(bot.REJECTION_CATEGORIES)


def test_report_takes_period_flagged_and_sample(qc):
    posts = [post(timestamp=NOW - 3 * DAY, original_title="Stara vijest"), post(hashtags="#Zadar #Новини")]
    posts += [post(url=f"https://023.hr/{i}/") for i in range(8)]
    runs = [{"timestamp": "2030-03-17 10:00:00", "funnel": {"rejection_reasons_list": [
        "• Koncert u Zadru → Не за тематикою (концерт) | Сутності: Zadar",
        "• Zadar slavi → Спорт (матч) | Сутності: Zadar",
        "• Požar u Splitu → Побут інших міст (пожежа) | Сутності: Split"]}}]
    report = qc.build_report(posts, runs, days=2, sample=5, now=NOW)
    assert "Пости за 2 дн.: 9; підозрілих 1; випадкових 5" in report
    assert "gemma-4-31b-it 9/1" in report and "Stara vijest" not in report
    assert "Koncert u Zadru → Не за тематикою (концерт)" in report
    assert "Zadar slavi" not in report and "Požar u Splitu" not in report


def test_report_without_posts(qc, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert qc.load_list(qc.PUBLISHED_FILE) == []
    open(qc.PUBLISHED_FILE, "w").close()
    assert "постів у published_posts.json немає" in qc.build_report(qc.load_list(qc.PUBLISHED_FILE), [], 2, 5, NOW)
