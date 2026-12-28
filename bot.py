import asyncio
import logging
import os
import re
import secrets
import signal

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

TOKEN = os.getenv("BOT_TOKEN", "").strip()
PORT = int(os.getenv("PORT", "8080"))
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()


def get_webhook_base_url() -> str:
    """URL сервиса для webhook: WEBHOOK_BASE_URL или RENDER_EXTERNAL_URL (Render)."""
    base_url = os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
    return base_url.strip().rstrip("/")


class EspressoDialogue(StatesGroup):
    waiting_for_roast = State()
    waiting_for_preinfusion_params = State()
    waiting_for_dose = State()
    waiting_for_yield = State()
    waiting_for_flow = State()
    waiting_for_time = State()
    waiting_for_taste = State()
    quick_waiting_for_taste = State()


def roast_keyboard():
    b = InlineKeyboardBuilder()
    b.button(text="Светлая", callback_data="roast_light")
    b.button(text="Средняя", callback_data="roast_medium")
    b.button(text="Тёмная", callback_data="roast_dark")
    b.adjust(1)
    return b.as_markup()


def taste_keyboard():
    b = InlineKeyboardBuilder()
    b.button(text="Кислый / травянистый", callback_data="taste_sour")
    b.button(text="Горький / сухой", callback_data="taste_bitter")
    b.button(text="Сбалансированный", callback_data="taste_balanced")
    b.adjust(1)
    return b.as_markup()


# ---------- Парсеры ----------

def extract_numbers(text: str):
    return [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", text)]


def single_number(text: str):
    nums = extract_numbers(text)
    return nums[0] if len(nums) == 1 else None


GRAM = r"г(?:р|рамм\w*)?"
NUM = r"(\d+(?:\.\d+)?)"

PREINFUSION_KEYWORD_RE = re.compile(r"предсмач\w*|преинфуз\w*|preinfus\w*", re.IGNORECASE)
# Граница фразы внутри описания предсмачивания: знак препинания + слово,
# не относящееся к предсмачиванию (чтобы «7 с, кофе 18» не стало паузой 18 с).
PREINFUSION_CLAUSE_BREAK_RE = re.compile(
    r"[,.;!?]\s*(?!пауза|подач|вода|залив|предсмач|преинфуз|preinfus|p-?0?[12])[а-яёa-z]",
    re.IGNORECASE,
)


def parse_roast_text(text: str):
    t = (text or "").lower()
    if re.search(r"светл|light", t):
        return "light"
    if re.search(r"т[её]мн|dark", t):
        return "dark"
    if re.search(r"средн|medium", t):
        return "medium"
    return None


def parse_taste_text(text: str):
    t = (text or "").lower()
    if re.search(r"кисл|травян|резк|недоэкстрак", t):
        return "sour"
    if re.search(r"горьк|горч|сух|вяж|переэкстрак", t):
        return "bitter"
    if re.search(r"сбаланс|норм|вкусн", t):
        return "balanced"
    return None


def _preinfusion_nums(chunk: str, limit: int = 2):
    nums = []
    pos = 0
    for mnum in re.finditer(r"\d+(?:[.,]\d+)?", chunk):
        between = chunk[pos:mnum.start()]
        if nums and PREINFUSION_CLAUSE_BREAK_RE.search(between):
            break
        nums.append(float(mnum.group().replace(",", ".")))
        pos = mnum.end()
        if len(nums) == limit:
            break
    return nums


def parse_preinfusion(text: str):
    t = text.lower()
    if re.search(r"\b(нет|без|выключ|off|no)\b", t) or re.fullmatch(r"\s*0+(?:[.,]0+)?\s*", t):
        return {"preinfusion_on": False, "water": 0.0, "pause": 0.0}

    nums = _preinfusion_nums(t)
    if not nums:
        return None

    water = nums[0]
    pause = nums[1] if len(nums) >= 2 else 0.0
    return {"preinfusion_on": True, "water": water, "pause": pause}


def parse_preinfusion_quick(text: str):
    """Для /diagnose: разбираем предсмачивание, только если о нём явно сказано.

    Иначе доза, выход или ratio принимались бы за время подачи и паузы.
    """
    m = PREINFUSION_KEYWORD_RE.search(text)
    if not m:
        return None

    before = text[max(0, m.start() - 15):m.start()].lower()
    chunk = text[m.start():m.start() + 40]
    if re.search(r"\b(нет|без|выключ\w*|off|no)\b", before + " " + chunk.lower()):
        return {"preinfusion_on": False, "water": 0.0, "pause": 0.0}

    nums = _preinfusion_nums(chunk)
    if not nums:
        return None

    return {
        "preinfusion_on": True,
        "water": nums[0],
        "pause": nums[1] if len(nums) >= 2 else 0.0,
    }


def _in_preinfusion_clause(text: str, pos: int, window: int = 60) -> bool:
    """True, если позиция pos относится к тому же предложению, что и слово о предсмачивании."""
    frag = text[max(0, pos - window):pos]
    m = PREINFUSION_KEYWORD_RE.search(frag)
    if not m:
        return False
    # Запятая перед «пауза»/«подача» и т.п. фразу о предсмачивании не заканчивает
    return not PREINFUSION_CLAUSE_BREAK_RE.search(frag[m.end():])


def parse_brew(text: str):
    t = text.lower().replace(",", ".")
    data = {}

    # Ratio: "ratio 2.2", "brew ratio 2.2", "1:2.2", "соотношение 1:2"
    m = re.search(r"(?:brew\s*ratio|ratio|соотнош\w*|1\s*:\s*)\s*(?:1\s*:\s*)?(\d+(?:\.\d+)?)", t)
    if m:
        data["ratio"] = float(m.group(1))

    # Доза/выход парой: "18г -> 36г", "18 -> 36", "18г на 36г", "18г/36г"
    m = re.search(rf"{NUM}\s*(?:{GRAM}\b)?\s*(?:->|→|=>|—>|–>)\s*{NUM}", t)
    if not m:
        m = re.search(rf"{NUM}\s*{GRAM}\b\s*(?:на|/|к)\s*{NUM}", t)
    if m:
        data["dose"] = float(m.group(1))
        data["yield"] = float(m.group(2))

    if "dose" not in data:
        m = re.search(rf"(?:доз\w*|кофе|dose)\D{{0,10}}{NUM}\s*(?:{GRAM}\b)?", t)
        if not m:
            m = re.search(rf"{NUM}\s*{GRAM}\b\s*(?:кофе|доза)", t)
        if m:
            data["dose"] = float(m.group(1))

    if "yield" not in data:
        m = re.search(rf"(?:выход\w*|yield|эспрессо)\D{{0,10}}{NUM}\s*(?:{GRAM}\b)?", t)
        if not m:
            m = re.search(rf"{NUM}\s*{GRAM}\b\s*(?:выход|yield)", t)
        if m:
            data["yield"] = float(m.group(1))

    # «кофе 18г, 36г» или «18г, 36г» — два значения в граммах без подписей
    grams = [float(x) for x in re.findall(rf"{NUM}\s*{GRAM}\b", t)]
    if "dose" not in data and "yield" not in data and len(grams) == 2:
        data["dose"], data["yield"] = grams
    elif "dose" in data and "yield" not in data:
        rest = [g for g in grams if g != data["dose"]]
        if rest:
            data["yield"] = rest[0]

    m = re.search(rf"(?:поток\w*|flow)\D{{0,10}}{NUM}", t)
    if not m:
        m = re.search(rf"{NUM}\s*мл\s*/\s*с", t)
    if m:
        data["flow"] = float(m.group(1))

    m = re.search(rf"(?:время|пролив\w*|time)\D{{0,10}}{NUM}", t)
    if not m:
        for tm in re.finditer(rf"{NUM}\s*(?:сек\w*|с)\b", t):
            if not _in_preinfusion_clause(t, tm.start()):
                m = tm
                break
    if m:
        data["time"] = float(m.group(1))

    taste = parse_taste_text(t)
    if taste:
        data["taste"] = taste

    roast = parse_roast_text(t)
    if roast:
        data["roast"] = roast

    if "ratio" in data and "dose" in data and "yield" not in data:
        data["yield"] = round(data["dose"] * data["ratio"], 1)
    if "ratio" in data and "yield" in data and "dose" not in data:
        data["dose"] = round(data["yield"] / data["ratio"], 1)
    if "dose" in data and "yield" in data and "ratio" not in data:
        data["ratio"] = round(data["yield"] / data["dose"], 2)

    return data


# ---------- Диагностика ----------

def diagnose(d: dict) -> str:
    roast = d.get("roast")
    pre_on = d.get("preinfusion_on")
    water = d.get("water", 0.0)
    pause = d.get("pause", 0.0)
    dose = d.get("dose")
    yield_g = d.get("yield")
    ratio = d.get("ratio")
    flow = d.get("flow")
    total_time = d.get("time")
    taste = d.get("taste")

    lines = []

    # Контекстные противоречия
    if ratio and ratio >= 2.2 and taste == "sour":
        lines.append(
            "⚠️ Ratio 1:2.2+ и кислый вкус — противоречие: длинный выход должен повышать экстракцию. "
            "Чаще всего это каналирование/неравномерная таблетка, а не «слишком крупный помол»."
        )

    if ratio and ratio <= 1.8 and taste == "bitter":
        lines.append(
            "⚠️ Низкий ratio и горький вкус — тоже противоречие. Проверьте каналы в таблетке "
            "и локальную переэкстракцию."
        )

    if taste == "sour":
        lines.append("🔹 Кислый / травянистый вкус — недоэкстракция или каналирование.")
        steps = []

        if pre_on is False:
            if roast == "light":
                steps.append(
                    "Включите предсмачивание (3-я кнопка) — для светлой обжарки это главный способ "
                    "снизить риск каналирования. Старт: 7 с подачи + 7 с паузы."
                )
            elif roast in ("medium", "dark"):
                steps.append(
                    "Предсмачивание выключено. Для средней/тёмной обжарки это нормально. "
                    "Сначала проверьте помол и подготовку таблетки — причина кислоты может быть не в этом."
                )
            else:
                steps.append(
                    "Уточните обжарку: для светлой предсмачивание полезно, для тёмной — не всегда."
                )
        elif pre_on is True and roast == "light" and (water < 5 or pause < 5):
            steps.append(
                f"Предсмачивание включено, но {water}+{pause} с. Для светлой обжарки "
                "попробуйте 7 с подачи + 7 с паузы."
            )

        if flow and flow >= 6:
            steps.append(f"Снизьте поток с {flow} до 4–4.5 мл/с.")

        if ratio and ratio >= 2.2:
            steps.append("Не увеличивайте ratio дальше: сначала стабилизируйте таблетку и предсмачивание.")

        steps.append("Проверьте подготовку таблетки: WDT, ровная темповка, без каналов.")
        steps.append("Если после этого кислота осталась — помол мельче на 1–2 деления.")

        if roast == "light":
            steps.append("Для светлой обжарки можно поднять температуру до 93–95°C.")

        lines += [f"{i+1}. {s}" for i, s in enumerate(steps)]

    elif taste == "bitter":
        lines.append("🔹 Горький / сухой вкус — переэкстракция или локальные каналы.")
        steps = []

        if pre_on is True:
            if roast in ("dark", "medium"):
                steps.append(
                    "Предсмачивание включено, а обжарка тёмная/средняя — это частая причина "
                    "переэкстракции. Сократите или отключите предсмачивание."
                )
            elif roast == "light" and (water > 8 or pause > 8):
                steps.append(
                    f"Предсмачивание длинное ({water}+{pause} с). Для светлой обжарки сократите до 5–7 с + 5–7 с."
                )
            elif roast is None and (water > 8 or pause > 8):
                steps.append(
                    f"Предсмачивание длинное ({water}+{pause} с). Уточните обжарку: для тёмной его часто отключают."
                )
        elif pre_on is False:
            steps.append(
                "Предсмачивание выключено. Если включаете — начните с короткого 3–5 с + 3–5 с, не с длинного."
            )

        if flow and flow <= 3.5:
            steps.append(f"Поднимите поток с {flow} до 4.5–5 мл/с.")

        if ratio and ratio >= 2.2:
            steps.append("Попробуйте уменьшить ratio до 1:2.0–1:2.1 или сделать помол крупнее.")

        if total_time and total_time > 35:
            steps.append(f"Общее время {total_time} с — великовато; сделайте помол крупнее.")

        steps.append("Проверьте таблетку: при каналах возможна и горечь, и кислота одновременно.")
        steps.append("Если всё стабильно — помол крупнее.")

        if roast == "dark":
            steps.append("Для тёмной обжарки снизьте температуру до 90–92°C.")

        lines += [f"{i+1}. {s}" for i, s in enumerate(steps)]

    elif taste == "balanced":
        lines.append("🎉 Вкус сбалансирован — рецепт можно считать настроенным.")
        params = []
        if pre_on is True and water and pause:
            params.append(f"предсмачивание {water}+{pause} с")
        elif pre_on is False:
            params.append("предсмачивание выключено")
        if flow:
            params.append(f"поток {flow} мл/с")
        if params:
            lines.append("Параметры: " + ", ".join(params) + ".")
    else:
        lines.append("Не хватает оценки вкуса: кислый / горький / сбалансированный.")

    if dose and yield_g:
        lines.append(f"Данные: доза {dose} г → выход {yield_g} г, ratio 1:{ratio or round(yield_g / dose, 2)}.")
    elif ratio and dose:
        lines.append(f"Данные: доза {dose} г, ratio 1:{ratio}.")

    return "\n".join(lines)


# ---------- Хендлеры ----------

dp = Dispatcher(storage=MemoryStorage())

PREINFUSION_PROMPT = (
    "На 3007Z предсмачивание настраивается в меню: **P-01** — время подачи воды, "
    "**P-02** — время паузы.\n\n"
    "Напишите параметры, например **«5 5»** или **«7 и 7»**. "
    "Если предсмачивания нет — напишите **«нет»**."
)

ROAST_ERROR = (
    "Не понял обжарку. Нажмите кнопку или напишите: **светлая**, **средняя** или **тёмная**."
)

TASTE_ERROR = (
    "Не понял оценку вкуса. Нажмите кнопку или напишите: "
    "**кислый**, **горький** или **сбалансированный**."
)

DIAGNOSE_HELP = (
    "Напишите данные одной фразой, например:\n"
    "`/diagnose кофе 18г, выход 36г, предсмачивание 7 и 7, поток 4.5 мл/с, время 28 с, кислый`\n"
    "Можно короче: `18г -> 36г, горький` или `ratio 2.2, кофе 18, без предсмачивания, кислый`."
)

# Команды регистрируем раньше state-хендлеров, чтобы они срабатывали из любого состояния.


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Привет! Я помогу настроить эспрессо на **Gemilai 3007Z**.\n\n"
        "Обычно готовим на 3-ю кнопку (предсмачивание), но если его нет — я это тоже приму.\n\n"
        "Можно пойти по шагам или сразу написать одной фразой:\n"
        "`/diagnose кофе 18г, выход 36г, предсмачивание 7 и 7, кислый`\n\n"
        "Какая у вас обжарка зерна? Можно нажать кнопку или написать текстом.",
        reply_markup=roast_keyboard(),
    )
    await state.set_state(EspressoDialogue.waiting_for_roast)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "Я помогаю настроить эспрессо на **Gemilai 3007Z**.\n\n"
        "**Команды:**\n"
        "/start — начать подбор по шагам\n"
        "/diagnose — быстрая диагностика одной фразой\n"
        "/cancel — прервать текущий диалог\n"
        "/help — эта справка\n\n"
        "**По шагам:** обжарка → предсмачивание → доза → выход или ratio → поток → время → вкус. "
        "На вопросы про обжарку и вкус можно отвечать кнопкой или текстом.\n\n"
        "**Одной фразой:**\n"
        "`/diagnose кофе 18г, выход 36г, предсмачивание 7 и 7, поток 4.5 мл/с, время 28 с, кислый`\n"
        "Можно короче: `18г -> 36г, горький`, `ratio 2.2, кофе 18, без предсмачивания, кислый`.\n"
        "Понимаю: обжарку (светлая/средняя/тёмная), предсмачивание (числа или «нет»), "
        "дозу/выход/ratio, поток, время пролива и вкус (кислый/горький/сбалансированный)."
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    current = await state.get_state()
    await state.clear()
    if current is None:
        await message.answer("Нечего отменять. /start — начать подбор, /help — справка.")
    else:
        await message.answer(
            "Диалог прерван. /start — начать заново, /diagnose — быстрая диагностика."
        )


@dp.message(Command("diagnose"))
async def cmd_diagnose(message: Message, state: FSMContext):
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    text = parts[1].strip() if len(parts) > 1 else ""
    if not text:
        await message.answer(DIAGNOSE_HELP)
        return

    data = parse_brew(text)
    pre = parse_preinfusion_quick(text)
    if pre:
        data.update(pre)

    await state.update_data(**data)

    if "taste" not in data:
        await message.answer("Данные принял. Оцените вкус:", reply_markup=taste_keyboard())
        await state.set_state(EspressoDialogue.quick_waiting_for_taste)
        return

    await message.answer(diagnose(data))
    await state.clear()


@dp.callback_query(EspressoDialogue.quick_waiting_for_taste, F.data.startswith("taste_"))
async def quick_taste(callback: CallbackQuery, state: FSMContext):
    taste = callback.data.split("_")[1]
    data = await state.get_data()
    data["taste"] = taste
    await callback.message.edit_text(diagnose(data))
    await state.clear()
    await callback.answer()


@dp.message(EspressoDialogue.quick_waiting_for_taste, F.text)
async def quick_taste_text(message: Message, state: FSMContext):
    taste = parse_taste_text(message.text or "")
    if not taste:
        await message.answer(TASTE_ERROR, reply_markup=taste_keyboard())
        return
    data = await state.get_data()
    data["taste"] = taste
    await message.answer(diagnose(data))
    await state.clear()


@dp.callback_query(EspressoDialogue.waiting_for_roast, F.data.startswith("roast_"))
async def process_roast(callback: CallbackQuery, state: FSMContext):
    roast = callback.data.split("_")[1]
    await state.update_data(roast=roast)
    await callback.message.edit_text(PREINFUSION_PROMPT)
    await state.set_state(EspressoDialogue.waiting_for_preinfusion_params)
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_roast, F.text)
async def process_roast_text(message: Message, state: FSMContext):
    roast = parse_roast_text(message.text or "")
    if not roast:
        await message.answer(ROAST_ERROR, reply_markup=roast_keyboard())
        return
    await state.update_data(roast=roast)
    await message.answer(PREINFUSION_PROMPT)
    await state.set_state(EspressoDialogue.waiting_for_preinfusion_params)


@dp.message(EspressoDialogue.waiting_for_preinfusion_params)
async def process_preinfusion_params(message: Message, state: FSMContext):
    parsed = parse_preinfusion(message.text or "")
    if not parsed:
        await message.answer("Напишите два числа (подача и пауза) или слово **«нет»**.")
        return

    await state.update_data(**parsed)
    if parsed["preinfusion_on"]:
        await message.answer(
            f"Записал: подача — **{parsed['water']} с**, пауза — **{parsed['pause']} с**.\n\n"
            "Теперь укажите **дозу кофе** (г), например: 18"
        )
    else:
        await message.answer(
            "Понял, предсмачивания нет. Учту это в диагностике.\n\n"
            "Теперь укажите **дозу кофе** (г), например: 18"
        )
    await state.set_state(EspressoDialogue.waiting_for_dose)


@dp.message(EspressoDialogue.waiting_for_dose)
async def process_dose(message: Message, state: FSMContext):
    text = message.text or ""
    brew = parse_brew(text)
    dose = brew.get("dose")
    if dose is None:
        dose = single_number(text)
    if dose is None:
        await message.answer("Нужна доза кофе в граммах, например: **18** или **кофе 18г**.")
        return

    await state.update_data(dose=dose)
    await message.answer(
        "Теперь **выход эспрессо** (г) или **brew ratio**, например: **36** или **ratio 2.2**."
    )
    await state.set_state(EspressoDialogue.waiting_for_yield)


@dp.message(EspressoDialogue.waiting_for_yield)
async def process_yield(message: Message, state: FSMContext):
    text = message.text or ""
    brew = parse_brew(text)
    data = await state.get_data()
    dose = data.get("dose")

    yield_g = brew.get("yield")
    ratio = brew.get("ratio")
    if yield_g is None and ratio is None:
        yield_g = single_number(text)

    if yield_g is not None:
        ratio = round(yield_g / dose, 2) if dose else ratio
    elif ratio is not None and dose:
        yield_g = round(dose * ratio, 1)
    else:
        await message.answer("Напишите выход в граммах (**36**) или ratio (**ratio 2.2**).")
        return

    await state.update_data(**{"yield": yield_g}, ratio=ratio)
    await message.answer(
        f"Доза {dose} г → выход {yield_g} г, ratio 1:{ratio}.\n\n"
        "Теперь скорость потока (мл/с). Если не регулировали — рекомендую **4,5**."
    )
    await state.set_state(EspressoDialogue.waiting_for_flow)


@dp.message(EspressoDialogue.waiting_for_flow, F.text.regexp(r"^\d+([.,]\d+)?$"))
async def process_flow(message: Message, state: FSMContext):
    flow = float(message.text.replace(",", "."))
    await state.update_data(flow=flow)
    await message.answer(
        "Сколько секунд занял **общий пролив** (от нажатия 3-й кнопки до конца)? "
        "Пауза входит в это время."
    )
    await state.set_state(EspressoDialogue.waiting_for_time)


@dp.message(EspressoDialogue.waiting_for_flow)
async def process_flow_invalid(message: Message):
    await message.answer(
        "Нужно число — скорость потока в мл/с, например: **4,5** или **4.5**."
    )


@dp.message(EspressoDialogue.waiting_for_time, F.text.regexp(r"^\d+([.,]\d+)?$"))
async def process_time(message: Message, state: FSMContext):
    time_val = float(message.text.replace(",", "."))
    await state.update_data(time=time_val)
    await message.answer("Теперь оцените **вкус**:", reply_markup=taste_keyboard())
    await state.set_state(EspressoDialogue.waiting_for_taste)


@dp.message(EspressoDialogue.waiting_for_time)
async def process_time_invalid(message: Message):
    await message.answer(
        "Нужно число — общее время пролива в секундах, например: **28** или **27,5**."
    )


@dp.callback_query(EspressoDialogue.waiting_for_taste, F.data.startswith("taste_"))
async def process_taste(callback: CallbackQuery, state: FSMContext):
    taste = callback.data.split("_")[1]
    data = await state.get_data()
    data["taste"] = taste
    await callback.message.edit_text(diagnose(data))
    await state.clear()
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_taste, F.text)
async def process_taste_text(message: Message, state: FSMContext):
    taste = parse_taste_text(message.text or "")
    if not taste:
        await message.answer(TASTE_ERROR, reply_markup=taste_keyboard())
        return
    data = await state.get_data()
    data["taste"] = taste
    await message.answer(diagnose(data))
    await state.clear()


async def run_webhook(bot: Bot, base_url: str):
    """Webhook-режим для Render Web Service (бесплатный тариф)."""
    webhook_url = f"{base_url}{WEBHOOK_PATH}"
    # Если секрет не задан в окружении — генерируем новый на каждый запуск.
    secret = WEBHOOK_SECRET or secrets.token_urlsafe(32)

    await bot.set_webhook(
        url=webhook_url,
        secret_token=secret,
        drop_pending_updates=False,
    )
    logging.info("Webhook установлен: %s", webhook_url)

    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=secret,
    ).register(app, path=WEBHOOK_PATH)

    setup_application(app, dp, bot=bot)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    logging.info("HTTP-сервер слушает порт %s", PORT)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    try:
        await stop.wait()
    finally:
        await runner.cleanup()


async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not TOKEN:
        raise SystemExit(
            "Не задан BOT_TOKEN. Получите токен у @BotFather и запустите:\n"
            "  BOT_TOKEN=123456:ABC... ./venv/bin/python bot.py"
        )

    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    base_url = get_webhook_base_url()
    if base_url:
        await run_webhook(bot, base_url)
    else:
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
