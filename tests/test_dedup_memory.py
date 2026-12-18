"""T-21 / D-25: пам'ять відхилених новин і промпт фільтра."""
import json
import time
import types

NOW = 1_900_000_000


# --- пам'ять відхилених новин ---

def test_remember_and_load_rejected(bot, tmp_path):
    assert bot.load_rejected(NOW) == []
    (tmp_path / bot.REJECTED_FILE).write_text("")  # workflow робить touch
    assert bot.load_rejected(NOW) == []
    bot.remember_rejected([{"url": "https://a/1", "title": "Old"}], now=NOW - 25 * 3600)
    bot.remember_rejected([{"url": "https://a/2", "title": "Two"}, {"url": "https://a/2", "title": "Two"}], now=NOW)
    memory = bot.load_rejected(NOW)
    assert [item["url"] for item in memory] == ["https://a/2"]  # старше 24 год — забуто, дубль не пишеться
    stored = json.load(open(tmp_path / bot.REJECTED_FILE, encoding="utf-8"))
    assert stored == [{"url": "https://a/2", "title": "Two", "timestamp": NOW}]


def test_scraper_skips_rejected_url_and_title(bot, monkeypatch, tmp_path):
    class Scraper:
        def get(self, url, headers=None, timeout=15):
            return types.SimpleNamespace(status_code=200, text="<rss/>", raise_for_status=lambda: None)

    published = time.gmtime(NOW - 600)
    entries = [
        {"link": "https://023.hr/a/1", "title": "Tučnjava četvorice muškaraca u Zadru", "published_parsed": published},
        {"link": "https://023.hr/a/2", "title": "Isti naslov drugi link", "published_parsed": published},
    ]
    monkeypatch.setattr(bot.cloudscraper, "create_scraper", lambda **kw: Scraper())
    monkeypatch.setattr(bot.feedparser, "parse", lambda text: types.SimpleNamespace(entries=entries, bozo=0))
    monkeypatch.setattr(bot.time, "time", lambda: NOW)
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(tmp_path / "feeds.json", "w"))
    bot.remember_rejected([{"url": "https://023.hr/a/1", "title": "x"},
                           {"url": "https://other/9", "title": "Isti naslov drugi link"}], now=NOW)
    stats = bot._empty_stats()
    bot.scrape_feeds(stats)
    assert stats["funnel"]["already_rejected"] == 2
    assert bot.load_backlog() == []


def test_default_filter_cascade(bot):
    assert bot.FILTER_MODELS[:3] == ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.6-flash"]


def test_filter_prompt_other_source_same_event(bot, monkeypatch):
    captured = {}

    def fake_call(prompt, stats=None, system_instruction=None):
        captured["prompt"] = system_instruction
        return bot.NewsFilterResponse(keep=[0], rejected=[])

    monkeypatch.setattr(bot, "call_gemini_json", fake_call)
    bot.deduplicate_news([{"title": "T", "description": "D", "url": "https://a/1"}], [], bot._empty_stats())
    assert "- ІНШЕ ДЖЕРЕЛО — ТА САМА ПОДІЯ: якщо в HISTORY вже є новина" in captured["prompt"]


def test_filter_prompt_geoblock_not_for_ukraine(bot, monkeypatch):
    """R-20 (03.11): lite відхиляла новини про Україну як «Геоблок» — уточнення власника в КРОЦІ 4.4.
    R-42 (18.12): «Крим» і речення про владу та поліцію Хорватії (D-46)."""
    captured = {}

    def fake_call(prompt, stats=None, system_instruction=None):
        captured["prompt"] = system_instruction
        return bot.NewsFilterResponse(keep=[0], rejected=[])

    monkeypatch.setattr(bot, "call_gemini_json", fake_call)
    bot.deduplicate_news([{"title": "T", "description": "D", "url": "https://a/1"}], [], bot._empty_stats())
    assert ("якщо вони прямо не стосуються українських біженців або українців. УВАГА: події В УКРАЇНІ "
            "(Київ, фронт, Крим, будь-яке українське місто) і події за кордоном, що прямо стосуються війни в Україні "
            "(мирні переговори, санкції, допомога Україні), — це НЕ геоблок: оцінюй їх за КРОКОМ 5.3. "
            "Рішення уряду, міністерств, Сабору й президента Хорватії та операції хорватської поліції й USKOK — "
            "теж НЕ геоблок, навіть якщо в новині згадано Загреб чи інше місто: оцінюй їх за КРОКОМ 5.2.\n"
            "5. СВІТОВИЙ ШУМ") in captured["prompt"]


def test_filter_prompt_owner_edits_03_11_topics(bot, monkeypatch):
    """R-21 (03.11): КРОК 5.1 — рішення міста й культура Задару; КРОК 5.2 — практичне для всієї Хорватії,
    великі концерти й фестивалі будь-якого міста."""
    captured = {}

    def fake_call(prompt, stats=None, system_instruction=None):
        captured["prompt"] = system_instruction
        return bot.NewsFilterResponse(keep=[0], rejected=[])

    monkeypatch.setattr(bot, "call_gemini_json", fake_call)
    bot.deduplicate_news([{"title": "T", "description": "D", "url": "https://a/1"}], [], bot._empty_stats())
    prompt = captured["prompt"]
    assert ("погода, місцевий кримінал, рішення міста і жупанії, культурні події (концерти, виставки, "
            "вистави, фестивалі).\n2. ХОРВАТІЯ") in prompt
    assert ("це КРОК 4.3, відхиляй. Також залишай практичне для всіх жителів Хорватії: нові закони й правила, "
            "зарплати, пенсії й виплати, ціни й тарифи, медицина (HZZO), відкликання товарів, шахрайства, "
            "штормові попередження й метеоалярм для Далмації — "
            "навіть якщо в новині згадане інше місто. Великі концерти й фестивалі загальнонаціонального рівня "
            "в будь-якому місті (зірки, зали на кілька тисяч) — залишай; локальні виставки, вистави й "
            "презентації інших міст — відхиляй.\n3. УКРАЇНА") in prompt
