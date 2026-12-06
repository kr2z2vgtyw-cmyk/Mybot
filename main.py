import asyncio
import html
import io
import imaplib
import json
import logging
import os
import re
import socket
import time
from datetime import timezone
from email import message_from_bytes, policy
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    BusinessConnection,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = os.getenv("OWNER_ID", "").strip()
YANDEX_EMAIL = os.getenv("YANDEX_EMAIL", "").strip()
YANDEX_APP_PASSWORD = os.getenv("YANDEX_APP_PASSWORD", "").strip()
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "60"))

IMAP_HOST = "imap.yandex.ru"
IMAP_PORT = 993
MAX_LEN = 4000  # лимит Telegram 4096 символов


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def build_text(subject: str, sender: str, body: str, files: list) -> str:
    text = f"📧 <b>{html.escape(subject)}</b>\nОт: {html.escape(sender)}"
    if body:
        text += f"\n\n{html.escape(body)}"
    if files:
        text += "\n\n📎 Вложения: " + html.escape(", ".join(files))
    return text


def format_message(raw: bytes) -> str:
    msg = message_from_bytes(raw, policy=policy.default)
    subject = str(msg["Subject"] or "(без темы)")
    sender = str(msg["From"] or "неизвестно")

    body = ""
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is not None:
        try:
            content = part.get_content()
        except Exception:
            content = ""
        if part.get_content_type() == "text/html":
            body = html_to_text(content)
        else:
            body = content.strip()

    files = [p.get_filename() or "файл" for p in msg.iter_attachments()]

    text = build_text(subject, sender, body, files)
    while len(text) > MAX_LEN and body:
        body = body[: len(body) * 3 // 4].rstrip() + "…"
        text = build_text(subject, sender, body, files)
    return text[:MAX_LEN]


class IMAP4_SSL_IPv4(imaplib.IMAP4_SSL):
    """IMAP-подключение только по IPv4 (на части хостингов IPv6 недоступен: Errno 101)."""

    def _create_socket(self, timeout=None):
        sock = None
        last_error = None
        for af, socktype, proto, _, sa in socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        ):
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(timeout or 30)
                sock.connect(sa)
                break
            except OSError as e:
                last_error = e
                if sock:
                    sock.close()
                sock = None
        if sock is None:
            raise last_error or OSError("Не удалось подключиться к почтовому серверу")
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


def connect() -> imaplib.IMAP4_SSL:
    m = IMAP4_SSL_IPv4(IMAP_HOST, IMAP_PORT)
    m.login(YANDEX_EMAIL, YANDEX_APP_PASSWORD)
    m.select("INBOX", readonly=True)
    return m


def get_max_uid() -> int:
    m = connect()
    try:
        _, data = m.uid("search", None, "ALL")
        uids = data[0].split()
        return int(uids[-1]) if uids else 0
    finally:
        try:
            m.logout()
        except Exception:
            pass


def fetch_new(last_uid: int) -> list:
    m = connect()
    try:
        _, data = m.uid("search", None, f"UID {last_uid + 1}:*")
        uids = sorted(int(u) for u in data[0].split() if int(u) > last_uid)
        result = []
        for uid in uids:
            _, msg_data = m.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((x[1] for x in msg_data if isinstance(x, tuple)), None)
            if raw:
                result.append((uid, format_message(raw)))
        return result
    finally:
        try:
            m.logout()
        except Exception:
            pass


async def mail_loop(bot: Bot) -> None:
    last_uid = None
    while last_uid is None:
        try:
            last_uid = await asyncio.to_thread(get_max_uid)
        except Exception:
            logging.exception("Не удалось подключиться к почте, повтор через 30 сек")
            await asyncio.sleep(30)

    try:
        await bot.send_message(int(OWNER_ID), "✅ Слежу за почтой. Новые письма будут приходить сюда.")
    except Exception:
        logging.exception("Не удалось отправить стартовое сообщение")

    while True:
        await asyncio.sleep(POLL_SECONDS)
        try:
            items = await asyncio.to_thread(fetch_new, last_uid)
            for uid, text in items:
                await bot.send_message(int(OWNER_ID), text)
                last_uid = uid
        except Exception:
            logging.exception("Ошибка при проверке почты")


# ---------------------------------------------------------------------------
# Запись переписок через Telegram Business («Чат-боты» в настройках Telegram)
# ---------------------------------------------------------------------------

DATA_DIR = os.getenv("DATA_DIR", "data")
CHATS_DIR = os.path.join(DATA_DIR, "chats")
TEMP_MEDIA_DIR = os.path.join(DATA_DIR, "temp_media")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
IGNORE_CHAT_IDS = {777000}  # служебный аккаунт Telegram
MAX_PENDING = 200  # сколько сообщений помнить, пока вы не ответили на вопрос

try:
    LOCAL_TZ = ZoneInfo(os.getenv("TZ", "Europe/Moscow"))
except Exception:
    LOCAL_TZ = timezone.utc

os.makedirs(CHATS_DIR, exist_ok=True)
os.makedirs(TEMP_MEDIA_DIR, exist_ok=True)

LABELS = {
    "photo": "[фото]",
    "video": "[видео]",
    "voice": "[голосовое]",
    "video_note": "[кружок]",
    "audio": "[аудио]",
    "document": "[файл]",
    "sticker": "[стикер]",
    "animation": "[гифка]",
    "contact": "[контакт]",
    "location": "[геолокация]",
    "venue": "[место]",
    "poll": "[опрос]",
}


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("chats", {})
        return data
    except Exception:
        return {"chats": {}}


state = load_state()  # chats: {chat_id: {name, username, status: pending|on|off, file}}
pending: dict = {}  # chat_id -> строки, пока владелец не ответил «да/нет»
conn_cache: dict = {}  # business_connection_id -> принадлежит ли владельцу


def save_state() -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def make_filename(name: str, chat_id: str) -> str:
    safe = re.sub(r"[^\w\-]+", "_", name or "", flags=re.UNICODE).strip("_")[:40] or "chat"
    return f"{safe}_{chat_id}.txt"


def chat_path(chat_id: str) -> str:
    return os.path.join(CHATS_DIR, state["chats"][chat_id]["file"])


def describe(m: Message) -> str:
    ct = getattr(m.content_type, "value", m.content_type)
    text = m.text or m.caption or ""
    if ct == "text":
        return text
    label = LABELS.get(ct, f"[{ct}]")
    if ct == "document" and m.document and m.document.file_name:
        label = f"[файл: {m.document.file_name}]"
    elif ct == "sticker" and m.sticker and m.sticker.emoji:
        label = f"[стикер {m.sticker.emoji}]"
    return f"{label} {text}".strip()


def make_line(m: Message, info: dict, edited: bool = False) -> str:
    moment = (m.edit_date if edited and m.edit_date else m.date).astimezone(LOCAL_TZ)
    is_partner = m.from_user is not None and m.from_user.id == m.chat.id
    who = info["name"] if is_partner else "Я"
    mark = " (изменено)" if edited else ""
    body = describe(m).replace("\n", "\n    ")
    return f"[{moment:%d.%m.%Y %H:%M}] {who}{mark}: {body}"


def write_line(chat_id: str, line: str) -> None:
    info = state["chats"][chat_id]
    path = chat_path(chat_id)
    is_new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8") as f:
        if is_new:
            f.write(f"Переписка с {info['name']} (id {chat_id})\n\n")
        f.write(line + "\n")


def set_recording(chat_id: str, on: bool) -> None:
    state["chats"][chat_id]["status"] = "on" if on else "off"
    lines = pending.pop(chat_id, [])
    if on:
        for line in lines:
            write_line(chat_id, line)
    save_state()


def is_owner(message: Message) -> bool:
    return bool(OWNER_ID and message.from_user and str(message.from_user.id) == OWNER_ID)


async def is_owner_connection(bot: Bot, connection_id) -> bool:
    """Принимаем сообщения только из бизнес-аккаунта владельца бота."""
    if not connection_id or not OWNER_ID:
        return False
    if connection_id in conn_cache:
        return conn_cache[connection_id]
    try:
        conn = await bot.get_business_connection(connection_id)
    except Exception:
        logging.exception("Не удалось получить бизнес-подключение")
        return False
    ok = str(conn.user.id) == OWNER_ID
    conn_cache[connection_id] = ok
    return ok


async def send_and_delete(bot: Bot, chat_id: str) -> str:
    """Отправляет файл переписки владельцу и после успешной отправки удаляет его с сервера.

    Возвращает: "ok", "none" (файла нет) или "error" (файл остался на сервере).
    """
    info = state["chats"].get(chat_id)
    if info is None:
        return "none"
    path = chat_path(chat_id)
    if not os.path.exists(path):
        return "none"

    # Переименовываем, чтобы новые сообщения во время отправки не потерялись:
    # они попадут в новый файл.
    tmp = path + ".sending"
    os.replace(path, tmp)
    try:
        await bot.send_document(int(OWNER_ID), FSInputFile(tmp, filename=info["file"]))
    except Exception:
        logging.exception("Не удалось отправить файл переписки")
        # возвращаем файл на место вместе с сообщениями, пришедшими за это время
        try:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    extra = f.read()
                if extra.startswith("Переписка с"):
                    extra = extra.split("\n\n", 1)[-1]
                with open(tmp, "a", encoding="utf-8") as f:
                    f.write(extra)
            os.replace(tmp, path)
        except Exception:
            logging.exception("Не удалось вернуть файл на место")
        return "error"

    os.remove(tmp)
    return "ok"


async def download_chat(bot: Bot, chat_id: str) -> None:
    result = await send_and_delete(bot, chat_id)
    name = html.escape(state["chats"][chat_id]["name"]) if chat_id in state["chats"] else chat_id
    if result == "ok":
        text = (
            f"✅ Файл переписки с <b>{name}</b> отправлен и удалён с сервера.\n"
            "Если запись включена, новые сообщения пойдут в новый файл."
        )
    elif result == "none":
        text = f"Файла переписки с <b>{name}</b> пока нет: сообщения ещё не записаны."
    else:
        text = "⚠️ Не удалось отправить файл. Он остался на сервере, попробуйте ещё раз."
    await bot.send_message(int(OWNER_ID), text)


async def ask_to_record(bot: Bot, chat_id: str, info: dict) -> None:
    username = f" (@{html.escape(info['username'])})" if info.get("username") else ""
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, записывать", callback_data=f"rec:yes:{chat_id}"),
                InlineKeyboardButton(text="❌ Нет", callback_data=f"rec:no:{chat_id}"),
            ]
        ]
    )
    try:
        await bot.send_message(
            int(OWNER_ID),
            f"💬 Вам написал(а) <b>{html.escape(info['name'])}</b>{username}.\n\n"
            "Начать записывать переписку с этим человеком в текстовый файл?",
            reply_markup=kb,
        )
    except Exception:
        logging.exception("Не удалось отправить вопрос о записи")


async def handle_business_message(m: Message, bot: Bot, edited: bool) -> None:
    if not await is_owner_connection(bot, m.business_connection_id):
        return
    if m.chat.type != "private" or m.chat.id in IGNORE_CHAT_IDS:
        return

    chat_id = str(m.chat.id)
    is_partner = m.from_user is not None and m.from_user.id == m.chat.id
    info = state["chats"].get(chat_id)

    if info is None:
        # новый чат: спрашиваем один раз, когда человек написал первым
        if not is_partner or m.from_user.is_bot or edited:
            return
        name = m.chat.full_name or f"id {chat_id}"
        info = {
            "name": name,
            "username": m.chat.username or "",
            "status": "pending",
            "file": make_filename(name, chat_id),
        }
        state["chats"][chat_id] = info
        pending[chat_id] = []
        save_state()
        await ask_to_record(bot, chat_id, info)
    else:
        if is_partner:
            name = m.chat.full_name or info["name"]
            if name != info["name"]:
                info["name"] = name
                save_state()
        if info["status"] == "pending" and chat_id not in pending:
            # бот перезапускался, пока вопрос висел без ответа
            pending[chat_id] = []
            await ask_to_record(bot, chat_id, info)

    status = info["status"]
    if status == "on":
        write_line(chat_id, make_line(m, info, edited))
    elif status == "pending":
        buf = pending.setdefault(chat_id, [])
        if len(buf) < MAX_PENDING:
            buf.append(make_line(m, info, edited))
    # status == "off": ничего не пишем и больше не спрашиваем


def chats_text() -> str:
    if not state["chats"]:
        return (
            "Пока нет ни одного чата. Они появятся здесь, когда вам напишет человек "
            "(должен быть подключён Telegram Business)."
        )
    lines = ["Ваши чаты. Нажмите на кнопку, чтобы включить или выключить запись. 📥 — скачать файл (после скачивания он удалится с сервера).\n"]
    for chat_id, info in list(state["chats"].items())[-50:]:
        mark = {"on": "🔴 пишу", "off": "⚪ не пишу", "pending": "❓ ждёт ответа"}.get(info["status"], "")
        lines.append(f"• {html.escape(info['name'])} — <code>{chat_id}</code> — {mark}")
    return "\n".join(lines)


def chats_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for chat_id, info in list(state["chats"].items())[-50:]:
        title = ("⏹ Остановить" if info["status"] == "on" else "▶️ Записывать") + f": {info['name']}"
        kb.row(
            InlineKeyboardButton(text=title[:50], callback_data=f"tog:{chat_id}"),
            InlineKeyboardButton(text="📥", callback_data=f"exp:{chat_id}"),
        )
    return kb.as_markup()


def register_chat_logger(dp: Dispatcher) -> None:
    @dp.business_connection()
    async def on_business_connection(conn: BusinessConnection, bot: Bot):
        if not OWNER_ID or str(conn.user.id) != OWNER_ID:
            return
        conn_cache[conn.id] = True
        if getattr(conn, "is_enabled", True):
            text = (
                "✅ Бот подключён к вашему аккаунту Telegram Business.\n"
                "Когда вам напишет человек, я спрошу, записывать ли переписку. Список чатов: /chats"
            )
        else:
            text = "⚠️ Бот отключён от Telegram Business, запись переписок остановлена."
        await bot.send_message(int(OWNER_ID), text)

    @dp.business_message()
    async def on_business_message(m: Message, bot: Bot):
        await handle_business_message(m, bot, edited=False)

    @dp.edited_business_message()
    async def on_edited_business_message(m: Message, bot: Bot):
        await handle_business_message(m, bot, edited=True)

    @dp.callback_query(F.data.startswith("rec:"))
    async def on_rec(c: CallbackQuery):
        if str(c.from_user.id) != OWNER_ID:
            await c.answer()
            return
        _, action, chat_id = c.data.split(":", 2)
        info = state["chats"].get(chat_id)
        if info is None:
            await c.answer("Чат не найден", show_alert=True)
            return
        name = html.escape(info["name"])
        if action == "yes":
            set_recording(chat_id, True)
            text = f"✅ Записываю переписку с <b>{name}</b>.\nОстановить: /chats"
        else:
            set_recording(chat_id, False)
            text = f"🚫 Не записываю переписку с <b>{name}</b>. Больше не буду спрашивать.\nВключить вручную: /chats"
        try:
            await c.message.edit_text(text)
        except Exception:
            await c.message.answer(text)
        await c.answer()

    @dp.callback_query(F.data.startswith("tog:"))
    async def on_toggle(c: CallbackQuery):
        if str(c.from_user.id) != OWNER_ID:
            await c.answer()
            return
        chat_id = c.data.split(":", 1)[1]
        info = state["chats"].get(chat_id)
        if info is None:
            await c.answer("Чат не найден", show_alert=True)
            return
        turn_on = info["status"] != "on"
        set_recording(chat_id, turn_on)
        try:
            await c.message.edit_text(chats_text(), reply_markup=chats_keyboard())
        except Exception:
            pass
        await c.answer("Запись включена" if turn_on else "Запись выключена")

    @dp.callback_query(F.data.startswith("exp:"))
    async def on_export(c: CallbackQuery, bot: Bot):
        if str(c.from_user.id) != OWNER_ID:
            await c.answer()
            return
        chat_id = c.data.split(":", 1)[1]
        await c.answer("Отправляю файл…")
        await download_chat(bot, chat_id)

    @dp.message(Command("chats"))
    async def cmd_chats(message: Message):
        if not is_owner(message):
            return
        await message.answer(chats_text(), reply_markup=chats_keyboard() if state["chats"] else None)

    @dp.message(Command("record"))
    async def cmd_record(message: Message, command: CommandObject):
        if not is_owner(message):
            return
        arg = (command.args or "").strip()
        if not arg:
            await message.answer(
                "Выберите чат кнопкой ниже или напишите: /record ID_чата\n\n" + chats_text(),
                reply_markup=chats_keyboard() if state["chats"] else None,
            )
            return
        if not arg.isdigit():
            await message.answer("ID чата состоит из цифр. Пример: /record 123456789")
            return
        info = state["chats"].get(arg)
        if info is None:
            info = {"name": f"id {arg}", "username": "", "status": "off", "file": make_filename("", arg)}
            state["chats"][arg] = info
        set_recording(arg, True)
        await message.answer(f"✅ Запись переписки с <b>{html.escape(info['name'])}</b> включена.")

    @dp.message(Command("download"))
    async def cmd_download(message: Message, command: CommandObject, bot: Bot):
        if not is_owner(message):
            return
        arg = (command.args or "").strip()
        if arg not in state["chats"]:
            await message.answer(
                "Нажмите 📥 рядом с нужным чатом или напишите: /download ID_чата\n\n" + chats_text(),
                reply_markup=chats_keyboard() if state["chats"] else None,
            )
            return
        await download_chat(bot, arg)

    @dp.message(Command("stop"))
    async def cmd_stop(message: Message, command: CommandObject):
        if not is_owner(message):
            return
        arg = (command.args or "").strip()
        info = state["chats"].get(arg)
        if info is None:
            await message.answer("Укажите ID чата из списка /chats. Пример: /stop 123456789")
            return
        set_recording(arg, False)
        await message.answer(f"⏹ Запись переписки с <b>{html.escape(info['name'])}</b> остановлена.")


BUILD_TAG = "temporary-media-disk-only-2026-12-06"


async def main() -> None:
    logging.info(
        "Запуск бота. BUILD_TAG=%s MAX_CACHED_MEDIA_MB=%s MAX_TOTAL_CACHED_MEDIA_MB=%s",
        BUILD_TAG,
        os.getenv("MAX_CACHED_MEDIA_MB", "20"),
        os.getenv("MAX_TOTAL_CACHED_MEDIA_MB", "100"),
    )
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def start(message: Message):
        user_id = message.from_user.id
        if not OWNER_ID:
            await message.answer(
                f"Ваш Telegram ID: <code>{user_id}</code>\n"
                "Впишите его в переменную OWNER_ID и перезапустите бота."
            )
        elif str(user_id) == OWNER_ID:
            await message.answer(
                "Бот работает. Новые письма приходят сюда.\n"
                "Запись переписок: /chats"
            )
        else:
            await message.answer("Это приватный бот.")

    register_chat_logger(dp)

    if OWNER_ID:
        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="chats", description="Чаты и запись переписок"),
                    BotCommand(command="download", description="Скачать файл: /download ID"),
                    BotCommand(command="record", description="Включить запись: /record ID"),
                    BotCommand(command="stop", description="Выключить запись: /stop ID"),
                ]
            )
        except Exception:
            logging.exception("Не удалось задать команды бота")

    if OWNER_ID:
        try:
            await bot.send_message(int(OWNER_ID), f"🔧 Бот запущен. BUILD_TAG={BUILD_TAG}")
        except Exception:
            logging.exception("Не удалось отправить сообщение о версии сборки")

    if OWNER_ID and YANDEX_EMAIL and YANDEX_APP_PASSWORD:
        asyncio.create_task(mail_loop(bot))
    else:
        logging.warning("Не заданы OWNER_ID / YANDEX_EMAIL / YANDEX_APP_PASSWORD: пересылка писем отключена")

    asyncio.create_task(_one_time_cleanup_loop())

    # Явно запрашиваем все используемые типы обновлений Telegram Business.
    # Без этого Telegram может продолжить использовать старый набор allowed_updates,
    # в котором отсутствуют события редактирования и удаления.
    await dp.start_polling(
        bot,
        allowed_updates=[
            "message",
            "callback_query",
            "business_connection",
            "business_message",
            "edited_business_message",
            "deleted_business_messages",
        ],
    )

# Дополнительные уведомления о редактировании и удалении сообщений Telegram Business.
_original_handle_business_message = handle_business_message
_original_register_chat_logger = register_chat_logger

# Кэш только в RAM: необходим, чтобы сформировать блоки Old / New
# при редактировании и показать текст при удалении. На диск этот кэш не пишется.
# Ограничение размера не даёт ему расти бесконечно.
_MESSAGE_CACHE = {}
_MESSAGE_CACHE_LIMIT = 5000
_BOT_USERNAME = None


def _message_text(message):
    if message.text:
        return message.text
    if message.caption:
        return message.caption
    content_type = getattr(message.content_type, "value", str(message.content_type))
    labels = {
        "photo": "[Фото]",
        "video": "[Видео]",
        "document": "[Документ]",
        "animation": "[GIF]",
        "voice": "[Голосовое сообщение]",
        "video_note": "[Видеосообщение]",
        "audio": "[Аудио]",
        "sticker": "[Стикер]",
        "location": "[Геопозиция]",
        "contact": "[Контакт]",
        "poll": "[Опрос]",
    }
    return labels.get(content_type, f"[{content_type}]")


_MEDIA_TYPES = ("video", "voice", "video_note", "audio", "document", "sticker", "animation")

# Очередь «несохранённых» одноразовых медиа: (business_connection_id, chat_id) -> список items.
# Телеграм не документирует явный флаг одноразовости в Bot API, поэтому его ищут
# по всем известным именам полей — так же защитно, как это делают похожие открытые боты
# (например vestige-bot, core.telegram.org/bots/api#businessconnection).
_ONE_TIME_PENDING = {}
_ONE_TIME_TTL_SECONDS = float(os.getenv("ONE_TIME_TTL_HOURS", "24")) * 3600
_ONE_TIME_FIELD_NAMES = ("view_once", "is_view_once", "self_destruct", "ttl_seconds", "ttl_period")


def _is_one_time(message) -> bool:
    """Определяет временное медиа по доступным полям/названиям типов Telegram.

    Если Telegram не передал признак временности, сообщение намеренно не архивируется:
    обычные медиа сохранять нельзя по заданному правилу.
    """
    content_type = str(getattr(message, "content_type", "")).lower()
    class_name = type(message).__name__.lower()
    if any(token in content_type or token in class_name for token in (
        "selfdestruct", "self_destruct", "viewonce", "view_once", "ephemeral"
    )):
        return True

    media_type, _ = _media_info(message)
    media_obj = None
    if media_type == "photo" and getattr(message, "photo", None):
        media_obj = message.photo[-1]
    elif media_type:
        media_obj = getattr(message, media_type, None)

    for obj in (message, media_obj):
        if obj is None:
            continue
        obj_name = type(obj).__name__.lower()
        if any(token in obj_name for token in (
            "selfdestruct", "self_destruct", "viewonce", "view_once", "ephemeral"
        )):
            return True
        extra = getattr(obj, "model_extra", None) or {}
        for name in _ONE_TIME_FIELD_NAMES:
            value = getattr(obj, name, None)
            if value is None:
                value = extra.get(name)
            if value not in (None, False, 0, "", "0"):
                return True
    return False


def _persist_temporary_media(data: bytes, media_type: str, chat_id: int, message_id: int) -> str | None:
    """Постоянно сохраняет только уже распознанное временное вложение."""
    if not data:
        return None
    extension = {
        "photo": ".jpg", "video": ".mp4", "voice": ".ogg",
        "video_note": ".mp4", "audio": ".mp3", "document": ".bin",
        "animation": ".mp4", "sticker": ".webp",
    }.get(media_type, ".bin")
    filename = f"{int(chat_id)}_{int(message_id)}_{int(time.time())}{extension}"
    path = os.path.join(TEMP_MEDIA_DIR, filename)
    try:
        with open(path, "xb") as file:
            file.write(data)
        logging.info(
            "Временное вложение сохранено на диск: chat_id=%s message_id=%s path=%s",
            chat_id, message_id, path,
        )
        return path
    except Exception:
        logging.exception(
            "Не удалось сохранить временное вложение на диск: chat_id=%s message_id=%s",
            chat_id, message_id,
        )
        return None


def _one_time_key(message):
    # business_connection_id может быть None в части апдейтов,
    # поэтому ключ строим только по chat_id.
    return message.chat.id


def _pop_one_time(key):
    now = time.time()
    items = [it for it in _ONE_TIME_PENDING.pop(key, []) if now - it["ts"] <= _ONE_TIME_TTL_SECONDS]
    return items


def _trim_one_time_cache() -> None:
    """Ограничивает общий объём байтового кэша, удаляя самые старые вложения."""
    limit = int(os.getenv("MAX_TOTAL_CACHED_MEDIA_MB", "100")) * 1024 * 1024
    while True:
        total = sum(len(item.get("data") or b"") for items in _ONE_TIME_PENDING.values() for item in items)
        if total <= limit:
            return
        oldest_key = None
        oldest_index = None
        oldest_ts = float("inf")
        for key, items in _ONE_TIME_PENDING.items():
            for index, item in enumerate(items):
                if item.get("data") and item.get("ts", 0) < oldest_ts:
                    oldest_key, oldest_index, oldest_ts = key, index, item.get("ts", 0)
        if oldest_key is None:
            return
        removed = _ONE_TIME_PENDING[oldest_key].pop(oldest_index)
        logging.warning(
            "Кэш медиа очищен по общему лимиту %s MB: chat_id=%s message_id=%s",
            os.getenv("MAX_TOTAL_CACHED_MEDIA_MB", "100"),
            oldest_key,
            removed.get("message_id"),
        )
        if not _ONE_TIME_PENDING[oldest_key]:
            _ONE_TIME_PENDING.pop(oldest_key, None)


def _media_info(message):
    """Возвращает (тип, file_id) для медиа-сообщения или (None, None)."""
    content_type = getattr(message.content_type, "value", str(message.content_type))
    if content_type == "photo" and message.photo:
        return "photo", message.photo[-1].file_id
    if content_type in _MEDIA_TYPES:
        obj = getattr(message, content_type, None)
        if obj is not None:
            return content_type, obj.file_id
    return None, None


async def _download_media_bytes(bot, file_id: str):
    """Скачивает файл через Bot API и возвращает (bytes, file_path).

    Важно: это не обходит ограничения Telegram. Если Bot API не отдаёт файл
    (например, для SelfDestructingPhoto), функция вернёт None и запишет причину.
    """
    if not file_id:
        return None
    max_bytes = int(os.getenv("MAX_CACHED_MEDIA_MB", "20")) * 1024 * 1024
    try:
        tg_file = await bot.get_file(file_id)
        if not tg_file or not tg_file.file_path:
            logging.warning("getFile не вернул file_path для media file_id=%s", file_id[:24])
            return None
        if tg_file.file_size is not None and tg_file.file_size > max_bytes:
            logging.warning(
                "Медиа превышает лимит кэша: %s байт (лимит %s)",
                tg_file.file_size, max_bytes,
            )
            return None

        buffer = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buffer)
        data = buffer.getvalue()
        if not data:
            logging.warning("Скачанный файл пустой: %s", tg_file.file_path)
            return None
        if len(data) > max_bytes:
            logging.warning(
                "Скачанный файл превышает лимит кэша: %s байт (лимит %s)",
                len(data), max_bytes,
            )
            return None
        return data
    except Exception as error:
        logging.warning(
            "Bot API не разрешил скачать медиа file_id=%s: %s: %s",
            file_id[:24], type(error).__name__, error,
        )
        return None


async def _send_cached_media(bot, media_type, file_id=None, caption="", data=None, disk_path=None):
    """Отправляет временное вложение из RAM/дискового архива; file_id — резервный вариант."""
    chat = int(OWNER_ID)
    cap = html.escape(_clip(caption, 900)) if caption else None

    upload = None
    if data:
        extension = {
            "photo": ".jpg", "video": ".mp4", "voice": ".ogg",
            "video_note": ".mp4", "audio": ".mp3", "document": ".bin",
            "animation": ".mp4", "sticker": ".webp",
        }.get(media_type, ".bin")
        upload = BufferedInputFile(data, filename=f"saved_media{extension}")
    elif disk_path and os.path.isfile(disk_path):
        upload = FSInputFile(disk_path)
    target = upload if upload is not None else file_id
    if target is None:
        return False

    try:
        if media_type == "photo":
            await bot.send_photo(chat, target, caption=cap)
        elif media_type == "video":
            await bot.send_video(chat, target, caption=cap)
        elif media_type == "voice":
            await bot.send_voice(chat, target, caption=cap)
        elif media_type == "video_note":
            await bot.send_video_note(chat, target)
        elif media_type == "audio":
            await bot.send_audio(chat, target, caption=cap)
        elif media_type == "document":
            await bot.send_document(chat, target, caption=cap)
        elif media_type == "animation":
            await bot.send_animation(chat, target, caption=cap)
        elif media_type == "sticker":
            await bot.send_sticker(chat, target)
        else:
            return False
        return True
    except Exception as error:
        logging.warning(
            "Не удалось отправить медиа (%s, источник=%s): %s: %s",
            media_type, "bytes" if data else "file_id",
            type(error).__name__, error,
        )
        return False


def _cache_message(message):
    key = (message.business_connection_id, message.chat.id, message.message_id)
    user = message.from_user
    sender = {
        "name": (user.full_name if user else None) or message.chat.full_name or "Собеседник",
        "username": user.username if user else None,
        "user_id": user.id if user else message.chat.id,
        "text": _message_text(message),
    }
    media_type, file_id = _media_info(message)
    sender["media_type"] = media_type
    sender["file_id"] = file_id
    sender["caption"] = message.caption or ""
    _MESSAGE_CACHE[key] = sender
    if len(_MESSAGE_CACHE) > _MESSAGE_CACHE_LIMIT:
        # Удаляем самые ранние записи; словари сохраняют порядок добавления.
        for old_key in list(_MESSAGE_CACHE)[: len(_MESSAGE_CACHE) - _MESSAGE_CACHE_LIMIT]:
            _MESSAGE_CACHE.pop(old_key, None)
    return key


def _clip(text, limit=1500):
    # Лимит Telegram — 4096 символов на всё сообщение (Old + New + заголовок).
    text = text or ""
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _format_sender(sender):
    name = html.escape(sender["name"])
    username = sender.get("username")
    user_id = sender.get("user_id")
    if username:
        visible = f"{name} (@{html.escape(username)})"
    else:
        visible = name
    if user_id:
        visible = f'<a href="tg://user?id={int(user_id)}">{visible}</a> <code>[{int(user_id)}]</code>'
    return visible


def _sender_header(sender, verb):
    return f"{_format_sender(sender)} {verb} сообщение:"


async def _footer(bot):
    global _BOT_USERNAME
    if _BOT_USERNAME is None:
        try:
            me = await bot.get_me()
            _BOT_USERNAME = me.username or ""
        except Exception:
            _BOT_USERNAME = ""
    return f"\n\n@{html.escape(_BOT_USERNAME)}" if _BOT_USERNAME else ""


async def _one_time_cleanup_loop() -> None:
    """Раз в 10 минут убирает из очереди то, на что не ответили за ONE_TIME_TTL_HOURS."""
    while True:
        await asyncio.sleep(600)
        now = time.time()
        for key in list(_ONE_TIME_PENDING):
            kept = [it for it in _ONE_TIME_PENDING[key] if now - it["ts"] <= _ONE_TIME_TTL_SECONDS]
            if kept:
                _ONE_TIME_PENDING[key] = kept
            else:
                _ONE_TIME_PENDING.pop(key, None)


async def _flush_one_time(bot, key) -> None:
    """Отправляет владельцу всё, что накопилось как одноразовое медиа в этом чате."""
    items = _pop_one_time(key)
    for item in items:
        header = (
            f"{_format_sender(item['sender'])} отправил(а) медиа "
            f"(сохранено по вашему ответу):"
        )
        try:
            await bot.send_message(int(OWNER_ID), header)
        except Exception:
            logging.exception("Не удалось отправить заголовок сохранённого медиа")
        sent = await _send_cached_media(
            bot, item["media_type"], item.get("file_id"), item["caption"], item.get("data"), item.get("disk_path")
        )
        if not sent:
            try:
                await bot.send_message(
                    int(OWNER_ID),
                    "⚠️ Вложение не удалось скачать или отправить. Если это SelfDestructingPhoto, Bot API может не предоставлять к нему доступ.",
                )
            except Exception:
                pass


async def _handle_business_message_with_mirror(message, bot, edited: bool) -> None:
    content_type = getattr(message.content_type, "value", str(message.content_type))
    logging.info(
        "Business update: edited=%s chat_id=%s message_id=%s from=%s content_type=%s owner_id=%s",
        edited,
        message.chat.id,
        message.message_id,
        message.from_user.id if message.from_user else None,
        content_type,
        OWNER_ID,
    )
    # Диагностика без каких-либо условий и ранних выходов: смотрим на АБСОЛЮТНО
    # любое сообщение, чтобы понять, доходит ли вообще медиа и как оно размечено.
    # Уберите этот блок, когда разберёмся.
    if content_type != "text":
        try:
            dump = message.model_dump(exclude_none=True)
        except Exception as dump_error:
            dump = f"<не удалось сериализовать: {dump_error}>"
        logging.info("RAW не-текстовое сообщение (диагностика): %s", dump)

    # Сначала выполняется вся исходная логика main(4).py.
    # Ошибка в ней не должна блокировать уведомления о правках.
    try:
        await _original_handle_business_message(message, bot, edited)
    except Exception:
        logging.exception("Ошибка в исходном обработчике business-сообщения")

    if not OWNER_ID:
        return
    if message.chat.type != "private" or message.chat.id in IGNORE_CHAT_IDS:
        return
    if not await is_owner_connection(bot, message.business_connection_id):
        logging.info("Пропуск: подключение не принадлежит владельцу")
        return
    if message.from_user is None or message.from_user.is_bot:
        logging.info("Пропуск: отправитель отсутствует или бот")
        return

    if str(message.from_user.id) == str(OWNER_ID):
        if not edited:
            pending_count = len(_ONE_TIME_PENDING.get(_one_time_key(message), []))
            logging.info(
                "Ответ владельца в chat_id=%s: в очереди медиа — %s шт.",
                message.chat.id,
                pending_count,
            )

            # 1) Если ответ сделан реплаем на медиа — пересылаем именно его.
            rt = message.reply_to_message
            if rt is not None and _is_one_time(rt):
                media_type, file_id = _media_info(rt)
                if media_type is None and rt.photo:
                    media_type, file_id = "photo", rt.photo[-1].file_id
                if file_id:
                    rt_user = rt.from_user
                    sender = {
                        "name": (rt_user.full_name if rt_user else None) or "Собеседник",
                        "username": rt_user.username if rt_user else None,
                        "user_id": rt_user.id if rt_user else rt.chat.id,
                    }
                    header = (
                        f"{_format_sender(sender)} — временное сообщение "
                        "(сохранено по вашему ответу):"
                    )
                    try:
                        await bot.send_message(int(OWNER_ID), header)
                    except Exception:
                        logging.exception("Не удалось отправить заголовок")
                    # Сначала ищем уже скачанные байты для этого исходного сообщения.
                    cached_item = next(
                        (
                            item for item in _ONE_TIME_PENDING.get(_one_time_key(message), [])
                            if item.get("message_id") == rt.message_id
                        ),
                        None,
                    )
                    media_bytes = cached_item.get("data") if cached_item else None
                    if media_bytes is None:
                        media_bytes = await _download_media_bytes(bot, file_id)
                    sent = await _send_cached_media(
                        bot, media_type, file_id, rt.caption or "", media_bytes
                    )
                    if not sent:
                        try:
                            await bot.send_message(
                                int(OWNER_ID),
                                "⚠️ Не удалось получить вложение через Bot API. Для SelfDestructingPhoto это может быть ограничением Telegram.",
                            )
                        except Exception:
                            pass

            # 2) Плюс сбрасываем всё, что накопилось в очереди по этому чату.
            await _flush_one_time(bot, _one_time_key(message))
        return

    # На диск и во временную очередь попадают только сообщения,
    # которые Telegram явно пометил как временные/самоуничтожающиеся.
    if not edited and _is_one_time(message):
        media_type, file_id = _media_info(message)
        if media_type is None and getattr(message, "photo", None):
            media_type, file_id = "photo", message.photo[-1].file_id
        if file_id:
            name = message.from_user.full_name or message.chat.full_name or "Собеседник"
            media_bytes = await _download_media_bytes(bot, file_id)
            disk_path = _persist_temporary_media(
                media_bytes, media_type, message.chat.id, message.message_id
            ) if media_bytes else None
            queue = _ONE_TIME_PENDING.setdefault(_one_time_key(message), [])
            queue.append(
                {
                    "media_type": media_type,
                    "file_id": file_id,
                    "data": media_bytes,
                    "disk_path": disk_path,
                    "caption": message.caption or "",
                    "ts": time.time(),
                    "message_id": message.message_id,
                    "sender": {
                        "name": name,
                        "username": message.from_user.username,
                        "user_id": message.from_user.id,
                    },
                }
            )
            del queue[:-MAX_PENDING]
            _trim_one_time_cache()
            logging.info(
                "Временное медиа обработано: chat_id=%s message_id=%s type=%s "
                "bytes_cached=%s disk_saved=%s",
                message.chat.id, message.message_id, media_type,
                bool(media_bytes), bool(disk_path),
            )
    elif not edited and _media_info(message)[0]:
        logging.info(
            "Обычное (не временное) медиа пропущено, не сохраняется: chat_id=%s message_id=%s",
            message.chat.id, message.message_id,
        )

    key = (message.business_connection_id, message.chat.id, message.message_id)
    new_text = _message_text(message)

    if not edited:
        _cache_message(message)
        return

    old = _MESSAGE_CACHE.get(key)
    sender = {
        "name": message.from_user.full_name or message.chat.full_name or "Собеседник",
        "username": message.from_user.username,
        "user_id": message.from_user.id,
    }
    if old:
        old_text = old["text"]
    else:
        old_text = "Предыдущая версия недоступна: бот не получил исходное сообщение до редактирования."

    _cache_message(message)

    text = (
        _sender_header(sender, "изменил(а)") +
        "\n\n<b>Old:</b>\n"
        f"<blockquote>{html.escape(_clip(old_text))}</blockquote>"
        "\n\n<b>New:</b>\n"
        f"<blockquote>{html.escape(_clip(new_text))}</blockquote>"
        + await _footer(bot)
    )
    try:
        try:
            await bot.send_message(int(OWNER_ID), text)
        except Exception as html_error:
            logging.warning("Отправка с HTML не удалась (%s), пробую без разметки", html_error)
            plain = re.sub(r"<[^>]+>", "", html.unescape(text))[:MAX_LEN]
            await bot.send_message(int(OWNER_ID), plain, parse_mode=None)
        logging.info(
            "Business edit notification sent: chat_id=%s message_id=%s",
            message.chat.id,
            message.message_id,
        )
    except Exception as error:
        logging.warning(
            "Business edit notification failed: %s: %s",
            type(error).__name__,
            error,
        )


async def _on_deleted_business_messages(event, bot) -> None:
    if not OWNER_ID:
        return
    if not await is_owner_connection(bot, event.business_connection_id):
        return

    for message_id in event.message_ids:
        key = (event.business_connection_id, event.chat.id, message_id)
        cached = _MESSAGE_CACHE.pop(key, None)
        if cached:
            sender = cached
            text = (
                _sender_header(sender, "удалил(а)") +
                "\n\n<blockquote>" + html.escape(_clip(cached["text"])) + "</blockquote>"
                + await _footer(bot)
            )
        else:
            chat_name = (
                getattr(event.chat, "full_name", None)
                or getattr(event.chat, "title", None)
                or "Собеседник"
            )
            text = (
                f"<b>{html.escape(chat_name)} удалил(а) сообщение</b>\n"
                f"ID сообщения: <code>{int(message_id)}</code>"
                + await _footer(bot)
            )
        try:
            await bot.send_message(int(OWNER_ID), text)
        except Exception as error:
            logging.warning(
                "Delete notification failed: %s: %s",
                type(error).__name__,
                error,
            )

        if cached and cached.get("file_id"):
            sent = await _send_cached_media(
                bot, cached["media_type"], cached["file_id"], cached.get("caption", ""), cached.get("data")
            )
            if not sent:
                try:
                    await bot.send_message(
                        int(OWNER_ID),
                        "⚠️ Само вложение переслать не удалось (возможно, оно одноразовое или недоступно).",
                    )
                except Exception:
                    pass


def _register_chat_logger_with_mirror(dp) -> None:
    # Сохраняем исходные обработчики и добавляем событие удаления.
    _original_register_chat_logger(dp)
    observer = getattr(dp, "deleted_business_messages", None)
    if observer is None:
        raise RuntimeError(
            "Эта версия aiogram не поддерживает deleted_business_messages. "
            "Установите актуальную версию aiogram 3."
        )
    observer.register(_on_deleted_business_messages)


# Исходный main(4).py остаётся встроенным без изменения его байтов.
handle_business_message = _handle_business_message_with_mirror
register_chat_logger = _register_chat_logger_with_mirror


if __name__ == "__main__":
    asyncio.run(main())
