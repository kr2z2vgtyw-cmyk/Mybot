import asyncio
import html
import imaplib
import logging
import os
import re
from email import message_from_bytes, policy

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import Message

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


def connect() -> imaplib.IMAP4_SSL:
    m = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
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


async def main() -> None:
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
            await message.answer("Бот работает. Новые письма приходят сюда.")
        else:
            await message.answer("Это приватный бот.")

    if OWNER_ID and YANDEX_EMAIL and YANDEX_APP_PASSWORD:
        asyncio.create_task(mail_loop(bot))
    else:
        logging.warning("Не заданы OWNER_ID / YANDEX_EMAIL / YANDEX_APP_PASSWORD: пересылка писем отключена")

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
