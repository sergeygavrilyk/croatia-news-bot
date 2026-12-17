"""T-47 (R-37, 17.12): усі моделі недоступні → пауза 3 хв і ще один прохід каскаду, один раз за запуск."""
import pytest

from conftest import (FakeAPIError, Recorder, deadline_error, quota_error, translations,
                      unavailable_error)

NOW = 1_900_000_000


@pytest.fixture
def clock(bot, monkeypatch):
    """Годинник, який рухає лише time.sleep; bot.RUN_STARTED = NOW."""
    state = {"now": NOW, "sleeps": []}

    def sleep(seconds):
        state["sleeps"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr(bot.time, "time", lambda: state["now"])
    monkeypatch.setattr(bot.time, "sleep", sleep)
    bot.RUN_STARTED = NOW
    return state


def down(models, times=1):
    return {model: [unavailable_error() for _ in range(times)] for model in models}


def test_second_pass_rescues_filter(bot, fake_gemini, clock):
    script = down(bot.FILTER_MODELS)
    script[bot.FILTER_MODELS[1]].append({"keep": [0], "rejected": [], "updates": []})
    calls = fake_gemini(bot, script)
    stats = bot._empty_stats()
    kept, _ = bot.deduplicate_news([{"title": "Novost iz Zadra", "description": "Opis", "url": "https://a/1"}],
                                   [], stats)
    assert len(kept) == 1
    assert calls == bot.FILTER_MODELS + bot.FILTER_MODELS[:2]
    assert clock["sleeps"] == [180]
    assert stats["second_pass"] == {"task": "filter", "ok": True}


def test_second_pass_rescues_translation(bot, fake_gemini, clock):
    script = down(bot.TRANSLATE_MODELS)
    script[bot.TRANSLATE_MODELS[0]].append(translations(0))
    fake_gemini(bot, script)
    stats = bot._empty_stats()
    assert bot.generate_news_texts_json("p", {0}, stats)[0]["id"] == 0
    assert stats["second_pass"] == {"task": "translate", "ok": True}


def test_only_one_second_pass_per_run(bot, fake_gemini, clock):
    calls = fake_gemini(bot, down(bot.TRANSLATE_MODELS, times=3))
    stats = bot._empty_stats()
    for expected_calls in (10, 15):  # 1-й запит — два кола, 2-й — одне
        with pytest.raises(bot.GeminiUnavailable):
            bot.generate_news_texts_json("p", {0}, stats)
        assert len(calls) == expected_calls
    assert clock["sleeps"] == [180]
    assert stats["second_pass"] == {"task": "translate", "ok": False}


def test_no_second_pass_when_pause_does_not_fit(bot, fake_gemini, clock):
    clock["now"] = NOW + bot.RUN_TIME_BUDGET_SECONDS - bot.SECOND_PASS_PAUSE_SECONDS + 1
    calls = fake_gemini(bot, down(bot.TRANSLATE_MODELS))
    stats = bot._empty_stats()
    with pytest.raises(bot.GeminiUnavailable):
        bot.generate_news_texts_json("p", {0}, stats)
    assert len(calls) == 5 and clock["sleeps"] == [] and stats["second_pass"] is None


def test_second_pass_stops_at_time_budget(bot, monkeypatch, clock):
    """Моделі мовчать по 90 с: перше коло 7,5 хв + пауза 3 хв, далі нові виклики лише до 13-ї хвилини."""
    import types
    calls = []

    def generate_content(model, contents, config):
        calls.append(model)
        clock["now"] += 90
        raise deadline_error()

    bot.client = types.SimpleNamespace(models=types.SimpleNamespace(generate_content=generate_content))
    with pytest.raises(bot.GeminiUnavailable, match="понад 13 хв"):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert len(calls) == 7
    assert clock["now"] - NOW <= bot.RUN_TIME_BUDGET_SECONDS + 90


def test_no_second_pass_when_all_quotas_are_spent(bot, fake_gemini, clock):
    fake_gemini(bot, {model: [quota_error()] for model in bot.TRANSLATE_MODELS})
    with pytest.raises(bot.GeminiUnavailable):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert clock["sleeps"] == []


def test_no_second_pass_for_region_or_real_error(bot, fake_gemini, clock):
    location = FakeAPIError(400, "FAILED_PRECONDITION. User location is not supported for the API use.")
    fake_gemini(bot, {bot.TRANSLATE_MODELS[0]: [location]})
    with pytest.raises(bot.GeminiRegionUnavailable):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    fake_gemini(bot, {model: ["not json"] for model in bot.TRANSLATE_MODELS})
    with pytest.raises(RuntimeError):
        bot.generate_news_texts_json("p", {0}, bot._empty_stats())
    assert clock["sleeps"] == []


def test_model_that_answered_in_second_pass_is_not_a_failure(bot):
    """«Пам'ять» (R-19): 503 у першому колі й відповідь у другому — модель у цьому запуску відповіла."""
    stamp = bot.time.strftime("%Y-%m-%d %H:%M:%S", bot.time.localtime(NOW - 3600))
    run = {"timestamp": stamp, "model_attempts": [
        {"task": "filter", "model": "m", "outcome": "unavailable"},
        {"task": "filter", "model": "m", "outcome": "ok"}]}
    assert bot.demoted_models([run, run], "filter", NOW) == set()


@pytest.mark.parametrize("ok, text", [(True, "допомогло ✅"), (False, "не допомогло")])
def test_report_line(bot, monkeypatch, ok, text):
    recorder = Recorder()
    monkeypatch.setattr(bot.requests, "post", recorder)
    stats = {**bot._empty_stats(), "execution_time": 1, "second_pass": {"task": "filter", "ok": ok}}
    bot.send_analytics_to_admin(stats)
    assert f"🔁 Друге коло (фільтр, пауза 3 хв): {text}" in recorder.sent[0]["data"]["text"]
