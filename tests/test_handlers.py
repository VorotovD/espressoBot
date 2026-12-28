import bot
import storage
from conftest import USER_ID, last_call, sent_text


def cb_data(reply_markup):
    if not reply_markup:
        return []
    return [btn.callback_data for row in reply_markup.inline_keyboard for btn in row]


async def test_step_flow_with_quick_buttons(tg):
    calls = await tg.send("/start")
    assert await tg.state() == "EspressoDialogue:waiting_for_roast"
    assert "обжарка" in sent_text(calls)

    calls = await tg.click("roast_light")
    assert await tg.state() == "EspressoDialogue:waiting_for_preinfusion_params"
    assert "P-01" in sent_text(calls)

    calls = await tg.send("7 и 7")
    assert await tg.state() == "EspressoDialogue:waiting_for_dose"
    assert "dose:18" in cb_data(last_call(calls, "SendMessage").reply_markup)

    calls = await tg.click("dose:18")
    assert await tg.state() == "EspressoDialogue:waiting_for_yield"
    markup = last_call(calls, "EditMessageText").reply_markup
    assert {"ratio:2", "ratio:2.2", "ratio:2.5", "back:dose"} <= set(cb_data(markup))

    calls = await tg.click("ratio:2.2")
    assert await tg.state() == "EspressoDialogue:waiting_for_flow"
    assert "выход 39.6 г" in sent_text(calls)
    assert "flow:skip" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    calls = await tg.click("flow:skip")
    assert await tg.state() == "EspressoDialogue:waiting_for_time"
    assert (await tg.data())["flow"] is None
    assert "time:28" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    calls = await tg.click("time:28")
    assert await tg.state() == "EspressoDialogue:waiting_for_taste"
    assert "taste_mixed" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    calls = await tg.click("taste_sour")
    assert await tg.state() is None
    advice = sent_text(calls)
    assert "Кислый / травянистый вкус" in advice
    assert "iter:start" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    shot = storage.get_last_shot(USER_ID)
    assert shot["dose"] == 18.0
    assert shot["yield"] == 39.6
    assert shot["ratio"] == 2.2
    assert shot["time"] == 28.0
    assert shot["flow"] is None
    assert shot["taste"] == "sour"

    profile = storage.get_profile(USER_ID)
    assert profile["roast"] == "light"
    assert profile["dose"] == 18.0
    assert profile["preinfusion_on"] is True
    assert profile["water"] == 7.0


async def test_text_answers_and_back_buttons(tg):
    await tg.send("/start")
    calls = await tg.click("roast_medium")
    assert "P-01" in sent_text(calls)

    calls = await tg.send("нет")
    assert await tg.state() == "EspressoDialogue:waiting_for_dose"
    assert "dose:18" in cb_data(last_call(calls, "SendMessage").reply_markup)

    await tg.click("back:dose")  # старая кнопка back:dose в состоянии dose не подходит
    assert await tg.state() == "EspressoDialogue:waiting_for_dose"

    await tg.click("back:preinfusion")
    assert await tg.state() == "EspressoDialogue:waiting_for_preinfusion_params"
    await tg.click("back:roast")
    assert await tg.state() == "EspressoDialogue:waiting_for_roast"

    await tg.send("светлая обжарка")
    assert await tg.state() == "EspressoDialogue:waiting_for_preinfusion_params"
    await tg.send("5 5")
    assert await tg.state() == "EspressoDialogue:waiting_for_dose"

    await tg.send("18")
    assert await tg.state() == "EspressoDialogue:waiting_for_yield"
    await tg.click("back:dose")
    assert await tg.state() == "EspressoDialogue:waiting_for_dose"

    await tg.send("кофе 18г")
    calls = await tg.click("back:preinfusion")
    assert await tg.state() == "EspressoDialogue:waiting_for_preinfusion_params"
    await tg.send("5 5")
    await tg.send("18")

    await tg.send("36")
    assert await tg.state() == "EspressoDialogue:waiting_for_flow"
    await tg.click("back:yield")
    assert await tg.state() == "EspressoDialogue:waiting_for_yield"
    await tg.click("ratio:2")
    assert await tg.state() == "EspressoDialogue:waiting_for_flow"

    await tg.click("flow:4.5")
    assert await tg.state() == "EspressoDialogue:waiting_for_time"
    await tg.click("back:flow")
    assert await tg.state() == "EspressoDialogue:waiting_for_flow"
    calls = await tg.click("flow:4.5")
    assert "time:28" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    calls = await tg.send("28")
    assert await tg.state() == "EspressoDialogue:waiting_for_taste"
    assert "taste_sour" in cb_data(last_call(calls, "SendMessage").reply_markup)

    calls = await tg.send("кисловато")
    assert await tg.state() is None
    assert "Кислый / травянистый вкус" in sent_text(calls)
    shot = storage.get_last_shot(USER_ID)
    assert shot["roast"] == "light"
    assert shot["dose"] == 18.0
    assert shot["yield"] == 36.0
    assert shot["flow"] == 4.5
    assert shot["time"] == 28.0


async def test_invalid_text_keeps_state_and_keyboard(tg):
    await tg.send("/start")
    calls = await tg.send("не знаю")
    assert await tg.state() == "EspressoDialogue:waiting_for_roast"
    assert "Не понял обжарку" in sent_text(calls)
    assert "roast_light" in cb_data(last_call(calls, "SendMessage").reply_markup)

    await tg.click("roast_dark")
    calls = await tg.send("непонятно")
    assert await tg.state() == "EspressoDialogue:waiting_for_preinfusion_params"
    assert "два числа" in sent_text(calls)

    await tg.send("5 5")
    calls = await tg.send("abc")
    assert await tg.state() == "EspressoDialogue:waiting_for_dose"
    assert "Нужна доза" in sent_text(calls)

    await tg.click("dose:20")
    calls = await tg.send("abc")
    assert await tg.state() == "EspressoDialogue:waiting_for_yield"
    assert "Напишите выход" in sent_text(calls)

    await tg.send("40")
    calls = await tg.send("abc")
    assert await tg.state() == "EspressoDialogue:waiting_for_flow"
    assert "Нужно число" in sent_text(calls)
    assert "flow:skip" in cb_data(last_call(calls, "SendMessage").reply_markup)

    await tg.click("flow:skip")
    calls = await tg.send("abc")
    assert await tg.state() == "EspressoDialogue:waiting_for_time"
    assert "Нужно число" in sent_text(calls)

    await tg.click("time:skip")
    assert await tg.state() == "EspressoDialogue:waiting_for_taste"
    calls = await tg.send("не понял")
    assert await tg.state() == "EspressoDialogue:waiting_for_taste"
    assert "Не понял оценку вкуса" in sent_text(calls)


async def test_saved_profile_start_and_go_saved(tg):
    storage.update_profile(USER_ID, {
        "roast": "light", "preinfusion_on": True, "water": 7, "pause": 7,
        "dose": 18, "basket": 18, "grind": "12",
    })

    calls = await tg.send("/start")
    text = sent_text(calls)
    assert "Ваша настройка" in text
    assert "обжарка светлая" in text
    assert "корзина 18" in text
    assert {"go:saved", "go:change"} <= set(cb_data(last_call(calls, "SendMessage").reply_markup))
    assert await tg.state() is None

    calls = await tg.click("go:saved")
    assert await tg.state() == "EspressoDialogue:waiting_for_yield"
    assert "Ваша настройка" in sent_text(calls)
    assert "ratio:2" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    await tg.click("ratio:2")
    assert await tg.state() == "EspressoDialogue:waiting_for_flow"
    await tg.click("flow:4.5")
    await tg.click("time:28")
    await tg.click("taste_balanced")
    assert await tg.state() is None

    shot = storage.get_last_shot(USER_ID)
    assert shot["dose"] == 18.0
    assert shot["yield"] == 36.0
    assert shot["basket"] == 18.0
    assert shot["grind"] == "12"
    assert shot["taste"] == "balanced"


async def test_go_change_starts_from_roast_and_keeps_extra_fields(tg):
    storage.update_profile(USER_ID, {
        "roast": "dark", "preinfusion_on": False, "water": 0, "pause": 0,
        "dose": 18, "basket": 18, "grind": "8",
    })
    await tg.send("/start")
    calls = await tg.click("go:change")
    assert await tg.state() == "EspressoDialogue:waiting_for_roast"
    assert "roast_light" in cb_data(last_call(calls, "EditMessageText").reply_markup)
    data = await tg.data()
    assert data["basket"] == 18.0
    assert data["grind"] == "8"


async def test_profile_wizard_and_reset(tg):
    calls = await tg.send("/profile")
    assert "не заполнен" in sent_text(calls)
    assert "profile:edit" in cb_data(last_call(calls, "SendMessage").reply_markup)

    calls = await tg.click("profile:edit")
    assert await tg.state() == "EspressoDialogue:wiz_roast"
    assert "roast_dark" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    calls = await tg.click("roast_dark")
    assert await tg.state() == "EspressoDialogue:wiz_preinfusion"
    await tg.send("6 4")
    assert await tg.state() == "EspressoDialogue:wiz_dose"
    await tg.send("20")
    assert await tg.state() == "EspressoDialogue:wiz_basket"

    calls = await tg.send("abc")
    assert await tg.state() == "EspressoDialogue:wiz_basket"
    assert "wizskip:basket" in cb_data(last_call(calls, "SendMessage").reply_markup)

    calls = await tg.click("wizskip:basket")
    assert await tg.state() == "EspressoDialogue:wiz_grind"
    assert "wizskip:grind" in cb_data(last_call(calls, "EditMessageText").reply_markup)

    calls = await tg.send("средний")
    assert await tg.state() is None
    assert "Профиль сохранён" in sent_text(calls)

    profile = storage.get_profile(USER_ID)
    assert profile["roast"] == "dark"
    assert profile["preinfusion_on"] is True
    assert profile["water"] == 6.0
    assert profile["pause"] == 4.0
    assert profile["dose"] == 20.0
    assert profile["basket"] is None
    assert profile["grind"] == "средний"

    # Повторное редактирование: пропуск помола сохраняет старое значение
    await tg.click("profile:edit")
    await tg.send("светлая")
    await tg.send("нет")
    await tg.send("18")
    calls = await tg.send("18")
    assert await tg.state() == "EspressoDialogue:wiz_grind"
    assert "wizskip:grind" in cb_data(last_call(calls, "SendMessage").reply_markup)
    calls = await tg.click("wizskip:grind")
    assert await tg.state() is None

    profile = storage.get_profile(USER_ID)
    assert profile["roast"] == "light"
    assert profile["preinfusion_on"] is False
    assert profile["dose"] == 18.0
    assert profile["basket"] == 18.0
    assert profile["grind"] == "средний"

    calls = await tg.click("profile:reset")
    assert storage.get_profile(USER_ID) is None
    assert "Профиль очищен" in sent_text(calls)


async def test_iteration_cycle(tg):
    calls = await tg.send("/diagnose 18г -> 36г, горький")
    assert await tg.state() is None
    assert "iter:start" in cb_data(last_call(calls, "SendMessage").reply_markup)
    assert len(storage.get_shots(USER_ID)) == 1

    calls = await tg.click("iter:start")
    assert await tg.state() == "EspressoDialogue:waiting_for_iteration"
    data = await tg.data()
    assert data["dose"] == 18.0
    assert data["yield"] == 36.0
    assert data["taste"] == "bitter"

    calls = await tg.send("привет")
    assert await tg.state() == "EspressoDialogue:waiting_for_iteration"
    assert "Не понял новые данные" in sent_text(calls)

    calls = await tg.send("выход 38г, время 31с, кисло")
    assert await tg.state() is None
    shot = storage.get_last_shot(USER_ID)
    assert shot["yield"] == 38.0
    assert shot["time"] == 31.0
    assert shot["taste"] == "sour"
    assert shot["ratio"] == 2.11
    assert len(storage.get_shots(USER_ID)) == 2

    await tg.click("iter:start")
    assert await tg.state() == "EspressoDialogue:waiting_for_iteration"
    calls = await tg.send("помол мельче, 39г за 30с, горько")
    assert await tg.state() is None
    shot = storage.get_last_shot(USER_ID)
    assert shot["grind"] == "мельче"
    assert shot["yield"] == 39.0
    assert shot["time"] == 30.0
    assert shot["taste"] == "bitter"
    assert "Горький / сухой вкус" in sent_text(calls)
    assert storage.get_profile(USER_ID)["grind"] == "мельче"


async def test_iteration_bare_number_is_new_yield(tg):
    await tg.send("/diagnose 18/36, кислый")
    await tg.click("iter:start")
    calls = await tg.send("40")
    assert await tg.state() is None
    shot = storage.get_last_shot(USER_ID)
    assert shot["yield"] == 40.0
    assert shot["taste"] == "sour"
    assert "выход 40.0 г" in sent_text(calls)


async def test_diagnose_command_formats_and_quick_taste_text(tg):
    calls = await tg.send("/diagnose 18/36, 28с, кисло и горько")
    assert await tg.state() is None
    advice = sent_text(calls)
    assert "Кислый и горький одновременно" in advice
    shot = storage.get_last_shot(USER_ID)
    assert shot["dose"] == 18.0
    assert shot["yield"] == 36.0
    assert shot["time"] == 28.0
    assert shot["taste"] == "mixed"

    calls = await tg.send("/diagnose помол мелкий, 18/36, 4.5мл/с")
    assert await tg.state() == "EspressoDialogue:quick_waiting_for_taste"
    assert "taste_mixed" in cb_data(last_call(calls, "SendMessage").reply_markup)

    calls = await tg.send("не знаю")
    assert await tg.state() == "EspressoDialogue:quick_waiting_for_taste"

    calls = await tg.send("кисло и горько")
    assert await tg.state() is None
    shot = storage.get_last_shot(USER_ID)
    assert shot["grind"] == "мелкий"
    assert shot["flow"] == 4.5
    assert shot["taste"] == "mixed"
    assert storage.get_profile(USER_ID)["grind"] == "мелкий"

    calls = await tg.send("/diagnose")
    assert "Напишите данные одной фразой" in sent_text(calls)


async def test_quick_diagnose_works_mid_dialog(tg):
    await tg.send("/start")
    await tg.click("roast_light")
    calls = await tg.send("/diagnose 18/36, предсмачивание 7/5, горький")
    assert await tg.state() is None
    assert "Горький / сухой вкус" in sent_text(calls)
    shot = storage.get_last_shot(USER_ID)
    assert shot["preinfusion_on"] is True
    assert shot["water"] == 7.0
    assert shot["pause"] == 5.0


async def test_repeat_and_profile_show_last_recipe(tg):
    await tg.send("/diagnose 18г -> 36г, предсмачивание 7 и 7, кислый")
    calls = await tg.send("/repeat")
    text = sent_text(calls)
    assert "Последний рецепт" in text
    assert "Доза: 18.0 г" in text
    assert "Предсмачивание: 7.0+7.0 с" in text
    assert "iter:start" in cb_data(last_call(calls, "SendMessage").reply_markup)

    calls = await tg.send("/profile")
    text = sent_text(calls)
    assert "Ваша настройка" in text
    assert "Последний рецепт" in text
    assert {"profile:edit", "repeat:last", "profile:reset"} <= set(
        cb_data(last_call(calls, "SendMessage").reply_markup)
    )

    calls = await tg.click("repeat:last")
    assert "Последний рецепт" in sent_text(calls)


async def test_help_and_cancel_from_any_state(tg):
    await tg.send("/start")
    calls = await tg.send("/help")
    assert "Команды" in sent_text(calls)
    assert await tg.state() == "EspressoDialogue:waiting_for_roast"

    calls = await tg.send("/cancel")
    assert "Диалог прерван" in sent_text(calls)
    assert await tg.state() is None

    calls = await tg.send("/cancel")
    assert "Нечего отменять" in sent_text(calls)


async def test_stale_callback_gets_answer(tg):
    calls = await tg.click("taste_sour")
    answer = last_call(calls, "AnswerCallbackQuery")
    assert answer is not None
    assert "неактуальна" in answer.text
    assert answer.show_alert is True


async def test_diagnose_uses_saved_profile_defaults(tg):
    storage.update_profile(USER_ID, {
        "roast": "light", "preinfusion_on": True, "water": 7, "pause": 7,
        "dose": 18, "basket": 18, "grind": "12",
    })

    calls = await tg.send("/diagnose выход 40г, время 21с, кислый")
    assert await tg.state() is None
    text = sent_text(calls)
    assert "Кислый / травянистый вкус" in text
    assert "Включите предсмачивание" not in text
    assert "Для светлой обжарки можно поднять температуру" in text

    shot = storage.get_last_shot(USER_ID)
    assert shot["roast"] == "light"
    assert shot["preinfusion_on"] is True
    assert shot["water"] == 7.0
    assert shot["dose"] == 18.0
    assert shot["basket"] == 18.0
    assert shot["grind"] == "12"
    assert shot["yield"] == 40.0
    assert shot["time"] == 21.0


async def test_diagnose_explicit_data_overrides_saved_profile(tg):
    storage.update_profile(USER_ID, {
        "roast": "light", "preinfusion_on": True, "water": 7, "pause": 7, "dose": 18,
    })

    calls = await tg.send("/diagnose 18/36, тёмная обжарка, без предсмачивания, горький")
    shot = storage.get_last_shot(USER_ID)
    assert shot["roast"] == "dark"
    assert shot["preinfusion_on"] is False
    assert "Для тёмной обжарки снизьте температуру до 90–92°C" in sent_text(calls)


async def test_profile_shows_recent_history(tg):
    await tg.send("/diagnose 18/36, 28с, кислый")
    await tg.send("/diagnose 18/38, 30с, сбалансированный")

    calls = await tg.send("/profile")
    text = sent_text(calls)
    assert "История замеров (последние 2)" in text
    assert "18→38 г, 30 с, сбалансированный" in text
    assert "18→36 г, 28 с, кислый" in text

    calls = await tg.send("/repeat")
    text = sent_text(calls)
    assert "18.0 г" in text and "сбалансированный" in text
