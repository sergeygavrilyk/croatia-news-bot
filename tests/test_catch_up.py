"""T-34 (R-27): надолуження після «Gemini недоступний», переклад частинами, ліміт часу запуску."""
import json
import time
import types

import pytest

from conftest import Recorder

NOW = 1_900_000_000


def ts(offset=0):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW + offset))


def outage_runs(count, published_before=True):
    runs = [{"timestamp": ts(-10_000), "published": {"total": 3}}] if published_before else []
    return runs + [{"timestamp": ts(-3600 * (count - i)), "gemini_unavailable": True,
                    "published": {"total": 0}} for i in range(count)]


def write_state(path, count, runs=None):
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(path / "feeds.json", "w"))
    items = [{"title": f"Novost broj {i} iz Zadra danas", "description": "Opis " * 20,
              "url": f"https://www.023.hr/v-{i}/", "image_urls": ["https://x/p.jpg"], "source": "023",
              "timestamp": NOW - i} for i in range(count)]
    json.dump(items, open(path / "news_backlog.json", "w"))
    if runs is not None:
        json.dump(runs, open(path / "analytics.json", "w"))


@pytest.fixture
def cycle(bot, monkeypatch):
    """Фільтр схвалює все; переклад валідний; Telegram приймає все. Повертає журнал викликів."""
    log = types.SimpleNamespace(filter_sizes=[], translate_ids=[], sent=[], sleeps=[])
    monkeypatch.setattr(bot.time, "time", lambda: NOW + 100)
    monkeypatch.setattr(bot.time, "sleep", lambda s: log.sleeps.append(s))
    monkeypatch.setattr(bot, "scrape_feeds", lambda stats=None: None)

    def fake_filter(articles, history=None, stats=None):
        log.filter_sizes.append(len(articles))
        return list(articles), []

    def fake_translate(prompt, ids, stats=None, id_aliases=None):
        log.translate_ids.append(sorted(ids))
        return [{"id": i, "title": f"Новина {i}", "content": "Текст.", "hashtags": "#Zadar #Суспільство"}
                for i in sorted(ids)]

    monkeypatch.setattr(bot, "deduplicate_news", fake_filter)
    monkeypatch.setattr(bot, "generate_news_texts_json", fake_translate)
    monkeypatch.setattr(bot, "send_to_telegram",
                        lambda text, url, source, images=None: log.sent.append(url) or (True, "image"))
    monkeypatch.setattr(bot, "add_og_images", lambda batch, stats=None: None)
    monkeypatch.setattr(bot.requests, "post", Recorder())
    return log


def backlog_urls(path):
    return [item["url"] for item in json.load(open(path / "news_backlog.json"))]


# --- розмір партії -----------------------------------------------------------------------------
@pytest.mark.parametrize("streak, expected", [(0, 3), (1, 6), (2, 9), (3, 12), (5, 12)])
def test_choose_batch_size_grows_with_outage_streak(bot, streak, expected):
    assert bot.choose_batch_size(outage_runs(streak)) == expected


def test_choose_batch_size_counts_only_latest_outages(bot):
    runs = [{"gemini_unavailable": True}, {"gemini_unavailable": True}, {"published": {"total": 3}}]
    assert bot.choose_batch_size(runs) == bot.BATCH_SIZE  # останній запуск був звичайним
    assert bot.choose_batch_size([]) == bot.BATCH_SIZE
    # 400 «location» (D-13) і звичайні помилки — не «Gemini недоступний»
    assert bot.choose_batch_size([{"gemini_region_blocked": True}, {"errors_count": 1}]) == bot.BATCH_SIZE


# --- звичайний запуск: як раніше -----------------------------------------------------------------
def test_normal_run_unchanged(bot, cycle, tmp_path):
    write_state(tmp_path, 30)
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert cycle.filter_sizes == [bot.MAX_CANDIDATES_PER_FILTER]  # 25
    assert cycle.translate_ids == [[0, 1, 2]]  # один запит перекладу
    assert len(cycle.sent) == 3 and stats["published"]["total"] == 3
    assert stats["batch_size"] == 3 and stats["filter_candidates_limit"] == 25
    assert cycle.sleeps.count(bot.POST_PUBLICATION_DELAY_SECONDS) == 2


# --- надолуження -------------------------------------------------------------------------------
def test_catch_up_after_outage_streak(bot, cycle, tmp_path):
    write_state(tmp_path, 60, outage_runs(3))
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert cycle.filter_sizes == [bot.CATCH_UP_CANDIDATES_PER_FILTER]  # 40
    assert cycle.translate_ids == [[0, 1, 2]] * 4  # 12 новин частинами по 3
    assert len(cycle.sent) == 12 and stats["published"]["total"] == 12
    assert stats["batch_size"] == 12 and stats["filter_candidates_limit"] == 40
    assert cycle.sleeps.count(bot.PRE_TRANSLATION_DELAY_SECONDS) == 4
    assert cycle.sleeps.count(bot.POST_PUBLICATION_DELAY_SECONDS) == 11  # без паузи після останнього
    # схвалені, але не взяті в партію, лишаються в черзі; опубліковані — ні
    left = backlog_urls(tmp_path)
    assert len(left) == 48 and not set(cycle.sent) & set(left)


def test_catch_up_through_main_is_saved_and_reported(bot, cycle, tmp_path, monkeypatch):
    write_state(tmp_path, 10, outage_runs(1))
    monkeypatch.setattr(bot.genai, "Client", lambda **kw: types.SimpleNamespace(models=None))
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    bot.main()
    saved = json.load(open(tmp_path / "analytics.json"))[-1]
    assert saved["batch_size"] == 6 and saved["published"]["total"] == 6
    assert bot.RUN_STARTED == NOW + 100  # ліміт часу рахується від старту запуску
    text = recorder.sent[-1]["data"]["text"]
    assert "⏩ Надолуження: партія до 6 новин, фільтр — до 40 кандидатів" in text


def test_fewer_approved_than_batch(bot, cycle, tmp_path, monkeypatch):
    write_state(tmp_path, 20, outage_runs(3))
    monkeypatch.setattr(bot, "deduplicate_news", lambda a, h=None, stats=None: (a[:4], []))
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert cycle.translate_ids == [[0, 1, 2], [0]] and stats["published"]["total"] == 4


# --- переклад частинами: збої ------------------------------------------------------------------
def test_outage_in_second_chunk_keeps_rest_without_failures(bot, cycle, tmp_path, monkeypatch):
    write_state(tmp_path, 20, outage_runs(2))  # партія 9
    calls = []

    def translate(prompt, ids, stats=None, id_aliases=None):
        calls.append(sorted(ids))
        if len(calls) == 2:
            raise bot.GeminiUnavailable("переклад новин: Gemini недоступний")
        return [{"id": i, "title": f"Новина {i}", "content": "Текст.", "hashtags": "#Zadar #Суспільство"}
                for i in sorted(ids)]

    monkeypatch.setattr(bot, "generate_news_texts_json", translate)
    stats = bot._empty_stats()
    bot.process_backlog(stats)  # без винятку: частину вже опубліковано
    assert len(cycle.sent) == 3 and stats["translation_deferred"] == 6
    assert len(calls) == 2  # третю частину не пробували
    backlog = json.load(open(tmp_path / "news_backlog.json"))
    assert all("translation_failures" not in item for item in backlog)
    assert not set(cycle.sent) & {item["url"] for item in backlog}
    assert stats["errors_count"] == 0 and not stats.get("gemini_unavailable")


def test_outage_in_first_chunk_still_raises(bot, cycle, tmp_path, monkeypatch):
    write_state(tmp_path, 20, outage_runs(2))

    def down(*args, **kwargs):
        raise bot.GeminiUnavailable("переклад новин: Gemini недоступний")

    monkeypatch.setattr(bot, "generate_news_texts_json", down)
    with pytest.raises(bot.GeminiUnavailable):
        bot.process_backlog(bot._empty_stats())
    assert cycle.sent == []


def test_error_in_second_chunk_marks_only_that_chunk(bot, cycle, tmp_path, monkeypatch):
    write_state(tmp_path, 20, outage_runs(2))  # партія 9
    calls = []

    def translate(prompt, ids, stats=None, id_aliases=None):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("bad json")
        return [{"id": i, "title": f"Новина {i}", "content": "Текст.", "hashtags": "#Zadar #Суспільство"}
                for i in sorted(ids)]

    monkeypatch.setattr(bot, "generate_news_texts_json", translate)
    alerts = []
    monkeypatch.setattr(bot, "send_alert_to_admin", alerts.append)
    stats = bot._empty_stats()
    with pytest.raises(RuntimeError):
        bot.process_backlog(stats)
    backlog = {item["url"]: item for item in json.load(open(tmp_path / "news_backlog.json"))}
    failed = [url for url, item in backlog.items() if item.get("translation_failures")]
    assert sorted(failed) == sorted(f"https://www.023.hr/v-{i}/" for i in (3, 4, 5))  # лише друга частина
    assert len(cycle.sent) == 3 and not set(cycle.sent) & set(backlog)
    assert stats["errors_count"] == 1 and len(alerts) == 1


# --- ліміт часу запуску ------------------------------------------------------------------------
def test_time_budget_stops_new_posts(bot, cycle, tmp_path):
    write_state(tmp_path, 10)
    bot.RUN_STARTED = NOW + 100 - bot.RUN_TIME_BUDGET_SECONDS - 1
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert len(cycle.sent) == 1 and stats["time_budget_deferred"] == 2  # перший пост — завжди
    left = backlog_urls(tmp_path)
    assert "https://www.023.hr/v-1/" in left and "https://www.023.hr/v-2/" in left
    assert all("translation_failures" not in item for item in json.load(open(tmp_path / "news_backlog.json")))


def test_time_budget_stops_new_chunks(bot, cycle, tmp_path):
    write_state(tmp_path, 20, outage_runs(1))  # партія 6
    bot.RUN_STARTED = NOW + 100 - bot.RUN_TIME_BUDGET_SECONDS - 1
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert len(cycle.translate_ids) == 1 and len(cycle.sent) == 1
    assert stats["time_budget_deferred"] == 5


def test_no_time_budget_outside_main(bot):
    assert bot.RUN_STARTED is None and bot.time_budget_left()


# --- звіти -------------------------------------------------------------------------------------
def test_admin_report_lines(bot, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    stats = bot._empty_stats()
    bot.send_analytics_to_admin(stats)
    plain = recorder.sent[-1]["data"]["text"]
    assert "Надолуження" not in plain and "⏸" not in plain and "лишились у черзі до наступного" not in plain
    stats.update(batch_size=12, filter_candidates_limit=40, translation_deferred=6, time_budget_deferred=2)
    bot.send_analytics_to_admin(stats)
    text = recorder.sent[-1]["data"]["text"]
    assert "⏩ Надолуження: партія до 12 новин, фільтр — до 40 кандидатів" in text
    assert "⏸ Переклад відкладено (Gemini недоступний посеред партії): 6 новин" in text
    assert "⏱ Запуск довше 13 хв: 2 новин лишились у черзі" in text


def test_dry_run_filter_report_shows_batch_size(bot, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    article = {"title": "Novost", "url": "https://a/1", "source": "023"}
    bot.send_dry_run_filter_report([article], [article], [], bot._empty_stats(), 12)
    assert "у пости підуть перші 12" in recorder.sent[-1]["data"]["text"]
