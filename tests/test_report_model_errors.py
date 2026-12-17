"""T-33 (02.12): у звіті 504 — окремо від 503, «Невдалих викликів Gemini» замість «Повторних спроб»."""
import time

import pytest

from conftest import Recorder, deadline_error, quota_error, translations, unavailable_error


@pytest.fixture(autouse=True)
def one_pass_only(bot):
    """Тут перевіряється одне коло каскаду; друге коло (T-47) — у test_second_pass.py."""
    bot.SECOND_PASS_USED = True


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
    """«Пам'ять» моделей (R-19) і «Gemini недоступний» (R-22) рахують 504 так само, як і раніше."""
    assert "deadline" in bot.MODEL_FAILURE_OUTCOMES
    runs = [{"timestamp": ts(7000), "model_attempts": [{"task": "filter", "model": "p", "outcome": "deadline"}]},
            {"timestamp": ts(3600), "model_attempts": [{"task": "filter", "model": "p", "outcome": "unavailable"}]}]
    assert bot.demoted_models(runs, "filter", NOW) == {"p"}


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
