"""Личный бот Telegram Business и Яндекс Почты. Python 3.11+, aiogram 3."""

from __future__ import annotations

import asyncio
import hashlib
import imaplib
import io
import json
import logging
import mimetypes
import os
import re
import socket
import ssl
import tempfile
import time
from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from email import message_from_bytes, policy
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher
from aiogram import types as tg_types
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    ReplyParameters,
    Update,
)
from aiogram.utils.token import TokenValidationError
from aiohttp import (
    ClientConnectionError,
    ClientError,
    ClientPayloadError,
    ClientResponseError,
)

log = logging.getLogger("personal_bot")
MIB = 1024 * 1024
MAX_TEXT = 4000
MAX_CAPTION = 1024
MAX_RECENT = 5000
MAX_PENDING = 200
PAGE_SIZE = 8
EXPORT_LIMIT = 44 * MIB
ALBUM_DELAY = 0.8
MODES = {"auto": "автоматически", "reply": "по ответу и при удалении", "off": "выключена"}
LABELS = {
    "photo": "фото",
    "video": "видео",
    "voice": "голосовое",
    "video_note": "кружок",
    "audio": "аудио",
    "document": "файл",
    "sticker": "стикер",
    "animation": "GIF",
    "contact": "контакт",
    "location": "геопозиция",
    "venue": "место",
    "poll": "опрос",
    "live_photo": "живое фото",
    "paid_media": "платное медиа",
    "unknown": "неизвестный тип",
}


def env_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name, "").strip() or str(default)
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18 or not low <= int(raw) <= high:
        raise ValueError(f"{name} должно быть целым числом от {low} до {high}")
    return int(raw)


@dataclass(frozen=True, slots=True)
class Settings:
    token: str = field(repr=False)
    owner: int
    directory: Path
    tz: ZoneInfo
    email: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    poll: int = 60
    mail_files: bool = True
    mail_limit: int = 25 * MIB
    download_limit: int = 20 * MIB

    @classmethod
    def from_env(cls):
        token = os.getenv("BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Укажите BOT_TOKEN в окружении или в .env рядом с main.py")
        owner = env_int("OWNER_ID", 0, 0, 2**52 - 1)
        try:
            tz = ZoneInfo(os.getenv("TZ") or "Europe/Moscow")
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Проверьте TZ и установку tzdata. Пример TZ=Europe/Moscow") from None
        email = os.getenv("YANDEX_EMAIL", "").strip()
        password = os.getenv("YANDEX_APP_PASSWORD", "").strip()
        if bool(email) != bool(password):
            log.warning("Почта отключена. Нужны и YANDEX_EMAIL, и YANDEX_APP_PASSWORD.")
        return cls(
            token,
            owner,
            Path(os.getenv("DATA_DIR") or "data"),
            tz,
            email,
            password,
            env_int("POLL_SECONDS", 60, 5, 86400),
            bool(env_int("MAIL_ATTACHMENTS", 1, 0, 1)),
            env_int("MAX_MAIL_MB", 25, 1, 50) * MIB,
            min(env_int("MAX_CACHED_MEDIA_MB", 20, 0, 100000), 20) * MIB,
        )

    @property
    def mail_enabled(self):
        return bool(self.owner and self.email and self.password)


def clean(text: str) -> str:
    return (
        re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(text))
        .encode("utf-8", "replace")
        .decode()
        .replace("\r\n", "\n")
        .replace("\r", "\n")
    )


def short(text: str, limit: int = 72) -> str:
    value = " ".join(clean(text).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, size: int = MAX_TEXT):
    """Делим до отправки, учитывая пары UTF-16. Разметки HTML в данных нет."""
    if size < 2:
        raise ValueError("Размер части должен вмещать символ UTF-16 целиком")
    text = clean(text)
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        while units(text[start:end]) > size:
            end -= (units(text[start:end]) - size + 1) // 2
        if end < len(text):
            boundary = text.rfind("\n", start + (end - start) // 2, end)
            if boundary >= 0:
                end = boundary + 1
        part = text[start:end]
        if part.strip():
            yield part
        start = end


def safe_name(filename: str, default: str = "file.bin") -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", clean(filename or "")).strip(" .")
    if not name:
        return default
    if len(name.encode()) > 210:
        name = name[:44] + Path(name).suffix[:8]
    return name


def save_json(path: Path, data: dict):
    """Временный файл находится на том же диске. Старый файл жив до os.replace."""
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError):
        raise ValueError(f"Файл {path.name} повреждён. Восстановите его из копии.") from None
    if not isinstance(data, dict):
        raise ValueError(f"Неверный формат {path.name}")  # noqa: TRY004
    return data


def chat_id_valid(cid: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{0,15}", cid)) and int(cid) < 2**52 and cid != "777000"


def make_chat(cid: str, name: str = "", username: str = ""):
    safe = re.sub(r"[^\w-]+", "_", name).strip("_")[:40] or "chat"
    return {
        "name": short(name) or f"id {cid}",
        "username": username,
        "status": "pending",
        "file": f"{safe}_{cid}.txt",
    }


class Store:
    def __init__(self, cfg: Settings):
        self.root = cfg.directory / "chats"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = cfg.directory / "state.json"
        data = read_json(self.path)
        if data.get("owner_id") not in (None, cfg.owner) and cfg.owner:
            raise ValueError(
                "В DATA_DIR данные другого владельца. Укажите его OWNER_ID или новый DATA_DIR."
            )
        self.owner = cfg.owner
        self.mode = data.get("media_mode", "auto")
        self.chats = data.get("chats", {})
        if not isinstance(self.mode, str) or self.mode not in MODES or not isinstance(self.chats, dict):
            raise ValueError("Проверьте chats и media_mode в state.json")
        for cid, info in self.chats.items():
            if (
                not chat_id_valid(cid)
                or not isinstance(info, dict)
                or info.get("status") not in ("pending", "on", "off", "declined")
            ):
                raise ValueError("Некорректная запись чата в state.json")
            info["name"] = short(info.get("name") or f"id {cid}")
            info.setdefault("username", "")
            info["file"] = info.get("file") or make_chat(cid, info["name"])["file"]
            self.chat_path(cid)
        if self.owner and data.get("owner_id") is None:
            self.save()

    def save(self):
        save_json(self.path, {"owner_id": self.owner, "media_mode": self.mode, "chats": self.chats})

    def set_mode(self, mode: str):
        old = self.mode
        self.mode = mode
        try:
            self.save()
        except OSError:
            self.mode = old
            raise

    def change(self, cid, **changes):
        old = self.chats.get(cid)
        self.chats[cid] = {**(old or make_chat(cid)), **changes}
        try:
            self.save()
        except OSError:
            if old is None:
                del self.chats[cid]
            else:
                self.chats[cid] = old
            raise

    def chat_path(self, cid: str):
        name = self.chats[cid]["file"]
        if not isinstance(name, str) or not re.fullmatch(rf"[\w-]+_{cid}\.txt", name):
            raise ValueError("Имя файла чата в state.json не соответствует ID")
        path = self.root / name
        if path.is_symlink() or Path(str(path) + ".sending").is_symlink():
            raise ValueError("Символическая ссылка вместо файла чата")
        return path

    def append(self, cid: str, line: str):
        with self.chat_path(cid).open("a", encoding="utf-8") as f:
            if f.tell() == 0:
                f.write(f"Переписка с {self.chats[cid]['name']} (id {cid})\n\n")
            f.write(line + "\n")


class DeliveryStopped(Exception):
    """Владелец отключил пересылку, пока бот ожидал разрешённого времени отправки."""


async def request(method, /, *args, permit=None, **kwargs):
    """Повторяем временные сбои. При 400/403 сразу передаём решение вызывающему коду."""
    for attempt in range(4):
        if permit and not permit():
            raise DeliveryStopped
        try:
            return await method(*args, **kwargs)
        except TelegramEntityTooLarge:
            raise
        except TelegramRetryAfter as e:
            if attempt == 3:
                raise
            delay = e.retry_after + 0.2
        except ClientResponseError as e:
            if attempt == 3 or e.status < 500:
                raise
            delay = 2**attempt
        except (
            TelegramServerError,
            TelegramNetworkError,
            TimeoutError,
            ConnectionError,
            ClientConnectionError,
            ClientPayloadError,
        ):
            if attempt == 3:
                raise
            delay = 2**attempt
        log.warning("Временная ошибка Telegram. Повтор через %.1f с.", delay)
        await asyncio.sleep(delay)


def reply_to(message_id: int | None):
    return (
        ReplyParameters(message_id=message_id, allow_sending_without_reply=True) if message_id else None
    )


class OwnerChat:
    """Все исходящие данные направляются только в личный чат владельца."""

    def __init__(self, bot: Bot, cfg: Settings, interval: float = 1.0):
        self.bot = bot
        self.cfg = cfg
        self.interval = interval
        self.next_send = 0.0
        self.lock = asyncio.Lock()

    async def send(self, method, **kwargs):
        if not self.cfg.owner:
            raise RuntimeError("Не задан OWNER_ID")
        async with self.lock:
            delay = self.next_send - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_send = time.monotonic() + self.interval
            return await request(method, chat_id=self.cfg.owner, **kwargs)

    async def text(self, value: str, keyboard=None, reply=None, permit=None):
        result = None
        for part in split_text(value):
            result = await self.send(
                self.bot.send_message,
                permit=permit,
                text=part,
                parse_mode=None,
                reply_markup=keyboard,
                reply_parameters=reply_to(reply),
            )
        return result

    async def notice(self, value: str, **kwargs):
        try:
            return await self.text(value, **kwargs)
        except (TelegramAPIError, OSError) as exc:
            log.error("Не удалось отправить уведомление (%s).", type(exc).__name__)
            return None


# Для повторной отправки используется file_id того же бота. Бизнес-чат не
# совпадает с личным чатом бота, даже если числовые chat_id одинаковы.
MEDIA_DEFAULTS = {
    "photo": "photo.jpg",
    "video": "video.mp4",
    "voice": "voice.ogg",
    "audio": "audio.mp3",
    "video_note": "video_note.mp4",
    "document": "file.bin",
    "sticker": "sticker.webp",
    "animation": "animation.mp4",
    "live_photo": "live_photo.mp4",
}
ALBUM_TYPES = {
    "photo": InputMediaPhoto,
    "video": InputMediaVideo,
    "audio": InputMediaAudio,
    "document": InputMediaDocument,
}
if hasattr(tg_types, "InputMediaLivePhoto"):
    ALBUM_TYPES["live_photo"] = tg_types.InputMediaLivePhoto
NO_CAPTION = {"video_note", "sticker"}


def restricted(m: Message) -> bool:
    if m.message_id <= 0 or m.paid_media or m.is_paid_post or getattr(m, "ephemeral_message_id", None):
        return True
    flags = (
        "has_protected_content",
        "view_once",
        "is_view_once",
        "self_destruct",
        "self_destruct_type",
        "ttl_seconds",
        "ttl_period",
        "is_ephemeral",
    )
    objects = [m, m.chat, *(m.photo or [])]
    objects.extend(getattr(m, k, None) for k in MEDIA_DEFAULTS if k != "photo")
    return any(getattr(obj, key, None) for obj in objects if obj is not None for key in flags)


@dataclass(frozen=True, slots=True)
class Media:
    kind: str
    file_id: str
    filename: str
    size: int = 0
    caption: str = ""
    spoiler: bool = False
    cover: str | None = None

    @classmethod
    def from_message(cls, m: Message):
        if restricted(m):
            return None
        kind = str(getattr(m.content_type, "value", m.content_type))
        if kind not in MEDIA_DEFAULTS:
            return None
        obj = m.photo[-1] if kind == "photo" else getattr(m, kind, None)
        cover = None
        if kind == "live_photo":
            still = getattr(obj, "photo", None) or m.photo
            if still:
                cover = still[-1].file_id
        if not getattr(obj, "file_id", None):
            return None
        name = MEDIA_DEFAULTS[kind]
        if kind == "sticker":
            if obj.is_animated:
                name = "sticker.tgs"
            elif obj.is_video:
                name = "sticker.webm"
        elif mime := getattr(obj, "mime_type", None):
            ext = mimetypes.guess_extension(mime, strict=False)
            if ext and kind not in {"video_note", "voice"}:
                name = kind + ext
        return cls(
            kind,
            obj.file_id,
            safe_name(getattr(obj, "file_name", None), name),
            getattr(obj, "file_size", None) or 0,
            clean(m.caption or ""),
            bool(m.has_media_spoiler),
            cover,
        )

    @property
    def separate_caption(self):
        return bool(self.caption) and (self.kind in NO_CAPTION or units(self.caption) > MAX_CAPTION)

    def options(self):
        opts = {}
        if self.kind not in NO_CAPTION:
            opts.update(caption=None if self.separate_caption else self.caption or None, parse_mode=None)
        if self.spoiler and self.kind in ("photo", "video", "animation", "live_photo"):
            opts["has_spoiler"] = True
        if self.kind == "live_photo" and self.cover:
            opts["photo"] = self.cover
        return opts


class LimitedBuffer(io.BytesIO):
    def __init__(self, maximum: int):
        super().__init__()
        self.maximum = maximum

    def write(self, data):
        if self.tell() + len(data) > self.maximum:
            raise ValueError("Превышен размер файла")
        return super().write(data)


class MediaSender:
    def __init__(self, out: OwnerChat):
        self.out = out
        self.bot = out.bot

    async def download(self, media: Media, allowed):
        limit = self.out.cfg.download_limit
        if not limit or media.size > limit:
            return None
        meta = await request(self.bot.get_file, file_id=media.file_id, permit=allowed)
        if not meta.file_path or (meta.file_size or 0) > limit:
            return None

        async def read_once():
            with LimitedBuffer(limit) as buf:
                await self.bot.download_file(meta.file_path, destination=buf, timeout=60)
                return buf.getvalue()

        data = await request(read_once, permit=allowed)
        if not data or (meta.file_size and len(data) != meta.file_size):
            return None
        return BufferedInputFile(data, filename=media.filename)

    async def native(self, media: Media, target, reply: int | None, allowed):
        method = getattr(self.bot, "send_" + media.kind)
        return await self.out.send(
            method,
            permit=allowed,
            **{media.kind: target},
            **media.options(),
            reply_parameters=reply_to(reply),
            request_timeout=90,
        )

    async def single(self, media: Media, reply: int | None, allowed):
        if media.kind == "live_photo" and (not media.cover or not hasattr(self.bot, "send_live_photo")):
            await self.out.notice("У живого фото нет доступной пары фото и видео.", reply=reply)
            return None
        try:
            return await self.native(media, media.file_id, reply, allowed)
        except TelegramBadRequest as exc:
            # Не повторяем запросы при запрете доступа, защите или ошибке адресата.
            reason = exc.message.lower()
            if any(
                k in reason
                for k in ("forbidden", "protect", "restricted", "not allowed", "can't be forwarded")
            ):
                raise
            if not any(
                k in reason
                for k in (
                    "file identifier",
                    "file_id",
                    "file id",
                    "file reference",
                    "file_reference",
                    "wrong file",
                    "failed to get",
                    "invalid file",
                )
            ):
                raise
        upload = await self.download(media, allowed)
        if upload is None:
            await self.out.notice(
                f"Telegram отклонил файл «{media.filename}». "
                "Повторная загрузка недоступна или превышен лимит.",
                reply=reply,
            )
            return None
        try:
            return await self.native(media, upload, reply, allowed)
        except TelegramBadRequest as exc:
            # Документом можно отправить только полученные байты, нельзя менять тип file_id.
            if (
                media.kind == "document"
                or media.spoiler
                or not any(
                    k in exc.message.lower()
                    for k in (
                        "format",
                        "content type",
                        "invalid video",
                        "video_note_invalid",
                        "video_content_type_invalid",
                        "image_process_failed",
                        "sticker_invalid",
                        "wrong type",
                        "invalid dimensions",
                        "invalid audio",
                    )
                )
            ):
                raise
        return await self.out.send(
            self.bot.send_document,
            permit=allowed,
            document=upload,
            caption=media.options().get("caption"),
            parse_mode=None,
            reply_parameters=reply_to(reply),
            request_timeout=90,
        )

    async def deliver(self, items: list[Snapshot], reply: int | None, allowed):
        if not allowed():
            return
        if 2 <= len(items) <= 10 and all(
            x.media and x.media.kind in ALBUM_TYPES and (x.media.kind != "live_photo" or x.media.cover)
            for x in items
        ):
            attachments = [
                ALBUM_TYPES[x.media.kind](media=x.media.file_id, **x.media.options()) for x in items
            ]
            try:
                results = await self.out.send(
                    self.bot.send_media_group,
                    permit=allowed,
                    media=attachments,
                    reply_parameters=reply_to(reply),
                    request_timeout=90,
                )
            except TelegramBadRequest:
                log.info("Telegram отклонил альбом. Отправляем элементы по одному.")
            else:
                for x, sent in zip(items, results):
                    x.sent = sent.message_id
                for x in items:
                    if x.sent and x.media.separate_caption and allowed():
                        await self.out.notice(x.media.caption, reply=x.sent, permit=allowed)
                return
        for item in items:
            if not allowed():
                return
            media = item.media
            if media is None:
                continue
            try:
                sent = await self.single(media, reply, allowed)
                if sent:
                    item.sent = sent.message_id
                    if media.separate_caption:
                        await self.out.notice(media.caption, reply=item.sent, permit=allowed)
            except (TelegramAPIError, OSError, ValueError, ClientError) as exc:
                log.warning("Ошибка отправки %s (%s).", media.kind, type(exc).__name__)
                if not isinstance(exc, (TelegramForbiddenError, TelegramUnauthorizedError)):
                    await self.out.notice(
                        f"Не удалось отправить «{media.filename}». "
                        "Если оригинал доступен, повторите ответ на него в переписке.",
                        reply=reply,
                    )


@dataclass(slots=True)
class Snapshot:
    mid: int
    incoming: bool
    body: str
    media: Media | None = None
    album: str | None = None
    blocked: bool = False
    sent: int | None = None

    @classmethod
    def from_message(cls, m: Message, incoming: bool):
        if restricted(m):
            return cls(m.message_id, incoming, "[защищённое или временное сообщение]", blocked=True)
        kind = str(getattr(m.content_type, "value", m.content_type))
        label = LABELS.get(kind, kind)
        if kind == "document" and m.document.file_name:
            label += " · " + safe_name(m.document.file_name)
        if kind == "sticker" and m.sticker.emoji:
            label += " " + m.sticker.emoji
        text = clean(m.text or m.caption or "")
        body = text if kind == "text" else f"[{label}] {text}".rstrip()
        return cls(
            m.message_id, incoming, body, Media.from_message(m) if incoming else None, m.media_group_id
        )


@dataclass(slots=True)
class Job:
    connection: str
    cid: str
    generation: int
    kind: str
    items: list[Snapshot]
    previous: Snapshot | None = None
    ready: float = 0


class Relay:
    """Ограниченная FIFO. События получают один порядок, а сеть не задерживает запись."""

    def __init__(self, out: OwnerChat, store: Store):
        self.out = out
        self.sender = MediaSender(out)
        self.store = store
        self.queue = asyncio.Queue(maxsize=512)
        self.albums = {}
        self.generation = {}
        self.connections: dict[str, tuple[bool, float]] = {}
        self.recent: OrderedDict[tuple[str, str, int], Snapshot] = OrderedDict()

    def remember(self, key, item):
        self.recent[key] = item
        self.recent.move_to_end(key)
        while len(self.recent) > MAX_RECENT:
            self.recent.popitem(last=False)

    def forget(self, cid):
        self.generation[cid] = self.generation.get(cid, 0) + 1
        for key in list(self.recent):
            if key[1] == cid:
                del self.recent[key]

    def enabled(self, job: Job):
        return (
            self.store.chats.get(job.cid, {}).get("status") == "on"
            and self.generation.get(job.cid, 0) == job.generation
            and self.connections.get(job.connection, (False, 0))[0]
        )

    async def put(self, connection, cid, kind, item, previous=None):
        generation = self.generation.get(cid, 0)
        job = Job(connection, cid, generation, kind, [item], previous)
        if kind == "auto" and item.album and item.media.kind in ALBUM_TYPES:
            key = (connection, cid, generation, item.album)
            batch = self.albums.get(key)
            if batch and len(batch.items) < 10 and time.monotonic() <= batch.ready:
                batch.items.append(item)
                return
            job.ready = time.monotonic() + ALBUM_DELAY
            self.albums[key] = job
        await self.queue.put(job)

    async def process(self, job: Job):
        if job.ready:
            await asyncio.sleep(max(0, job.ready - time.monotonic()))
            key = (job.connection, job.cid, job.generation, job.items[0].album)
            if self.albums.get(key) is job:
                del self.albums[key]
            job.items.sort(key=lambda i: i.mid)
        if not self.enabled(job):
            return
        chat = self.store.chats[job.cid]
        name = short(chat["name"])
        if chat.get("username"):
            name += " (@" + short(chat["username"], 32) + ")"
        name += f" · {job.cid}"
        item = job.items[0]
        kind = job.kind
        mode = self.store.mode
        if kind == "edit":
            old = job.previous
            before = old.body if old else "Предыдущей версии нет в памяти бота."
            if old and item.media and old.media:
                if old.media.file_id == item.media.file_id:
                    # Отправка оригинала могла завершиться уже после получения правки.
                    item.sent = old.sent
                else:
                    before += "\n(Вложение заменено.)"
            message = (
                f"✏️ Изменено сообщение №{item.mid} · {name}\n\nБыло\n{before}\n\nСтало\n{item.body}"
            )
        elif kind == "deleted":
            message = f"🗑 Удалено сообщение №{item.mid} · {name}\n\n{item.body}"
        elif kind == "protected":
            message = f"🔒 {name}\nЗащищённое или временное вложение недоступно для пересылки."
        elif kind == "manual":
            if mode == "off" or (mode == "auto" and item.sent):
                return
            message = f"↪️ По вашему ответу · {name}"
        else:
            if mode != "auto":
                return
            message = f"📎 {name}"
        header = await self.out.notice(message, reply=item.sent, permit=lambda: self.enabled(job))

        def allowed():
            return (
                self.enabled(job)
                and self.store.mode != "off"
                and (kind in ("manual", "deleted") or self.store.mode == "auto")
            )

        if item.media and (kind == "manual" or not item.sent) and allowed():
            await self.sender.deliver(job.items, header.message_id if header else None, allowed)

    async def worker(self):
        while True:
            job = await self.queue.get()
            try:
                await self.process(job)
            except DeliveryStopped:
                pass
            except Exception as exc:  # noqa: BLE001 - один сбой не должен останавливать очередь
                log.error("Не удалось обработать уведомление (%s).", type(exc).__name__)
                if self.enabled(job) and not isinstance(
                    exc, (TelegramForbiddenError, TelegramUnauthorizedError)
                ):
                    await self.out.notice("Часть данных отправить не удалось. Проверьте /status.")
            finally:
                self.queue.task_done()


@dataclass(slots=True)
class Event:
    connection: str
    item: Snapshot
    line: str
    edited: bool = False
    target: Snapshot | None = None
    deleted: bool = False
    created: float = field(default_factory=time.monotonic)


class Business:
    def __init__(self, out: OwnerChat, store: Store):
        self.out = out
        self.store = store
        self.cfg = out.cfg
        self.relay = Relay(out, store)
        self.pending: OrderedDict[str, deque[Event]] = OrderedDict()
        self.prompted = {}
        self.last_disk_warning = None

    def connection(self, conn: BusinessConnection):
        ok = bool(self.cfg.owner and conn.user.id == self.cfg.owner and conn.is_enabled)
        if not ok and self.relay.connections.get(conn.id, (False, 0))[0]:
            # Накопленные до отключения задания не оживут при быстром переподключении.
            for cid in self.store.chats:
                self.relay.generation[cid] = self.relay.generation.get(cid, 0) + 1
        self.relay.connections[conn.id] = (ok, time.monotonic())
        if not ok:
            for key in list(self.relay.recent):
                if key[0] == conn.id:
                    del self.relay.recent[key]
            for cid, events in list(self.pending.items()):
                self.pending[cid] = deque(
                    (e for e in events if e.connection != conn.id), maxlen=MAX_PENDING
                )
        return ok

    async def connected(self, key: str | None):
        if not key or not self.cfg.owner:
            return False
        cached = self.relay.connections.get(key)
        if cached and time.monotonic() - cached[1] < 300:
            return cached[0]
        try:
            conn = await request(self.out.bot.get_business_connection, business_connection_id=key)
        except (TelegramAPIError, OSError) as exc:
            log.warning("Проверка бизнес-подключения не удалась (%s).", type(exc).__name__)
            return False
        return conn.id == key and self.connection(conn)

    async def state_changed(self, conn: BusinessConnection):
        active = self.connection(conn)
        if conn.user.id == self.cfg.owner:
            await self.out.notice(
                "✅ Telegram Business подключён. Выберите чаты в /chats."
                if active
                else "Telegram Business отключён. Обработка остановлена."
            )

    async def disk_error(self):
        log.error("Не удалось записать данные. Проверьте DATA_DIR и свободное место.")
        if self.last_disk_warning is None or time.monotonic() - self.last_disk_warning >= 60:
            self.last_disk_warning = time.monotonic()
            await self.out.notice("⚠️ Не удалось записать историю. Проверьте место и права на DATA_DIR.")

    async def set_status(self, cid, status):
        self.store.change(cid, status=status)
        self.prompted.pop(cid, None)
        events = self.pending.pop(cid, ())
        if status != "on":
            self.relay.forget(cid)
            return
        for event in events:
            if time.monotonic() - event.created < 86400 and await self.connected(event.connection):
                await self.apply(cid, event)

    async def capture(self, m: Message, edited=False):
        cid = str(m.chat.id)
        u = m.from_user
        if (
            m.chat.type != "private"
            or not chat_id_valid(cid)
            or m.chat.id == self.cfg.owner
            or not u
            or u.is_bot
            or u.id not in (self.cfg.owner, m.chat.id)
            or m.sender_business_bot
            or not await self.connected(m.business_connection_id)
        ):
            return
        incoming = u.id == m.chat.id
        info = self.store.chats.get(cid)
        if info is None:
            if not incoming or edited:
                return
            self.store.change(
                cid, **make_chat(cid, m.chat.full_name or u.full_name, m.chat.username or "")
            )
            info = self.store.chats[cid]
        if info["status"] not in ("pending", "on"):
            return
        if incoming:
            name = short(m.chat.full_name or u.full_name) or info["name"]
            username = m.chat.username or u.username or ""
            if (name, username) != (info["name"], info.get("username")):
                try:
                    self.store.change(cid, name=name, username=username)
                    info = self.store.chats[cid]
                except OSError:
                    await self.disk_error()
        stamp = m.edit_date if edited and m.edit_date else m.date
        moment = (
            stamp.astimezone(self.cfg.tz)
            if isinstance(stamp, datetime)
            else datetime.fromtimestamp(stamp, self.cfg.tz)
        )
        who = info["name"] if incoming else "Я"
        item = Snapshot.from_message(m, incoming)
        mark = " (изменено)" if edited else ""
        line = f"[{moment:%d.%m.%Y %H:%M}] {who}{mark}: " + item.body.replace("\n", "\n    ")
        rt = m.reply_to_message
        target = None
        if (
            not incoming
            and not edited
            and rt
            and rt.chat.id == m.chat.id
            and rt.business_connection_id in (None, m.business_connection_id)
            and rt.from_user
            and rt.from_user.id == m.chat.id
            and not rt.from_user.is_bot
        ):
            target = Snapshot.from_message(rt, True)
        event = Event(m.business_connection_id, item, line, edited, target)
        if info["status"] == "on":
            await self.apply(cid, event)
            return
        # До явного согласия только короткий буфер RAM, без загрузки файлов.
        self.pending.setdefault(cid, deque(maxlen=MAX_PENDING)).append(event)
        self.pending.move_to_end(cid)
        while len(self.pending) > 50:
            self.pending.popitem(last=False)
        if cid not in self.prompted or self.prompted[cid] <= time.monotonic():
            result = await self.out.notice(
                f"Новый чат · {info['name']} ({cid})\n\n"
                "Включить запись переписки в текстовый файл и уведомления об изменениях? "
                f"Пересылка вложений сейчас — {MODES[self.store.mode]}. "
                "До выбора храню до 200 последних событий в памяти максимум сутки.\n\n"
                "Изменить режим можно командой /media.",
                keyboard=InlineKeyboardMarkup(inline_keyboard=[decision_buttons(cid)]),
            )
            self.prompted[cid] = time.monotonic() + (86400 if result else 60)

    def expire(self):
        cutoff = time.monotonic() - 86400
        for cid, events in list(self.pending.items()):
            while events and events[0].created < cutoff:
                events.popleft()
            if not events:
                del self.pending[cid]
        self.prompted = {c: t for c, t in self.prompted.items() if t > time.monotonic()}

    async def apply(self, cid: str, event: Event):
        relay = self.relay
        item = event.item
        conn = event.connection
        key = (conn, cid, item.mid)
        old = relay.recent.get(key)
        if (
            not event.deleted
            and old
            and (not event.edited or (item.body, item.media) == (old.body, old.media))
        ):
            return
        try:
            self.store.append(cid, event.line)
        except OSError:
            await self.disk_error()
        if event.deleted:
            relay.recent.pop(key, None)
            if old and not old.incoming:
                return
            await relay.put(conn, cid, "deleted", old or item)
            return
        if self.store.mode == "off":
            item.media = None
        relay.remember(key, item)
        mode = self.store.mode
        if not item.incoming:
            target = event.target
            if target and mode != "off":
                cached = relay.recent.get((conn, cid, target.mid))
                if target.blocked or (cached and cached.blocked):
                    await relay.put(conn, cid, "protected", Snapshot(target.mid, True, "", blocked=True))
                elif target.media or (cached and cached.media):
                    if cached and cached.media:
                        target = cached
                    else:
                        relay.remember((conn, cid, target.mid), target)
                    await relay.put(conn, cid, "manual", target)
            return
        if event.edited:
            await relay.put(conn, cid, "edit", item, old)
        elif mode == "auto":
            if item.media:
                await relay.put(conn, cid, "auto", item)
            elif item.blocked:
                await relay.put(conn, cid, "protected", item)

    async def deleted(self, event: BusinessMessagesDeleted):
        cid = str(event.chat.id)
        status = self.store.chats.get(cid, {}).get("status")
        if (
            event.chat.type != "private"
            or not chat_id_valid(cid)
            or status not in ("on", "pending")
            or not await self.connected(event.business_connection_id)
        ):
            return
        now = datetime.now(self.cfg.tz)
        for mid in dict.fromkeys(event.message_ids):
            item = Snapshot(mid, True, "Исходное сообщение недоступно.")
            change = Event(
                event.business_connection_id,
                item,
                f"[{now:%d.%m.%Y %H:%M}] Удалено сообщение №{mid}",
                deleted=True,
            )
            if status == "on":
                await self.apply(cid, change)
            elif cid in self.pending:
                self.pending[cid].append(change)


def export_chunk(path: Path, offset: int) -> bytes:
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read(EXPORT_LIMIT)
    if len(data) == EXPORT_LIMIT:
        # Не обрываем UTF-8 между двумя частями большого текстового файла.
        for n in range(1, 5):
            if data[-n] & 0xC0 != 0x80:
                expected = 1 if data[-n] < 128 else 2 if data[-n] < 224 else 3 if data[-n] < 240 else 4
                return data[:-n] if expected > n else data
    return data


class Exports:
    def __init__(self, out: OwnerChat, store: Store):
        self.out = out
        self.store = store
        self.busy = set()

    async def send_file(self, path: Path, name: str):
        size = path.stat().st_size
        if size <= EXPORT_LIMIT:
            if size:
                await self.out.send(
                    self.out.bot.send_document,
                    document=FSInputFile(path, filename=name),
                    request_timeout=180,
                )
            return
        marker = path.with_suffix(".offset.json")
        position = read_json(marker)
        offset = position.get("offset", 0)
        index = position.get("index", 1)
        if not (
            isinstance(offset, int) and 0 <= offset <= size and isinstance(index, int) and index > 0
        ):
            raise ValueError("Повреждён файл прогресса экспорта")
        while offset < size:
            data = await asyncio.to_thread(export_chunk, path, offset)
            if not data:
                raise OSError("Не удалось прочитать файл")
            doc = BufferedInputFile(data, filename=f"{Path(name).stem}_part{index:03d}.txt")
            await self.out.send(self.out.bot.send_document, document=doc, request_timeout=180)
            offset += len(data)
            index += 1
            save_json(marker, {"offset": offset, "index": index})

    async def export(self, cid):
        if cid in self.busy:
            await self.out.notice("Уже отправляю этот файл.")
            return
        self.busy.add(cid)
        try:
            path = self.store.chat_path(cid)
            sending = Path(str(path) + ".sending")
            marker = sending.with_suffix(".offset.json")
            if not (path.exists() or sending.exists()):
                await self.out.notice("В этом чате пока нет записей.")
                return
            # Незавершённая отправка всегда идёт первой. Никогда не затираем её.
            for old in (True, False):
                if old and not sending.exists():
                    continue
                if not old:
                    if not path.exists():
                        continue
                    marker.unlink(missing_ok=True)
                    path.rename(sending)
                await self.send_file(sending, path.name)
                sending.unlink()
                marker.unlink(missing_ok=True)
            await self.out.notice("✅ История отправлена. Отправленные файлы удалены с сервера.")
        except (TelegramAPIError, OSError, ValueError) as exc:
            log.error("Выгрузка не завершена (%s).", type(exc).__name__)
            await self.out.notice("⚠️ Выгрузка не завершена. Повторите /download " + cid)
        finally:
            self.busy.discard(cid)


COMMANDS = {
    "start": "Начало работы",
    "chats": "Чаты и запись переписки",
    "media": "Режим пересылки вложений",
    "record": "Включить запись по ID",
    "stop": "Остановить запись по ID",
    "download": "Получить историю по ID",
    "status": "Проверить настройки и очередь",
    "help": "Справка",
}
HELP = (
    "Бот принимает сообщения из подключённого Telegram Business.\n\n"
    "/chats — выбрать чаты, подтвердить запись, получить историю\n"
    "/record ID — включить запись и уведомления\n"
    "/stop ID — остановить запись и уведомления\n"
    "/download ID — получить текстовый файл. После успешной отправки серверная копия удаляется\n"
    "/media — выбрать режим пересылки вложений\n"
    "/status — проверить настройки и очередь\n\n"
    "Получатель — только этот личный чат. Записывайте переписки с согласия собеседников."
)


def button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def decision_buttons(cid):
    return [button("✅ Да, записывать", f"rec:yes:{cid}"), button("Нет", f"rec:no:{cid}")]


def media_menu(store: Store):
    text = (
        f"📎 Пересылка · {MODES[store.mode]}\n\nТолько для чатов с включённой записью.\n"
        "Авто — сразу присылать входящие вложения.\n"
        "По ответу — присылать вложение, если вы ответили на него в переписке "
        "или сообщение удалено и файл ещё доступен.\n"
        "Выкл. — оставить текстовые уведомления без файлов.\n\n"
        "Защищённые и одноразовые вложения пропускаются."
    )
    rows = [
        [button(("✓ " if k == store.mode else "") + title, "mode:" + k)]
        for k, title in (("auto", "Авто"), ("reply", "По ответу и при удалении"), ("off", "Выкл."))
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def chats_menu(store: Store, page=0):
    chats = [(c, i) for c, i in reversed(store.chats.items()) if i["status"] != "declined"]
    if not chats:
        return (
            (
                "Пока нет чатов. Подключите Telegram Business, дождитесь сообщения "
                "или включите запись командой /record ID."
            ),
            None,
        )
    last = (len(chats) - 1) // PAGE_SIZE
    page = max(0, min(page, last))
    lines = [
        f"Чаты · {page + 1}/{last + 1}     Вложения · {MODES[store.mode]}",
        (
            "📥 Получить историю и удалить отправленную копию с сервера. "
            "🗑 Скрыть чат и остановить запись.\n"
        ),
    ]
    rows = []
    for pos, (cid, info) in enumerate(chats[page * PAGE_SIZE : (page + 1) * PAGE_SIZE], 1):
        status = info["status"]
        label = {"on": "идёт запись", "off": "пауза", "pending": "ждёт решения"}[status]
        lines.append(f"{pos}. {short(info['name'], 44)} · {cid} · {label}")
        if status == "pending":
            rows.append(
                [button(f"{pos}. ✅ Записывать", f"yes:{cid}:{page}"), button("Нет", f"no:{cid}:{page}")]
            )
        else:
            title, action = ("⏸ Пауза", "off") if status == "on" else ("▶️ Запись", "on")
            rows.append(
                [
                    button(f"{pos}. {title}", f"{action}:{cid}:{page}"),
                    button("📥", f"exp:{cid}"),
                    button("🗑", f"del:{cid}:{page}"),
                ]
            )
    nav = []
    if page:
        nav.append(button("‹ Назад", f"page:{page - 1}"))
    if page < last:
        nav.append(button("Вперёд ›", f"page:{page + 1}"))
    if nav:
        rows.append(nav)
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


class App:
    def __init__(self, bot: Bot, cfg: Settings, interval=1.0):
        self.cfg = cfg
        self.bot = bot
        self.out = OwnerChat(bot, cfg, interval)
        self.store = Store(cfg)
        self.business = Business(self.out, self.store)
        self.exports = Exports(self.out, self.store)
        self.tasks = {}
        self.mail_status = "ожидание подключения" if cfg.mail_enabled else "отключена"
        self.seen = OrderedDict()

    def schedule_export(self, cid):
        if cid in self.tasks and not self.tasks[cid].done():
            return False
        task = asyncio.create_task(self.exports.export(cid), name=f"export-{cid}")
        self.tasks[cid] = task

        def done(task):
            if self.tasks.get(cid) is task:
                del self.tasks[cid]
            if not task.cancelled() and task.exception():
                log.error("Ошибка задачи выгрузки (%s).", type(task.exception()).__name__)

        task.add_done_callback(done)
        return True

    async def command(self, message: Message, command: CommandObject):
        if (
            message.chat.type != "private"
            or not message.from_user
            or message.chat.id != message.from_user.id
        ):
            return
        cmd = command.command.lower()
        if not self.cfg.owner:
            if cmd == "start":
                await message.answer(
                    f"Ваш Telegram ID — {message.chat.id}.\nУкажите его в OWNER_ID и перезапустите бота."
                )
            return
        if message.chat.id != self.cfg.owner:
            if cmd == "start":
                await message.answer("Это приватный бот.")
            return
        arg = (command.args or "").strip().lower()
        if cmd in ("start", "help"):
            await self.out.text(
                HELP + f"\n\nВложения · {MODES[self.store.mode]}\nПочта · {self.mail_status}"
            )
        elif cmd == "status":
            active = sum(i["status"] == "on" for i in self.store.chats.values())
            await self.out.text(
                f"Чатов с записью · {active}\nВложения · {MODES[self.store.mode]}\n"
                f"В очереди · {self.business.relay.queue.qsize()}\nЯндекс Почта · {self.mail_status}"
            )
        elif cmd == "media":
            if arg in MODES:
                self.store.set_mode(arg)
            elif arg:
                await self.out.text("Доступны /media auto, /media reply и /media off.")
                return
            await self.out.text(*media_menu(self.store))
        elif cmd == "chats" or not arg:
            text, kb = chats_menu(self.store)
            prefix = "" if cmd == "chats" else f"Выберите чат или отправьте /{cmd} ID.\n\n"
            await self.out.text(prefix + text, kb)
        elif not chat_id_valid(arg) or int(arg) == self.cfg.owner:
            await self.out.text("Укажите положительный ID собеседника из /chats.")
        elif cmd == "record":
            await self.business.set_status(arg, "on")
            await self.out.text(
                f"✅ Запись включена · {self.store.chats[arg]['name']}\n"
                f"Пересылка · {MODES[self.store.mode]}"
            )
        elif arg not in self.store.chats:
            await self.out.text("Чат не найден. Проверьте /chats.")
        elif cmd == "download":
            if not self.schedule_export(arg):
                await self.out.notice("Уже отправляю этот файл.")
        elif cmd == "stop":
            await self.business.set_status(arg, "off")
            await self.out.text(f"⏸ Запись и уведомления остановлены · {self.store.chats[arg]['name']}")

    async def edit_menu(self, c: CallbackQuery, text, kb=None):
        try:
            await request(
                self.bot.edit_message_text,
                chat_id=self.cfg.owner,
                message_id=c.message.message_id,
                text=text,
                parse_mode=None,
                reply_markup=kb,
            )
        except TelegramBadRequest as exc:
            if "not modified" not in exc.message.lower():
                await self.out.notice(text, keyboard=kb)

    async def callback(self, c: CallbackQuery):
        async def answer(text=""):
            with suppress(TelegramAPIError, OSError):
                await c.answer(text or None)

        if (
            not self.cfg.owner
            or c.from_user.id != self.cfg.owner
            or not isinstance(c.message, Message)
            or c.message.chat.id != self.cfg.owner
            or c.message.chat.type != "private"
        ):
            await answer()
            return
        data = c.data or ""
        if match := re.fullmatch(r"page:([0-9]{1,8})", data):
            await answer()
            await self.edit_menu(c, *chats_menu(self.store, int(match[1])))
            return
        if match := re.fullmatch(r"mode:(auto|reply|off)", data):
            self.store.set_mode(match[1])
            await answer("Сохранено")
            await self.edit_menu(c, *media_menu(self.store))
            return
        match = re.fullmatch(
            r"(rec:yes|rec:no|yes|no|on|off|del|tog|exp):([0-9]{1,16})(?::([0-9]{1,8}))?", data
        )
        if not match or match[2] not in self.store.chats:
            await answer("Кнопка устарела. Откройте /chats.")
            return
        action, cid, page = match.groups()
        info = self.store.chats[cid]
        if action == "exp":
            await answer("Отправляю…" if self.schedule_export(cid) else "Файл уже отправляется")
            return
        decision = action in ("rec:yes", "rec:no", "yes", "no")
        if (decision and info["status"] != "pending") or (
            not decision and info["status"] not in ("on", "off")
        ):
            await answer("Решение уже принято. Откройте /chats.")
            return
        if action == "tog":
            action = "on" if info["status"] == "off" else "off"
        status = "on" if action in ("yes", "rec:yes", "on") else "off" if action == "off" else "declined"
        await answer()
        await self.business.set_status(cid, status)
        if action.startswith("rec:"):
            result = ("✅ Запись включена" if status == "on" else "Не записываю") + f" · {info['name']}"
            await self.edit_menu(c, result + f"\nID {cid} · /chats")
        else:
            await self.edit_menu(c, *chats_menu(self.store, int(page or 0)))

    async def guard(self, handler, event: Update, data):
        if event.update_id in self.seen:
            return
        try:
            result = await handler(event, data)
        except Exception as exc:  # noqa: BLE001 - внешняя граница обработки обновления
            frame = exc.__traceback__
            while frame.tb_next:
                frame = frame.tb_next
            log.error(
                "Событие %s, %s в %s, строка %d.",
                event.update_id,
                type(exc).__name__,
                frame.tb_frame.f_code.co_name,
                frame.tb_lineno,
            )
            if isinstance(exc, OSError):
                await self.business.disk_error()
            elif self.cfg.owner and not isinstance(exc, TelegramAPIError):
                await self.out.notice(
                    "Не удалось обработать событие. Проверьте настройки и журнал бота."
                )
            return
        self.seen[event.update_id] = None
        if len(self.seen) > MAX_RECENT:
            self.seen.popitem(last=False)
        return result

    def dispatcher(self):
        dp = Dispatcher(disable_fsm=True)
        dp.update.outer_middleware(self.guard)
        dp.message.register(self.command, Command(*COMMANDS, ignore_case=True))
        dp.callback_query.register(self.callback)
        dp.business_connection.register(self.business.state_changed)
        dp.business_message.register(self.business.capture)

        async def edit(message: Message):
            await self.business.capture(message, edited=True)

        dp.edited_business_message.register(edit)
        dp.deleted_business_messages.register(self.business.deleted)
        return dp


# Яндекс Почта. IMAP и разбор MIME выполняются вне цикла обработки Telegram.
class BodyParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.content = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        if tag in {"br", "tr", "li", "p", "div"} and not self.hidden:
            self.content.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"div", "p", "tr", "li", "td"} and not self.hidden:
            self.content.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.content.append(data)


def html_to_text(value):
    reader = BodyParser()
    reader.feed(value)
    reader.close()
    value = re.sub(r"[ \t]+", " ", "".join(reader.content))
    return re.sub(r"\n\s*\n+", "\n\n", value).strip()


@dataclass(slots=True)
class Letter:
    text: str
    files: list[tuple[str, bytes]] = field(default_factory=list)


def parse_letter(raw: bytes, cfg: Settings, large=False):
    mail = message_from_bytes(raw, policy=policy.default)
    subject = short(mail.get("Subject") or "(без темы)", 1000)
    sender = short(mail.get("From") or "неизвестно", 500)
    parts = [f"📧 {subject}\nОт: {sender}"]
    if large:
        return Letter(parts[0] + f"\n\nПисьмо больше {cfg.mail_limit // MIB} МБ. Откройте его в почте.")
    body = mail.get_body(preferencelist=("plain", "html"))
    if body is not None:
        try:
            content = body.get_content()
        except (UnicodeError, LookupError, ValueError):
            content = (body.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if isinstance(content, str):
            if body.get_content_type() == "text/html":
                content = html_to_text(content)
            if content.strip():
                parts.append(content.strip())
    files, names = [], []
    for attachment in mail.walk():
        if attachment is mail or attachment is body or attachment.is_multipart():
            continue
        if attachment.get_content_disposition() != "attachment" and not attachment.get_filename():
            continue
        name = safe_name(attachment.get_filename(), f"file_{len(names) + 1}.bin")
        if not cfg.mail_files:
            names.append(name)
            continue
        data = attachment.get_payload(decode=True)
        if not data or len(data) > min(cfg.mail_limit, 45 * MIB):
            names.append(name + " (откройте в почте)")
        else:
            names.append(name)
            files.append((name, data))
    if names:
        parts.append("📎 Вложения: " + ", ".join(names))
    text = clean("\n\n".join(parts))
    # Не превращаем одно большое письмо в тысячи запросов к Telegram.
    if units(text) > MAX_TEXT * 3:
        if cfg.mail_files:
            files.insert(0, ("letter.txt", text.encode()))
            text = parts[0] + "\n\nПолный текст в приложенном файле."
        else:
            text = text[:4500] + "\n\n… Продолжение доступно в почте."
    return Letter(text, files)


class IMAP4_SSL_IPv4(imaplib.IMAP4_SSL):
    """На хостингах без IPv6 используем IPv4 и проверяем сертификат сервера."""

    def _create_socket(self, timeout=None):
        error = None
        for af, kind, proto, _, addr in socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        ):
            sock = socket.socket(af, kind, proto)
            try:
                sock.settimeout(timeout or 30)
                sock.connect(addr)
                return self.ssl_context.wrap_socket(sock, server_hostname=self.host)
            except OSError as exc:
                error = exc
                sock.close()
        raise error or OSError("Почтовый сервер недоступен")


def checked(result):
    status, data = result
    if status != "OK" or not data:
        raise imaplib.IMAP4.error("Почтовый сервер не подтвердил операцию")
    return data


def close_mail(mail):
    with suppress(imaplib.IMAP4.error, OSError):
        mail.logout()


def open_mail(cfg):
    mail = IMAP4_SSL_IPv4("imap.yandex.ru", 993, ssl_context=ssl.create_default_context(), timeout=30)
    try:
        checked(mail.login(cfg.email, cfg.password))
        checked(mail.select("INBOX", readonly=True))
        validity = int(mail.response("UIDVALIDITY")[1][0])
        return mail, validity
    except BaseException:
        close_mail(mail)
        raise


def search_uids(mail, criteria):
    data = checked(mail.uid("search", None, criteria))
    if not isinstance(data[0], bytes):
        raise imaplib.IMAP4.error("Нет списка UID")
    return sorted(int(x) for x in data[0].split())


def initial_uid(mail):
    next_uid = mail.response("UIDNEXT")[1][0]
    if next_uid:
        return int(next_uid) - 1
    return max(search_uids(mail, "ALL"), default=0)


def fetch_letter(mail, uid, cfg):
    info = checked(mail.uid("fetch", str(uid), "(RFC822.SIZE)"))
    sizes = [re.search(rb"RFC822\.SIZE\s+(\d+)", x) for x in info if isinstance(x, bytes)]
    size = next((int(m[1]) for m in sizes if m), None)
    if size is None:
        if uid not in search_uids(mail, f"UID {uid}"):
            return None
        raise imaplib.IMAP4.error("Нет размера письма")
    large = size > cfg.mail_limit
    query = "(BODY.PEEK[HEADER.FIELDS (SUBJECT FROM)])" if large else "(BODY.PEEK[])"
    data = checked(mail.uid("fetch", str(uid), query))
    raw = next((x[1] for x in data if isinstance(x, tuple) and isinstance(x[1], bytes)), None)
    if raw is None:
        if uid not in search_uids(mail, f"UID {uid}"):
            return None
        raise imaplib.IMAP4.error("Нет тела письма")
    try:
        return parse_letter(raw, cfg, large)
    except Exception as exc:  # noqa: BLE001 - сбой разбора MIME не блокирует следующие письма
        log.warning("Не удалось разобрать письмо (%s).", type(exc).__name__)
        return Letter(f"Не удалось разобрать письмо №{uid}. Откройте его в Яндекс Почте.")


class Mailbox:
    def __init__(self, app: App):
        self.app = app
        self.cfg = app.cfg
        self.out = app.out
        account = f"{self.cfg.owner}:{self.cfg.email.lower()}".encode()
        digest = hashlib.sha256(account).hexdigest()[:16]
        self.path = self.cfg.directory / f"mail_{digest}.json"

    async def deliver(self, letter: Letter, uid: int, state: dict):
        resume = state.get("part", 0) if state.get("uid") == uid else 0
        parts = [*split_text(letter.text), *letter.files]
        for index, part in enumerate(parts):
            if index < resume:
                continue
            try:
                if isinstance(part, str):
                    await self.out.text(part)
                else:
                    name, content = part
                    await self.out.send(
                        self.out.bot.send_document,
                        document=BufferedInputFile(content, filename=name),
                        request_timeout=180,
                    )
            except (TelegramBadRequest, TelegramEntityTooLarge):
                await self.out.text(f"Часть письма №{uid} недоступна для отправки. Откройте её в почте.")
            state.update(uid=uid, part=index + 1)
            save_json(self.path, state)

    async def poll(self):
        state = read_json(self.path)
        mail, validity = await asyncio.to_thread(open_mail, self.cfg)
        try:
            if not state or state.get("validity") != validity:
                baseline = await asyncio.to_thread(initial_uid, mail)
                save_json(self.path, {"validity": validity, "last": baseline})
                return False
            last = int(state["last"])
            ids = await asyncio.to_thread(search_uids, mail, f"UID {last + 1}:*")
            ids = [i for i in ids if i > last]
            for uid in ids[:10]:
                letter = await asyncio.to_thread(fetch_letter, mail, uid, self.cfg)
                if letter is not None:
                    await self.deliver(letter, uid, state)
                state = {"validity": validity, "last": uid}
                save_json(self.path, state)
            return len(ids) > 10
        finally:
            await asyncio.to_thread(close_mail, mail)

    async def run(self):
        failures = 0
        while True:
            try:
                backlog = await self.poll()
                failures = 0
                self.app.mail_status = "последняя проверка " + datetime.now(self.cfg.tz).strftime(
                    "%d.%m %H:%M"
                )
                delay = 1 if backlog else self.cfg.poll
            except Exception as exc:  # noqa: BLE001 - фоновая задача восстанавливается после сбоев
                failures += 1
                delay = min(300, 15 * 2 ** min(5, failures - 1))
                self.app.mail_status = "ошибка, следующая попытка автоматически"
                log.error("Ошибка проверки почты (%s). Повтор через %s с.", type(exc).__name__, delay)
                if failures == 3:
                    await self.out.notice(
                        "⚠️ Почта недоступна. Проверьте IMAP, пароль приложения "
                        "и запись в папку DATA_DIR. Повторю автоматически."
                    )
            await asyncio.sleep(delay)


async def maintenance(app: App):
    while True:
        await asyncio.sleep(60)
        app.business.expire()


async def setup(app: App):
    try:
        commands = [BotCommand(command=c, description=d) for c, d in COMMANDS.items()]
        await request(app.bot.set_my_commands, commands=commands)
    except (TelegramAPIError, OSError) as exc:
        log.warning("Не удалось обновить команды (%s).", type(exc).__name__)
    if app.cfg.owner:
        await app.out.notice(
            f"✅ Бот запущен. Вложения · {MODES[app.store.mode]}.\n"
            "Чаты /chats · Настройки /media · Состояние /status"
        )


async def run(cfg: Settings):
    async with Bot(cfg.token, default=DefaultBotProperties(link_preview_is_disabled=True)) as bot:
        # Начальный запрос aiogram выполняется до встроенных повторов getUpdates.
        while True:
            try:
                await request(bot.me)
                break
            except (TelegramNetworkError, TelegramServerError, TimeoutError, ConnectionError):
                log.warning("Telegram недоступен. Повтор подключения через 30 с.")
                await asyncio.sleep(30)
        app = App(bot, cfg)
        dp = app.dispatcher()
        tasks = [
            asyncio.create_task(app.business.relay.worker(), name="relay"),
            asyncio.create_task(maintenance(app), name="cleanup"),
            asyncio.create_task(setup(app), name="setup"),
        ]
        if cfg.mail_enabled:
            tasks.append(asyncio.create_task(Mailbox(app).run(), name="mail"))
        try:
            # Принимаем обновления последовательно. Порядок сообщения, правки и удаления важен.
            await dp.start_polling(
                bot,
                allowed_updates=dp.resolve_used_update_types(),
                handle_as_tasks=False,
                close_bot_session=False,
            )
        finally:
            for task in tasks[1:]:
                task.cancel()
            try:
                async with asyncio.timeout(15):
                    await asyncio.gather(
                        app.business.relay.queue.join(),
                        *list(app.tasks.values()),
                        return_exceptions=True,
                    )
            except TimeoutError:
                log.warning("Остановка с незавершёнными отправками.")
            tasks += list(app.tasks.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    try:
        from dotenv import load_dotenv
    except ImportError:
        pass  # На хостинге можно использовать только системные переменные.
    else:
        load_dotenv(Path(__file__).with_name(".env"), override=False, interpolate=False)
    try:
        asyncio.run(run(Settings.from_env()))
    except (TokenValidationError, TelegramUnauthorizedError):
        raise SystemExit("Проверьте BOT_TOKEN. Telegram не принял токен.") from None
    except TelegramAPIError as exc:
        raise SystemExit(
            f"Telegram отклонил запуск ({type(exc).__name__}). Проверьте конфигурацию."
        ) from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except OSError as exc:
        raise SystemExit(f"Ошибка запуска ({type(exc).__name__}). Проверьте сеть и DATA_DIR.") from None
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
