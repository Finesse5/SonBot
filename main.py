import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
load_dotenv()

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("Не найден BOT_TOKEN в переменных окружения")

# ---- Sleep logic настройки ----
CYCLE_MINUTES = 90
CYCLES = [3, 4, 5, 6]
RECOMMENDED_CYCLE = 5

DEFAULT_LATENCY = 15
DEFAULT_TZ_OFFSET = 6  # Омск UTC+6

# ---- SQLite ----
DB_PATH = "sleep_bot.db"


def db_connect() -> sqlite3.Connection:
    # check_same_thread=False — чтобы SQLite не ругался на разные потоки.
    # Для aiogram + polling обычно ок.
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


conn = db_connect()


def init_db():
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            latency_min INTEGER NOT NULL,
            tz_offset_h INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def ensure_user_row(user_id: int):
    # Если записи нет — создаём с дефолтами
    row = conn.execute("SELECT user_id FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO user_settings (user_id, latency_min, tz_offset_h, updated_at) VALUES (?, ?, ?, ?)",
            (user_id, DEFAULT_LATENCY, DEFAULT_TZ_OFFSET, datetime.utcnow().isoformat()),
        )
        conn.commit()


def get_latency(user_id: int) -> int:
    ensure_user_row(user_id)
    row = conn.execute(
        "SELECT latency_min FROM user_settings WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(row["latency_min"]) if row else DEFAULT_LATENCY


def set_latency(user_id: int, value: int):
    ensure_user_row(user_id)
    conn.execute(
        "UPDATE user_settings SET latency_min = ?, updated_at = ? WHERE user_id = ?",
        (value, datetime.utcnow().isoformat(), user_id),
    )
    conn.commit()


def get_tz_offset(user_id: int) -> int:
    ensure_user_row(user_id)
    row = conn.execute(
        "SELECT tz_offset_h FROM user_settings WHERE user_id = ?", (user_id,)
    ).fetchone()
    return int(row["tz_offset_h"]) if row else DEFAULT_TZ_OFFSET


def set_tz_offset(user_id: int, offset: int):
    ensure_user_row(user_id)
    conn.execute(
        "UPDATE user_settings SET tz_offset_h = ?, updated_at = ? WHERE user_id = ?",
        (offset, datetime.utcnow().isoformat(), user_id),
    )
    conn.commit()


# ---- aiogram ----
dp = Dispatcher()


class SleepStates(StatesGroup):
    WAIT_WAKE_TIME = State()


# ---- helpers ----
def get_tz(user_id: int) -> timezone:
    offset = get_tz_offset(user_id)
    return timezone(timedelta(hours=offset))


def now_local(user_id: int) -> datetime:
    return datetime.now(tz=get_tz(user_id))


def fmt_time(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def parse_hhmm(text: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text or "")
    if not m:
        return None
    h = int(m.group(1))
    minute = int(m.group(2))
    if not (0 <= h <= 23 and 0 <= minute <= 59):
        return None
    return h, minute


def best_wake_times_from_bedtime(bedtime: datetime, latency_min: int) -> list[tuple[int, datetime]]:
    base = bedtime + timedelta(minutes=latency_min)
    return [(n, base + timedelta(minutes=CYCLE_MINUTES * n)) for n in CYCLES]


def best_bedtimes_from_waketime(waketime: datetime, latency_min: int) -> list[tuple[int, datetime]]:
    return [(n, waketime - timedelta(minutes=CYCLE_MINUTES * n + latency_min)) for n in CYCLES]


def build_lines(items: list[tuple[int, datetime]], mode: str) -> list[str]:
    # mode: "wake" or "bed"
    lines = []
    for n, dt in items:
        hours = (CYCLE_MINUTES * n) / 60
        badge = " ⭐" if n == RECOMMENDED_CYCLE else ""
        warn = " (мало сна)" if n == 3 else ""
        prefix = "• <b>" + fmt_time(dt) + "</b>"
        tail = f" — {n} циклов (~{hours:g} ч){badge}{warn}"
        lines.append(prefix + tail)
    return lines


# ---- keyboards ----
def main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛌 Я ложусь сейчас", callback_data="sleep_now")],
        [InlineKeyboardButton(text="⏰ Хочу проснуться в...", callback_data="wake_at")],
        [InlineKeyboardButton(text="⚡ Быстрый сон (через...)", callback_data="quick_sleep")],
        [InlineKeyboardButton(text="🧠 Настройки", callback_data="settings")],
        [InlineKeyboardButton(text="⚙️ Как это работает?", callback_data="help")],
    ])


def settings_kb(user_id: int) -> InlineKeyboardMarkup:
    lat = get_latency(user_id)
    tz_off = get_tz_offset(user_id)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"😴 Засыпание: {lat} мин", callback_data="lat_menu")],
        [InlineKeyboardButton(text=f"🌍 Таймзона: UTC{tz_off:+d}", callback_data="tz_menu")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")],
    ])


def latency_kb(user_id: int) -> InlineKeyboardMarkup:
    current = get_latency(user_id)
    options = [10, 15, 20, 30]
    row = []
    for v in options:
        mark = "✅ " if v == current else ""
        row.append(InlineKeyboardButton(text=f"{mark}{v} мин", callback_data=f"lat_set:{v}"))
    return InlineKeyboardMarkup(inline_keyboard=[
        row,
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="settings")]
    ])


def tz_kb(user_id: int) -> InlineKeyboardMarkup:
    current = get_tz_offset(user_id)
    options = [0, 3, 5, 6, 7]
    row = []
    for off in options:
        mark = "✅ " if off == current else ""
        row.append(InlineKeyboardButton(text=f"{mark}UTC{off:+d}", callback_data=f"tz_set:{off}"))
    return InlineKeyboardMarkup(inline_keyboard=[
        row,
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="settings")]
    ])


def quick_sleep_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="6 ч", callback_data="quick:360"),
            InlineKeyboardButton(text="7.5 ч", callback_data="quick:450"),
            InlineKeyboardButton(text="9 ч", callback_data="quick:540"),
        ],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]
    ])



# ---- handlers ----
@dp.message(CommandStart())
async def start(message: Message):
    init_db()
    ensure_user_row(message.from_user.id)
    await message.answer(
        "Привет! Я помогу подобрать время сна по циклам 💤\n\nВыбирай режим:",
        reply_markup=main_kb()
    )


@dp.callback_query(F.data == "back")
async def back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.answer("Окей 🙂", reply_markup=main_kb())
    await call.answer()


@dp.callback_query(F.data == "help")
async def help_cb(call: CallbackQuery):
    await call.message.answer(
        "Как я считаю:\n"
        f"• 1 цикл сна ≈ <b>{CYCLE_MINUTES} минут</b>\n"
        "• лучше вставать на границе циклов — так обычно легче проснуться\n"
        "• ⭐ часто комфортный вариант — <b>5 циклов (~7.5 часов)</b>\n\n"
        "Я учитываю время на засыпание и таймзону (в настройках).",
        parse_mode="HTML"
    )
    await call.answer()


@dp.callback_query(F.data == "settings")
async def settings_menu(call: CallbackQuery):
    user_id = call.from_user.id
    ensure_user_row(user_id)
    await call.message.answer("🧠 Настройки:", reply_markup=settings_kb(user_id))
    await call.answer()


@dp.callback_query(F.data == "lat_menu")
async def lat_menu(call: CallbackQuery):
    user_id = call.from_user.id
    await call.message.answer("😴 Сколько обычно уходит на засыпание?", reply_markup=latency_kb(user_id))
    await call.answer()


@dp.callback_query(F.data.startswith("lat_set:"))
async def lat_set(call: CallbackQuery):
    user_id = call.from_user.id
    value = int(call.data.split(":")[1])
    set_latency(user_id, value)
    await call.message.answer(f"Готово! Засыпание: <b>{value} мин</b> ✅", parse_mode="HTML",
                              reply_markup=settings_kb(user_id))
    await call.answer()


@dp.callback_query(F.data == "tz_menu")
async def tz_menu(call: CallbackQuery):
    user_id = call.from_user.id
    await call.message.answer("🌍 Выбери таймзону (UTC):", reply_markup=tz_kb(user_id))
    await call.answer()


@dp.callback_query(F.data.startswith("tz_set:"))
async def tz_set(call: CallbackQuery):
    user_id = call.from_user.id
    offset = int(call.data.split(":")[1])
    set_tz_offset(user_id, offset)
    await call.message.answer(f"Готово! Таймзона: <b>UTC{offset:+d}</b> ✅", parse_mode="HTML",
                              reply_markup=settings_kb(user_id))
    await call.answer()


@dp.callback_query(F.data == "quick_sleep")
async def quick_sleep(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.answer("⚡ Выбери, через сколько хочешь проснуться:", reply_markup=quick_sleep_kb())
    await call.answer()


@dp.callback_query(F.data.startswith("quick:"))
async def quick_calc(call: CallbackQuery):
    user_id = call.from_user.id
    minutes = int(call.data.split(":")[1])
    wake = now_local(user_id) + timedelta(minutes=minutes)

    lat = get_latency(user_id)
    await call.message.answer(
        "⚡ Если лечь <b>сейчас</b>, подъём будет примерно в:\n"
        f"• <b>{fmt_time(wake)}</b>\n\n"
        f"<i>Подсказка: у тебя засыпание ~{lat} мин (можно поменять в настройках).</i>",
        parse_mode="HTML",
        reply_markup=main_kb()
    )
    await call.answer()


@dp.callback_query(F.data == "sleep_now")
async def sleep_now(call: CallbackQuery, state: FSMContext):
    await state.clear()
    user_id = call.from_user.id

    bedtime = now_local(user_id)
    lat = get_latency(user_id)
    items = best_wake_times_from_bedtime(bedtime, lat)

    lines = [
        "🛌 Если лечь <b>сейчас</b>, попробуй встать в один из вариантов:",
        f"<i>(засыпание ~{lat} мин, цикл {CYCLE_MINUTES} мин)</i>\n",
        *build_lines(items, mode="wake")
    ]
    await call.message.answer("\n".join(lines), parse_mode="HTML", reply_markup=main_kb())
    await call.answer()


@dp.callback_query(F.data == "wake_at")
async def wake_at_prompt(call: CallbackQuery, state: FSMContext):
    await state.set_state(SleepStates.WAIT_WAKE_TIME)
    await call.message.answer(
        "⏰ Напиши время, когда хочешь проснуться (формат <b>HH:MM</b>, например 07:30).",
        parse_mode="HTML"
    )
    await call.answer()


@dp.message(SleepStates.WAIT_WAKE_TIME)
async def handle_wake_time(message: Message, state: FSMContext):
    user_id = message.from_user.id
    parsed = parse_hhmm(message.text)
    if not parsed:
        await message.answer("Не понял время 😅 Напиши в формате <b>HH:MM</b> (например 07:30).", parse_mode="HTML")
        return

    await state.clear()

    h, m = parsed
    now = now_local(user_id)
    waketime = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if waketime <= now:
        waketime += timedelta(days=1)

    lat = get_latency(user_id)
    items = best_bedtimes_from_waketime(waketime, lat)

    lines = [
        f"⏰ Чтобы проснуться в <b>{fmt_time(waketime)}</b>, попробуй лечь в одно из времён:",
        f"<i>(засыпание ~{lat} мин, цикл {CYCLE_MINUTES} мин)</i>\n",
        *build_lines(items, mode="bed")
    ]
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=main_kb())


@dp.message()
async def fallback(message: Message):
    await message.answer("Я могу посчитать сон по циклам 💤 Выбирай кнопку ниже:", reply_markup=main_kb())


async def main():
    init_db()
    bot = Bot(BOT_TOKEN)
    await dp.start_polling(bot)


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
