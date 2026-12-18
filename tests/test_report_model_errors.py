"""T-33 (02.12): у звіті 504 — окремо від 503, «Невдалих викликів Gemini» замість «Повторних спроб»."""
import time

from conftest import Recorder, deadline_error, quota_error, translations, unavailable_error

NOW = 1_900_000_000


def ts(seconds_ago):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(NOW - seconds_ago))


def test_classify_504_as_deadline(bot):
    assert bot.classify_model_error(deadline_error()) == "deadline"
    assert bot.classify_model_error(unavailable_error()) == "unavailable"
    assert bot.classify_model_error(quota_error()) == "quota"
    assert bot.classify_model_error(RuntimeError("Read timed out")) == "timeout"
    assert bot.classify_model_error(RuntimeError("DEADLINE_EXCEEDED")) == "deadline"


def test_deadline_counts_as_model_failure(bot):
    """«Gemini недоступний» (R-22) рахує 504 так само, як 503."""
    assert "deadline" in bot.MODEL_FAILURE_OUTCOMES


def test_all_models_503_or_504_is_still_gemini_unavailable(bot, fake_gemini):
    import pytest
    fake_gemini(bot, {"gemma-4-31b-it": [deadline_error()], "gemini-3.6-flash": [unavailable_error()],
                      "gemini-4-hydrogen": [unavailable_error()], "gemini-3.8-flash": [unavailable_error()],
                      "gemini-3.5-flash-lite": [deadline_error()]})
    stats = bot._empty_stats()
    with pytest.raises(bot.GeminiUnavailable):
        bot.generate_news_texts_json("p", {0}, stats)
    assert [a["outcome"] for a in stats["model_attempts"]] == ["unavailable", "deadline", "unavailable", "unavailable",
                                                              "deadline"]
    assert stats["gemini_retries"] == 5


def test_no_retry_on_same_model_after_504(bot, fake_gemini):
    calls = fake_gemini(bot, {"gemini-3.6-flash": [deadline_error()], "gemma-4-31b-it": [translations(0)]})
    bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert calls == ["gemini-3.6-flash", "gemma-4-31b-it"]


def test_admin_report_shows_504_and_failed_calls(bot, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    stats = bot._empty_stats()
    stats["gemini_retries"] = 2
    stats["model_attempts"] = [{"task": "filter", "model": "gemini-3-flash-preview", "outcome": "deadline"},
                               {"task": "filter", "model": "gemini-3.6-flash", "outcome": "unavailable"},
                               {"task": "filter", "model": "gemini-3.5-flash-lite", "outcome": "ok"}]
    bot.send_analytics_to_admin(stats)
    text = recorder.sent[-1]["data"]["text"]
    assert "Невдалих викликів Gemini: 2" in text
    assert "Повторних спроб" not in text
    assert "🧾 Спроби: 3-flash-preview ⏱ 504 | 3.6-flash 503 | 3.5-flash-lite ✅" in text


def test_weekly_report_shows_504(bot):
    runs = [{"timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(NOW - 3600)),
             "published": {"total": 0}, "funnel": {}, "backlog": {"total_size": 0},
             "model_attempts": [{"task": "filter", "model": "gemini-3-flash-preview", "outcome": "deadline"},
                                {"task": "filter", "model": "gemini-3-flash-preview", "outcome": "unavailable"},
                                {"task": "filter", "model": "gemini-3.5-flash-lite", "outcome": "ok"}]}]
    report = bot.build_weekly_report(runs, NOW)
    assert "3-flash-preview — виконала 0% | спроб 2, вдалих 0 (0%) | 503×1 · ⏱ 504×1" in report \
        or "3-flash-preview — виконала 0% | спроб 2, вдалих 0 (0%) | ⏱ 504×1 · 503×1" in report


# --- R-39, R-43 (18.12): модель, що змовчала, до кінця запуску не викликається — лише в тій самій задачі ---
def test_silent_in_filter_is_still_tried_in_translation(bot, fake_gemini):
    gemma, _, flash, lite = bot.FILTER_MODELS[:4]
    calls = fake_gemini(bot, {gemma: [unavailable_error()], "gemini-4-hydrogen": [deadline_error()],
                              flash: [deadline_error(), translations(0)], lite: [{"keep": [0], "rejected": []}]})
    stats = bot._empty_stats()
    bot.call_gemini_json("prompt", stats, system_instruction="ПРАВИЛА")
    bot.generate_news_texts_json("p", {0}, stats)
    assert flash == bot.TRANSLATE_MODELS[0] == "gemini-3.6-flash"
    assert calls == [*bot.FILTER_MODELS[:4], flash]


def test_silent_in_translation_is_skipped_in_next_chunk(bot, fake_gemini):
    first, second = bot.TRANSLATE_MODELS[:2]
    calls = fake_gemini(bot, {first: [RuntimeError("Read timed out")], second: [translations(0), translations(1)]})
    stats = bot._empty_stats()
    bot.generate_news_texts_json("p", {0}, stats)
    bot.generate_news_texts_json("p", {1}, stats)
    assert calls == [first, second, second]


def test_503_is_not_silence(bot, fake_gemini):
    """503 приходить одразу: таку модель у наступній частині пробуємо знову."""
    first, second = bot.TRANSLATE_MODELS[:2]
    calls = fake_gemini(bot, {first: [unavailable_error(), translations(1)], second: [translations(0)]})
    stats = bot._empty_stats()
    bot.generate_news_texts_json("p", {0}, stats)
    bot.generate_news_texts_json("p", {1}, stats)
    assert calls == [first, second, first]


def test_all_models_silent_earlier_is_gemini_unavailable(bot, fake_gemini):
    import pytest
    calls = fake_gemini(bot, {})
    bot.SILENT_MODELS.update(("translate", model) for model in bot.TRANSLATE_MODELS)
    with pytest.raises(bot.GeminiUnavailable):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert calls == []


def test_silence_is_forgotten_in_the_next_run(load_bot):
    load_bot().SILENT_MODELS.add(("filter", "gemma-4-31b-it"))
    assert load_bot().SILENT_MODELS == set()


# --- R-41 (18.12): переклад чекає 180 с, фільтр — 90 с (таймаут клієнта) ---
def test_only_translation_waits_longer(bot):
    import json
    import types
    timeouts = []

    def generate_content(model, contents, config):
        timeouts.append(config.http_options.timeout if config.http_options else None)
        return types.SimpleNamespace(text=json.dumps({"keep": [0], "rejected": [], **translations(0)}))

    bot.client = types.SimpleNamespace(models=types.SimpleNamespace(generate_content=generate_content))
    bot.call_gemini_json("prompt", bot._empty_stats(), system_instruction="ПРАВИЛА")
    bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert timeouts == [None, bot.TRANSLATE_TIMEOUT_MS]


def test_translation_tries_no_new_model_after_time_budget(bot, fake_gemini, monkeypatch):
    """Job — 20 хв: після 13 хв нових спроб не починаємо, інакше GitHub обірве запуск без коміту стану."""
    import pytest
    first = bot.TRANSLATE_MODELS[0]
    calls = fake_gemini(bot, {first: [deadline_error()]})
    monkeypatch.setattr(bot, "time_budget_left", lambda: False)
    with pytest.raises(bot.GeminiUnavailable):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert calls == [first]


def test_filter_is_not_limited_by_time_budget(bot, fake_gemini, monkeypatch):
    gemma, hydrogen = bot.FILTER_MODELS[:2]
    calls = fake_gemini(bot, {gemma: [unavailable_error()], hydrogen: [{"keep": [0], "rejected": []}]})
    monkeypatch.setattr(bot, "time_budget_left", lambda: False)
    bot.call_gemini_json("prompt", bot._empty_stats(), system_instruction="ПРАВИЛА")
    assert calls == [gemma, hydrogen]
