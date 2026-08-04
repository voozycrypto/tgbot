"""
Telegram-бот «Трансформационная игра» — Андрей Лопатнюк / Академия Духовной Психологии

Новая логика:
  1) /start -> приветствие -> инструкция по оплате (реквизиты) -> пользователь
     присылает СКРИНШОТ ЧЕКА (фото) вместо оплаты через Telegram-инвойс.
  2) Бот прогоняет скриншот через OCR (распознавание текста на картинке),
     чтобы вытащить сумму/ключевые слова, и пересылает чек админу с кнопками
     «Подтвердить» / «Отклонить». Игрок открывается только после подтверждения
     администратором (OCR подсказывает админу, но НЕ подтверждает оплату
     автоматически — скриншот легко подделать, финальное решение за человеком).
  3) После подтверждения оплаты открывается Шаг 1 — видео (файл добавляется
     позже, см. VIDEO_LEVEL1_PATH в .env).
  4) Перед Шагом 2 — обязательная проверка подписки на канал (REQUIRED_CHANNEL).
  5) Шаг 3 — финальный.

Прогресс и статус оплаты каждого пользователя хранится в sqlite (bot.db).
"""

import io
import logging
import os
import re
import sqlite3
from dataclasses import dataclass

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")  # твой личный chat_id — сюда придут чеки на проверку

# Текст с реквизитами для оплаты — покажется пользователю вместо кнопки Stars.
# Отредактируй под свои реальные реквизиты (карта / СБП / телефон и т.д.)
PAYMENT_INSTRUCTIONS = os.getenv(
    "PAYMENT_INSTRUCTIONS",
    "Переведи 990 руб. любым удобным способом:\n\n"
    "💳 Карта: 0000 0000 0000 0000\n"
    "📱 СБП (по номеру телефона): +7 000 000-00-00\n\n"
    "После оплаты пришли сюда СКРИНШОТ ЧЕКА (просто отправь фото в этот чат).",
)
# Используется для простой эвристики OCR — что искать на чеке.
PAYMENT_AMOUNT_HINT = os.getenv("PAYMENT_AMOUNT_HINT", "990")

# Канал/группа, подписка на который обязательна перед Шагом 2.
# Формат: "@username_канала" (канал должен быть публичным),
# и бот должен быть добавлен в этот канал как администратор,
# иначе Telegram не даст боту проверять подписчиков.
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "@your_channel")

# Путь к видеофайлу Шага 1. Пока файла нет — бот пришлёт текст-заглушку.
VIDEO_LEVEL1_PATH = os.getenv("VIDEO_LEVEL1_PATH", "")

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

DB_PATH = os.path.join(os.path.dirname(__file__), "bot.db")

# Пытаемся подключить OCR. Если библиотеки не установлены — бот всё равно
# работает, просто без автоматического распознавания текста на чеке
# (админ смотрит на фото чека глазами и жмёт «Подтвердить»/«Отклонить»).
try:
    import pytesseract
    from PIL import Image

    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False


# ---------------------------------------------------------------------------
# КОНТЕНТ ИГРЫ — редактируй тексты здесь
# ---------------------------------------------------------------------------

@dataclass
class Level:
    title: str
    text: str  # текст, который открывается пользователю на этом шаге


LEVELS: list[Level] = [
    Level(
        title="Шаг 1. Кто ты в игре под названием «жизнь»",
        text=(
            "🎬 <b>Шаг 1 открыт!</b>\n\n"
            "Короткое видео о каждом из нас — о твоих ролях: работа, финансы, "
            "отношения, здоровье. Посмотри его внимательно, а затем возвращайся "
            "командой /start — тебя ждёт второй шаг."
        ),
    ),
    Level(
        title="Шаг 2. Отключи негативные мысли",
        text=(
            "🧘 <b>Шаг 2 открыт!</b>\n\n"
            "Вот техника отключения негативных мыслей: [ТЕКСТ ТЕХНИКИ / ССЫЛКА]\n\n"
            "Выполни её не спеша, а затем возвращайся командой /start — "
            "тебя ждёт финальный шаг."
        ),
    ),
    Level(
        title="Шаг 3. Пойми, чего ты хочешь",
        text=(
            "🎯 <b>Шаг 3 открыт!</b>\n\n"
            "Финальная практика: [ТЕКСТ ПРАКТИКИ / ССЫЛКА]\n\n"
            "Поздравляю — ты прошёл всю игру! 🙏"
        ),
    ),
]


# ---------------------------------------------------------------------------
# БАЗА ДАННЫХ (sqlite)
# ---------------------------------------------------------------------------
# payment_status: 'none' -> 'pending' (чек отправлен, ждём админа) -> 'confirmed' / 'none' (если отклонили)
# unlocked_level: сколько шагов уже открыто (0..3)

def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            payment_status TEXT NOT NULL DEFAULT 'none',
            unlocked_level INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    return conn


def get_or_create_user(user_id: int, username: str, first_name: str) -> sqlite3.Row:
    conn = db_connect()
    conn.row_factory = sqlite3.Row
    cur = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users (user_id, username, first_name) VALUES (?, ?, ?)",
            (user_id, username, first_name),
        )
        conn.commit()
        cur = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
    conn.close()
    return row


def set_payment_status(user_id: int, status: str) -> None:
    conn = db_connect()
    conn.execute("UPDATE users SET payment_status = ? WHERE user_id = ?", (status, user_id))
    conn.commit()
    conn.close()


def set_unlocked_level(user_id: int, level_index: int) -> None:
    conn = db_connect()
    conn.execute(
        "UPDATE users SET unlocked_level = ? WHERE user_id = ? AND unlocked_level < ?",
        (level_index, user_id, level_index),
    )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# OCR ЧЕКА
# ---------------------------------------------------------------------------

def ocr_receipt(image_bytes: bytes) -> str:
    """Распознаёт текст на скриншоте чека. Возвращает пустую строку, если
    OCR недоступен или ничего не удалось прочитать."""
    if not OCR_AVAILABLE:
        return ""
    try:
        image = Image.open(io.BytesIO(image_bytes))
        return pytesseract.image_to_string(image, lang="rus+eng")
    except Exception:
        logger.exception("Ошибка OCR при разборе чека")
        return ""


def looks_like_receipt(ocr_text: str) -> tuple[bool, str]:
    """Простая эвристика: похоже ли распознанное на чек об оплате.
    Возвращает (похоже_ли, короткая_подсказка_для_админа)."""
    if not ocr_text.strip():
        return False, "OCR не смог прочитать текст (или не установлен)"

    text_lower = ocr_text.lower()
    keywords = ["оплат", "перевод", "чек", "квитанц", "успешно", "paid", "receipt", "transfer"]
    has_keyword = any(k in text_lower for k in keywords)

    amount_found = PAYMENT_AMOUNT_HINT in re.sub(r"[^0-9]", " ", ocr_text)

    if has_keyword and amount_found:
        return True, f"✅ Похоже на чек, сумма «{PAYMENT_AMOUNT_HINT}» найдена"
    if has_keyword:
        return True, "⚠️ Похоже на чек, но нужная сумма не найдена — проверь вручную"
    if amount_found:
        return True, f"⚠️ Сумма «{PAYMENT_AMOUNT_HINT}» найдена, но не похоже на чек — проверь вручную"
    return False, "❌ Не похоже на чек об оплате — проверь вручную"


# ---------------------------------------------------------------------------
# ХЕЛПЕРЫ ДЛЯ СООБЩЕНИЙ
# ---------------------------------------------------------------------------

async def send_payment_prompt(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "Чтобы начать игру, нужно произвести оплату:\n\n"
            f"{PAYMENT_INSTRUCTIONS}"
        ),
    )


async def send_pending_notice(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    await context.bot.send_message(
        chat_id=chat_id,
        text="⏳ Твой чек уже отправлен на проверку. Как только админ подтвердит оплату, я пришлю первый шаг.",
    )


async def deliver_level1(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    level = LEVELS[0]
    if VIDEO_LEVEL1_PATH and os.path.exists(VIDEO_LEVEL1_PATH):
        with open(VIDEO_LEVEL1_PATH, "rb") as video_file:
            await context.bot.send_video(
                chat_id=chat_id,
                video=video_file,
                caption=level.text,
                parse_mode="HTML",
            )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=level.text + "\n\n(видео скоро будет добавлено)",
            parse_mode="HTML",
        )
    set_unlocked_level(chat_id, 1)


def subscribe_keyboard() -> InlineKeyboardMarkup:
    channel_url = f"https://t.me/{REQUIRED_CHANNEL.lstrip('@')}"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📢 Подписаться на канал", url=channel_url)],
            [InlineKeyboardButton("✅ Я подписался", callback_data="check_sub")],
        ]
    )


async def send_subscribe_prompt(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "Перед вторым шагом нужно подписаться на наш канал 👇\n\n"
            "Подпишись и нажми «Я подписался»."
        ),
        reply_markup=subscribe_keyboard(),
    )


async def is_subscribed(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    try:
        member = await context.bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
        return member.status in (
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        )
    except Exception:
        logger.exception("Не удалось проверить подписку (бот админ канала?)")
        return False


async def deliver_level(context: ContextTypes.DEFAULT_TYPE, chat_id: int, index: int):
    level = LEVELS[index]
    await context.bot.send_message(chat_id=chat_id, text=level.text, parse_mode="HTML")
    set_unlocked_level(chat_id, index + 1)


async def send_finished_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    await context.bot.send_message(
        chat_id=chat_id,
        text=(
            "🙏 Ты прошёл все шаги игры целиком!\n\n"
            "Если хочешь пойти глубже — напиши сюда, и мы обсудим "
            "индивидуальную консультацию с Андреем."
        ),
    )


# ---------------------------------------------------------------------------
# ОСНОВНОЙ ПОТОК ПОЛЬЗОВАТЕЛЯ
# ---------------------------------------------------------------------------

async def advance_user(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int):
    """Смотрит на статус пользователя и показывает то, что положено на этом этапе."""
    row = get_or_create_user(user_id, "", "")

    if row["payment_status"] == "none":
        await send_payment_prompt(context, chat_id)
        return

    if row["payment_status"] == "pending":
        await send_pending_notice(context, chat_id)
        return

    # payment_status == "confirmed"
    unlocked = row["unlocked_level"]

    if unlocked < 1:
        await deliver_level1(context, chat_id)
        return

    if unlocked == 1:
        if await is_subscribed(context, user_id):
            await deliver_level(context, chat_id, 1)
        else:
            await send_subscribe_prompt(context, chat_id)
        return

    if unlocked == 2:
        await deliver_level(context, chat_id, 2)
        return

    await send_finished_message(context, chat_id)


# ---------------------------------------------------------------------------
# ХЕНДЛЕРЫ
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    get_or_create_user(user.id, user.username or "", user.first_name or "")

    await update.message.reply_text(
        "Привет! Я — бот трансформационной игры Андрея Лопатнюка, "
        "основателя Академии Духовной Психологии. 🙏\n\n"
        "Всего 3 простых шага — и ты поймёшь, как помочь себе быстро и просто "
        "в работе, финансах, отношениях и здоровье."
    )

    await advance_user(context, update.effective_chat.id, user.id)


async def progress(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    row = get_or_create_user(user.id, user.username or "", user.first_name or "")
    status_map = {
        "none": "оплата не произведена",
        "pending": "чек отправлен, ждём подтверждения",
        "confirmed": "оплата подтверждена",
    }
    await update.message.reply_text(
        f"Статус оплаты: {status_map.get(row['payment_status'], row['payment_status'])}\n"
        f"Пройдено шагов: {row['unlocked_level']} из {len(LEVELS)}."
    )


async def on_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Пользователь прислал фото — считаем это скриншотом чека об оплате."""
    user = update.effective_user
    chat_id = update.effective_chat.id
    row = get_or_create_user(user.id, user.username or "", user.first_name or "")

    if row["payment_status"] == "confirmed":
        # Оплата уже подтверждена — фото не нужно, просто подсказываем команду.
        await update.message.reply_text("Оплата уже подтверждена. Напиши /start, чтобы продолжить игру.")
        return

    if row["payment_status"] == "pending":
        await update.message.reply_text("Чек уже отправлен и ждёт проверки админом. Немного терпения 🙏")
        return

    if not ADMIN_CHAT_ID:
        await update.message.reply_text(
            "⚠️ Приём чеков временно недоступен (не настроен ADMIN_CHAT_ID у бота). "
            "Напиши администратору напрямую."
        )
        return

    # Берём самое большое по размеру фото из присланных вариантов
    photo = update.message.photo[-1]
    tg_file = await photo.get_file()
    file_bytes = await tg_file.download_as_bytearray()

    ocr_text = ocr_receipt(bytes(file_bytes))
    looks_ok, hint = looks_like_receipt(ocr_text)

    set_payment_status(user.id, "pending")

    caption = (
        f"🧾 Новый чек на проверку\n"
        f"Пользователь: @{user.username or '—'} ({user.first_name}), id {user.id}\n"
        f"OCR: {hint}"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Подтвердить", callback_data=f"approve_pay:{user.id}"),
                InlineKeyboardButton("❌ Отклонить", callback_data=f"reject_pay:{user.id}"),
            ]
        ]
    )
    await context.bot.send_photo(
        chat_id=int(ADMIN_CHAT_ID),
        photo=photo.file_id,
        caption=caption,
        reply_markup=keyboard,
    )

    await update.message.reply_text(
        "📸 Чек получен и отправлен на проверку. Как только админ подтвердит оплату, "
        "я сразу пришлю первый шаг игры."
    )


async def on_admin_decision(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not ADMIN_CHAT_ID or query.from_user.id != int(ADMIN_CHAT_ID):
        await query.answer("Только админ может подтверждать оплату.", show_alert=True)
        return

    action, user_id_str = query.data.split(":")
    target_user_id = int(user_id_str)

    if action == "approve_pay":
        set_payment_status(target_user_id, "confirmed")
        await query.edit_message_caption(caption=(query.message.caption or "") + "\n\n✅ Подтверждено")
        await deliver_level1(context, target_user_id)
    else:
        set_payment_status(target_user_id, "none")
        await query.edit_message_caption(caption=(query.message.caption or "") + "\n\n❌ Отклонено")
        await context.bot.send_message(
            chat_id=target_user_id,
            text="❌ Чек не подтверждён. Проверь оплату и пришли новый скриншот, либо напиши /start для реквизитов.",
        )


async def on_check_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id

    if await is_subscribed(context, user_id):
        await query.edit_message_text("✅ Подписка найдена! Открываю Шаг 2...")
        await deliver_level(context, query.message.chat_id, 1)
    else:
        await query.answer("Пока не вижу подписку. Подпишись на канал и попробуй снова.", show_alert=True)


async def on_unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Не понял команду 🙂 Напиши /start, чтобы начать или продолжить игру."
    )


# ---------------------------------------------------------------------------
# ЗАПУСК
# ---------------------------------------------------------------------------

def main():
    if not BOT_TOKEN:
        raise RuntimeError(
            "Не найден BOT_TOKEN. Скопируй env.example в .env и вставь токен от @BotFather."
        )

    if not OCR_AVAILABLE:
        logger.warning(
            "pytesseract/Pillow не установлены (или не найден tesseract-ocr в системе) — "
            "чеки будут пересылаться админу БЕЗ автоматического распознавания текста."
        )

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("progress", progress))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(CallbackQueryHandler(on_admin_decision, pattern=r"^(approve_pay|reject_pay):\d+$"))
    app.add_handler(CallbackQueryHandler(on_check_subscription, pattern=r"^check_sub$"))
    app.add_handler(MessageHandler(filters.COMMAND, on_unknown))

    logger.info("Бот запущен, жду сообщений...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
