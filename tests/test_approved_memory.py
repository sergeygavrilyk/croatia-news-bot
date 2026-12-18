"""T-50 (R-40): пам'ять схвалених фільтром новин — без повторної відмови і без дублів."""
import json
import types

import pytest

from conftest import Recorder

NOW = 1_900_000_000
URL = "https://www.023.hr/v-{}/"


def article(i, **extra):
    return {"title": f"Novost broj {i} iz Zadra danas", "description": "Opis " * 20, "url": URL.format(i),
            "image_urls": ["https://x/p.jpg"], "source": "023", "timestamp": NOW - i, **extra}


def backlog(path):
    return {item["url"]: item for item in json.load(open(path / "news_backlog.json"))}


@pytest.fixture
def cycle(bot, monkeypatch, tmp_path):
    """process_backlog() з підміненими Gemini й Telegram; filter_result / translate_error задає тест."""
    log = types.SimpleNamespace(sent=[], filter_error=None, translate_error=None, keep=None, rejected=())
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(tmp_path / "feeds.json", "w"))
    monkeypatch.setattr(bot.time, "time", lambda: NOW + 100)
    monkeypatch.setattr(bot, "add_og_images", lambda batch, stats=None: None)
    monkeypatch.setattr(bot.requests, "post", Recorder())
    monkeypatch.setattr(bot, "send_to_telegram",
                        lambda text, url, source, images=None: log.sent.append(url) or (True, "image"))

    def call_filter(prompt, stats=None, system_instruction=None):
        if log.filter_error:
            raise log.filter_error
        size = len(json.loads(prompt.split("<CANDIDATES>")[1].split("</CANDIDATES>")[0]))
        keep = list(range(size)) if log.keep is None else log.keep
        return bot.NewsFilterResponse(keep=keep, rejected=[
            {"id": i, "entities_found": [], "reason": reason} for i, reason in log.rejected])

    def translate(prompt, ids, stats=None, id_aliases=None):
        if log.translate_error:
            raise log.translate_error
        return [{"id": i, "title": f"Новина {i}", "content": "Текст.", "hashtags": "#Zadar #Суспільство"}
                for i in sorted(ids)]

    monkeypatch.setattr(bot, "call_gemini_json", call_filter)
    monkeypatch.setattr(bot, "generate_news_texts_json", translate)
    return log


def write(path, *items):
    json.dump(list(items), open(path / "news_backlog.json", "w"))


def test_approved_then_translated_while_filter_is_down(bot, cycle, tmp_path):
    """Запуск 1: фільтр ✅, переклад недоступний. Запуск 2: фільтр недоступний — схвалену перекладаємо, нова чекає."""
    write(tmp_path, article(0))
    cycle.translate_error = bot.GeminiUnavailable("переклад: 503")
    with pytest.raises(bot.GeminiUnavailable):
        bot.process_backlog(bot._empty_stats())
    assert backlog(tmp_path)[URL.format(0)]["approved_at"] == NOW + 100

    write(tmp_path, *backlog(tmp_path).values(), article(1))
    cycle.translate_error, cycle.filter_error = None, bot.GeminiUnavailable("фільтр: 503")
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert cycle.sent == [URL.format(0)]
    assert list(backlog(tmp_path)) == [URL.format(1)] and "approved_at" not in backlog(tmp_path)[URL.format(1)]
    assert stats["approved_without_filter"] == 1


def test_filter_down_without_approved_is_outage(bot, cycle, tmp_path):
    write(tmp_path, article(0))
    cycle.filter_error = bot.GeminiUnavailable("фільтр: 503")
    with pytest.raises(bot.GeminiUnavailable):
        bot.process_backlog(bot._empty_stats())
    assert cycle.sent == []


def test_region_block_does_not_try_translation(bot, cycle, tmp_path):
    write(tmp_path, article(0, approved_at=NOW))
    cycle.filter_error = bot.GeminiRegionUnavailable("регіон")
    with pytest.raises(bot.GeminiRegionUnavailable):
        bot.process_backlog(bot._empty_stats())
    assert cycle.sent == []


def test_broken_filter_answer_still_stops_the_run(bot, cycle, tmp_path):
    """Fail closed (R-05): некоректна відповідь фільтра — не «недоступний», нічого не публікуємо."""
    write(tmp_path, article(0, approved_at=NOW))
    cycle.filter_error = RuntimeError("некоректна відповідь")
    with pytest.raises(RuntimeError):
        bot.process_backlog(bot._empty_stats())
    assert cycle.sent == []


def test_second_thematic_rejection_is_ignored(bot, cycle, tmp_path):
    write(tmp_path, article(0, approved_at=NOW), article(1))
    cycle.keep, cycle.rejected = [], [(0, "Геоблок"), (1, "Геоблок")]
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert cycle.sent == [URL.format(0)] and stats["approved_kept"] == 1
    assert stats["funnel"]["rejected_by_reason"] == {"Геоблок": 1}
    assert [item["url"] for item in json.load(open(tmp_path / bot.REJECTED_FILE))] == [URL.format(1)]


@pytest.mark.parametrize("reason", ["Дубль", "Вже публікувалось"])
def test_duplicate_verdict_removes_approval(bot, cycle, tmp_path, reason):
    write(tmp_path, article(0, approved_at=NOW), article(1))
    cycle.keep, cycle.rejected = [1], [(0, reason)]
    bot.process_backlog(bot._empty_stats())
    assert cycle.sent == [URL.format(1)] and backlog(tmp_path) == {}


def test_approval_is_lost_when_not_compared(bot, cycle, tmp_path, monkeypatch):
    """Поза вікном фільтра схвалена новина не порівнювалась з новими постами — далі вирішує фільтр."""
    monkeypatch.setattr(bot, "MAX_CANDIDATES_PER_FILTER", 1)
    write(tmp_path, article(0), article(5, approved_at=NOW))
    bot.process_backlog(bot._empty_stats())
    assert cycle.sent == [URL.format(0)]
    assert "approved_at" not in backlog(tmp_path)[URL.format(5)]


def test_report_lines(bot, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    stats = bot._empty_stats()
    stats["execution_time"] = 1
    stats.update(approved_without_filter=2, approved_kept=1, errors_count=1)
    bot.send_analytics_to_admin(stats)
    text = recorder.sent[0]["data"]["text"]
    assert "схвалені раніше: 2" in text and "не враховано: 1" in text
