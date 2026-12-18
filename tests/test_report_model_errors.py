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
    assert [a["outcome"] for a in stats["model_attempts"]] == ["deadline", "unavailable", "unavailable", "unavailable",
                                                              "deadline"]
    assert stats["gemini_retries"] == 5


def test_no_retry_on_same_model_after_504(bot, fake_gemini):
    calls = fake_gemini(bot, {"gemma-4-31b-it": [deadline_error()], "gemini-4-hydrogen": [translations(0)]})
    bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert calls == ["gemma-4-31b-it", "gemini-4-hydrogen"]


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


# --- R-39 (18.12): модель, що змовчала, до кінця запуску не викликається ---
def test_silent_in_filter_is_skipped_in_translation(bot, fake_gemini):
    gemma, hydrogen = bot.FILTER_MODELS[:2]
    calls = fake_gemini(bot, {gemma: [deadline_error()],
                              hydrogen: [{"keep": [0], "rejected": []}, translations(0)]})
    stats = bot._empty_stats()
    bot.call_gemini_json("prompt", stats, system_instruction="ПРАВИЛА")
    bot.generate_news_texts_json("p", {0}, stats)
    assert calls == [gemma, hydrogen, hydrogen]


def test_silent_in_translation_is_skipped_in_next_chunk(bot, fake_gemini):
    gemma, hydrogen = bot.TRANSLATE_MODELS[:2]
    calls = fake_gemini(bot, {gemma: [RuntimeError("Read timed out")], hydrogen: [translations(0), translations(1)]})
    stats = bot._empty_stats()
    bot.generate_news_texts_json("p", {0}, stats)
    bot.generate_news_texts_json("p", {1}, stats)
    assert calls == [gemma, hydrogen, hydrogen]


def test_503_is_not_silence(bot, fake_gemini):
    """503 приходить одразу: таку модель у наступній частині пробуємо знову."""
    gemma, hydrogen = bot.TRANSLATE_MODELS[:2]
    calls = fake_gemini(bot, {gemma: [unavailable_error(), translations(1)], hydrogen: [translations(0)]})
    stats = bot._empty_stats()
    bot.generate_news_texts_json("p", {0}, stats)
    bot.generate_news_texts_json("p", {1}, stats)
    assert calls == [gemma, hydrogen, gemma]


def test_all_models_silent_earlier_is_gemini_unavailable(bot, fake_gemini):
    import pytest
    calls = fake_gemini(bot, {})
    bot.SILENT_MODELS.update(bot.TRANSLATE_MODELS)
    with pytest.raises(bot.GeminiUnavailable):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert calls == []


def test_silence_is_forgotten_in_the_next_run(load_bot):
    load_bot().SILENT_MODELS.add("gemma-4-31b-it")
    assert load_bot().SILENT_MODELS == set()
