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

DEFAULT_DEST_NAME = "ДНП Романовские Дворики"
DEFAULT_DEST_COORDS = "54.802600,37.381510"
DEFAULT_START_NAME = "Бутово"
DEFAULT_START_COORDS = "55.542300,37.566500"

START_POINTS = {
    "бутово": ("🚉 Бутово", "55.542300,37.566500"),
    "южная": ("🚇 Б-р Дмитрия Донского", "55.565200,37.576900"),
    "центр": ("🏙 Центр Москвы", "55.755800,37.617300"),
}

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

FORM_STATES: dict[tuple[int, int], dict] = {}
FORM_TIMEOUT = 15 * 60
FORM_STEPS = ["place", "coords", "date", "time", "start", "notes", "confirm"]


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
        return None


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


def nearest_thursday_dates():
    now = msk_now()
    days_ahead = (3 - now.weekday()) % 7
    if days_ahead == 0 and now.hour >= 18:
        days_ahead = 7
    d1 = now + timedelta(days=days_ahead)
    d2 = d1 + timedelta(days=7)
    return d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d")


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
    if "романов" in low or "дворик" in low or "заокск" in low:
        return DEFAULT_DEST_COORDS
    c = parse_coords(place + " " + (notes or ""))
    if c:
        return c
    return None


def resolve_start(start_query: str):
    if not start_query:
        return DEFAULT_START_NAME, DEFAULT_START_COORDS
    low = start_query.strip().lower()
    for k, (name, coords) in START_POINTS.items():
        if k in low:
            return name, coords
    c = parse_coords(start_query)
    if c:
        return start_query.strip(), c
    return start_query.strip(), DEFAULT_START_COORDS


def make_route_url(start_coords: str, dest_coords: str):
    s = urllib.parse.quote(start_coords.strip())
    d = urllib.parse.quote(dest_coords.strip())
    return f"https://yandex.ru/maps/?rtext={s}~{d}&rtt=auto"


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


def banya_keyboard(dest_coords: str = DEFAULT_DEST_COORDS, start_coords: str = DEFAULT_START_COORDS, place: str = ""):
    route_url = make_route_url(start_coords, dest_coords) if dest_coords else "https://yandex.ru/maps/?text=" + urllib.parse.quote(place)
    point_url = make_point_url(dest_coords, place)
    kb = [
        [
            InlineKeyboardButton(text="🗺 Маршрут (пробки)", url=route_url),
        ],
        [
            InlineKeyboardButton(text="📍 Точка на карте", url=point_url),
            InlineKeyboardButton(text="🧖‍♂️ Кто идёт?", callback_data="act:poll"),
        ],
        [
            InlineKeyboardButton(text="🌦 Погода", callback_data="act:weather"),
            InlineKeyboardButton(text="🎒 Кто что берёт", callback_data="act:shmot"),
        ],
        [
            InlineKeyboardButton(text="⏳ До бани", callback_data="act:countdown"),
            InlineKeyboardButton(text="➕ Переназначить", callback_data="form:start"),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)


def route_keyboard(dest_coords: str = DEFAULT_DEST_COORDS, place: str = DEFAULT_DEST_NAME):
    kb = []
    for key, (name, coords) in START_POINTS.items():
        kb.append([
            InlineKeyboardButton(
                text=f"🚗 {name} → Баня",
                url=make_route_url(coords, dest_coords) if dest_coords else "https://yandex.ru/maps/?text=" + urllib.parse.quote(place)
            )
        ])
    kb.append([
        InlineKeyboardButton(text="📍 Точка на карте", url=make_point_url(dest_coords, place))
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
    target = next_banya_dt()
    now = msk_now()
    diff = target - now
    if diff.total_seconds() <= 0:
        return "🔥 Баня уже сегодня/идёт! Веник в руки!"
    total_sec = int(diff.total_seconds())
    days = total_sec // 86400
    hours = (total_sec % 86400) // 3600
    minutes = (total_sec % 3600) // 60
    return (
        f"⏳ <b>До следующей бани:</b>\n"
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


def render_form_step(state: dict):
    step = state["step"]
    if step == "place":
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 1 из 7</b>\n\n"
            "📍 <b>Введите название / место бани</b>\n"
            "Напишите в чат (например: <code>ДНП Романовские Дворики</code>)\n"
            "или нажмите кнопку ниже.\n\n"
            "Отмена в любой момент: /cancel"
        )
        kb = [
            [InlineKeyboardButton(text="📍 ДНП Романовские Дворики", callback_data="form:preset_place")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel")],
        ]
    elif step == "coords":
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 2 из 7</b>\n\n"
            f"📍 Место: <b>{state['place']}</b>\n\n"
            "📌 <b>Введите координаты:</b> <code>широта,долгота</code>\n"
            "Например: <code>54.802600, 37.381510</code>\n"
            "или нажмите кнопку для Романовских Двориков."
        )
        kb = [
            [InlineKeyboardButton(text="📌 54.802600, 37.381510", callback_data="form:preset_coords")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]
    elif step == "date":
        d1, d2 = nearest_thursday_dates()
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 3 из 7</b>\n\n"
            f"📍 {state['place']}\n📌 {state['dest_coords']}\n\n"
            "📅 <b>Введите дату бани:</b>\n"
            "Например: <code>24.12.2026</code> или <code>24.12.26</code>\n"
            "или выберите быстрый вариант:"
        )
        kb = [
            [InlineKeyboardButton(text=f"📅 Ближайший четверг ({fmt_dmy(d1)})", callback_data=f"form:preset_date:{d1}")],
            [InlineKeyboardButton(text=f"📅 Следующий четверг ({fmt_dmy(d2)})", callback_data=f"form:preset_date:{d2}")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]
    elif step == "time":
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 4 из 7</b>\n\n"
            f"📍 {state['place']}\n📅 {fmt_dmy(state['date'])}\n\n"
            "🕐 <b>Введите время начала бани:</b> <code>20:00</code>\n"
            "или выберите кнопку:"
        )
        kb = [
            [
                InlineKeyboardButton(text="18:00", callback_data="form:preset_time:18:00"),
                InlineKeyboardButton(text="19:00", callback_data="form:preset_time:19:00"),
                InlineKeyboardButton(text="20:00", callback_data="form:preset_time:20:00"),
                InlineKeyboardButton(text="21:00", callback_data="form:preset_time:21:00"),
            ],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]
    elif step == "start":
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 5 из 7</b>\n\n"
            f"📍 {state['place']}\n📅 {fmt_dmy(state['date'])} · 🕐 {state['time']}\n\n"
            "🚉 <b>Где и во сколько сбор / откуда выезжаем?</b>\n"
            "Например: <code>Бутово, сбор в 18:30</code>\n"
            "или выберите готовую точку:"
        )
        kb = [
            [InlineKeyboardButton(text="🚉 Бутово", callback_data="form:preset_start:бутово")],
            [InlineKeyboardButton(text="🚇 Б-р Дмитрия Донского", callback_data="form:preset_start:южная")],
            [InlineKeyboardButton(text="🏙 Центр Москвы", callback_data="form:preset_start:центр")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]
    elif step == "notes":
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 6 из 7</b>\n\n"
            f"📍 {state['place']}\n📅 {fmt_dmy(state['date'])} · 🕐 {state['time']}\n🚉 {state['start_place']}\n\n"
            "📝 <b>Добавьте заметки</b> (что взять, пароль от калитки и т.п.)\n"
            "или нажмите «Пропустить»:"
        )
        kb = [
            [InlineKeyboardButton(text="⏭ Пропустить", callback_data="form:preset_notes_skip")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel"),
            ],
        ]
    else:
        route_url = make_route_url(state["start_coords"], state["dest_coords"])
        point_url = make_point_url(state["dest_coords"], state["place"])
        text = (
            "🧖‍♂️ <b>Назначение бани — Шаг 7 из 7: Проверка</b>\n\n"
            f"📍 <b>Место:</b> {state['place']}\n"
            f"📌 <b>Координаты:</b> <code>{state['dest_coords']}</code>\n"
            f"📅 <b>Дата:</b> {fmt_dmy(state['date'])}\n"
            f"🕐 <b>Время:</b> {state['time']}\n"
            f"🚉 <b>Сбор / старт:</b> {state['start_place']}\n"
            f"📝 <b>Заметки:</b> {state['notes'] or '—'}\n\n"
            f"🗺 <a href=\"{route_url}\">Маршрут с пробками</a> · "
            f"<a href=\"{point_url}\">Точка на карте</a>\n\n"
            "Всё верно?"
        )
        kb = [
            [InlineKeyboardButton(text="✅ Сохранить", callback_data="form:confirm")],
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data="form:back"),
                InlineKeyboardButton(text="🔄 Заново", callback_data="form:restart"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="form:cancel")],
        ]
    return text, InlineKeyboardMarkup(inline_keyboard=kb)


def new_form_state(user_id: int):
    return {
        "user_id": user_id,
        "step": "place",
        "place": "",
        "dest_coords": DEFAULT_DEST_COORDS,
        "date": "",
        "time": "",
        "start_place": "",
        "start_coords": DEFAULT_START_COORDS,
        "notes": "",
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


@dp.callback_query(lambda c: c.data.startswith("form:"))
async def handle_form_callback(callback: CallbackQuery):
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    user_id = callback.from_user.id
    key = (chat_id, user_id)
    data = callback.data
    action = data.split(":", 1)[1]

    if action == "start":
        state = new_form_state(user_id)
        FORM_STATES[key] = state
        if callback.message:
            await edit_form_step(callback.message, state)
        else:
            await send_form_step_new(chat_id, state)
        await callback.answer("Заполняем форму бани")
        return

    state = FORM_STATES.get(key)
    if not state:
        await callback.answer("Форма устарела или не найдена. Запусти заново: /setbanya", show_alert=True)
        return

    if action == "cancel":
        FORM_STATES.pop(key, None)
        await callback.answer("Отменено")
        try:
            await callback.message.edit_text("❌ Назначение бани отменено.")
        except Exception:
            pass
        return

    if action == "restart":
        FORM_STATES[key] = new_form_state(user_id)
        await edit_form_step(callback.message, FORM_STATES[key])
        await callback.answer("Начинаем заново")
        return

    if action == "back":
        idx = FORM_STEPS.index(state["step"])
        if idx > 0:
            state["step"] = FORM_STEPS[idx - 1]
            await edit_form_step(callback.message, state)
            await callback.answer()
        else:
            await callback.answer("Это первый шаг")
        return

    if action == "preset_place":
        state["place"] = DEFAULT_DEST_NAME
        state["dest_coords"] = DEFAULT_DEST_COORDS
        state["step"] = "coords"
    elif action == "preset_coords":
        state["dest_coords"] = DEFAULT_DEST_COORDS
        state["step"] = "date"
    elif action == "preset_date":
        date_val = data.split(":", 2)[2]
        nd = normalize_date(date_val)
        if not nd:
            await callback.answer("Некорректная дата", show_alert=True)
            return
        state["date"] = nd
        state["step"] = "time"
    elif action == "preset_time":
        tm_val = data.split(":", 2)[2]
        nt = normalize_time(tm_val)
        if not nt:
            await callback.answer("Некорректное время", show_alert=True)
            return
        state["time"] = nt
        state["step"] = "start"
    elif action == "preset_start":
        key_start = data.split(":", 2)[2]
        name, coords = START_POINTS.get(key_start, (DEFAULT_START_NAME, DEFAULT_START_COORDS))
        state["start_place"] = name
        state["start_coords"] = coords
        state["step"] = "notes"
    elif action == "preset_notes_skip":
        state["notes"] = ""
        state["step"] = "confirm"
    elif action == "confirm":
        if not state["date"] or not state["time"] or not state["place"]:
            await callback.answer("Не все поля заполнены", show_alert=True)
            return
        db.upsert_banya(
            state["date"], state["time"], state["place"], state["notes"],
            user_id,
            start_place=state["start_place"],
            start_coords=state["start_coords"],
            dest_coords=state["dest_coords"],
        )
        FORM_STATES.pop(key, None)
        route_url = make_route_url(state["start_coords"], state["dest_coords"])
        point_url = make_point_url(state["dest_coords"], state["place"])
        final_text = (
            "✅ <b>Баня сохранена!</b>\n\n"
            f"📅 Дата: <b>{state['date']}</b>\n"
            f"🕐 Время: <b>{state['time']}</b>\n"
            f"📍 Место: <b>{state['place']}</b>\n"
            f"📌 Координаты: <code>{state['dest_coords']}</code>\n"
            f"🚉 Сбор / старт: <b>{state['start_place']}</b>\n"
            f"📝 Заметки: {state['notes'] or '—'}\n\n"
            f"🗺 <a href=\"{route_url}\">Маршрут с пробками</a>\n"
            f"📍 <a href=\"{point_url}\">Точка на карте</a>"
        )
        try:
            await callback.message.edit_text(
                final_text,
                reply_markup=banya_keyboard(state["dest_coords"], state["start_coords"], state["place"]),
            )
        except Exception:
            await bot.send_message(
                chat_id,
                final_text,
                reply_markup=banya_keyboard(state["dest_coords"], state["start_coords"], state["place"]),
            )
        await callback.answer("Сохранено! ✅")
        return
    else:
        await callback.answer()
        return

    await edit_form_step(callback.message, state)
    await callback.answer()


async def handle_form_text(message: Message, state: dict):
    if time.time() - state.get("updated_at", 0) > FORM_TIMEOUT:
        FORM_STATES.pop((message.chat.id, message.from_user.id), None)
        await message.answer("⌛ Форма назначения бани устарела (прошло больше 15 минут). Начни заново: /setbanya")
        return

    text = (message.text or "").strip()
    step = state["step"]

    if step == "place":
        state["place"] = text[:120]
        if "романов" in text.lower() or "дворик" in text.lower():
            state["dest_coords"] = DEFAULT_DEST_COORDS
        state["step"] = "coords"
    elif step == "coords":
        coords = parse_coords(text)
        if not coords:
            await message.answer("❌ Не понял координаты. Напиши в формате <code>54.802600, 37.381510</code>.")
            return
        state["dest_coords"] = coords
        state["step"] = "date"
    elif step == "date":
        nd = normalize_date(text)
        if not nd:
            await message.answer("❌ Не понял дату. Напиши, например: <code>24.12.2026</code> или <code>24.12.26</code>.")
            return
        state["date"] = nd
        state["step"] = "time"
    elif step == "time":
        nt = normalize_time(text)
        if not nt:
            await message.answer("❌ Не понял время. Напиши в формате <code>20:00</code>.")
            return
        state["time"] = nt
        state["step"] = "start"
    elif step == "start":
        state["start_place"] = text[:120]
        _, coords = resolve_start(text)
        state["start_coords"] = coords
        state["step"] = "notes"
    elif step == "notes":
        state["notes"] = text[:300]
        state["step"] = "confirm"
    else:
        return

    await send_form_step_new(message.chat.id, state)


@dp.message(Command("start", "help"))
async def cmd_start(message: Message):
    db.get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
    await message.answer(
        "Привет! Я <b>Банный Бот</b> 🧖‍♂️\n"
        "Помогаю нашей банной банде по четвергам в Тульской области.\n\n"
        "Команды:\n"
        "/setbanya — назначить баню (пошаговая форма)\n"
        "/banya — следующая баня + маршрут и карта\n"
        "/route — маршрут с пробками\n"
        "/clearbanya — удалить предстоящие бани\n"
        "/cancel — отменить заполнение формы\n"
        "/poll — опрос «кто идёт»\n"
        "/rating — рейтинг\n"
        "/top — топ-3\n"
        "/wish — начислить пожелание (+5 lvl)\n"
        "/minus — штрафное пожелание (-5 lvl)\n"
        "/shmot — кто что берёт\n"
        "/quote — сохранить цитату (ответом)\n"
        "/randomquote — случайная цитата из наших\n"
        "/countdown — сколько до бани\n"
        "/weather — погода в Романовских Двориках\n"
        "/tip — банная мудрость\n"
        "/roll — случайный дежурный\n"
        "/rules — правила рейтинга\n"
        "/backup — бэкап базы (в личку)\n"
        "/bind — привязать этот чат для напоминаний\n\n"
        "Или жми кнопки ниже 👇",
        reply_markup=main_menu_keyboard(),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    key = (message.chat.id, message.from_user.id)
    if key in FORM_STATES:
        FORM_STATES.pop(key, None)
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
    key = (message.chat.id, message.from_user.id)
    state = new_form_state(message.from_user.id)
    FORM_STATES[key] = state
    await send_form_step_new(message.chat.id, state)


@dp.message(Command("clearbanya"))
async def cmd_clearbanya(message: Message):
    db.delete_future_banyas()
    await message.answer("🧹 Все предстоящие бани удалены. Назначить новую: /setbanya")


@dp.message(Command("banya"))
async def cmd_banya(message: Message):
    row = db.get_next_banya()
    if not row:
        text = (
            "Пока следующая баня не назначена 🤷\n"
            "Но по традиции ждём в четверг!\n"
            f"📍 <b>{DEFAULT_DEST_NAME}</b>\n"
            f"🗺 <a href=\"{make_route_url(DEFAULT_START_COORDS, DEFAULT_DEST_COORDS)}\">Маршрут из Бутово с пробками</a>\n"
            f"📍 <a href=\"{make_point_url(DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)}\">Точка на Яндекс.Картах</a>\n\n"
            "Назначить баню: /setbanya (пошаговая форма)"
        )
        await message.answer(text, reply_markup=banya_keyboard(DEFAULT_DEST_COORDS, DEFAULT_START_COORDS, DEFAULT_DEST_NAME))
        return

    _, date, tm, place, notes, start_place, start_coords, dest_coords = row
    dest_coords = dest_coords or resolve_dest_coords(place, notes) or DEFAULT_DEST_COORDS
    start_coords = start_coords or DEFAULT_START_COORDS
    start_place = start_place or DEFAULT_START_NAME

    route_url = make_route_url(start_coords, dest_coords)
    point_url = make_point_url(dest_coords, place)

    await message.answer(
        f"🧖‍♂️ <b>Следующая баня</b>\n\n"
        f"📅 Дата: <b>{date}</b>\n"
        f"🕐 Время: <b>{tm}</b>\n"
        f"📍 Место: <b>{place}</b>\n"
        f"📌 Координаты: <code>{dest_coords}</code>\n"
        f"🚉 Сбор / старт: <b>{start_place}</b>\n"
        f"📝 Заметки: {notes or '—'}\n\n"
        f"🗺 <a href=\"{route_url}\">Маршрут с пробками (Яндекс.Карты)</a>\n"
        f"📍 <a href=\"{point_url}\">Точка на карте</a>\n\n"
        f"<i>Актуальные пробки и время в пути Яндекс посчитает при открытии ссылки.</i>",
        reply_markup=banya_keyboard(dest_coords, start_coords, place),
    )


@dp.message(Command("route"))
async def cmd_route(message: Message):
    row = db.get_next_banya()
    if row:
        _, date, tm, place, notes, start_place, start_coords, dest_coords = row
        dest_coords = dest_coords or resolve_dest_coords(place, notes) or DEFAULT_DEST_COORDS
        title = f"🧖‍♂️ <b>Маршрут до бани:</b> {place}\n📅 {date} в {tm}\n🚉 Старт по умолчанию: {start_place}\n\nВыбери точку старта ниже — Яндекс откроет маршрут с пробками:"
    else:
        place = DEFAULT_DEST_NAME
        dest_coords = DEFAULT_DEST_COORDS
        title = f"📍 <b>{DEFAULT_DEST_NAME}</b>\n\nБаня пока не назначена, но маршрут до места уже можно посмотреть:"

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
            await message.answer(
                f"Не нашёл «{query}». Пусть человек напишет любое сообщение в чат, и бот его запомнит."
            )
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
        _, _, _, place, notes, _, start_coords, dest_coords = row
        dest_coords = dest_coords or resolve_dest_coords(place, notes) or DEFAULT_DEST_COORDS
        start_coords = start_coords or DEFAULT_START_COORDS
        await message.answer(build_countdown_text(), reply_markup=banya_keyboard(dest_coords, start_coords, place))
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


async def get_weather():
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": 54.802600,
        "longitude": 37.381510,
        "current": "temperature_2m,weather_code",
        "daily": "temperature_2m_max,temperature_2m_min,weather_code",
        "timezone": "Europe/Moscow",
        "forecast_days": 1,
    }
    async with aiohttp.ClientSession() as session:
        async with session.get(url, params=params) as resp:
            return await resp.json()


async def build_weather_text():
    data = await get_weather()
    cur = data["current"]
    daily = data["daily"]
    temp = cur["temperature_2m"]
    desc = WEATHER_CODES.get(cur["weather_code"], f"Код {cur['weather_code']}")
    t_max = daily["temperature_2m_max"][0]
    t_min = daily["temperature_2m_min"][0]
    d_desc = WEATHER_CODES.get(daily["weather_code"][0], "")
    route_url = make_route_url(DEFAULT_START_COORDS, DEFAULT_DEST_COORDS)
    point_url = make_point_url(DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)
    return (
        f"📍 <b>{DEFAULT_DEST_NAME}</b>\n"
        f"🌡 Сейчас: <b>{temp}°C</b>, {desc}\n"
        f"📅 Днём: от <b>{t_min}°C</b> до <b>{t_max}°C</b>, {d_desc}\n"
        f"🗺 <a href=\"{route_url}\">Маршрут из Бутово (пробки)</a> · "
        f"<a href=\"{point_url}\">Точка на карте</a>"
    )


@dp.message(Command("weather"))
async def cmd_weather(message: Message):
    try:
        await message.answer(await build_weather_text())
    except Exception as e:
        log.error(f"weather cmd error: {e}")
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
            await callback.message.answer(await build_weather_text())
        except Exception:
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
    try:
        await send_banya_poll(chat_id, intro="🧖‍♂️ Завтра баня! Кто идёт?")
    except Exception as e:
        log.error(f"poll job error: {e}")


async def job_thursday():
    chat_id = read_chat_id()
    if not chat_id:
        return
    try:
        weather_text = await build_weather_text()
        row = db.get_next_banya()
        if row:
            _, date, tm, place, notes, start_place, start_coords, dest_coords = row
            dest_coords = dest_coords or resolve_dest_coords(place, notes) or DEFAULT_DEST_COORDS
            start_coords = start_coords or DEFAULT_START_COORDS
            start_place = start_place or DEFAULT_START_NAME
            route_line = (
                f"🚉 Старт: <b>{start_place}</b> → <b>{place}</b>\n"
                f"🗺 <a href=\"{make_route_url(start_coords, dest_coords)}\">Маршрут с пробками</a>\n"
                f"📍 <a href=\"{make_point_url(dest_coords, place)}\">Точка на карте</a>\n\n"
            )
            kb = banya_keyboard(dest_coords, start_coords, place)
        else:
            route_line = (
                f"🗺 <a href=\"{make_route_url(DEFAULT_START_COORDS, DEFAULT_DEST_COORDS)}\">Маршрут из Бутово с пробками</a>\n"
                f"📍 <a href=\"{make_point_url(DEFAULT_DEST_COORDS, DEFAULT_DEST_NAME)}\">Точка на карте</a>\n\n"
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
    except Exception as e:
        log.error(f"weather job error: {e}")
        await bot.send_message(chat_id, "🧖‍♂️ Сегодня баня! Но погоду узнать не удалось.")


async def job_evening_report():
    chat_id = read_chat_id()
    if not chat_id:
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
    except Exception as e:
        log.error(f"evening report error: {e}")


async def job_daily_tip():
    chat_id = read_chat_id()
    if not chat_id:
        return
    try:
        if db.get_quotes_count() > 0 and random.random() < 0.35:
            author, qtext = db.get_random_quote()
            msg = f"🧖‍♂️ <b>Утренняя мудрость из «Книги пара»:</b>\n\n«<i>{qtext}</i>»\n— <b>{author}</b>"
        else:
            msg = "🧖‍♂️ <b>Утренняя банная мудрость:</b>\n\n" + random.choice(TIPS)
        await bot.send_message(chat_id, msg)
    except Exception as e:
        log.error(f"daily tip error: {e}")


async def job_msg(text: str):
    chat_id = read_chat_id()
    if not chat_id:
        return
    try:
        await bot.send_message(chat_id, text)
    except Exception as e:
        log.error(f"msg job error: {e}")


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
    scheduler.start()


@dp.message()
async def handle_any_message(message: Message):
    global LAST_TIP_TS
    if not message.text or message.text.startswith("/"):
        return

    key = (message.chat.id, message.from_user.id)
    if key in FORM_STATES:
        await handle_form_text(message, FORM_STATES[key])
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
