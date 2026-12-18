"""T-36 (R-30): промпт фільтра 11.12 — правила в system_instruction, корінь новини (roots), rejected_news.json."""
import json
import types

from conftest import FakeResponse, Recorder, translations

NOW = 1_900_000_000


def capture_filter(bot, monkeypatch, result=None, articles=None):
    captured = {}

    def fake_call(prompt, stats=None, system_instruction=None):
        captured["prompt"], captured["rules"] = prompt, system_instruction
        return result or bot.NewsFilterResponse(keep=[0], rejected=[])

    monkeypatch.setattr(bot, "call_gemini_json", fake_call)
    articles = articles or [{"title": "T", "description": "D", "url": "https://a/1"}]
    out = bot.deduplicate_news(articles, ["Stari naslov"], bot._empty_stats())
    return captured, out


# --- текст промпту (погоджено власником 11.12 21:20 і 21:24) -------------------------------------
def test_rules_contain_owner_approved_text(bot, monkeypatch):
    rules = capture_filter(bot, monkeypatch)[0]["rules"]
    approved = [
        # 1а — шапка КРОКУ 4
        "УВАГА: пункти 4.1, 4.2, 4.3 і 4.5 мають пріоритет над КРОКОМ 5, навіть якщо в новині згадано "
        "Задар чи Україну. Пункт 4.4 (геоблок) не стосується подій в Україні та війни в Україні.",
        # 1б — виняток у 4.3
        "ОКРІМ Задара. Виняток — великі концерти й фестивалі загальнонаціонального рівня (див. КРОК 5.2).",
        # 1в — оновлення й реакції; «вчорашньої» → «події з HISTORY»
        "- Залишай як оновлення лише нові факти або рішення: зросла кількість жертв, затримано підозрюваного, "
        "ухвалено закон чи рішення, влада оголосила конкретні заходи (виплати, заборони, евакуацію). Заяви, "
        "оцінки й коментарі політиків, партій та експертів без нових рішень — «Вже публікувалось».",
        "- Якщо новина є просто переказом події з HISTORY",
        # 1д — сумнівні випадки
        "Якщо сумніваєшся: новину Задару чи Задарської жупанії — залишай; новину з іншого міста чи країни — "
        "відхиляй.",
        # 2 — корінь новини
        "і записуй його в масив \"roots\".",
        "\"root_event\": корінь новини у форматі «ХТО — ЩО — ДЕ».",
        # 4 — приклади
        "- «Crna Gora potpisuje pristupni ugovor s EU» → «Геоблок»: побіжна згадка України новину не рятує.",
        "- Бійка на Релї з іншого сайту, коли перша новина вже є в HISTORY → «Вже публікувалось».",
        # 5 — мова полів, 4.5, 5.2, косметика
        "в оригінальному написанні латиницею,",
        "\"detail\": коротке пояснення українською до 10 слів",
        "5. СВІТОВИЙ ШУМ: Абстрактна наука, поради дієтологів, рецепти, естрада й плітки про знаменитостей, "
        "гороскопи.",
        "шахрайства, штормові попередження й метеоалярм для Далмації — навіть якщо",
        "3. УКРАЇНА ТА УКРАЇНСЬКІ БІЖЕНЦІ:",
    ]
    for fragment in approved:
        assert fragment in rules, fragment


def test_removed_wording_and_r20_kept(bot, monkeypatch):
    rules = capture_filter(bot, monkeypatch)[0]["rules"]
    for old in ("АБСОЛЮТНА ЗАБОРОНА", "БЕЗЖАЛЬНО", "ЗОБОВ'ЯЗАНИЙ", "ОБОВ'ЯЗКОВО", "Цей крок перекриває всі інші",
                "вчорашньої", "РЕАКЦІЇ ТА КОМЕНТАРІ", "виняток — концерти, культурні події та фестивалі",
                "УКРАЇНА ТА  УКРАЇНСЬКІ"):
        assert old not in rules, old
    # R-20 — зі своїм «УВАГА» (рішення власника 11.12: лишити як є); «Крим» додано 18.12 (R-42)
    assert ("УВАГА: події В УКРАЇНІ (Київ, фронт, Крим, будь-яке українське місто) і події за кордоном, що прямо "
            "стосуються війни в Україні (мирні переговори, санкції, допомога Україні), — це НЕ геоблок: "
            "оцінюй їх за КРОКОМ 5.3.") in rules
    assert rules.count("УВАГА") == 2
    assert not any(line != line.rstrip() for line in rules.splitlines())  # без пробілів у кінці рядків


def test_data_goes_to_contents_rules_to_system_instruction(bot, monkeypatch):
    captured, _ = capture_filter(bot, monkeypatch)
    prompt, rules = captured["prompt"], captured["rules"]
    assert prompt.startswith("<CANDIDATES>\n") and prompt.rstrip().endswith("</HISTORY>")
    assert json.loads(prompt.split("<HISTORY>\n", 1)[1].split("\n</HISTORY>", 1)[0]) == ["Stari naslov"]
    assert "АЛГОРИТМ ВІДБОРУ" not in prompt
    assert "Stari naslov" not in rules and "https://a/1" not in rules


# --- roots ---------------------------------------------------------------------------------------
def test_roots_optional_and_first_in_schema(bot):
    assert bot.NewsFilterResponse(keep=[0], rejected=[]).roots == []
    assert list(bot.NewsFilterResponse.model_fields)[0] == "roots"


def test_root_events_by_id(bot):
    roots = [bot.RootEvent(id=0, root_event="  Policija —  uhitila —\nZadar "),
             bot.RootEvent(id=0, root_event="другий запис"),   # дубль ID — перший виграє
             bot.RootEvent(id=7, root_event="чужий ID"),
             bot.RootEvent(id=1, root_event="   ")]
    assert bot.root_events_by_id(roots, {0, 1, 2}) == {0: "Policija — uhitila — Zadar"}


def test_rejected_items_carry_root_event(bot, monkeypatch):
    articles = [{"title": f"T{i}", "description": "D", "url": f"https://a/{i}"} for i in range(3)]
    result = bot.NewsFilterResponse(
        roots=[bot.RootEvent(id=1, root_event="KK Zadar — utakmica — Zadar")],
        keep=[0],
        rejected=[bot.RejectedItem(id=1, entities_found=["KK Zadar"], reason="Спорт"),
                  bot.RejectedItem(id=2, entities_found=[], reason="Геоблок")],
    )
    _, (kept, rejected) = capture_filter(bot, monkeypatch, result, articles)
    assert [item["url"] for item in kept] == ["https://a/0"]
    assert {item["id"]: item["root_event"] for item in rejected} == {1: "KK Zadar — utakmica — Zadar", 2: ""}


def test_missing_roots_do_not_stop_filter(bot, monkeypatch):
    result = bot.NewsFilterResponse(keep=[0], rejected=[bot.RejectedItem(id=1, entities_found=[], reason="Спорт")])
    articles = [{"title": f"T{i}", "description": "D", "url": f"https://a/{i}"} for i in range(2)]
    _, (kept, rejected) = capture_filter(bot, monkeypatch, result, articles)
    assert len(kept) == 1 and rejected[0]["root_event"] == ""


# --- rejected_news.json ---------------------------------------------------------------------------
def test_remember_rejected_stores_root_event_only_when_present(bot, tmp_path):
    bot.remember_rejected([{"url": "https://a/1", "title": "One", "root_event": "X — Y — Z"},
                           {"url": "https://a/2", "title": "Two", "root_event": ""},
                           {"url": "https://a/3", "title": "Three"}], now=NOW)
    stored = json.load(open(tmp_path / bot.REJECTED_FILE, encoding="utf-8"))
    assert stored == [{"url": "https://a/1", "title": "One", "timestamp": NOW, "root_event": "X — Y — Z"},
                      {"url": "https://a/2", "title": "Two", "timestamp": NOW},
                      {"url": "https://a/3", "title": "Three", "timestamp": NOW}]
    # старі записи без поля читаються як раніше
    assert [item["url"] for item in bot.load_rejected(NOW)] == ["https://a/1", "https://a/2", "https://a/3"]


def test_process_backlog_saves_root_event(bot, monkeypatch, tmp_path):
    monkeypatch.setattr(bot.time, "time", lambda: NOW + 100)
    monkeypatch.setattr(bot, "scrape_feeds", lambda stats=None: None)
    items = [{"title": f"Novost broj {i} iz Zadra danas", "description": "Opis " * 20,
              "url": f"https://www.023.hr/v-{i}/", "image_urls": ["https://x/p.jpg"], "source": "023",
              "timestamp": NOW - i} for i in range(2)]
    json.dump(items, open(tmp_path / "news_backlog.json", "w"))
    json.dump([{"name": "023", "url": "https://023.hr/feed/"}], open(tmp_path / "feeds.json", "w"))

    def fake_filter(articles, history=None, stats=None):
        return [articles[0]], [{"id": 1, "entities_found": [], "reason": "Спорт", "detail": "",
                                "root_event": "KK Zadar — utakmica — Zadar"}]

    monkeypatch.setattr(bot, "deduplicate_news", fake_filter)
    monkeypatch.setattr(bot, "generate_news_texts_json",
                        lambda prompt, ids, stats=None, id_aliases=None: translations(*sorted(ids))["translations"])
    monkeypatch.setattr(bot, "send_to_telegram", lambda text, url, source, images=None: (True, "image"))
    monkeypatch.setattr(bot, "add_og_images", lambda batch, stats=None: None)
    monkeypatch.setattr(bot.requests, "post", Recorder())
    bot.process_backlog(bot._empty_stats())
    stored = json.load(open(tmp_path / bot.REJECTED_FILE, encoding="utf-8"))
    assert [(item["url"], item.get("root_event")) for item in stored] == [
        ("https://www.023.hr/v-1/", "KK Zadar — utakmica — Zadar")]


# --- system_instruction лише для фільтра ----------------------------------------------------------
def install_config_recorder(bot, answer):
    configs = []

    def generate_content(model, contents, config):
        configs.append(config)
        return FakeResponse(json.dumps(answer))

    bot.client = types.SimpleNamespace(models=types.SimpleNamespace(generate_content=generate_content))
    return configs


def test_filter_call_passes_system_instruction(bot):
    configs = install_config_recorder(bot, {"roots": [], "keep": [0], "rejected": [], "updates": []})
    bot.call_gemini_json("<CANDIDATES>…", bot._empty_stats(), system_instruction="ПРАВИЛА")
    assert configs[0].system_instruction == "ПРАВИЛА"


def test_filter_call_without_rules_and_translation_have_no_system_instruction(bot):
    configs = install_config_recorder(bot, {"keep": [0], "rejected": []})
    bot.call_gemini_json("prompt", bot._empty_stats())
    configs_t = install_config_recorder(bot, translations(0))
    bot.generate_news_texts_json("prompt", {0}, bot._empty_stats())
    assert configs[0].system_instruction is None and configs_t[0].system_instruction is None
