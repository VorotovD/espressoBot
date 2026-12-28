import bot


def test_sour_fast_shot_suggests_finer_grind():
    text = bot.diagnose({"taste": "sour", "dose": 18, "yield": 36, "time": 16})
    assert "Пролив быстрый (16 с)" in text
    assert "помол мельче" in text


def test_sour_long_shot_mentions_channeling():
    text = bot.diagnose({"taste": "sour", "dose": 18, "yield": 36, "time": 40})
    assert "Пролив долгий (40 с)" in text
    assert "каналирование" in text.lower()


def test_sour_light_roast_off_preinfusion_and_temperature():
    text = bot.diagnose({"taste": "sour", "roast": "light", "preinfusion_on": False, "dose": 18, "yield": 36})
    assert "Включите предсмачивание" in text
    assert "93–95°C" in text


def test_sour_dark_roast_grind_hint():
    text = bot.diagnose({"taste": "sour", "roast": "dark", "dose": 18, "yield": 36})
    assert "тёмной обжарки кислота" in text


def test_bitter_fast_shot_mentions_channeling():
    text = bot.diagnose({"taste": "bitter", "time": 15, "dose": 18, "yield": 36})
    assert "Пролив быстрый (15 с) при горечи" in text
    assert "каналирование" in text.lower()


def test_bitter_dark_roast_preinfusion_and_temperature():
    text = bot.diagnose({
        "taste": "bitter", "roast": "dark", "preinfusion_on": True,
        "water": 9, "pause": 9, "dose": 18, "yield": 36, "time": 36.0,
    })
    assert "Сократите или отключите предсмачивание" in text
    assert "90–92°C" in text
    assert "Общее время 36.0 с" in text


def test_bitter_light_roast_hint():
    text = bot.diagnose({"taste": "bitter", "roast": "light", "dose": 18, "yield": 36})
    assert "слишком мелкий помол" in text


def test_bitter_low_ratio_warning():
    text = bot.diagnose({"taste": "bitter", "ratio": 1.5, "dose": 18, "yield": 27})
    assert "Низкий ratio" in text


def test_sour_high_ratio_warning():
    text = bot.diagnose({"taste": "sour", "ratio": 2.5, "dose": 18, "yield": 45})
    assert "Ratio 1:2.2+" in text


def test_mixed_taste_branch():
    text = bot.diagnose({
        "taste": "mixed", "roast": "dark", "preinfusion_on": True,
        "water": 9, "pause": 9, "flow": 6.5, "time": 18.0, "dose": 18, "yield": 36,
    })
    assert "Кислый и горький одновременно" in text
    assert "Поток 6.5 мл/с" in text
    assert "Предсмачивание длинное (9+9 с)" in text
    assert "Быстрый пролив (18.0 с)" in text
    assert "не выше 90–92°C" in text


def test_balanced_lists_all_parameters():
    text = bot.diagnose({
        "taste": "balanced", "preinfusion_on": True, "water": 7, "pause": 7,
        "flow": 4.5, "time": 28, "grind": "мелкий", "dose": 18, "yield": 36,
    })
    assert "сбалансирован" in text
    assert "Параметры: предсмачивание 7+7 с, поток 4.5 мл/с, время 28 с, помол мелкий." in text


def test_balanced_preinfusion_off():
    text = bot.diagnose({"taste": "balanced", "preinfusion_on": False, "dose": 18, "yield": 36})
    assert "предсмачивание выключено" in text


def test_diagnose_without_taste():
    text = bot.diagnose({"dose": 18, "yield": 36})
    assert "Не хватает оценки вкуса" in text


def test_thresholds_are_configurable(monkeypatch):
    monkeypatch.setitem(bot.DIAGNOSIS_THRESHOLDS, "fast_time_s", 10.0)
    text = bot.diagnose({"taste": "sour", "time": 15})
    assert "Пролив быстрый" not in text


def test_basket_advice_over_under_and_ok():
    over = bot.diagnose({"taste": "sour", "basket": 18, "dose": 20, "yield": 40})
    assert "не помещается в корзину 18 г" in over

    under = bot.diagnose({"taste": "bitter", "basket": 20, "dose": 14, "yield": 28})
    assert "доза 14 г маловата" in under

    ok = bot.diagnose({"taste": "balanced", "basket": 18, "dose": 18, "yield": 36})
    assert "согласованы" in ok


def test_roast_dependent_time_limits():
    light = bot.diagnose({"taste": "sour", "roast": "light", "time": 36.0})
    assert "Пролив долгий" not in light

    dark = bot.diagnose({"taste": "sour", "roast": "dark", "time": 36.0})
    assert "Пролив долгий (36.0 с)" in dark
