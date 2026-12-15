"""T-35 (11.12): новий каскад перекладу і денна статистика моделей у model_stats.json (90 днів)."""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run(day="2026-12-11", attempts=(), published=None, rejected=None):
    stats = {"timestamp": f"{day} 17:01:32", "model_attempts": [
        {"task": task, "model": model, "outcome": outcome} for task, model, outcome in attempts]}
    if published:
        stats["published_by_model"] = published
    if rejected:
        stats["translation_rejected_by_model"] = rejected
    return stats


def test_translate_cascade_order(bot):
    assert bot.TRANSLATE_MODELS == ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.8-flash",
                                    "gemini-3.6-flash", "gemini-3.5-flash-lite"]


def test_daily_totals_by_task_and_model(bot):
    data = bot.add_run_to_model_stats({}, run(attempts=[
        ("filter", "gemini-3.6-flash", "unavailable"), ("filter", "gemini-3.1-flash-lite", "ok"),
        ("translate", "gemma-4-31b-it", "deadline"), ("translate", "gemini-3.6-flash", "ok"),
        ("translate", "gemma-4-31b-it", "ok")],
        published={"gemini-3.6-flash": 2, "gemma-4-31b-it": 3},
        rejected={"gemma-4-31b-it": {"чужий алфавіт": 1}}))
    data = bot.add_run_to_model_stats(data, run(attempts=[("translate", "gemma-4-31b-it", "ok")],
                                                published={"gemma-4-31b-it": 1}))
    day = data["2026-12-11"]
    assert day["runs"] == 2
    assert day["tasks"]["filter"]["gemini-3.6-flash"] == {"calls": 1, "unavailable": 1}
    assert day["tasks"]["translate"]["gemma-4-31b-it"] == {
        "calls": 3, "deadline": 1, "ok": 2, "published": 4, "rejected": {"чужий алфавіт": 1}}
    assert day["tasks"]["translate"]["gemini-3.6-flash"] == {"calls": 1, "ok": 1, "published": 2}


def test_keeps_only_last_90_days(bot):
    data = {f"2026-09-{d:02d}": {"runs": 1, "tasks": {}} for d in range(1, 31)}
    data.update({f"2026-10-{d:02d}": {"runs": 1, "tasks": {}} for d in range(1, 32)})
    data.update({f"2026-11-{d:02d}": {"runs": 1, "tasks": {}} for d in range(1, 31)})
    data = bot.add_run_to_model_stats(data, run(day="2026-12-01"))
    assert len(data) == bot.MODEL_STATS_KEEP_DAYS == 90
    assert min(data) == "2026-09-03" and max(data) == "2026-12-01"


def test_save_and_load_roundtrip(bot):
    bot.save_model_stats(run(attempts=[("translate", "gemini-4-hydrogen", "quota")]))
    bot.save_model_stats(run(attempts=[("translate", "gemini-4-hydrogen", "ok")], published={"gemini-4-hydrogen": 1}))
    data = json.load(open(bot.MODEL_STATS_FILE, encoding="utf-8"))
    assert data["2026-12-11"]["tasks"]["translate"]["gemini-4-hydrogen"] == {
        "calls": 2, "quota": 1, "ok": 1, "published": 1}
    assert bot.load_model_stats() == data


def test_broken_file_starts_over(bot):
    open(bot.MODEL_STATS_FILE, "w").write("{не json")
    assert bot.load_model_stats() == {}


def test_published_and_rejected_counted_by_chunk_model(bot, monkeypatch, tmp_path):
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(tmp_path / "feeds.json", "w"))
    now = 1_900_000_000
    json.dump([{"title": f"Naslov {i}", "description": "Opis " * 20, "url": f"https://www.novilist.hr/v-{i}/",
                "image_urls": [], "source": "Zadarski list", "timestamp": now - i} for i in range(2)],
              open(tmp_path / "news_backlog.json", "w"))
    monkeypatch.setattr(bot.time, "time", lambda: now + 100)
    monkeypatch.setattr(bot, "deduplicate_news", lambda a, h=None, stats=None: (a, []))
    monkeypatch.setattr(bot, "add_og_images", lambda batch, stats=None: None)

    def fake_translate(prompt, ids, stats=None, id_aliases=None):
        stats["models_by_task"]["translate"] = "gemma-4-31b-it"
        return [{"id": 0, "title": "Новина Задару", "content": "Текст новини про подію в місті.",
                 "hashtags": "#Zadar #Суспільство"},
                {"id": 1, "title": "Друга новина", "content": "Для родин із چهارма дітьми.",
                 "hashtags": "#Hrvatska #Економіка"}]

    monkeypatch.setattr(bot, "generate_news_texts_json", fake_translate)
    monkeypatch.setattr(bot, "send_to_telegram", lambda *a, **k: (True, "text"))
    stats = bot._empty_stats()
    bot.process_backlog(stats)
    assert stats["published_by_model"] == {"gemma-4-31b-it": 1}
    assert stats["translation_rejected_by_model"] == {"gemma-4-31b-it": {"чужий алфавіт": 1}}


def test_state_file_in_dry_run_sandbox_and_workflow_commit(bot, monkeypatch, tmp_path):
    open(bot.MODEL_STATS_FILE, "w").write("{}")
    for name in (bot.FEEDS_FILE,):
        open(name, "w").write("[]")
    sandbox = bot._enter_dry_run_sandbox()
    assert (pathlib.Path(sandbox) / bot.MODEL_STATS_FILE).exists()
    workflow = (ROOT / ".github/workflows/news_bot_run.yml").read_text(encoding="utf-8")
    assert workflow.count("model_stats.json") == 2  # touch + git add
