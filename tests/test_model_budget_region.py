"""R-38: порядок каскаду сталий (без «пам'яті» моделей і бюджету перекладу); D-13: 400 «User location is not supported»."""
import json
import time

import pytest

from conftest import FakeAPIError, Recorder, translations, unavailable_error

SHARED = "gemini-3.6-flash"


def location_error():
    return FakeAPIError(400, "FAILED_PRECONDITION. {'error': {'code': 400, "
                             "'message': 'User location is not supported for the API use.'}}")


def ts(epoch):
    """Timestamp у форматі analytics.json, що повертається назад через _run_epoch()."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))


def run_with(epoch, model, n, task="filter", outcome="ok"):
    return {"timestamp": ts(epoch), "model_attempts": [{"task": task, "model": model, "outcome": outcome}] * n,
            # поля, які писали запуски до R-38: старий analytics.json має читатись без помилок
            "demoted_models": [f"{task}: {model}"], "translate_budget_deferred": [model]}


NOON_UTC = 1_793_448_000  # 31.10.2026 12:00 UTC


def test_translation_order_ignores_calls_already_made_today(bot, fake_gemini, monkeypatch, tmp_path):
    """R-38: виклики за добу не змінюють порядок — до lite черга доходить останньою."""
    shared = ["gemini-4-hydrogen", "gemini-3.8-flash", SHARED]
    json.dump([run_with(NOON_UTC - 3600, model, 15) for model in shared], open(tmp_path / "analytics.json", "w"))
    monkeypatch.setattr(bot.time, "time", lambda: NOON_UTC)
    script = {model: [unavailable_error()] for model in bot.TRANSLATE_MODELS[:3]}
    script["gemini-3.8-flash"] = [translations(0)]
    calls = fake_gemini(bot, script)
    assert bot.generate_news_texts_json("prompt", {0}, bot._empty_stats())[0]["id"] == 0
    assert calls == [SHARED, "gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.8-flash"]


def test_failed_runs_do_not_change_cascades(bot, monkeypatch, tmp_path):
    """R-38: моделі, що не відповідали в попередніх запусках, у main() не відкладаються; старі файли читаються."""
    before = list(bot.FILTER_MODELS), list(bot.TRANSLATE_MODELS)
    json.dump([run_with(time.time() - ago, model, 1, task=task, outcome="unavailable")
               for ago in (7000, 3600) for task, model in (("filter", before[0][0]), ("translate", SHARED))],
              open(tmp_path / "analytics.json", "w"))
    seen = []
    monkeypatch.setattr(bot, "scrape_feeds", lambda stats=None: None)

    def unavailable(stats=None):  # запуск «☁️ Gemini недоступний» — звіт адміну надсилається
        seen.append((list(bot.FILTER_MODELS), list(bot.TRANSLATE_MODELS)))
        raise bot.GeminiUnavailable("фільтрація новин: 503")

    monkeypatch.setattr(bot, "process_backlog", unavailable)
    monkeypatch.setattr(bot.genai, "Client", lambda **kw: None)
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    bot.main()
    assert seen == [before]
    saved = json.load(open(tmp_path / "analytics.json"))[-1]
    assert "demoted_models" not in saved and "translate_budget_deferred" not in saved
    texts = "".join(item["data"]["text"] for item in recorder.sent)
    assert "Звіт" in texts and "⏬" not in texts and "💰" not in texts


def test_location_error_stops_cascade(bot, fake_gemini):
    calls = fake_gemini(bot, {bot.FILTER_MODELS[0]: [location_error()]})
    stats = bot._empty_stats()
    with pytest.raises(bot.GeminiRegionUnavailable):
        bot.call_gemini_json("prompt", stats)
    assert calls == [bot.FILTER_MODELS[0]]  # решта каскаду не викликається
    assert stats["model_attempts"][0]["outcome"] == "location"


def test_filter_location_error_propagates_without_alert(bot, fake_gemini, monkeypatch):
    fake_gemini(bot, {bot.FILTER_MODELS[0]: [location_error()]})
    alerts = []
    monkeypatch.setattr(bot, "send_alert_to_admin", alerts.append)
    articles = [{"title": "Novost iz Zadra", "description": "Opis", "url": "https://023.hr/a/", "source": "023"}]
    with pytest.raises(bot.GeminiRegionUnavailable):
        bot.deduplicate_news(articles, [], bot._empty_stats())
    assert alerts == []


def test_translation_location_error_keeps_failure_counter(bot, monkeypatch, tmp_path):
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(tmp_path / "feeds.json", "w"))
    now = 1_900_000_000
    json.dump([{"title": "Novost broj 1 iz Zadra danas", "description": "Opis " * 20,
                "url": "https://www.023.hr/v-1/", "image_urls": ["https://x/p.jpg"], "source": "023",
                "timestamp": now}], open(tmp_path / "news_backlog.json", "w"))
    monkeypatch.setattr(bot.time, "time", lambda: now + 100)
    monkeypatch.setattr(bot, "deduplicate_news", lambda a, h=None, stats=None: ([a[0]], []))

    def region(*args, **kwargs):
        raise bot.GeminiRegionUnavailable("переклад новин: регіон")

    monkeypatch.setattr(bot, "generate_news_texts_json", region)
    stats = bot._empty_stats()
    with pytest.raises(bot.GeminiRegionUnavailable):
        bot.process_backlog(stats)
    backlog = json.load(open(tmp_path / "news_backlog.json"))
    assert [item["url"] for item in backlog] == ["https://www.023.hr/v-1/"]
    assert "translation_failures" not in backlog[0]
    assert stats["errors_count"] == 0


def test_region_blocked_run_stays_green_and_reports(bot, monkeypatch, tmp_path):
    def region(stats=None):
        raise bot.GeminiRegionUnavailable("фільтрація новин: регіон")

    monkeypatch.setattr(bot, "scrape_feeds", lambda stats=None: None)
    monkeypatch.setattr(bot, "process_backlog", region)
    monkeypatch.setattr(bot.genai, "Client", lambda **kw: None)
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    bot.main()  # без SystemExit: запуск зелений
    saved = json.load(open(tmp_path / "analytics.json"))[-1]
    assert saved["gemini_region_blocked"] is True and saved["errors_count"] == 0
    assert any("регіону раннера" in item["data"]["text"] for item in recorder.sent)


def test_weekly_report_lines(bot):
    now = NOON_UTC
    runs = [{"timestamp": ts(now - 3600), "gemini_region_blocked": True, "model_attempts": [
                {"task": "filter", "model": "gemini-3-flash-preview", "outcome": "location"}]},
            {"timestamp": ts(now - 1800), "demoted_models": [f"filter: {SHARED}"],
             "translate_budget_deferred": [SHARED], "model_attempts": [
                {"task": "translate", "model": "gemini-3.5-flash-lite", "outcome": "ok"}]}]
    text = bot.build_weekly_report(runs, now=now)
    assert "🌍 Gemini недоступний з регіону раннера GitHub: 1 запусків" in text
    assert "⏬" not in text and "💰" not in text  # R-38: старі поля в analytics.json ігноруються
    assert "🌍×1" in text


def test_last_filter_model_answers_when_the_rest_are_down(bot, fake_gemini):
    script = {model: [unavailable_error()] for model in bot.FILTER_MODELS[:-1]}
    script["gemini-3.1-flash-lite"] = [{"keep": [0], "rejected": []}]
    calls = fake_gemini(bot, script)
    stats = bot._empty_stats()
    assert bot.call_gemini_json("prompt", stats, system_instruction="ПРАВИЛА").keep == [0]
    assert calls == bot.FILTER_MODELS and stats["models_by_task"]["filter"] == "gemini-3.1-flash-lite"
