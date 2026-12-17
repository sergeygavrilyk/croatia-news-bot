"""T-37 (R-31): промпт перекладу 11.12 — блок «ГОЛОВНЕ», правила 2, 4, 5, 9, 10, зразок і перевірка зразка."""
import json

ARTICLE = {"title": "Novi zakon o plaćama", "description": "Opis zakona.", "url": "https://a.hr/1",
           "image_urls": ["https://a.hr/p.jpg"]}


def build(bot):
    return bot._build_translation_prompt([ARTICLE])


def example_answer(prompt):
    return json.loads(prompt.split("Відповідь:\n", 1)[1].split("\n", 1)[0])


# --- текст промпту (погоджено власником 11.12 21:33–21:45) ----------------------------------------
def test_main_block_goes_before_numbered_rules(bot):
    prompt = build(bot)
    main = prompt.index("ГОЛОВНЕ (важливіше за всі правила нижче):")
    assert main < prompt.index("ПРАВИЛА ПЕРЕКЛАДУ ТА ФОРМАТУВАННЯ:") < prompt.index("\n1. ГЕОГРАФІЯ:")
    for fragment in (
        "- МОВА: заголовок і content — повністю українською. ЖОДНОГО речення хорватською чи іншою мовою; "
        "латиницею лишаються тільки імена, назви й хештеги з правил 5 і 9.",
        "- ТОЧНІСТЬ: зберігай час і впевненість оригіналу — план, проєкт, підозра чи припущення не стають "
        "здійсненим фактом. Зберігай посилання на джерела («як пише Jutarnji list», «за даними MUP») і "
        "застереження. Не скорочуй цифри, дати й умови.",
        "- ЧИСЛА: значення не змінюй; записуй в українському форматі (2 389 680,15 €; 4 листопада).",
        "- ФОРМАТ: поверни тільки JSON, який відповідає схемі TranslationResponse.",
    ):
        assert fragment in prompt, fragment


def test_self_check_before_answer_r36(bot):
    """T-44 (R-36): дослівний текст, погоджений власником 17.12; останній пункт блоку «ГОЛОВНЕ»."""
    prompt = build(bot)
    line = ("\n- Перед відповіддю звір з оригіналом: хто саме що сказав чи зробив; чи не зникло заперечення "
            "звинувачень; чи немає суду, затримання або іншої події, якої немає в тексті.\n")
    assert prompt.count(line) == 1
    assert prompt.index("- ФОРМАТ:") < prompt.index(line) < prompt.index("ПРАВИЛА ПЕРЕКЛАДУ ТА ФОРМАТУВАННЯ:")


def test_numbered_rules_owner_text(bot):
    prompt = build(bot)
    for fragment in (
        # правило 2 — пріоритет при нестачі місця, лише 📄
        "Для новин про тимчасовий захист при нестачі місця скорочуй пояснення, але не цифри, дати й назви "
        "документів. Додай на початок заголовка емодзі 📄.",
        # правило 4 — скорочено
        "Не вигадуй слів: замість кальки \"бізарний\" використовуй існуючі аналоги",
        # правило 5 — діакритика й абревіатури
        "з діакритикою: Ivan Šipić, а не «Іван Шипич». Абревіатури установ — латиницею, з поясненням при "
        "першій згадці: HZZO (фонд медичного страхування), MUP (МВС).",
        # правило 9 — без діакритики, закритий список
        "латиницею без діакритики. Якщо ти знаєш місто — пиши тільки його (наприклад, #Zadar, #Split, "
        "#Korcula, #SeverinNaKupi).",
        "1–2 тематичні хештеги тільки з цього списку: #Економіка, #Суспільство, #Закон, #Політика, "
        "#Кримінал, #Культура, #Транспорт, #Погода, #Україна, #ТимчасовийЗахист.",
        # правило 10 — лише «•»
        "використовуй марковані списки із символом •, щоб",
    ):
        assert fragment in prompt, fragment
    for old in ("📄 або 🇪🇺", "• або -", "бізшрний", "СУВОРІ ПРАВИЛА", "Ніколи не пропускай літери",
                "словнику української мови", "\n11. ID:", "НІКОЛИ не міняй"):
        assert old not in prompt, old
    assert prompt.count("КАТЕГОРИЧНО") == 1  # лишилось тільки про хештеги поза content (правило 9)
    assert not any(line != line.rstrip() for line in prompt.splitlines())


def test_r23_rule_3_unchanged(bot):
    assert ("Якщо підходять і правило 2, і правило 3 — спершу 🇺🇦, потім 📄 (наприклад: «🇺🇦📄 …»)."
            in build(bot))


def test_example_is_valid_schema_and_follows_rules(bot):
    prompt = build(bot)
    assert "ПРИКЛАД ФОРМАТУ (вигадана новина — лише приклад формату, не перекладай її і не повертай у " \
           "відповіді):" in prompt
    assert prompt.index("ПРИКЛАД ФОРМАТУ") < prompt.index("НОВИНИ ДЛЯ ПЕРЕКЛАДУ:")
    answer = example_answer(prompt)
    parsed = bot.TranslationResponse.model_validate(answer)
    item = parsed.translations[0]
    assert item.hashtags == "#Zadar #Транспорт" and "\n\n• об'їзд" in item.content
    assert "Mažuranić" not in prompt and "Bokanjca" not in prompt  # реальні вулиці Задару прибрано


# --- перевірка зразка ----------------------------------------------------------------------------
def test_prompt_example_leaked_markers(bot):
    for text in ("вулицю Ante Zelvika", "Put ZELVIKOVIH vrtova", "вулицю Анте Зелвіка", "Зельвіка",
                 "вулицю Анте Зелвика", "Зельвика"):
        assert bot.prompt_example_leaked(text), text
    assert not bot.prompt_example_leaked("Новий закон про зарплати в Задарі #Zadar #Закон")


def test_strict_validation_rejects_example_from_prompt(bot):
    item = example_answer(build(bot))["translations"][0]
    assert bot.validate_translation_strict(item, ARTICLE) is False
    assert item["rejection_reason"] == "текст зразка з промпту"


def test_strict_validation_rejects_example_in_cyrillic(bot):
    item = {"id": 0, "title": "У Задарі закриють вулицю Анте Зелвіка",
            "content": "Місто Задар повідомило про ремонт.", "hashtags": "#Zadar #Транспорт"}
    assert bot.validate_translation_strict(item, ARTICLE) is False
    assert item["rejection_reason"] == "текст зразка з промпту"


def test_strict_validation_passes_normal_translation(bot):
    item = {"id": 0, "title": "У Хорватії ухвалили новий закон про зарплати",
            "content": "Сабор ухвалив закон. Він набуде чинності <b>1 січня</b>.", "hashtags": "#Hrvatska #Закон"}
    assert bot.validate_translation_strict(item, ARTICLE) is True
    assert "rejection_reason" not in item
