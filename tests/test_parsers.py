import pytest

import bot


@pytest.mark.parametrize(
    "text, expected",
    [
        ("5 5", {"preinfusion_on": True, "water": 5.0, "pause": 5.0}),
        ("7 и 7", {"preinfusion_on": True, "water": 7.0, "pause": 7.0}),
        ("7 с, пауза 5 с", {"preinfusion_on": True, "water": 7.0, "pause": 5.0}),
        ("7+5", {"preinfusion_on": True, "water": 7.0, "pause": 5.0}),
        ("7,5 3", {"preinfusion_on": True, "water": 7.5, "pause": 3.0}),
        ("нет", {"preinfusion_on": False, "water": 0.0, "pause": 0.0}),
        ("без предсмачивания", {"preinfusion_on": False, "water": 0.0, "pause": 0.0}),
        ("0", {"preinfusion_on": False, "water": 0.0, "pause": 0.0}),
        ("непонятно", None),
    ],
)
def test_parse_preinfusion(text, expected):
    assert bot.parse_preinfusion(text) == expected


def test_parse_preinfusion_quick_ignores_other_numbers():
    assert bot.parse_preinfusion_quick("кофе 18, выход 36, кислый") is None
    assert bot.parse_preinfusion_quick("кофе 18, выход 36, предсмачивание 7 и 5, кислый") == {
        "preinfusion_on": True, "water": 7.0, "pause": 5.0,
    }
    assert bot.parse_preinfusion_quick("кофе 18, предсмачивание 7/5, кислый") == {
        "preinfusion_on": True, "water": 7.0, "pause": 5.0,
    }
    assert bot.parse_preinfusion_quick("без предсмачивания, кофе 18")["preinfusion_on"] is False
    assert bot.parse_preinfusion_quick("предсмачивание выключено, кофе 18")["preinfusion_on"] is False
    assert bot.parse_preinfusion_quick("предсмачивание 7 с, кофе 18") == {
        "preinfusion_on": True, "water": 7.0, "pause": 0.0,
    }


@pytest.mark.parametrize(
    "text, expected_subset",
    [
        ("кофе 18г, выход 36г, кислый", {"dose": 18.0, "yield": 36.0, "ratio": 2.0, "taste": "sour"}),
        ("доза 18, выход 36, горький", {"dose": 18.0, "yield": 36.0, "ratio": 2.0, "taste": "bitter"}),
        ("18г -> 36г, кислый", {"dose": 18.0, "yield": 36.0, "ratio": 2.0, "taste": "sour"}),
        ("18 -> 36, горький", {"dose": 18.0, "yield": 36.0, "ratio": 2.0}),
        ("18г на 36г, горький", {"dose": 18.0, "yield": 36.0, "ratio": 2.0}),
        ("18г/36г, кислый", {"dose": 18.0, "yield": 36.0, "ratio": 2.0}),
        ("18/36, горький", {"dose": 18.0, "yield": 36.0, "ratio": 2.0, "taste": "bitter"}),
        ("кофе 18г, 36г, светлая обжарка, кислый", {"dose": 18.0, "yield": 36.0, "roast": "light", "taste": "sour"}),
        ("ratio 2.2, кофе 18, без предсмачивания, кислый", {"ratio": 2.2, "dose": 18.0, "yield": 39.6, "taste": "sour"}),
        ("1:2.5, доза 18, горький", {"ratio": 2.5, "dose": 18.0, "yield": 45.0}),
        ("ratio 2.2, горький", {"ratio": 2.2}),
        ("18г -> 36г, поток 4.5 мл/с, время 28 с, кислый", {"dose": 18.0, "yield": 36.0, "flow": 4.5, "time": 28.0}),
        ("4.5мл/с, 28с, 18г -> 36г, кислый", {"dose": 18.0, "yield": 36.0, "flow": 4.5, "time": 28.0}),
        ("28 сек, кисло и горько", {"time": 28.0, "taste": "mixed"}),
        ("28s, bitter", {"time": 28.0}),
        ("помол мелкий, 18г -> 36г, горько", {"grind": "мелкий", "dose": 18.0, "yield": 36.0, "taste": "bitter"}),
        ("помол: 12, доза 18, выход 36, кислый", {"grind": "12", "dose": 18.0, "yield": 36.0}),
        ("помол мельче на 1 деление, 40г за 34с, горько", {"grind": "мельче на 1 деление", "time": 34.0, "taste": "bitter"}),
        ("18г -> 36г, кисло-горький", {"taste": "mixed"}),
        ("кофе 18, выход 36, предсмачивание 7 с, пауза 5 с, горький", {"dose": 18.0, "yield": 36.0}),
    ],
)
def test_parse_brew_formats(text, expected_subset):
    data = bot.parse_brew(text)
    assert data == expected_subset or all(data.get(k) == v for k, v in expected_subset.items())
    # для точных кейсов без лишних полей
    if text == "кофе 18, выход 36, предсмачивание 7 с, пауза 5 с, горький":
        assert "time" not in data


def test_parse_preinfusion_fraction_not_treated_as_dose_yield():
    data = bot.parse_brew("предсмачивание 7/5, кофе 18, кислый")
    assert data["dose"] == 18.0
    assert "yield" not in data


@pytest.mark.parametrize(
    "text, expected",
    [
        ("светлая", "light"),
        ("Средняя обжарка", "medium"),
        ("тёмная", "dark"),
        ("темная", "dark"),
        ("light", "light"),
        ("не знаю", None),
    ],
)
def test_parse_roast_text(text, expected):
    assert bot.parse_roast_text(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("кислый", "sour"),
        ("кисловато", "sour"),
        ("травянистый", "sour"),
        ("горький", "bitter"),
        ("горчит", "bitter"),
        ("сухой", "bitter"),
        ("сбалансированный", "balanced"),
        ("норм", "balanced"),
        ("вкусно", "balanced"),
        ("кисло и горько", "mixed"),
        ("кислый и горький", "mixed"),
        ("кисло-горький", "mixed"),
        ("не знаю", None),
    ],
)
def test_parse_taste_text(text, expected):
    assert bot.parse_taste_text(text) == expected
