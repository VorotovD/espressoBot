import asyncio
import hashlib
import logging
import os
import re
import secrets
import signal

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

import storage
from storage import (
    PROFILE_FIELDS,
    add_shot,
    clear_profile,
    get_last_shot,
    get_profile,
    get_shots,
    init_db,
    update_profile,
)

def _load_token() -> str:
    """Токен из BOT_TOKEN или из файла, путь к которому задан в BOT_TOKEN_FILE."""
    token = os.getenv("BOT_TOKEN", "").strip()
    if token:
        return token

    token_file = os.path.expanduser(os.getenv("BOT_TOKEN_FILE", "").strip())
    if not token_file:
        return ""

    try:
        mode = os.stat(token_file).st_mode
    except OSError as exc:
        raise SystemExit(f"Не удалось открыть BOT_TOKEN_FILE ({token_file}): {exc}")

    if os.name == "posix" and mode & 0o077:
        logging.getLogger(__name__).warning(
            "Файл с токеном %s доступен другим пользователям. Выполните: chmod 600 %s",
            token_file,
            token_file,
        )

    try:
        with open(token_file, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError as exc:
        raise SystemExit(f"Не удалось прочитать BOT_TOKEN_FILE ({token_file}): {exc}")


TOKEN = _load_token()
PORT = int(os.getenv("PORT", "8080"))

ROAST_LABELS = {"light": "светлая", "medium": "средняя", "dark": "тёмная"}
TASTE_LABELS = {
    "sour": "кислый",
    "bitter": "горький",
    "mixed": "кисло и горько",
    "balanced": "сбалансированный",
}

# Пороги и ориентиры для диагностики — в одном месте, чтобы их было легко править и тестировать.
DIAGNOSIS_THRESHOLDS = {
    "high_ratio": 2.2,
    "low_ratio": 1.8,
    "high_flow_ml_s": 6.0,
    "low_flow_ml_s": 3.5,
    # Запасные пороги, если обжарка не указана.
    "fast_time_s": 20.0,
    "long_time_s": 35.0,
    # Светлая обжарка течёт медленнее, тёмная — быстрее.
    "roast_time_limits": {
        "light": (18.0, 38.0),
        "medium": (20.0, 32.0),
        "dark": (20.0, 30.0),
    },
    "long_preinfusion_s": 8.0,
    "short_preinfusion_s": 5.0,
    "basket_underfill": 0.75,
    "target_flow": "4–4.5",
    "target_flow_raise": "4.5–5",
    "light_temp": "93–95°C",
    "dark_temp": "90–92°C",
}
WEBHOOK_PATH = "/webhook"
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()


def get_webhook_base_url() -> str:
    """URL сервиса для webhook: WEBHOOK_BASE_URL или RENDER_EXTERNAL_URL (Render)."""
    base_url = os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or ""
    return base_url.strip().rstrip("/")


_TELEGRAM_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")


def normalize_webhook_secret(raw: str) -> str:
    """Telegram принимает в secret_token только A-Za-z0-9_- длиной до 256.

    Render при generateValue может выдать base64 с символами +/=, которые
    Telegram отклоняет. Неподходящий секрет детерминированно превращаем
    в hex-хэш SHA-256 (тоже валидный секрет и стабильный между запусками).
    """
    raw = (raw or "").strip()
    if not raw:
        return secrets.token_urlsafe(32)
    if _TELEGRAM_SECRET_RE.fullmatch(raw):
        return raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class EspressoDialogue(StatesGroup):
    waiting_for_roast = State()
    waiting_for_preinfusion_params = State()
    waiting_for_dose = State()
    waiting_for_yield = State()
    waiting_for_flow = State()
    waiting_for_time = State()
    waiting_for_taste = State()
    quick_waiting_for_taste = State()
    waiting_for_iteration = State()
    wiz_roast = State()
    wiz_preinfusion = State()
    wiz_dose = State()
    wiz_basket = State()
    wiz_grind = State()


def _kb(buttons, adjust=1):
    b = InlineKeyboardBuilder()
    for text, data in buttons:
        b.button(text=text, callback_data=data)
    b.adjust(adjust)
    return b.as_markup()


def roast_keyboard():
    return _kb([
        ("Светлая", "roast_light"),
        ("Средняя", "roast_medium"),
        ("Тёмная", "roast_dark"),
    ])


def taste_keyboard():
    return _kb([
        ("Кислый / травянистый", "taste_sour"),
        ("Горький / сухой", "taste_bitter"),
        ("Кислый и горький одновременно", "taste_mixed"),
        ("Сбалансированный", "taste_balanced"),
    ])


def back_keyboard(target: str):
    return _kb([("⬅️ Назад", f"back:{target}")])


def dose_keyboard():
    return _kb([
        ("16 г", "dose:16"),
        ("18 г", "dose:18"),
        ("20 г", "dose:20"),
        ("⬅️ Назад", "back:preinfusion"),
    ])


def yield_keyboard(dose: float):
    dose = dose or 18
    return _kb([
        (f"1:2 — {round(dose * 2, 1)} г", "ratio:2"),
        (f"1:2.2 — {round(dose * 2.2, 1)} г", "ratio:2.2"),
        (f"1:2.5 — {round(dose * 2.5, 1)} г", "ratio:2.5"),
        ("⬅️ Назад", "back:dose"),
    ])


def flow_keyboard():
    return _kb([
        ("4 мл/с", "flow:4"),
        ("4,5 мл/с", "flow:4.5"),
        ("5 мл/с", "flow:5"),
        ("Не знаю", "flow:skip"),
        ("⬅️ Назад", "back:yield"),
    ])


def time_keyboard():
    return _kb([
        ("25 с", "time:25"),
        ("28 с", "time:28"),
        ("32 с", "time:32"),
        ("Не знаю", "time:skip"),
        ("⬅️ Назад", "back:flow"),
    ])


def diagnosis_keyboard():
    return _kb([("➡️ Сделал, есть новый результат", "iter:start")])


def saved_recipe_keyboard():
    return _kb([
        ("✅ Всё как обычно", "go:saved"),
        ("✏️ Изменить настройки", "go:change"),
    ])


def profile_keyboard():
    return _kb([
        ("✏️ Изменить настройки", "profile:edit"),
        ("🔁 Последний рецепт", "repeat:last"),
        ("🗑 Сбросить профиль", "profile:reset"),
    ])


def skip_keyboard(target: str):
    return _kb([("Пропустить", f"wizskip:{target}")])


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
    if re.search(r"кисл\w*.*горьк\w*|горьк\w*.*кисл\w*|кисл\w*.*сух\w*|сух\w*.*кисл\w*", t):
        return "mixed"
    if re.search(r"кисл|травян|резк|недоэкстрак", t):
        return "sour"
    if re.search(r"горьк|горч|сух|вяж|переэкстрак", t):
        return "bitter"
    if re.search(r"сбаланс|норм|вкусн", t):
        return "balanced"
    return None


def parse_grind_text(text: str):
    """Текст про помол: «помол мелкий» → «мелкий», «помол: 12» → «12»."""
    t = (text or "").lower()
    m = re.search(r"(?:помол\w*|grind)\s*[:\-—]?\s*((?:[^,.;!?\n]|[.,](?=\d))+)", t)
    if not m:
        return None
    value = m.group(1).strip(" :-—")
    return value[:40] if value else None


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

    grind = parse_grind_text(text)
    if grind:
        data["grind"] = grind

    # Ratio: "ratio 2.2", "brew ratio 2.2", "1:2.2", "соотношение 1:2"
    m = re.search(r"(?:brew\s*ratio|ratio|соотнош\w*|1\s*:\s*)\s*(?:1\s*:\s*)?(\d+(?:\.\d+)?)", t)
    if m:
        data["ratio"] = float(m.group(1))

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

    # Доза/выход парой: "18 -> 36", "18г/36г", "18г на 36г", "18/36"
    pair = re.search(rf"{NUM}\s*(?:{GRAM}\b)?\s*(?:->|→|=>|—>|–>)\s*{NUM}", t)
    if not pair:
        pair = re.search(rf"{NUM}\s*{GRAM}\b\s*(?:на|/|к)\s*{NUM}", t)
    if not pair:
        for pm in re.finditer(rf"{NUM}\s*/\s*{NUM}", t):
            if not _in_preinfusion_clause(t, pm.start()):
                pair = pm
                break
    if pair:
        a, b = float(pair.group(1)), float(pair.group(2))
        if "dose" not in data and "yield" not in data:
            data["dose"], data["yield"] = a, b
        elif "dose" in data and "yield" not in data:
            data["yield"] = b if b != data["dose"] else a
        elif "yield" in data and "dose" not in data:
            data["dose"] = a if a != data["yield"] else b

    # «кофе 18г, 36г» или «18г, 36г» — два значения в граммах без подписей
    grams = [float(x) for x in re.findall(rf"{NUM}\s*{GRAM}\b", t)]
    if "dose" not in data and "yield" not in data and len(grams) == 2:
        data["dose"], data["yield"] = grams
    elif "dose" in data and "yield" not in data:
        rest = [g for g in grams if g != data["dose"]]
        if rest:
            data["yield"] = rest[0]
    elif "yield" in data and "dose" not in data:
        rest = [g for g in grams if g != data["yield"]]
        if rest:
            data["dose"] = rest[0]

    m = re.search(rf"(?:поток\w*|flow)\D{{0,10}}{NUM}", t)
    if not m:
        m = re.search(rf"{NUM}\s*мл\s*/\s*с", t)
    if m:
        data["flow"] = float(m.group(1))

    m = re.search(rf"(?:время|пролив\w*|time)\D{{0,10}}{NUM}", t)
    if not m:
        for tm in re.finditer(rf"{NUM}\s*(?:сек\w*|sec\w*|[сc]|s)\b", t):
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

def _fmt_num(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _time_limits(roast):
    th = DIAGNOSIS_THRESHOLDS
    limits = th.get("roast_time_limits", {}).get(roast)
    if limits:
        return limits
    return th["fast_time_s"], th["long_time_s"]


def _basket_advice(d: dict):
    basket = d.get("basket")
    if not basket:
        return None
    dose = d.get("dose")
    if dose and dose > basket + 0.5:
        return (
            f"Доза {_fmt_num(dose)} г не помещается в корзину {_fmt_num(basket)} г — "
            "уменьшите дозу или возьмите корзину больше."
        )
    if dose and dose < basket * DIAGNOSIS_THRESHOLDS["basket_underfill"]:
        return (
            f"Для корзины {_fmt_num(basket)} г доза {_fmt_num(dose)} г маловата — "
            f"попробуйте ближе к {_fmt_num(basket)} г или корзину меньше."
        )
    if dose:
        return (
            f"Корзина {_fmt_num(basket)} г и доза {_fmt_num(dose)} г по объёму согласованы."
        )
    return None


def diagnose(d: dict) -> str:
    th = DIAGNOSIS_THRESHOLDS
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
    fast_limit, long_limit = _time_limits(roast)
    basket_note = _basket_advice(d)

    lines = []

    # Контекстные противоречия
    if ratio and ratio >= th["high_ratio"] and taste == "sour":
        lines.append(
            f"⚠️ Ratio 1:{th['high_ratio']}+ и кислый вкус — противоречие: длинный выход должен повышать экстракцию. "
            "Чаще всего это каналирование/неравномерная таблетка, а не «слишком крупный помол»."
        )

    if ratio and ratio <= th["low_ratio"] and taste == "bitter":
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
        elif pre_on is True and roast == "light" and (
            water < th["short_preinfusion_s"] or pause < th["short_preinfusion_s"]
        ):
            steps.append(
                f"Предсмачивание включено, но {water}+{pause} с. Для светлой обжарки "
                "попробуйте 7 с подачи + 7 с паузы."
            )

        if total_time and total_time < fast_limit:
            steps.append(
                f"Пролив быстрый ({total_time} с) — типичный признак слишком крупного помола. "
                "Сделайте помол мельче на 1–2 деления."
            )
        elif total_time and total_time > long_limit:
            steps.append(
                f"Пролив долгий ({total_time} с), а вкус всё ещё кислый — вероятно, каналирование: "
                "вода проходит по трещинам, не добирая середину таблетки."
            )

        if flow and flow >= th["high_flow_ml_s"]:
            steps.append(f"Снизьте поток с {flow} до {th['target_flow']} мл/с.")

        if ratio and ratio >= th["high_ratio"]:
            steps.append("Не увеличивайте ratio дальше: сначала стабилизируйте таблетку и предсмачивание.")

        steps.append("Проверьте подготовку таблетки: WDT, ровная темповка, без каналов.")
        steps.append("Если после этого кислота осталась — помол мельче на 1–2 деления.")

        if roast == "light":
            steps.append(f"Для светлой обжарки можно поднять температуру до {th['light_temp']}.")
        elif roast == "dark":
            steps.append("Для тёмной обжарки кислота обычно означает слишком крупный помол — начните с него.")
        if basket_note:
            steps.append(basket_note)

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
            elif roast == "light" and (water > th["long_preinfusion_s"] or pause > th["long_preinfusion_s"]):
                steps.append(
                    f"Предсмачивание длинное ({water}+{pause} с). Для светлой обжарки сократите до 5–7 с + 5–7 с."
                )
            elif roast is None and (water > th["long_preinfusion_s"] or pause > th["long_preinfusion_s"]):
                steps.append(
                    f"Предсмачивание длинное ({water}+{pause} с). Уточните обжарку: для тёмной его часто отключают."
                )
        elif pre_on is False:
            steps.append(
                "Предсмачивание выключено. Если включаете — начните с короткого 3–5 с + 3–5 с, не с длинного."
            )

        if total_time and total_time < fast_limit:
            steps.append(
                f"Пролив быстрый ({total_time} с) при горечи — почти наверняка каналирование: "
                "вода проскакивает по каналам. Проверьте таблетку, а не только помол."
            )

        if flow and flow <= th["low_flow_ml_s"]:
            steps.append(f"Поднимите поток с {flow} до {th['target_flow_raise']} мл/с.")

        if ratio and ratio >= th["high_ratio"]:
            steps.append("Попробуйте уменьшить ratio до 1:2.0–1:2.1 или сделать помол крупнее.")

        if total_time and total_time > long_limit:
            steps.append(f"Общее время {total_time} с — великовато; сделайте помол крупнее.")

        steps.append("Проверьте таблетку: при каналах возможна и горечь, и кислота одновременно.")
        steps.append("Если всё стабильно — помол крупнее.")

        if roast == "dark":
            steps.append(f"Для тёмной обжарки снизьте температуру до {th['dark_temp']}.")
        elif roast == "light":
            steps.append(
                "Для светлой обжарки горечь часто даёт слишком мелкий помол или завышенная температура — "
                "попробуйте помол крупнее или чуть прохладнее."
            )
        if basket_note:
            steps.append(basket_note)

        lines += [f"{i+1}. {s}" for i, s in enumerate(steps)]

    elif taste == "mixed":
        lines.append("🔹 Кислый и горький одновременно — почти всегда каналирование или неравномерная экстракция.")
        steps = [
            "Проверьте таблетку: WDT, ровная темповка, без каналов. При каналах часть таблетки "
            "недожарена, а часть пережарена."
        ]
        if flow and flow >= th["high_flow_ml_s"]:
            steps.append(f"Поток {flow} мл/с — высоковат, снизьте до {th['target_flow']} мл/с.")
        elif flow and flow <= th["low_flow_ml_s"]:
            steps.append(f"Поток {flow} мл/с — низковат, поднимите до {th['target_flow_raise']} мл/с.")
        if pre_on is True and roast in ("dark", "medium") and (
            water > th["long_preinfusion_s"] or pause > th["long_preinfusion_s"]
        ):
            roast_name = "тёмной" if roast == "dark" else "средней"
            steps.append(
                f"Предсмачивание длинное ({water}+{pause} с) для {roast_name} обжарки — сократите или отключите."
            )
        if total_time and total_time < fast_limit:
            steps.append(
                f"Быстрый пролив ({total_time} с) усиливает неравномерность — сделайте помол мельче на 1 деление."
            )
        elif total_time and total_time > long_limit:
            steps.append(f"Долгий пролив ({total_time} с) — сделайте помол крупнее на 1 деление.")
        steps.append("Меняйте только один параметр за раз: сначала стабилизируйте таблетку, затем помол.")
        if roast == "light":
            steps.append(f"Для светлой обжарки проверьте температуру: комфортно {th['light_temp']}.")
        elif roast == "dark":
            steps.append(f"Для тёмной обжарки проверьте температуру: не выше {th['dark_temp']}.")
        if basket_note:
            steps.append(basket_note)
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
        if total_time:
            params.append(f"время {total_time} с")
        if d.get("grind"):
            params.append(f"помол {md_escape(d['grind'])}")
        if params:
            lines.append("Параметры: " + ", ".join(params) + ".")
        if basket_note:
            lines.append(basket_note)
    else:
        lines.append("Не хватает оценки вкуса: кислый / горький / сбалансированный.")

    if dose and yield_g:
        lines.append(f"Данные: доза {dose} г → выход {yield_g} г, ratio 1:{ratio or round(yield_g / dose, 2)}.")
    elif ratio and dose:
        lines.append(f"Данные: доза {dose} г, ratio 1:{ratio}.")

    return "\n".join(lines)


def md_escape(text: str) -> str:
    """Экранирует пользовательский текст для legacy Markdown Telegram."""
    return re.sub(r"([_*`\[])", r"\\\1", str(text))


def format_profile(profile: dict) -> str:
    if not profile:
        return "Профиль пока не заполнен."
    parts = []
    if profile.get("roast"):
        parts.append(f"обжарка {ROAST_LABELS.get(profile['roast'], profile['roast'])}")
    pre = profile.get("preinfusion_on")
    if pre is True:
        parts.append(f"предсмачивание {profile.get('water') or 0}+{profile.get('pause') or 0} с")
    elif pre is False:
        parts.append("предсмачивание выключено")
    if profile.get("dose"):
        parts.append(f"доза {profile['dose']} г")
    if profile.get("basket"):
        parts.append(f"корзина {profile['basket']} г")
    if profile.get("grind"):
        parts.append(f"помол {md_escape(profile['grind'])}")
    return "Ваша настройка: " + ", ".join(parts) + "."


def format_recipe(shot: dict) -> str:
    lines = ["**Последний рецепт:**"]
    if shot.get("roast"):
        lines.append(f"Обжарка: {ROAST_LABELS.get(shot['roast'], shot['roast'])}")
    pre = shot.get("preinfusion_on")
    if pre is True:
        lines.append(f"Предсмачивание: {shot.get('water') or 0}+{shot.get('pause') or 0} с")
    elif pre is False:
        lines.append("Предсмачивание: выключено")
    if shot.get("dose"):
        lines.append(f"Доза: {shot['dose']} г")
    if shot.get("basket"):
        lines.append(f"Корзина: {shot['basket']} г")
    if shot.get("yield"):
        lines.append(f"Выход: {shot['yield']} г")
    if shot.get("ratio"):
        lines.append(f"Ratio: 1:{shot['ratio']}")
    if shot.get("flow"):
        lines.append(f"Поток: {shot['flow']} мл/с")
    if shot.get("time"):
        lines.append(f"Время: {shot['time']} с")
    if shot.get("grind"):
        lines.append(f"Помол: {md_escape(shot['grind'])}")
    if shot.get("taste"):
        lines.append(f"Вкус: {TASTE_LABELS.get(shot['taste'], shot['taste'])}")
    return "\n".join(lines)


def format_history(shots) -> str:
    if not shots:
        return "История замеров пока пуста."
    lines = [f"**История замеров (последние {len(shots)}):**"]
    for i, shot in enumerate(shots, 1):
        when = (shot.get("created_at") or "")[:16].replace("T", " ")
        parts = []
        if shot.get("dose") and shot.get("yield"):
            parts.append(f"{_fmt_num(shot['dose'])}→{_fmt_num(shot['yield'])} г")
        elif shot.get("yield"):
            parts.append(f"выход {_fmt_num(shot['yield'])} г")
        if shot.get("time"):
            parts.append(f"{_fmt_num(shot['time'])} с")
        if shot.get("taste"):
            parts.append(TASTE_LABELS.get(shot["taste"], shot["taste"]))
        summary = ", ".join(parts) or "без параметров"
        lines.append(f"{i}. {when} — {summary}")
    return "\n".join(lines)


# ---------- Хендлеры ----------

dp = Dispatcher(storage=MemoryStorage())

PREINFUSION_PROMPT = (
    "На 3007Z предсмачивание настраивается в меню: **P-01** — время подачи воды, "
    "**P-02** — время паузы.\n\n"
    "Напишите параметры, например **«5 5»** или **«7 и 7»**. "
    "Если предсмачивания нет — напишите **«нет»**."
)

ROAST_QUESTION = "Какая у вас обжарка зерна? Можно нажать кнопку или написать текстом."
DOSE_PROMPT = "Теперь укажите **дозу кофе** (г), например: 18"
YIELD_PROMPT = "Теперь **выход эспрессо** (г) или **brew ratio**, например: **36** или **ratio 2.2**."
FLOW_PROMPT = "Теперь скорость потока (мл/с). Если не регулировали — рекомендую **4,5**."
TIME_PROMPT = (
    "Сколько секунд занял **общий пролив** (от нажатия 3-й кнопки до конца)? "
    "Пауза входит в это время."
)
TASTE_PROMPT = "Теперь оцените **вкус**:"

ROAST_ERROR = (
    "Не понял обжарку. Нажмите кнопку или напишите: **светлая**, **средняя** или **тёмная**."
)

TASTE_ERROR = (
    "Не понял оценку вкуса. Нажмите кнопку или напишите: "
    "**кислый**, **горький**, **кисло и горько** или **сбалансированный**."
)

DIAGNOSE_HELP = (
    "Напишите данные одной фразой, например:\n"
    "`/diagnose кофе 18г, выход 36г, предсмачивание 7 и 7, поток 4.5 мл/с, время 28 с, кислый`\n"
    "Можно короче: `18/36, горький`, `ratio 2.2, кофе 18, без предсмачивания, кислый`, "
    "`помол мелкий, 18г -> 36г, кисло и горько`."
)

SHOT_DATA_KEYS = (
    "roast", "preinfusion_on", "water", "pause", "dose", "basket",
    "yield", "ratio", "flow", "time", "grind", "taste",
)


def _has_saved_recipe(profile) -> bool:
    return bool(
        profile
        and profile.get("roast")
        and profile.get("preinfusion_on") is not None
        and profile.get("dose")
    )


def _profile_to_data(profile: dict) -> dict:
    keys = ("roast", "preinfusion_on", "water", "pause", "dose", "basket", "grind")
    return {k: profile.get(k) for k in keys if profile.get(k) is not None}


def _shot_to_data(shot: dict) -> dict:
    return {k: shot.get(k) for k in SHOT_DATA_KEYS if shot.get(k) is not None}


async def _finish_diagnosis(user_id: int, data: dict) -> str:
    """Считает диагноз, сохраняет замер в историю и обновляет профиль."""
    advice = diagnose(data)
    update_profile(user_id, {k: data[k] for k in PROFILE_FIELDS if data.get(k) is not None})
    add_shot(user_id, data, advice)
    return advice


async def _send_step(target, state: FSMContext, state_name, text: str, markup=None):
    """Отправляет шаг диалога: новым сообщением для Message или редактирует для CallbackQuery."""
    await state.set_state(state_name)
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=markup)
    else:
        await target.answer(text, reply_markup=markup)


async def _ask_yield(target, state: FSMContext, dose: float):
    await state.update_data(dose=dose)
    await _send_step(target, state, EspressoDialogue.waiting_for_yield, YIELD_PROMPT, yield_keyboard(dose))


# Команды регистрируем раньше state-хендлеров, чтобы они срабатывали из любого состояния.


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    profile = get_profile(user_id)
    if _has_saved_recipe(profile):
        await state.update_data(**_profile_to_data(profile))
        await message.answer(
            "Привет! Я помогу настроить эспрессо на **Gemilai 3007Z**.\n\n"
            + format_profile(profile)
            + "\n\nНачать с этих настроек или изменить их?",
            reply_markup=saved_recipe_keyboard(),
        )
        return

    await message.answer(
        "Привет! Я помогу настроить эспрессо на **Gemilai 3007Z**.\n\n"
        "Обычно готовим на 3-ю кнопку (предсмачивание), но если его нет — я это тоже приму.\n\n"
        "Можно пойти по шагам или сразу написать одной фразой:\n"
        "`/diagnose кофе 18г, выход 36г, предсмачивание 7 и 7, кислый`\n\n"
        + ROAST_QUESTION,
        reply_markup=roast_keyboard(),
    )
    await state.set_state(EspressoDialogue.waiting_for_roast)


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "Я помогаю настроить эспрессо на **Gemilai 3007Z**.\n\n"
        "**Команды:**\n"
        "/start — начать подбор по шагам (с сохранённой настройкой — сразу к выходу)\n"
        "/diagnose — быстрая диагностика одной фразой\n"
        "/profile — моя настройка и последний рецепт\n"
        "/repeat — показать последний рецепт\n"
        "/cancel — прервать текущий диалог\n"
        "/help — эта справка\n\n"
        "**По шагам:** обжарка → предсмачивание → доза → выход или ratio → поток → время → вкус. "
        "Можно отвечать кнопками или текстом; поток и время можно пропустить кнопкой «Не знаю», "
        "а на шагах есть кнопка «Назад».\n\n"
        "**После диагноза** нажмите «Сделал, есть новый результат» и напишите, что изменилось "
        "(`выход 38г, время 31с, кисло`) — бот пересчитает совет без повторного ввода всех параметров.\n\n"
        "**Одной фразой:**\n"
        "`/diagnose кофе 18г, выход 36г, предсмачивание 7 и 7, поток 4.5 мл/с, время 28 с, кислый`\n"
        "Можно короче: `18/36, горький`, `28с, кисло и горько`, `помол мелкий, 18г -> 36г, горький`.\n"
        "Понимаю: обжарку (светлая/средняя/тёмная), предсмачивание (числа или «нет»), "
        "дозу/выход/ratio, поток, время пролива, помол и вкус "
        "(кислый/горький/кисло и горько/сбалансированный)."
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

    # Недостающие параметры берём из сохранённого профиля (обжарка, предсмачивание, корзина, помол, доза).
    profile = get_profile(message.from_user.id)
    if profile:
        for key, value in _profile_to_data(profile).items():
            data.setdefault(key, value)

    await state.update_data(**data)

    if "taste" not in data:
        await message.answer("Данные принял. Оцените вкус:", reply_markup=taste_keyboard())
        await state.set_state(EspressoDialogue.quick_waiting_for_taste)
        return

    advice = await _finish_diagnosis(message.from_user.id, data)
    await message.answer(advice, reply_markup=diagnosis_keyboard())
    await state.clear()


@dp.message(Command("profile"))
async def cmd_profile(message: Message):
    user_id = message.from_user.id
    text = format_profile(get_profile(user_id))
    last = get_last_shot(user_id)
    if last:
        text += "\n\n" + format_recipe(last)
    shots = get_shots(user_id, limit=5)
    if shots:
        text += "\n\n" + format_history(shots)
    await message.answer(text, reply_markup=profile_keyboard())


@dp.message(Command("repeat"))
async def cmd_repeat(message: Message):
    shot = get_last_shot(message.from_user.id)
    if not shot:
        await message.answer("Сохранённых замеров пока нет. Начните с /start или /diagnose.")
        return
    await message.answer(
        format_recipe(shot) + "\n\n" + (shot.get("advice") or ""),
        reply_markup=diagnosis_keyboard(),
    )



@dp.callback_query(F.data == "go:saved")
async def go_saved(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    profile = get_profile(user_id)
    if not _has_saved_recipe(profile):
        await callback.answer("Сохранённая настройка не найдена, начнём заново", show_alert=True)
        await _send_step(callback, state, EspressoDialogue.waiting_for_roast, ROAST_QUESTION, roast_keyboard())
        return
    await state.set_data(_profile_to_data(profile))
    await _send_step(
        callback,
        state,
        EspressoDialogue.waiting_for_yield,
        format_profile(profile) + "\n\n" + YIELD_PROMPT,
        yield_keyboard(profile["dose"]),
    )
    await callback.answer()


@dp.callback_query(F.data == "go:change")
async def go_change(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    profile = get_profile(user_id)
    await state.set_data(_profile_to_data(profile) if profile else {})
    await _send_step(callback, state, EspressoDialogue.waiting_for_roast, ROAST_QUESTION, roast_keyboard())
    await callback.answer()


@dp.callback_query(F.data == "profile:edit")
async def profile_edit(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await _send_step(
        callback,
        state,
        EspressoDialogue.wiz_roast,
        "Настроим профиль.\n\n" + ROAST_QUESTION,
        roast_keyboard(),
    )
    await callback.answer()


@dp.callback_query(F.data == "profile:reset")
async def profile_reset(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    clear_profile(callback.from_user.id)
    await callback.message.edit_text("Профиль очищен. /start — начать заново, /help — справка.")
    await callback.answer("Профиль сброшен")


@dp.callback_query(F.data == "repeat:last")
async def repeat_last(callback: CallbackQuery, state: FSMContext):
    shot = get_last_shot(callback.from_user.id)
    await callback.answer()
    if not shot:
        await callback.message.answer("Сохранённых замеров пока нет. Начните с /start или /diagnose.")
        return
    await callback.message.answer(
        format_recipe(shot) + "\n\n" + (shot.get("advice") or ""),
        reply_markup=diagnosis_keyboard(),
    )


@dp.callback_query(EspressoDialogue.quick_waiting_for_taste, F.data.startswith("taste_"))
async def quick_taste(callback: CallbackQuery, state: FSMContext):
    taste = callback.data.split("_")[1]
    data = await state.get_data()
    data["taste"] = taste
    advice = await _finish_diagnosis(callback.from_user.id, data)
    await callback.message.edit_text(advice, reply_markup=diagnosis_keyboard())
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
    advice = await _finish_diagnosis(message.from_user.id, data)
    await message.answer(advice, reply_markup=diagnosis_keyboard())
    await state.clear()


@dp.callback_query(EspressoDialogue.waiting_for_roast, F.data.startswith("roast_"))
async def process_roast(callback: CallbackQuery, state: FSMContext):
    roast = callback.data.split("_")[1]
    await state.update_data(roast=roast)
    await _send_step(
        callback, state, EspressoDialogue.waiting_for_preinfusion_params,
        PREINFUSION_PROMPT, back_keyboard("roast"),
    )
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_roast, F.text)
async def process_roast_text(message: Message, state: FSMContext):
    roast = parse_roast_text(message.text or "")
    if not roast:
        await message.answer(ROAST_ERROR, reply_markup=roast_keyboard())
        return
    await state.update_data(roast=roast)
    await message.answer(PREINFUSION_PROMPT, reply_markup=back_keyboard("roast"))
    await state.set_state(EspressoDialogue.waiting_for_preinfusion_params)


@dp.message(EspressoDialogue.waiting_for_preinfusion_params)
async def process_preinfusion_params(message: Message, state: FSMContext):
    parsed = parse_preinfusion(message.text or "")
    if not parsed:
        await message.answer(
            "Напишите два числа (подача и пауза) или слово **«нет»**.",
            reply_markup=back_keyboard("roast"),
        )
        return

    await state.update_data(**parsed)
    if parsed["preinfusion_on"]:
        prefix = (
            f"Записал: подача — **{parsed['water']} с**, пауза — **{parsed['pause']} с**."
        )
    else:
        prefix = "Понял, предсмачивания нет. Учту это в диагностике."
    await message.answer(f"{prefix}\n\n{DOSE_PROMPT}", reply_markup=dose_keyboard())
    await state.set_state(EspressoDialogue.waiting_for_dose)


@dp.message(EspressoDialogue.waiting_for_dose)
async def process_dose(message: Message, state: FSMContext):
    text = message.text or ""
    brew = parse_brew(text)
    dose = brew.get("dose")
    if dose is None:
        dose = single_number(text)
    if dose is None:
        await message.answer(
            "Нужна доза кофе в граммах, например: **18** или **кофе 18г**.",
            reply_markup=dose_keyboard(),
        )
        return
    await _ask_yield(message, state, dose)


@dp.callback_query(EspressoDialogue.waiting_for_dose, F.data.startswith("dose:"))
async def process_dose_cb(callback: CallbackQuery, state: FSMContext):
    dose = float(callback.data.split(":", 1)[1])
    await _ask_yield(callback, state, dose)
    await callback.answer()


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
        await message.answer(
            "Напишите выход в граммах (**36**) или ratio (**ratio 2.2**).",
            reply_markup=yield_keyboard(dose or 18),
        )
        return

    await state.update_data(**{"yield": yield_g}, ratio=ratio)
    await _send_step(
        message, state, EspressoDialogue.waiting_for_flow,
        f"Доза {dose} г → выход {yield_g} г, ratio 1:{ratio}.\n\n{FLOW_PROMPT}",
        flow_keyboard(),
    )


@dp.callback_query(EspressoDialogue.waiting_for_yield, F.data.startswith("ratio:"))
async def process_yield_cb(callback: CallbackQuery, state: FSMContext):
    ratio_val = float(callback.data.split(":", 1)[1])
    data = await state.get_data()
    dose = data.get("dose") or 18
    yield_g = round(dose * ratio_val, 1)
    ratio = round(yield_g / dose, 2)
    await state.update_data(**{"yield": yield_g}, ratio=ratio)
    await _send_step(
        callback, state, EspressoDialogue.waiting_for_flow,
        f"Доза {dose} г → выход {yield_g} г, ratio 1:{ratio}.\n\n{FLOW_PROMPT}",
        flow_keyboard(),
    )
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_flow, F.text.regexp(r"^\d+([.,]\d+)?$"))
async def process_flow(message: Message, state: FSMContext):
    flow = float(message.text.replace(",", "."))
    await state.update_data(flow=flow)
    await _send_step(message, state, EspressoDialogue.waiting_for_time, TIME_PROMPT, time_keyboard())


@dp.callback_query(EspressoDialogue.waiting_for_flow, F.data.startswith("flow:"))
async def process_flow_cb(callback: CallbackQuery, state: FSMContext):
    value = callback.data.split(":", 1)[1]
    flow = None if value == "skip" else float(value)
    await state.update_data(flow=flow)
    await _send_step(callback, state, EspressoDialogue.waiting_for_time, TIME_PROMPT, time_keyboard())
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_flow)
async def process_flow_invalid(message: Message):
    await message.answer(
        "Нужно число — скорость потока в мл/с, например: **4,5** или **4.5**. "
        "Можно нажать «Не знаю».",
        reply_markup=flow_keyboard(),
    )


@dp.message(EspressoDialogue.waiting_for_time, F.text.regexp(r"^\d+([.,]\d+)?$"))
async def process_time(message: Message, state: FSMContext):
    time_val = float(message.text.replace(",", "."))
    await state.update_data(time=time_val)
    await _send_step(message, state, EspressoDialogue.waiting_for_taste, TASTE_PROMPT, taste_keyboard())


@dp.callback_query(EspressoDialogue.waiting_for_time, F.data.startswith("time:"))
async def process_time_cb(callback: CallbackQuery, state: FSMContext):
    value = callback.data.split(":", 1)[1]
    time_val = None if value == "skip" else float(value)
    await state.update_data(time=time_val)
    await _send_step(callback, state, EspressoDialogue.waiting_for_taste, TASTE_PROMPT, taste_keyboard())
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_time)
async def process_time_invalid(message: Message):
    await message.answer(
        "Нужно число — общее время пролива в секундах, например: **28** или **27,5**. "
        "Можно нажать «Не знаю».",
        reply_markup=time_keyboard(),
    )


BACK_STATES = (
    EspressoDialogue.waiting_for_preinfusion_params,
    EspressoDialogue.waiting_for_dose,
    EspressoDialogue.waiting_for_yield,
    EspressoDialogue.waiting_for_flow,
    EspressoDialogue.waiting_for_time,
)


@dp.callback_query(StateFilter(*BACK_STATES), F.data.startswith("back:"))
async def process_back(callback: CallbackQuery, state: FSMContext):
    target = callback.data.split(":", 1)[1]
    data = await state.get_data()
    if target == "roast":
        await _send_step(callback, state, EspressoDialogue.waiting_for_roast, ROAST_QUESTION, roast_keyboard())
    elif target == "preinfusion":
        await _send_step(
            callback, state, EspressoDialogue.waiting_for_preinfusion_params,
            PREINFUSION_PROMPT, back_keyboard("roast"),
        )
    elif target == "dose":
        await _send_step(callback, state, EspressoDialogue.waiting_for_dose, DOSE_PROMPT, dose_keyboard())
    elif target == "yield":
        dose = data.get("dose") or 18
        await _send_step(callback, state, EspressoDialogue.waiting_for_yield, YIELD_PROMPT, yield_keyboard(dose))
    elif target == "flow":
        await _send_step(callback, state, EspressoDialogue.waiting_for_flow, FLOW_PROMPT, flow_keyboard())
    await callback.answer()


@dp.callback_query(EspressoDialogue.waiting_for_taste, F.data.startswith("taste_"))
async def process_taste(callback: CallbackQuery, state: FSMContext):
    taste = callback.data.split("_")[1]
    data = await state.get_data()
    data["taste"] = taste
    advice = await _finish_diagnosis(callback.from_user.id, data)
    await callback.message.edit_text(advice, reply_markup=diagnosis_keyboard())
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
    advice = await _finish_diagnosis(message.from_user.id, data)
    await message.answer(advice, reply_markup=diagnosis_keyboard())
    await state.clear()


# ---------- Цикл подбора: новый замер после диагноза ----------

@dp.callback_query(F.data == "iter:start")
async def iter_start(callback: CallbackQuery, state: FSMContext):
    shot = get_last_shot(callback.from_user.id)
    if not shot:
        await callback.answer("Пока нет последнего замера — начните с /start", show_alert=True)
        return
    history_count = len(get_shots(callback.from_user.id, limit=100))
    await state.set_data(_shot_to_data(shot))
    await state.set_state(EspressoDialogue.waiting_for_iteration)
    await callback.message.edit_text(
        f"**Шаг {history_count + 1}.** Что изменилось после прошлого замера? "
        "Напишите новые данные — можно только изменившееся, например:\n"
        "`выход 38г, время 31с, кисло`\n"
        "Можно добавить помол: `помол мельче, 40г за 34с, горько` или `кисло и горько`.\n\n"
        + format_recipe(shot),
    )
    await callback.answer()


@dp.message(EspressoDialogue.waiting_for_iteration, F.text)
async def process_iteration(message: Message, state: FSMContext):
    text = message.text or ""
    data = await state.get_data()

    updates = parse_brew(text)
    pre = parse_preinfusion_quick(text)
    if pre:
        updates.update(pre)

    # Одно число с «г» (или просто число) в итерации — это новый выход
    norm = text.lower().replace(",", ".")
    grams = [float(x) for x in re.findall(rf"{NUM}\s*{GRAM}\b", norm)]
    if len(grams) == 1 and "dose" not in updates and "yield" not in updates:
        updates["yield"] = grams[0]
    if not updates:
        num = single_number(text)
        if num is not None:
            updates["yield"] = num

    tracked = ("dose", "yield", "ratio", "flow", "time", "taste", "roast", "grind", "preinfusion_on")
    if not any(k in updates for k in tracked):
        await message.answer(
            "Не понял новые данные. Напишите, например: `выход 38г, время 31с, кисло` "
            "или `помол крупнее, горько`."
        )
        return

    data.update(updates)
    if ("dose" in updates or "yield" in updates) and "ratio" not in updates:
        if data.get("dose") and data.get("yield"):
            data["ratio"] = round(data["yield"] / data["dose"], 2)

    advice = await _finish_diagnosis(message.from_user.id, data)
    await message.answer(advice, reply_markup=diagnosis_keyboard())
    await state.clear()


# ---------- Мастер профиля ----------

@dp.callback_query(EspressoDialogue.wiz_roast, F.data.startswith("roast_"))
async def wiz_roast_cb(callback: CallbackQuery, state: FSMContext):
    roast = callback.data.split("_")[1]
    await state.update_data(roast=roast)
    await _send_step(callback, state, EspressoDialogue.wiz_preinfusion, PREINFUSION_PROMPT)
    await callback.answer()


@dp.message(EspressoDialogue.wiz_roast, F.text)
async def wiz_roast_text(message: Message, state: FSMContext):
    roast = parse_roast_text(message.text or "")
    if not roast:
        await message.answer(ROAST_ERROR, reply_markup=roast_keyboard())
        return
    await state.update_data(roast=roast)
    await message.answer(PREINFUSION_PROMPT)
    await state.set_state(EspressoDialogue.wiz_preinfusion)


@dp.message(EspressoDialogue.wiz_preinfusion)
async def wiz_preinfusion(message: Message, state: FSMContext):
    parsed = parse_preinfusion(message.text or "")
    if not parsed:
        await message.answer("Напишите два числа (подача и пауза) или слово **«нет»**.")
        return
    await state.update_data(**parsed)
    await message.answer("Доза кофе по умолчанию, г (например, **18**):")
    await state.set_state(EspressoDialogue.wiz_dose)


@dp.message(EspressoDialogue.wiz_dose)
async def wiz_dose(message: Message, state: FSMContext):
    text = message.text or ""
    brew = parse_brew(text)
    dose = brew.get("dose")
    if dose is None:
        dose = single_number(text)
    if dose is None:
        await message.answer("Нужна доза кофе в граммах, например: **18**.")
        return
    await state.update_data(dose=dose)
    await message.answer(
        "Объём корзины в граммах (например, **18**) или пропустите этот шаг:",
        reply_markup=skip_keyboard("basket"),
    )
    await state.set_state(EspressoDialogue.wiz_basket)


@dp.callback_query(EspressoDialogue.wiz_basket, F.data == "wizskip:basket")
async def wiz_skip_basket(callback: CallbackQuery, state: FSMContext):
    await _send_step(
        callback, state, EspressoDialogue.wiz_grind,
        "Текущий помол (например, «12» или «средний») или пропустите:",
        skip_keyboard("grind"),
    )
    await callback.answer()


@dp.message(EspressoDialogue.wiz_basket)
async def wiz_basket(message: Message, state: FSMContext):
    basket = single_number(message.text or "")
    if basket is None:
        await message.answer(
            "Напишите объём корзины числом (например, **18**) или нажмите «Пропустить».",
            reply_markup=skip_keyboard("basket"),
        )
        return
    await state.update_data(basket=basket)
    await message.answer(
        "Текущий помол (например, «12» или «средний») или пропустите:",
        reply_markup=skip_keyboard("grind"),
    )
    await state.set_state(EspressoDialogue.wiz_grind)


async def _finish_profile_wizard(target, state: FSMContext):
    data = await state.get_data()
    user_id = target.from_user.id
    update_profile(user_id, data)
    profile = get_profile(user_id)
    await state.clear()
    text = (
        "Профиль сохранён.\n\n" + format_profile(profile)
        + "\n\n/start — начать подбор с этими настройками."
    )
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=profile_keyboard())
    else:
        await target.answer(text, reply_markup=profile_keyboard())


@dp.callback_query(EspressoDialogue.wiz_grind, F.data == "wizskip:grind")
async def wiz_skip_grind(callback: CallbackQuery, state: FSMContext):
    await _finish_profile_wizard(callback, state)
    await callback.answer()


@dp.message(EspressoDialogue.wiz_grind, F.text)
async def wiz_grind(message: Message, state: FSMContext):
    grind = parse_grind_text(message.text or "") or (message.text or "").strip()[:40]
    if grind:
        await state.update_data(grind=grind)
    await _finish_profile_wizard(message, state)


# ---------- Устаревшие inline-кнопки ----------

@dp.callback_query()
async def stale_callback(callback: CallbackQuery):
    await callback.answer(
        "Кнопка уже неактуальна. /start — начать заново, /help — справка.",
        show_alert=True,
    )


async def run_webhook(bot: Bot, base_url: str):
    """Webhook-режим для Render Web Service (бесплатный тариф)."""
    webhook_url = f"{base_url}{WEBHOOK_PATH}"
    # Приводим секрет к формату, который принимает Telegram.
    secret = normalize_webhook_secret(WEBHOOK_SECRET)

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
            "Не задан токен. Получите его у @BotFather и запустите одним из способов:\n"
            "  BOT_TOKEN=123456:ABC... ./venv/bin/python bot.py\n"
            "  BOT_TOKEN_FILE=/путь/к/token.txt ./venv/bin/python bot.py"
        )

    init_db()
    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    base_url = get_webhook_base_url()
    if base_url:
        await run_webhook(bot, base_url)
    else:
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
