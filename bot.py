from __future__ import annotations
import asyncio
import logging
import os
import random
import re
import time
import urllib.parse
import aiohttp
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    Message, TelegramObject, CallbackQuery, PollAnswer,
    InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

import db
from levels import level_for_wishes, TIPS

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("Не задан BOT_TOKEN в .env")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("banya-bot")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
scheduler = AsyncIOScheduler(timezone="Europe/Moscow")

LAST_TIP_TS = 0.0
TIP_COOLDOWN = 4 * 3600
KEYWORD_COOLDOWN = 600

BOT_USERNAME = "banya_tula_bot"
DEFAULT_CHAT_ID = -1003377480509

DEFAULT_DEST_NAME = "Банька Димана"
DEFAULT_DEST_COORDS = "54.802600,37.381510"
DEFAULT_START_NAME = "ст. Бутово"
DEFAULT_START_COORDS = "55.542046,37.572248"

PLACE_PRESETS = [
    ("📍 Банька Димана", "54.802600,37.381510"),
    ("📍 Банька в Дрожжях", "55.531814,37.583410"),
    ("📍 Банька Ганса", "55.066140,37.439460"),
    ("📍 Общественная баня", ""),
]

START_PRESETS = [
    ("🚉 ст. Бутово", "55.542046,37.572248"),
    ("🚇 Б-р Дмитрия Донского", "55.565200,37.576900"),
    ("🏙 Центр Москвы", "55.755800,37.617300"),
    ("🤝 Каждый сам решает", ""),
]

TIME_PRESETS = [
    "12:00", "13:00", "14:00",
    "15:00", "16:00", "17:00",
    "18:00", "19:00", "20:00",
]

SHMOT_ITEMS = [
    "🧹 Веники (2–3 шт.)",
    "🍵 Чай, травы, мёд",
    "💧 Вода, ковш, тазики",
    "🧺 Простыни, полотенца, шапки",
]

WEATHER_CODES = {
    0: "Ясно", 1: "Преимущественно ясно", 2: "Переменная облачность", 3: "Пасмурно",
    45: "Туман", 48: "Туман с изморозью",
    51: "Слабая морось", 53: "Умеренная морось", 55: "Плотная морось",
    56: "Слабая ледяная морось", 57: "Плотная ледяная морось",
    61: "Слабый дождь", 63: "Умеренный дождь", 65: "Сильный дождь",
    66: "Слабый ледяной дождь", 67: "Сильный ледяной дождь",
    71: "Слабый снег", 73: "Умеренный снег", 75: "Сильный снег",
    77: "Снежные зёрна",
    80: "Слабый ливень", 81: "Умеренный ливень", 82: "Сильный ливень",
    85: "Слабый снегопад", 86: "Сильный снегопад",
    95: "Гроза", 96: "Гроза с мелким градом", 99: "Гроза с крупным градом",
}

FORM_STATES: dict[int, dict] = {}
FORM_TIMEOUT = 20 * 60
LAST_SENT: dict[str, str] = {}


class UserRegistrationMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if user is not None and not user.is_bot:
            db.get_or_create_user(user.id, user.username, user.full_name)
        return await handler(event, data)


dp.message.middleware(UserRegistrationMiddleware())
dp.callback_query.middleware(UserRegistrationMiddleware())


def read_chat_id():
    env_id = os.getenv("CHAT_ID", "").strip()
    if env_id:
        try:
            return int(env_id)
        except Exception:
            pass
    try:
        with open(".chatid", "r") as f:
            return int(f.read().strip())
    except Exception:
        pass
    return DEFAULT_CHAT_ID


def msk_now():
    return datetime.utcnow() + timedelta(hours=3)


def is_quiet_hours():
    h = msk_now().hour
    return h >= 23 or h < 9


def week_key():
    iso = msk_now().isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def normalize_date(s: str):
    s = s.strip().replace("/", ".").replace("-", ".").replace("_", ".")
    parts = s.split(".")
    if len(parts) != 3:
        return None
    try:
        a, b, c = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if len(parts[0]) == 4:
        y, m, d = a, b, c
    else:
        y = c if c >= 100 else 2000 + c
        d, m = a, b
    try:
        return datetime(y, m, d).strftime("%Y-%m-%d")
    except ValueError:
        return None


def normalize_time(s: str):
    s = s.strip().replace(".", ":").replace("-", ":")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return f"{h:02d}:{mi:02d}"
    return None


def fmt_dmy(date_str: str):
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").strftime("%d.%m.%Y")
    except Exception:
        return date_str


def parse_coords(text: str):
    m = re.search(r"(-?\d{1,2}\.\d+)\s*[,;\s]\s*(-?\d{1,3}\.\d+)", text)
    if not m:
        return None
    try:
        lat = float(m.group(1))
        lon = float(m.group(2))
    except ValueError:
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return f"{m.group(1)},{m.group(2)}"


def resolve_dest_coords(place: str, notes: str = ""):
    low = (place + " " + (notes or "")).lower()
    if "диман" in low or "романов" in low:
        return "54.802600,37.381510"
    if "дрожж" in low:
        return "55.531814,37.583410"
    if "ганс" in low or "волосов" in low:
        return "55.066140,37.439460"
    c = parse_coords(place + " " + (notes or ""))
    if c:
        return c
    return ""


def make_route_url(start_coords: str, dest_coords: str, place: str = ""):
    if dest_coords and start_coords:
        s = urllib.parse.quote(start_coords.strip())
        d = urllib.parse.quote(dest_coords.strip())
        return f"https://yandex.ru/maps/?rtext={s}~{d}&rtt=auto"
    if dest_coords:
        d = urllib.parse.quote(dest_coords.strip())
        return f"https://yandex.ru/maps/?rtext=~{d}&rtt=auto"
    return "https://yandex.ru/maps/?text=" + urllib.parse.quote(place or DEFAULT_DEST_NAME)


def make_point_url(dest_coords: str, place: str = ""):
    if dest_coords:
        try:
            lat_s, lon_s = dest_coords.split(",")
            lat, lon = float(lat_s.strip()), float(lon_s.strip())
            return f"https://yandex.ru/maps/?pt={lon},{lat}&z=16&l=map"
        except Exception:
            pass
    return "https://yandex.ru/maps/?text=" + urllib.parse.quote(place or DEFAULT_DEST_NAME)


def fmt_user(row):
    _, username, full_name, wishes = row
    lvl, name, _ = level_for_wishes(wishes)
    uname = f"@{username}" if username else full_name
    return uname, lvl, name, wishes


def find_user(query: str):
    q = query.lstrip("@").strip().lower()
    row = db.get_user_by_username(q)
    if row:
        return row
    for u in db.get_all_users():
        uname = (u[1] or "").lower()
        fname = (u[2] or "").lower()
        if q == uname or q == fname or q in fname.split():
            return u
    return None


def main_menu_keyboard():
    kb = [
        [
            InlineKeyboardButton(text="🧖‍♂️ Кто идёт?", callback_data="act:poll"),
            InlineKeyboardButton(text="🏆 Рейтинг", callback_data="act:rating"),
        ],
        [
            InlineKeyboardButton(text="🌦 Погода", callback_data="act:weather"),
            InlineKeyboardButton(text="⏳ До бани", callback_data="act:countdown"),
        ],
        [
            InlineKeyboardButton(text="🎲 Дежурный", callback_data="act:roll"),
            InlineKeyboardButton(text="🎒 Кто что берёт", callback_data="act:shmot"),
        ],
        [
            InlineKeyboardButton(text="🗺 Маршрут (пробки)", callback_data="act:route"),
            InlineKeyboardButton(text="➕ Назначить баню", callback_data="form:start"),
        ],
        [
            InlineKeyboardButton(text="📜 Правила", callback_data="act:rules"),
            InlineKeyboardButton(text="🧖‍♂️ Цитата", callback_data="act:tip"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def banya_keyboard(dest_coords: str = DEFAULT_DEST_COORDS, start_coords: str = DEFAULT_START_COORDS,
                   place: str = "", start_place: str = DEFAULT_START_NAME):
    route_url = make_route_url(start_coords, dest_coords, place)
    point_url = make_point_url(dest_coords, place)
    route_label = f"🗺 Маршрут: {start_place} (пробки)" if start_coords else "🗺 Маршрут (выбрать старт)"
    kb = [
        [InlineKeyboardButton(text=route_label, url=route_url if start_coords else None,
                              callback_data=None if start_coords else "act:route") if not start_coords
         else InlineKeyboardButton(text=route_label, url=route_url)],
        [
            InlineKeyboardButton(text="📍 Точка на карте", url=point_url),
            InlineKeyboardButton(text="🚉 Другие старты", callback_data="act:route"),
        ],
        [
            InlineKeyboardButton(text="🧖‍♂️ Кто идёт?", callback_data="act:poll"),
            InlineKeyboardButton(text="🌦 Погода", callback_data="act:weather"),
        ],
        [
            InlineKeyboardButton(text="🎒 Кто что берёт", callback_data="act:shmot"),
            InlineKeyboardButton(text="⏳ До бани", callback_data="act:countdown"),
        ],
        [
            InlineKeyboardButton(text="➕ Переназначить", callback_data="form:start"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def route_keyboard(dest_coords: str = DEFAULT_DEST_COORDS, place: str = DEFAULT_DEST_NAME):
    kb = []
    for name, coords in START_PRESETS:
        if not coords:
            continue
        url = make_route_url(coords, dest_coords, place)
        kb.append([InlineKeyboardButton(text=f"🚗 {name} → Баня (пробки)", url=url)])
    kb.append([
        InlineKeyboardButton(text="📍 Точка / поиск на карте", url=make_point_url(dest_coords, place))
    ])
    return InlineKeyboardMarkup(inline_keyboard=kb)


def shmot_keyboard():
    kb = [
        [InlineKeyboardButton(text="🧹 Взять веники", callback_data="shmot:0")],
        [InlineKeyboardButton(text="🍵 Взять чай/травы", callback_data="shmot:1")],
        [InlineKeyboardButton(text="💧 Взять воду/ковш", callback_data="shmot:2")],
        [InlineKeyboardButton(text="🧺 Взять полотенца", callback_data="shmot:3")],
        [
            InlineKeyboardButton(text="🎲 Распределить случайно", callback_data="shmot:rand"),
            InlineKeyboardButton(text="🧹 Очистить", callback_data="shmot:clear"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def next_banya_dt():
    row = db.get_next_banya()
    if row:
        date_s, time_s = row[1], row[2]
        try:
            return datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M")
        except Exception:
            pass
    now = msk_now()
    days_ahead = (3 - now.weekday()) % 7
    target = now.replace(hour=18, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
    if target <= now:
        target += timedelta(days=7)
    return target


def build_countdown_text():
    row = db.get_next_banya()
    now = msk_now()
    target = None
    place_line = "📍 Место: <b>пока не назначено</b>\n"
    if row:
        _, date_s, time_s, place, notes, start_place, start_coords, dest_coords = row
        if place:
            place_line = f"📍 Место: <b>{place}</b>\n"
        try:
            target = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M")
        except Exception:
            target = None

    if target is None:
        days_ahead = (3 - now.weekday()) % 7
        target = now.replace(hour=18, minute=0, second=0, microsecond=0) + timedelta(days=days_ahead)
        if target <= now:
            target += timedelta(days=7)

    diff = target - now
    if diff.total_seconds() <= 0:
        return f"🔥 <b>Баня уже сегодня/идёт!</b>\n{place_line}Веник в руки!"
    total_sec = int(diff.total_seconds())
    days = total_sec // 86400
    hours = (total_sec % 86400) // 3600
    minutes = (total_sec % 3600) // 60
    return (
        f"⏳ <b>До следующей бани:</b>\n"
        f"{place_line}"
        f"🗓 <b>{target.strftime('%d.%m.%Y %H:%M')}</b> (МСК)\n\n"
        f"Осталось: <b>{days} д. {hours} ч. {minutes} мин.</b>\n"
        f"Веник уже скучает!"
    )


def build_shmot_text():
    wk = week_key()
    rows = db.get_shmot(wk)
    taken = {}
    for slot, uid, uname, fname in rows:
        taken[slot] = f"@{uname}" if uname else fname
    lines = [f"🎒 <b>Снаряжение на неделю ({wk}):</b>\n"]
    for i, item in enumerate(SHMOT_ITEMS):
        who = taken.get(i, "— пока никто")
        lines.append(f"{item}: <b>{who}</b>")
    return "\n".join(lines)


def build_rules_text():
    return (
        "📜 <b>Правила рейтинга</b>\n\n"
        "• 1 пожелание = +5 lvl\n"
        "• Максимум — 100 lvl (20 пожеланий)\n"
        "• Себе начислять нельзя\n"
        "• Не больше 2 пожеланий в день от одного человека\n"
        "• Забыл веник — можно <code>/minus</code>, но только по-доброму (не ниже 0 lvl)\n"
        "• За опрос в среду: «Буду» — +1 пожелание, «Буду с веником» — +2 (автоматически в чт 22:00)\n\n"
        "Начислить: <code>/wish @username причина</code>\n"
        "Или ответом на сообщение: <code>/wish причина</code>\n"
        "Штраф: <code>/minus @username причина</code>"
    )


async def send_banya_poll(chat_id: int, intro: str = ""):
    if intro:
        await bot.send_message(chat_id, intro)
    poll_msg = await bot.send_poll(
        chat_id=chat_id,
        question="Кто в четверг в баню? 🧖‍♂️",
        options=["Буду", "Буду, но позже", "Пока не знаю", "Не смогу", "Буду с веником"],
        is_anonymous=False,
    )
    if poll_msg.poll:
        db.save_poll(poll_msg.poll.id)


def get_steps_for_state(state: dict):
    if state.get("need_coords"):
        return ["place", "coords", "date", "time", "start", "confirm"]
    return ["place", "date", "time", "start", "confirm"]


def render_form_step(state: dict):
    step = state["step"]
    steps = get_steps_for_state(state)
    step_num = steps.index(step) + 1 if step in steps else 1
    total = len(steps)

    if step == "place":
        text = (
            f"🧖‍♂️ <b>Назначение бани (приватно) — Шаг {step_num} из {total}</b>\n\n"
            "📍 <b>Выбери место бани кнопкой ниже</b>\n"
            "или напиши своё название текстом.\n\n"
            "Отмена в любой момент: /cancel"
        )
        kb = [[InlineKeyboardButton(text=name, callback_data=f"form:place:{i}")] for i, (name, _) in enumerate(PLACE_PRESETS)]
        kb.append([InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel")])

    elif step == "coords":
        text = (
            f"🧖‍♂️ <b>Назначение бани (приватно) — Шаг {step_num} из {total}</b>\n\n"
            f"📍 Место: <b>{state['place']}</b>\n\n"
            "📌 Введи координаты в формате <code>55.531814, 37.583410</code>\n"
            "или нажми кнопку «Без координат (по названию)»."
        )
        kb = [
            [InlineKeyboardButton(text="🔍 Без координат (по названию)", callback_data="form:nocoords")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]

    elif step == "date":
        text = (
            f"🧖‍♂️ <b>Назначение бани (приватно) — Шаг {step_num} из {total}</b>\n\n"
            f"📍 {state['place']}\n\n"
            "📅 <b>Введи дату бани текстом</b>\n"
            "Формат: <code>24.12.26</code> (или <code>24.12.2026</code>)."
        )
        kb = [
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]

    elif step == "time":
        text = (
            f"🧖‍♂️ <b>Назначение бани (приватно) — Шаг {step_num} из {total}</b>\n\n"
            f"📍 {state['place']}\n📅 {fmt_dmy(state['date'])}\n\n"
            "🕐 <b>Выбери время начала бани:</b>"
        )
        kb = []
        row = []
        for t in TIME_PRESETS:
            row.append(InlineKeyboardButton(text=t, callback_data=f"form:time:{t}"))
            if len(row) == 3:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
        kb.append([
            InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
        ])

    elif step == "start":
        text = (
            f"🧖‍♂️ <b>Назначение бани (приватно) — Шаг {step_num} из {total}</b>\n\n"
            f"📍 {state['place']}\n📅 {fmt_dmy(state['date'])} · 🕐 {state['time']}\n\n"
            "🚉 <b>Откуда стартуем / маршрут откуда считать?</b>\n"
            "Выбери кнопку ниже или введи свой адрес/координаты."
        )
        kb = [[InlineKeyboardButton(text=name, callback_data=f"form:sp:{i}")] for i, (name, _) in enumerate(START_PRESETS)]
        kb.append([InlineKeyboardButton(text="✏️ Свой адрес / координаты", callback_data="form:sp_custom")])
        kb.append([
            InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
        ])

    elif step == "start_custom":
        text = (
            f"🧖‍♂️ <b>Назначение бани (приватно) — Шаг {step_num} из {total}</b>\n\n"
            "✏️ <b>Напиши точку старта</b> (например: <code>м. Тёплый Стан</code> или <code>55.619, 37.506</code>)."
        )
        kb = [
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]

    else:
        route_url = make_route_url(state["start_coords"], state["dest_coords"], state["place"])
        point_url = make_point_url(state["dest_coords"], state["place"])
        coords_str = state["dest_coords"] or "по названию (без координат)"
        start_str = f"{state['start_place']} ({state['start_coords']})" if state["start_coords"] else state["start_place"]
        text = (
            f"🧖‍♂️ <b>Назначение бани — Шаг {step_num} из {total}: Проверка</b>\n\n"
            f"📍 <b>Место:</b> {state['place']}\n"
            f"📌 <b>Координаты бани:</b> <code>{coords_str}</code>\n"
            f"📅 <b>Дата:</b> {fmt_dmy(state['date'])}\n"
            f"🕐 <b>Время:</b> {state['time']}\n"
            f"🚉 <b>Старт:</b> {start_str}\n\n"
            f"🗺 <a href=\"{route_url}\">Маршрут (пробки)</a> · "
            f"<a href=\"{point_url}\">Точка на карте</a>\n\n"
            "Всё верно?"
        )
        kb = [
            [InlineKeyboardButton(text="✅ Сохранить и опубликовать в чат", callback_data="form:confirm")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="🔄 Заново", callback_data="form:restart"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel")],
        ]

    return text, InlineKeyboardMarkup(inline_keyboard=kb)


def new_form_state(user_id: int, origin_chat_id: int | None = None):
    return {
        "user_id": user_id,
        "origin_chat_id": origin_chat_id,
        "step": "place",
        "place": "",
        "dest_coords": "",
        "need_coords": False,
        "date": "",
        "time": "",
        "start_place": "🤝 Каждый сам решает",
        "start_coords": "",
        "prompt_msg_id": None,
        "updated_at": time.time(),
    }


async def send_form_step_new(chat_id: int, state: dict):
    text, kb = render_form_step(state)
    msg = await bot.send_message(chat_id, text, reply_markup=kb)
    state["prompt_msg_id"] = msg.message_id
    state["updated_at"] = time.time()


async def edit_form_step(message: Message, state: dict):
    text, kb = render_form_step(state)
    try:
        await message.edit_text(text, reply_markup=kb)
    except Exception:
        await send_form_step_new(message.chat.id, state)
    state["prompt_msg_id"] = message.message_id
    state["updated_at"] = time.time()


async def try_start_private_wizard(user_id: int, origin_chat_id: int | None):
    state = new_form_state(user_id, origin_chat_id)
    FORM_STATES[user_id] = state
    try:
        await send_form_step_new(user_id, state)
        return True
    except Exception as e:
        log.info(f"Не удалось отправить форму в личку {user_id}: {e}")
        FORM_STATES.pop(user_id, None)
        return False


@dp.callback_query(lambda c: c.data.startswith("form:"))
async def handle_form_callback(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    user_id = callback.from_user.id
    is_private = (callback.message.chat.type == "private") if callback.message else True

    parts = callback.data.split(":", 2)
    action = parts[1] if len(parts) > 1 else ""
    value = parts[2] if len(parts) > 2 else None

    if action == "start":
        origin = None if is_private else chat_id
        ok = await try_start_private_wizard(user_id, origin)
        if ok:
            await callback.answer("📩 Форма отправлена тебе в личку!", show_alert=False)
        else:
            await callback.answer(
                url=f"https://t.me/{BOT_USERNAME}?start=setbanya",
                show_alert=False,
            )
        return

    if not is_private:
        await callback.answer("Продолжи заполнение в личке с ботом 👇", url=f"https://t.me/{BOT_USERNAME}?start=setbanya")
        return

    state = FORM_STATES.get(user_id)
    if not state:
        await callback.answer("Форма устарела. Напиши /setbanya в личке.", show_alert=True)
        return

    if action == "cancel":
        FORM_STATES.pop(user_id, None)
        await callback.answer("Отменено")
        try:
            await callback.message.edit_text("❌ Назначение бани отменено.")
        except Exception:
            pass
        return

    if action == "restart":
        origin = state.get("origin_chat_id")
        FORM_STATES[user_id] = new_form_state(user_id, origin)
        await edit_form_step(callback.message, FORM_STATES[user_id])
        await callback.answer("Начинаем заново")
        return

    if action == "back":
        steps = get_steps_for_state(state)
        cur = state["step"]
        if cur == "start_custom":
            state["step"] = "start"
            await edit_form_step(callback.message, state)
            await callback.answer()
            return
        idx = steps.index(cur) if cur in steps else 0
        if idx > 0:
            state["step"] = steps[idx - 1]
            await edit_form_step(callback.message, state)
            await callback.answer()
        else:
            await callback.answer("Это первый шаг")
        return

    if action == "place":
        try:
            idx = int(value)
        except (TypeError, ValueError):
            await callback.answer("Ошибка выбора", show_alert=True)
            return
        if 0 <= idx < len(PLACE_PRESETS):
            name, coords = PLACE_PRESETS[idx]
            state["place"] = name.replace("📍 ", "").strip()
            state["dest_coords"] = coords
            if coords:
                state["need_coords"] = False
                state["step"] = "date"
            else:
                state["need_coords"] = True
                state["step"] = "coords"
        else:
            await callback.answer()
            return

    elif action == "nocoords":
        state["dest_coords"] = ""
        state["need_coords"] = True
        state["step"] = "date"

    elif action == "time":
        nt = normalize_time(value or "")
        if not nt:
            await callback.answer("Некорректное время", show_alert=True)
            return
        state["time"] = nt
        state["step"] = "start"

    elif action == "sp":
        try:
            idx = int(value)
        except (TypeError, ValueError):
            await callback.answer("Ошибка выбора старта", show_alert=True)
            return
        if 0 <= idx < len(START_PRESETS):
            name, coords = START_PRESETS[idx]
            state["start_place"] = name.replace("🤝 ", "").strip()
            state["start_coords"] = coords
            state["step"] = "confirm"
        else:
            await callback.answer()
            return

    elif action == "sp_custom":
        state["step"] = "start_custom"

    elif action == "confirm":
        if not state["date"] or not state["time"] or not state["place"]:
            await callback.answer("Не все поля заполнены", show_alert=True)
            return
        db.upsert_banya(
            state["date"],
            state["time"],
            state["place"],
            "",
            user_id,
            start_place=state["start_place"],
            start_coords=state["start_coords"],
            dest_coords=state["dest_coords"],
        )
        origin = state.get("origin_chat_id")
        FORM_STATES.pop(user_id, None)

        route_url = make_route_url(state["start_coords"], state["dest_coords"], state["place"])
        point_url = make_point_url(state["dest_coords"], state["place"])
        kb = banya_keyboard(state["dest_coords"], state["start_coords"], state["place"], state["start_place"])

        final_text = (
            "✅ <b>Баня сохранена!</b>\n\n"
            f"📅 Дата: <b>{fmt_dmy(state['date'])}</b>\n"
            f"🕐 Время: <b>{state['time']}</b>\n"
            f"📍 Место: <b>{state['place']}</b>\n"
            f"📌 Координаты: <code>{state['dest_coords'] or 'по названию'}</code>\n"
            f"🚉 Старт: <b>{state['start_place']}</b>\n\n"
            f"🗺 <a href=\"{route_url}\">Маршрут с пробками</a>\n"
            f"📍 <a href=\"{point_url}\">Точка на карте</a>"
        )
        try:
            await callback.message.edit_text(final_text, reply_markup=kb)
        except Exception:
            await bot.send_message(chat_id, final_text, reply_markup=kb)

        announce_chat_id = origin or read_chat_id()
        if announce_chat_id and announce_chat_id != user_id:
            try:
                await bot.send_message(
                    announce_chat_id,
                    f"📢 <b>Назначена новая баня!</b>\n\n{final_text}",
                    reply_markup=kb,
                )
            except Exception as e:
                log.error(f"announce error: {e}")

        await callback.answer("Сохранено! ✅")
        return

    else:
        await callback.answer()
        return

    await edit_form_step(callback.message, state)
    await callback.answer()


async def handle_form_text(message: Message, state: dict):
    if message.chat.type != "private":
        return
    if time.time() - state.get("updated_at", 0) > FORM_TIMEOUT:
        FORM_STATES.pop(message.from_user.id, None)
        await message.answer("⌛ Форма устарела (прошло больше 20 минут). Начни заново: /setbanya")
        return

    text = (message.text or "").strip()
    step = state["step"]

    if step == "place":
        state["place"] = text[:120]
        low = text.lower()
        if "диман" in low or "романов" in low:
            state["dest_coords"] = "54.802600,37.381510"
            state["need_coords"] = False
            state["step"] = "date"
        elif "дрожж" in low:
            state["dest_coords"] = "55.531814,37.583410"
            state["need_coords"] = False
            state["step"] = "date"
        elif "ганс" in low or "волосов" in low:
            state["dest_coords"] = "55.066140,37.439460"
            state["need_coords"] = False
            state["step"] = "date"
        else:
            state["need_coords"] = True
            state["step"] = "coords"

    elif step == "coords":
        coords = parse_coords(text)
        if not coords:
            await message.answer("❌ Не понял координаты. Напиши, например: <code>55.531814, 37.583410</code>, или нажми «Без координат».")
            return
        state["dest_coords"] = coords
        state["step"] = "date"

    elif step == "date":
        nd = normalize_date(text)
        if not nd:
            await message.answer("❌ Не понял дату. Напиши в формате <code>24.12.26</code> или <code>24.12.2026</code>.")
            return
        state["date"] = nd
        state["step"] = "time"

    elif step == "time":
        nt = normalize_time(text)
        if not nt:
            await message.answer("❌ Не понял время. Выбери кнопку или напиши <code>20:00</code>.")
            return
        state["time"] = nt
        state["step"] = "start"

    elif step == "start_custom":
        coords = parse_coords(text)
        state["start_place"] = text[:120]
        state["start_coords"] = coords or ""
        state["step"] = "confirm"

    await send_form_step_new(message.chat.id, state)


@dp.message(Command("start", "help"))
async def cmd_start(message: Message):
    db.get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    payload = ""
    if message.text:
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip().lower()

    if payload == "setbanya" and message.chat.type == "private":
        state = new_form_state(message.from_user.id, read_chat_id())
        FORM_STATES[message.from_user.id] = state
        await send_form_step_new(message.chat.id, state)
        return

    await message.answer(
        "Привет! Я <b>Банный Бот</b> 🧖‍♂️\n"
        "Помогаю нашей банной банде собираться.\n\n"
        "💡 Чтобы назначить баню приватно, напиши /setbanya здесь, в личке, "
        "или нажми «➕ Назначить баню» в группе.\n\n"
        "Команды:\n"
        "/setbanya — назначить баню (приватно в личке)\n"
        "/banya — следующая баня + маршрут и карта\n"
        "/route — маршрут с пробками из разных точек\n"
        "/clearbanya — удалить предстоящие бани\n"
        "/cancel — отменить форму\n"
        "/poll — опрос «кто идёт»\n"
        "/rating — рейтинг\n"
        "/top — топ-3\n"
        "/wish — начислить пожелание (+5 lvl)\n"
        "/minus — штрафное пожелание (-5 lvl)\n"
        "/shmot — кто что берёт\n"
        "/quote — сохранить цитату (ответом)\n"
        "/randomquote — случайная цитата\n"
        "/countdown — сколько до бани\n"
        "/weather — погода для следующей бани\n"
        "/tip — банная мудрость\n"
        "/roll — случайный дежурный\n"
        "/rules — правила рейтинга\n"
        "/backup — бэкап базы\n"
        "/bind — привязать чат\n\n"
        "Или жми кнопки ниже 👇",
        reply_markup=main_menu_keyboard(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    if message.from_user.id in FORM_STATES:
        FORM_STATES.pop(message.from_user.id, None)
        await message.answer("❌ Назначение бани отменено.")
    else:
        await message.answer("Сейчас нет активной формы. Начать: /setbanya")


@dp.message(Command("rules"))
async def cmd_rules(message: Message):
    await message.answer(build_rules_text())


@dp.message(Command("bind"))
async def cmd_bind(message: Message):
    if message.chat.type not in ("group", "supergroup"):
        await message.answer("Эту команду нужно вызывать в группе.")
        return
    with open(".chatid", "w") as f:
        f.write(str(message.chat.id))
    await message.answer(
        f"✅ Чат привязан: <code>{message.chat.id}</code>\n"
        "Напоминания по средам, четвергам и утренние цитаты будут приходить сюда."
    )


@dp.message(Command("setbanya"))
async def cmd_setbanya(message: Message):
    if message.chat.type == "private":
        state = new_form_state(message.from_user.id, read_chat_id())
        FORM_STATES[message.from_user.id] = state
        await send_form_step_new(message.chat.id, state)
        return

    ok = await try_start_private_wizard(message.from_user.id, message.chat.id)
    if ok:
        await message.reply(
            "📩 Отправил форму назначения бани тебе в личку.\n"
            "Заполни там — в группу придёт только итоговая карточка."
        )
    else:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text="📩 Открыть личку и заполнить",
                url=f"https://t.me/{BOT_USERNAME}?start=setbanya"
            )
        ]])
        await message.reply(
            "Чтобы не засорять чат, форма заполняется в личке со мной.\n"
            "Нажми кнопку ниже (или открой @banya_tula_bot и нажми Start):",
            reply_markup=kb,
        )


@dp.message(Command("clearbanya"))
async def cmd_clearbanya(message: Message):
    db.delete_future_banyas()
    await message.answer("🧹 Все предстоящие бани удалены. Назначить новую: /setbanya")


@dp.message(Command("banya"))
async def cmd_banya(message: Message):
    row = db.get_next_banya()
    if not row:
        text = (
            "Пока следующая баня не назначена 🤷\n\n"
            f"📍 <b>{DEFAULT_DEST_NAME}</b>\n"
            f"🗺 <a href=\"{make_route_url(DEFAULT_START_COORDS, DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)}\">Маршрут из Бутово (пробки)</a>\n"
            f"📍 <a href=\"{make_point_url(DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)}\">Точка на карте</a>\n\n"
            "Назначить баню: /setbanya"
        )
        await message.answer(
            text,
            reply_markup=banya_keyboard(DEFAULT_DEST_COORDS, DEFAULT_START_COORDS, DEFAULT_DEST_NAME, DEFAULT_START_NAME),
        )
        return

    _, date, tm, place, notes, start_place, start_coords, dest_coords = row
    if not dest_coords:
        dest_coords = resolve_dest_coords(place, notes or "")
    start_place = start_place or DEFAULT_START_NAME
    if not start_coords and "бутов" in start_place.lower():
        start_coords = DEFAULT_START_COORDS

    route_url = make_route_url(start_coords, dest_coords, place)
    point_url = make_point_url(dest_coords, place)
    coords_line = f"📌 Координаты: <code>{dest_coords}</code>\n" if dest_coords else ""
    start_line = (
        f"🚉 Старт: <b>{start_place}</b>\n"
        if start_place
        else "🚉 Старт: <b>каждый сам решает</b>\n"
    )

    await message.answer(
        f"🧖‍♂️ <b>Следующая баня</b>\n\n"
        f"📅 Дата: <b>{date}</b>\n"
        f"🕐 Время: <b>{tm}</b>\n"
        f"📍 Место: <b>{place}</b>\n"
        f"{coords_line}"
        f"{start_line}\n"
        f"🗺 <a href=\"{route_url}\">Маршрут (пробки)</a>\n"
        f"📍 <a href=\"{point_url}\">Точка на карте / поиск</a>\n\n"
        f"<i>Если едешь из другой точки — нажми «🚉 Другие старты».</i>",
        reply_markup=banya_keyboard(dest_coords, start_coords, place, start_place),
    )


@dp.message(Command("route"))
async def cmd_route(message: Message):
    row = db.get_next_banya()
    if row:
        _, date, tm, place, notes, start_place, start_coords, dest_coords = row
        if not dest_coords:
            dest_coords = resolve_dest_coords(place, notes or "")
        title = (
            f"🧖‍♂️ <b>Маршрут до бани:</b> {place}\n"
            f"📅 {date} в {tm}\n\n"
            "Выбери свою точку старта — Яндекс откроет маршрут с пробками:"
        )
    else:
        place = DEFAULT_DEST_NAME
        dest_coords = DEFAULT_DEST_COORDS
        title = f"📍 <b>{DEFAULT_DEST_NAME}</b>\n\nБаня пока не назначена, но маршрут посмотреть можно:"

    await message.answer(title, reply_markup=route_keyboard(dest_coords, place))


@dp.message(Command("poll"))
async def cmd_poll(message: Message):
    await send_banya_poll(message.chat.id)


@dp.message(Command("rating"))
async def cmd_rating(message: Message):
    users = db.get_all_users()
    if not users:
        await message.answer("Пока пусто. Пусть все напишут любое сообщение в чат.")
        return
    lines = ["🏆 <b>Рейтинг банщиков</b>\n"]
    for i, row in enumerate(users, 1):
        uname, lvl, name, wishes = fmt_user(row)
        lines.append(f"{i}. {uname} — <b>{lvl} lvl</b> ({name}) • пожеланий: {wishes}")
    await message.answer("\n".join(lines), reply_markup=main_menu_keyboard())


@dp.message(Command("top"))
async def cmd_top(message: Message):
    users = db.get_all_users()[:3]
    if not users:
        await message.answer("Пока пусто.")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = ["<b>Топ-3 банщика</b>\n"]
    for i, row in enumerate(users):
        uname, lvl, name, _ = fmt_user(row)
        lines.append(f"{medals[i]} {uname} — <b>{lvl} lvl</b> ({name})")
    await message.answer("\n".join(lines))


@dp.message(Command("wish"))
async def cmd_wish(message: Message):
    text = message.text or ""
    target_id = target_username = target_name = None

    if message.reply_to_message and message.reply_to_message.from_user:
        tu = message.reply_to_message.from_user
        target_id, target_username, target_name = tu.id, tu.username, tu.full_name
        reason = text[len("/wish"):].strip() or "без причины"
    else:
        parts = text.split(maxsplit=2)
        if len(parts) < 3:
            await message.answer(
                "Формат: <code>/wish @username причина</code>\n"
                "Или по имени: <code>/wish Имя причина</code>\n"
                "Или ответом на сообщение: <code>/wish причина</code>"
            )
            return
        query = parts[1]
        reason = parts[2]
        row = find_user(query)
        if not row:
            await message.answer(f"Не нашёл «{query}». Пусть человек напишет сообщение в чат.")
            return
        target_id, target_username, target_name = row[0], row[1], row[2]

    if target_id == message.from_user.id:
        await message.answer("Себе начислять нельзя 😄")
        return

    db.get_or_create_user(target_id, target_username, target_name)
    db.add_wish(target_id, reason, message.from_user.id)
    row = db.get_user(target_id)
    _, lvl, name, wishes = fmt_user(row)
    await message.answer(
        f"✅ <b>{target_name}</b> получает пожелание: <i>{reason}</i>\n"
        f"Теперь: <b>{lvl} lvl</b> — {name} (пожеланий: {wishes})"
    )


@dp.message(Command("minus"))
async def cmd_minus(message: Message):
    text = message.text or ""
    target_id = target_username = target_name = None

    if message.reply_to_message and message.reply_to_message.from_user:
        tu = message.reply_to_message.from_user
        target_id, target_username, target_name = tu.id, tu.username, tu.full_name
        reason = text[len("/minus"):].strip() or "без причины"
    else:
        parts = text.split(maxsplit=2)
        if len(parts) < 3:
            await message.answer(
                "Формат: <code>/minus @username причина</code>\n"
                "Или ответом на сообщение: <code>/minus причина</code>"
            )
            return
        query = parts[1]
        reason = parts[2]
        row = find_user(query)
        if not row:
            await message.answer(f"Не нашёл «{query}».")
            return
        target_id, target_username, target_name = row[0], row[1], row[2]

    if target_id == message.from_user.id:
        await message.answer("Себе штраф ставить нельзя 😄")
        return

    ok = db.remove_wish(target_id, reason, message.from_user.id)
    if not ok:
        await message.answer(f"У <b>{target_name}</b> уже 0 пожеланий — ниже нуля не падаем 😇")
        return
    row = db.get_user(target_id)
    _, lvl, name, wishes = fmt_user(row)
    await message.answer(
        f"➖ <b>{target_name}</b> получает штрафное пожелание: <i>{reason}</i>\n"
        f"Теперь: <b>{lvl} lvl</b> — {name} (пожеланий: {wishes})"
    )


@dp.message(Command("tip"))
async def cmd_tip(message: Message):
    await message.answer("🧖‍♂️ " + random.choice(TIPS))


@dp.message(Command("roll"))
async def cmd_roll(message: Message):
    users = db.get_all_users()
    if not users:
        await message.answer("Пока некого выбирать.")
        return
    row = random.choice(users)
    uname, lvl, name, _ = fmt_user(row)
    await message.answer(f"🎲 Дежурный по венику: <b>{uname}</b>! Не подведи.")


@dp.message(Command("shmot"))
async def cmd_shmot(message: Message):
    await message.answer(build_shmot_text(), reply_markup=shmot_keyboard())


@dp.message(Command("quote"))
async def cmd_quote(message: Message):
    text = message.text or ""
    if message.reply_to_message and message.reply_to_message.from_user:
        tu = message.reply_to_message.from_user
        qtext = (
            message.reply_to_message.text
            or message.reply_to_message.caption
            or text[len("/quote"):].strip()
        )
        if not qtext:
            await message.answer("В том сообщении нет текста для цитаты 🤷")
            return
        author = f"@{tu.username}" if tu.username else tu.full_name
        db.add_quote(tu.id, author, qtext)
        await message.answer(
            f"📖 Цитата сохранена в «Книгу пара»!\n"
            f"Автор: <b>{author}</b>\n"
            f"Текст: <i>{qtext}</i>"
        )
        return

    qtext = text[len("/quote"):].strip()
    if not qtext:
        await message.answer(
            "Ответь на сообщение друга и напиши <code>/quote</code>, чтобы сохранить фразу.\n"
            "Или напиши: <code>/quote твоя фраза</code>"
        )
        return
    author = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
    db.add_quote(message.from_user.id, author, qtext)
    await message.answer(f"📖 Сохранено в «Книгу пара»: <i>{qtext}</i> ({author})")


@dp.message(Command("randomquote"))
async def cmd_randomquote(message: Message):
    row = db.get_random_quote()
    if not row:
        await message.answer("В «Книге пара» пока пусто. Добавь первую: ответь на сообщение и напиши <code>/quote</code>")
        return
    author, text = row
    await message.answer(f"📖 <b>Из «Книги пара»:</b>\n\n«<i>{text}</i>»\n— <b>{author}</b>")


@dp.message(Command("countdown"))
async def cmd_countdown(message: Message):
    row = db.get_next_banya()
    if row:
        _, _, _, place, notes, start_place, start_coords, dest_coords = row
        if not dest_coords:
            dest_coords = resolve_dest_coords(place, notes or "")
        await message.answer(
            build_countdown_text(),
            reply_markup=banya_keyboard(dest_coords, start_coords or "", place, start_place or DEFAULT_START_NAME),
        )
    else:
        await message.answer(build_countdown_text(), reply_markup=banya_keyboard())


@dp.message(Command("backup"))
async def cmd_backup(message: Message):
    if not os.path.exists(db.DB_PATH):
        await message.answer("Файл базы ещё не создан.")
        return
    file = FSInputFile(db.DB_PATH)
    try:
        await bot.send_document(
            chat_id=message.from_user.id,
            document=file,
            caption="📦 Резервная копия базы Банного Бота",
        )
        if message.chat.type != "private":
            await message.answer("📦 Бэкап отправил тебе в личку!")
    except Exception:
        try:
            await message.answer_document(file, caption="📦 Резервная копия базы")
        except Exception as e:
            log.error(f"backup error: {e}")
            await message.answer("Не удалось отправить бэкап 😔")


async def fetch_weather_open_meteo(lat: float, lon: float):
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,weather_code",
        "timezone": "Europe/Moscow",
        "forecast_days": 1,
    }
    headers = {"User-Agent": "BanyaBot/1.0 (Telegram bot)"}
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url, params=params) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise RuntimeError(f"Open-Meteo HTTP {resp.status}: {text[:200]}")
            data = await resp.json()

    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    temp = cur.get("temperature_2m")
    code = cur.get("weather_code", cur.get("weathercode", 0))
    t_max = (daily.get("temperature_2m_max") or [None])[0]
    t_min = (daily.get("temperature_2m_min") or [None])[0]
    d_code = (daily.get("weather_code") or daily.get("weathercode") or [0])[0]
    if temp is None or t_max is None or t_min is None:
        raise RuntimeError("Open-Meteo: missing temperature fields")

    return {
        "temp": temp,
        "desc": WEATHER_CODES.get(int(code), f"Код {code}"),
        "t_max": t_max,
        "t_min": t_min,
        "d_desc": WEATHER_CODES.get(int(d_code), f"Код {d_code}"),
    }


async def fetch_weather_wttr(lat: float, lon: float):
    url = f"https://wttr.in/{lat},{lon}?format=j1&lang=ru"
    headers = {"User-Agent": "curl/8.0"}
    timeout = aiohttp.ClientTimeout(total=12)
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise RuntimeError(f"wttr.in HTTP {resp.status}")
            data = await resp.json()

    cur_list = data.get("current_condition") or []
    if not cur_list:
        raise RuntimeError("wttr.in: empty current_condition")
    cur = cur_list[0]
    temp = cur.get("temp_C")
    desc_ru = ""
    if cur.get("lang_ru"):
        desc_ru = cur["lang_ru"][0].get("value", "")
    if not desc_ru and cur.get("weatherDesc"):
        desc_ru = cur["weatherDesc"][0].get("value", "")

    w_list = data.get("weather") or []
    t_max = w_list[0].get("maxtempC") if w_list else temp
    t_min = w_list[0].get("mintempC") if w_list else temp
    d_desc = desc_ru
    if w_list and w_list[0].get("hourly"):
        try:
            noon = w_list[0]["hourly"][4]
            d_desc = (
                (noon.get("lang_ru") or [{}])[0].get("value")
                or (noon.get("weatherDesc") or [{}])[0].get("value")
                or desc_ru
            )
        except Exception:
            pass

    return {
        "temp": temp,
        "desc": desc_ru or "—",
        "t_max": t_max,
        "t_min": t_min,
        "d_desc": d_desc or "—",
    }


async def get_weather_at(lat: float, lon: float):
    try:
        return await fetch_weather_open_meteo(lat, lon)
    except Exception as e:
        log.warning(f"Open-Meteo failed for {lat},{lon}: {e}; trying wttr.in")
        return await fetch_weather_wttr(lat, lon)


async def build_weather_text_for_next_banya():
    row = db.get_next_banya()
    if not row:
        return "Баня пока не назначена. Назначь её через /setbanya, и я покажу погоду для нужной точки 🌦"

    _, date, tm, place, notes, start_place, start_coords, dest_coords = row
    place_clean = (place or "").strip()
    coords = dest_coords or resolve_dest_coords(place_clean, notes or "")

    if not coords:
        return f"Для бани «{place_clean}» не указаны координаты, поэтому не могу показать погоду 🌦\nМожно указать координаты при следующем назначении бани."

    try:
        lat_s, lon_s = coords.split(",")
        lat, lon = float(lat_s.strip()), float(lon_s.strip())
    except Exception:
        return f"Не удалось разобрать координаты для бани «{place_clean}» 🤷"

    try:
        w = await get_weather_at(lat, lon)
    except Exception as e:
        log.exception(f"weather fetch failed for {place_clean} ({lat},{lon}): {e}")
        return f"Не удалось получить погоду для бани «{place_clean}» 😔 Попробуй чуть позже."

    return (
        f"🌦 <b>Погода для следующей бани:</b>\n"
        f"📍 <b>{place_clean}</b> (координаты: <code>{coords}</code>)\n\n"
        f"🌡 Сейчас: <b>{w['temp']}°C</b>, {w['desc']}\n"
        f"📅 Днём: от <b>{w['t_min']}°C</b> до <b>{w['t_max']}°C</b>, {w['d_desc']}\n"
        f"🗓 Баня: <b>{fmt_dmy(date)}</b> в <b>{tm}</b>"
    )


@dp.message(Command("weather"))
async def cmd_weather(message: Message):
    try:
        text = await build_weather_text_for_next_banya()
        await message.answer(text)
    except Exception as e:
        log.exception(f"weather cmd error: {e}")
        await message.answer("Не удалось получить погоду 😔")


@dp.callback_query(lambda c: c.data.startswith("act:"))
async def handle_act(callback: CallbackQuery):
    action = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id

    if action == "poll":
        await send_banya_poll(chat_id)
        await callback.answer("Опрос запущен")
    elif action == "rating":
        users = db.get_all_users()
        if not users:
            await callback.message.answer("Пока пусто.")
        else:
            lines = ["🏆 <b>Рейтинг банщиков</b>\n"]
            for i, row in enumerate(users, 1):
                uname, lvl, name, wishes = fmt_user(row)
                lines.append(f"{i}. {uname} — <b>{lvl} lvl</b> ({name}) • пожеланий: {wishes}")
            await callback.message.answer("\n".join(lines))
        await callback.answer()
    elif action == "weather":
        try:
            await callback.message.answer(await build_weather_text_for_next_banya())
        except Exception as e:
            log.exception(f"weather cb error: {e}")
            await callback.message.answer("Не удалось получить погоду 😔")
        await callback.answer()
    elif action == "countdown":
        await cmd_countdown(callback.message)
        await callback.answer()
    elif action == "route":
        await cmd_route(callback.message)
        await callback.answer()
    elif action == "roll":
        users = db.get_all_users()
        if not users:
            await callback.message.answer("Пока некого выбирать.")
        else:
            row = random.choice(users)
            uname, lvl, name, _ = fmt_user(row)
            await callback.message.answer(f"🎲 Дежурный по венику: <b>{uname}</b>! Не подведи.")
        await callback.answer()
    elif action == "shmot":
        await callback.message.answer(build_shmot_text(), reply_markup=shmot_keyboard())
        await callback.answer()
    elif action == "rules":
        await callback.message.answer(build_rules_text())
        await callback.answer()
    elif action == "tip":
        await callback.message.answer("🧖‍♂️ " + random.choice(TIPS))
        await callback.answer()
    else:
        await callback.answer()


@dp.callback_query(lambda c: c.data.startswith("shmot:"))
async def handle_shmot_btn(callback: CallbackQuery):
    action = callback.data.split(":", 1)[1]
    wk = week_key()

    if action == "clear":
        db.clear_shmot(wk)
        await callback.message.edit_text(build_shmot_text(), reply_markup=shmot_keyboard())
        await callback.answer("Очищено")
        return

    if action == "rand":
        users = db.get_all_users()
        if not users:
            await callback.answer("Нет участников")
            return
        db.clear_shmot(wk)
        pool = list(users)
        random.shuffle(pool)
        for slot in range(len(SHMOT_ITEMS)):
            if slot < len(pool):
                u = pool[slot]
                db.set_shmot(wk, slot, u[0], u[1], u[2])
        await callback.message.edit_text(build_shmot_text(), reply_markup=shmot_keyboard())
        await callback.answer("Распределено! 🎲")
        return

    try:
        slot = int(action)
    except ValueError:
        await callback.answer()
        return

    if 0 <= slot < len(SHMOT_ITEMS):
        u = callback.from_user
        db.get_or_create_user(u.id, u.username, u.full_name)
        db.set_shmot(wk, slot, u.id, u.username, u.full_name)
        await callback.message.edit_text(build_shmot_text(), reply_markup=shmot_keyboard())
        await callback.answer(f"Записал на «{SHMOT_ITEMS[slot]}»!")
    else:
        await callback.answer()


@dp.poll_answer()
async def handle_poll_answer(poll_answer: PollAnswer):
    u = poll_answer.user
    if u and not u.is_bot:
        db.get_or_create_user(u.id, u.username, u.full_name)
    if poll_answer.option_ids:
        db.save_poll_vote(poll_answer.poll_id, u.id, poll_answer.option_ids[0])


async def job_poll():
    chat_id = read_chat_id()
    if not chat_id:
        log.warning("chat_id не привязан — напоминание пропущено")
        return
    today = msk_now().date().isoformat()
    if LAST_SENT.get("wed_poll") == today:
        return
    try:
        await send_banya_poll(chat_id, intro="🧖‍♂️ Завтра баня! Кто идёт?")
        LAST_SENT["wed_poll"] = today
    except Exception as e:
        log.error(f"poll job error: {e}")


async def job_thursday():
    chat_id = read_chat_id()
    if not chat_id:
        return
    today = msk_now().date().isoformat()
    if LAST_SENT.get("thu_remind") == today:
        return
    try:
        weather_text = await build_weather_text_for_next_banya()
        row = db.get_next_banya()
        if row:
            _, date, tm, place, notes, start_place, start_coords, dest_coords = row
            if not dest_coords:
                dest_coords = resolve_dest_coords(place, notes or "")
            route_line = (
                f"📍 <b>{place}</b>\n"
                f"🗺 <a href=\"{make_route_url(start_coords, dest_coords, place)}\">Маршрут (пробки)</a> · "
                f"<a href=\"{make_point_url(dest_coords, place)}\">Точка на карте</a>\n\n"
            )
            kb = banya_keyboard(dest_coords, start_coords or "", place, start_place or DEFAULT_START_NAME)
        else:
            route_line = (
                f"📍 <b>{DEFAULT_DEST_NAME}</b>\n"
                f"🗺 <a href=\"{make_route_url(DEFAULT_START_COORDS, DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)}\">Маршрут из Бутово (пробки)</a> · "
                f"<a href=\"{make_point_url(DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)}\">Точка на карте</a>\n\n"
            )
            kb = banya_keyboard()

        text = (
            f"🧖‍♂️ <b>Сегодня баня!</b>\n\n"
            f"{weather_text}\n\n"
            f"{route_line}"
            f"⏳ {build_countdown_text().splitlines()[-1]}\n\n"
            f"Веник сам себя не возьмёт!"
        )
        await bot.send_message(chat_id, text, reply_markup=kb)
        LAST_SENT["thu_remind"] = today
    except Exception as e:
        log.exception(f"thursday job error: {e}")
        await bot.send_message(chat_id, "🧖‍♂️ Сегодня баня! Но погоду узнать не удалось.")
        LAST_SENT["thu_remind"] = today


async def job_evening_report():
    chat_id = read_chat_id()
    if not chat_id:
        return
    today = msk_now().date().isoformat()
    if LAST_SENT.get("thu_report") == today:
        return
    try:
        polls = db.get_unprocessed_polls()
        awarded_lines = []
        seen_users = set()

        for pid in polls:
            votes = db.get_poll_votes(pid)
            for user_id, opt in votes:
                if user_id in seen_users:
                    continue
                seen_users.add(user_id)
                bonus = 1 if opt == 0 else 2
                reason = "Опрос: буду в бане" if opt == 0 else "Опрос: буду с веником"
                u = db.get_user(user_id)
                if not u:
                    continue
                for _ in range(bonus):
                    db.add_wish(user_id, reason, 0)
                row = db.get_user(user_id)
                uname, lvl, name, wishes = fmt_user(row)
                awarded_lines.append(f"• {uname}: +{bonus} пожел. → <b>{lvl} lvl</b> ({name})")
            db.mark_poll_processed(pid)

        text = "📊 <b>Итоги четверга</b>\n\nКак прошла баня? Кто был — молодец!\n"
        if awarded_lines:
            text += "\n🎁 <b>Автоначисление за опрос:</b>\n" + "\n".join(awarded_lines)
        else:
            text += "\nВ опросе никто не отметился «Буду» — в следующий раз активнее!"
        await bot.send_message(chat_id, text)
        LAST_SENT["thu_report"] = today
    except Exception as e:
        log.error(f"evening report error: {e}")


async def job_daily_tip():
    chat_id = read_chat_id()
    if not chat_id:
        return
    today = msk_now().date().isoformat()
    if LAST_SENT.get("daily_tip") == today:
        return
    try:
        if db.get_quotes_count() > 0 and random.random() < 0.35:
            author, qtext = db.get_random_quote()
            msg = f"🧖‍♂️ <b>Утренняя мудрость из «Книги пара»:</b>\n\n«<i>{qtext}</i>»\n— <b>{author}</b>"
        else:
            msg = "🧖‍♂️ <b>Утренняя банная мудрость:</b>\n\n" + random.choice(TIPS)
        await bot.send_message(chat_id, msg)
        LAST_SENT["daily_tip"] = today
    except Exception as e:
        log.error(f"daily tip error: {e}")


async def job_catchup():
    now = msk_now()
    today = now.date().isoformat()
    wd = now.weekday()
    h = now.hour

    if wd == 2 and h >= 15 and LAST_SENT.get("wed_poll") != today:
        log.info("Catch-up: отправляю опрос среды")
        await job_poll()
    if wd == 3 and h >= 11 and LAST_SENT.get("thu_remind") != today:
        log.info("Catch-up: отправляю напоминание четверга")
        await job_thursday()
    if wd == 3 and h >= 22 and LAST_SENT.get("thu_report") != today:
        log.info("Catch-up: отправляю итоги четверга")
        await job_evening_report()
    if 10 <= h < 13 and LAST_SENT.get("daily_tip") != today:
        await job_daily_tip()


def setup_scheduler():
    scheduler.add_job(
        job_poll,
        CronTrigger(day_of_week="wed", hour=15, minute=0),
        id="wed_poll",
    )
    scheduler.add_job(
        job_thursday,
        CronTrigger(day_of_week="thu", hour=11, minute=0),
        id="thu_weather",
    )
    scheduler.add_job(
        job_evening_report,
        CronTrigger(day_of_week="thu", hour=22, minute=0),
        id="thu_evening",
    )
    scheduler.add_job(
        job_daily_tip,
        CronTrigger(hour=10, minute=0),
        id="daily_tip",
    )
    scheduler.add_job(
        job_catchup,
        CronTrigger(minute="*/10"),
        id="catchup",
    )
    scheduler.start()


@dp.message()
async def handle_any_message(message: Message):
    global LAST_TIP_TS
    if not message.text or message.text.startswith("/"):
        return

    if message.chat.type == "private" and message.from_user.id in FORM_STATES:
        await handle_form_text(message, FORM_STATES[message.from_user.id])
        return

    if message.chat.type == "private":
        return

    if getattr(message, "forward_origin", None) or getattr(message, "forward_from", None):
        return
    if is_quiet_hours():
        return

    low = message.text.lower()
    now = time.time()

    if any(w in low for w in ("баня", "баню", "бане", "баньк")):
        if now - LAST_TIP_TS >= KEYWORD_COOLDOWN:
            LAST_TIP_TS = now
            await message.answer("🧖‍♂️ " + random.choice(TIPS))
        return

    if message.chat.type in ("group", "supergroup"):
        if now - LAST_TIP_TS >= TIP_COOLDOWN and random.random() < 0.08:
            LAST_TIP_TS = now
            if db.get_quotes_count() > 0 and random.random() < 0.3:
                author, qtext = db.get_random_quote()
                await message.answer(f"📖 «<i>{qtext}</i>» — <b>{author}</b>")
            else:
                await message.answer("🧖‍♂️ " + random.choice(TIPS))


async def main():
    db.init_db()
    setup_scheduler()
    log.info("Бот запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
