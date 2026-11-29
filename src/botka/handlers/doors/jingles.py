from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from http import HTTPStatus
from io import BytesIO
from typing import Literal

import httpx
from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    Audio,
    BufferedInputFile,
    CallbackQuery,
    Document,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    User,
    Voice,
)
from aiohttp import ClientError
from dishka.integrations.aiogram import FromDishka, inject
from pydantic import ValidationError

from botka.db.models import User as UserRecord
from botka.db.models import UserTier
from botka.handlers.doors.utils import usbutler_username
from botka.services.jingle_audio import (
    MAX_SECONDS,
    InvalidJingleAudio,
    JingleAudioUnavailable,
    prepare_jingle,
)
from botka.services.jingle_youtube import (
    YouTubeDownloadError,
    parse_timestamp,
    prepare_youtube_jingle,
    youtube_video_id,
)
from botka.services.usbutler_service import Jingle, UsbutlerService

router = Router(name=__name__)
logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10_000_000  # USButler's upload limit.
UPLOAD_LIMIT = "Jingle files must be 10 MB or smaller."
UPLOAD_FORMAT = "Use an audio-only WAV, MP3, or Ogg file (up to 10 MB)."
_ACCESS_DENIED = "Only residents and members can manage door jingles."
_TIMESTAMP_FORMAT = "Use seconds, MM:SS, or HH:MM:SS (for example, 1:23.5)."
SLOTS = (1, 2, 3)
_upload_events = SimpleEventIsolation()
_audio_slots = asyncio.Semaphore(2)


class JingleAction(CallbackData, prefix="jingle"):
    owner_id: int
    action: Literal["menu", "add", "replace", "preview", "delete", "cancel"]
    slot: int = 0


def _can_manage_jingles(user_record: UserRecord | None) -> bool:
    return user_record is not None and user_record.tier in (
        UserTier.resident,
        UserTier.member,
    )


def _button(
    text: str, owner_id: int, action: str, slot: int = 0
) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=text,
        callback_data=JingleAction(owner_id=owner_id, action=action, slot=slot).pack(),
    )


def _menu(
    owner_id: int, clips: list[Jingle], notice: str = ""
) -> tuple[str, InlineKeyboardMarkup]:
    slots = {clip.slot: clip for clip in clips}
    lines = ["Your door jingles"]
    rows = [[_button("Add jingle", owner_id, "add")]]
    for slot in SLOTS:
        clip = slots.get(slot)
        if clip is None:
            lines.append(f"{slot}. Empty")
            rows.append([_button(f"Upload to {slot}", owner_id, "replace", slot)])
        else:
            lines.append(f"{slot}. {clip.duration_seconds:g} seconds")
            rows.append(
                [
                    _button(f"Preview {slot}", owner_id, "preview", slot),
                    _button(f"Replace {slot}", owner_id, "replace", slot),
                    _button(f"Delete {slot}", owner_id, "delete", slot),
                ]
            )
    if len(slots) == len(SLOTS):
        lines.extend(("", "Adding a jingle replaces the oldest clip."))
    if notice:
        lines.extend(("", notice))
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _upload_context(state: FSMContext, message: Message) -> FSMContext:
    key = replace(state.key, destiny="jingle", thread_id=message.message_thread_id)
    return FSMContext(storage=state.storage, key=key)


def _matches_prompt(message: Message, upload: dict) -> bool:
    if message.sender_chat is not None or "prompt_id" not in upload:
        return False
    if message.reply_to_message is not None:
        return message.reply_to_message.message_id == upload["prompt_id"]
    return message.chat.type == "private"


async def _awaiting_upload(message: Message, state: FSMContext | None = None) -> bool:
    if state is None or message.from_user is None or message.sender_chat is not None:
        return False
    upload = await _upload_context(state, message).get_data()
    return _matches_prompt(message, upload)


class _UploadBuffer(BytesIO):
    def write(self, data: bytes, /) -> int:
        if self.tell() + len(data) > MAX_UPLOAD_BYTES:
            raise OverflowError(UPLOAD_LIMIT)
        return super().write(data)


def _audio_attachment(message: Message) -> Audio | Voice | Document | None:
    return message.audio or message.voice or message.document


class _UploadRejected(Exception):
    pass


async def _download_upload(bot: Bot, attachment: Audio | Voice | Document) -> bytes:
    try:
        with _UploadBuffer() as buffer:
            await bot.download(attachment, destination=buffer)
            audio = buffer.getvalue()
    except OverflowError as exc:
        raise _UploadRejected(UPLOAD_LIMIT) from exc
    except (TelegramAPIError, ClientError, TimeoutError) as exc:
        raise _UploadRejected("Telegram couldn’t deliver that audio file.") from exc
    if not audio:
        raise _UploadRejected("The audio file was empty.")
    return audio


class _AccountUnavailable(Exception):
    pass


_USBUTLER_ERRORS = (httpx.HTTPError, ValidationError, _AccountUnavailable)


async def _account_id(service: UsbutlerService, user: User) -> int:
    if not service.is_configured:
        raise _AccountUnavailable("USButler is not configured.")
    user_id = await service.get_user_id(usbutler_username(user))
    if user_id is None:
        raise _AccountUnavailable(
            "USButler couldn’t find a user matching your Telegram account."
        )
    return user_id


def _error_text(exc: Exception) -> str:
    if isinstance(exc, _AccountUnavailable):
        return str(exc)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
            return UPLOAD_LIMIT
        if status in (
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            HTTPStatus.UNPROCESSABLE_ENTITY,
        ):
            return UPLOAD_FORMAT
        logger.warning("USButler jingle request returned HTTP %d", status)
    else:
        logger.warning("USButler jingle request failed: %s", type(exc).__name__)
    return (
        "USButler couldn’t confirm the request. Check your slots before trying again."
    )


async def _edit_jingle_message(
    bot: Bot,
    message: Message,
    message_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        await bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=message_id,
            text=text,
            reply_markup=keyboard,
        )
    except TelegramBadRequest as exc:
        reason = str(exc).lower()
        if "message is not modified" in reason:
            return
        if (
            "message to edit not found" not in reason
            and "message can't be edited" not in reason
        ):
            raise
        await message.reply(text, reply_markup=keyboard)


async def _remove_prompt_buttons(bot: Bot, message: Message, prompt_id: int) -> None:
    try:
        await bot.edit_message_reply_markup(
            chat_id=message.chat.id, message_id=prompt_id
        )
    except TelegramAPIError:
        logger.debug("Could not remove jingle prompt buttons", exc_info=True)


async def _send_upload_prompt(
    bot: Bot,
    message: Message,
    session: FSMContext,
    upload: dict,
    user: User,
    notice: str = "",
) -> None:
    instruction = (
        "Send" if message.chat.type == "private" else "Reply to this message with"
    )
    if "start_ms" in upload:
        text = (
            f"{instruction} the end timestamp. The clip can be up to {MAX_SECONDS} seconds."
            f"\n{_TIMESTAMP_FORMAT}"
            f"\n\n{instruction} the YouTube link again to choose a new start time."
        )
    elif "video_id" in upload:
        text = f"{instruction} the start timestamp.\n{_TIMESTAMP_FORMAT}"
    else:
        slot = upload["slot"]
        target = f"Upload to slot {slot}" if slot else "Add a jingle"
        text = (
            f"{target}\n\n{instruction} an audio file or voice message.\n{UPLOAD_FORMAT} "
            f"The first {MAX_SECONDS} seconds are kept."
            f"\n\n{instruction} a YouTube video link to pick a clip."
        )
        if slot is None:
            text += "\n\nIf all three slots are full, this replaces the oldest clip."

    if notice:
        text = f"{notice}\n\n{text}"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[_button("Cancel", user.id, "cancel")]]
    )
    prompt = await message.reply(text, reply_markup=keyboard)
    previous_id = upload.get("prompt_id")
    await session.set_data({**upload, "prompt_id": prompt.message_id})
    if previous_id is not None:
        await _remove_prompt_buttons(bot, message, previous_id)


async def _select_youtube_clip(
    bot: Bot, message: Message, session: FSMContext, upload: dict, user: User
) -> Callable[[], bytes] | None:
    text = (message.text or "").strip()
    video_id = youtube_video_id(text)
    notice = ""
    if video_id is not None:
        upload["video_id"] = video_id
        upload.pop("start_ms", None)
    elif "video_id" not in upload:
        if message.reply_to_message is None and not text.lower().startswith(
            ("https://", "http://", "www.", "youtube.com", "youtu.be")
        ):
            raise SkipHandler
        notice = "That link couldn’t be read as a YouTube video link."
    else:
        timestamp = parse_timestamp(text)
        start = upload.get("start_ms")
        if timestamp is None:
            notice = "That timestamp couldn’t be read."
        elif start is None:
            upload["start_ms"] = timestamp
        elif not 0 < timestamp - start <= MAX_SECONDS * 1000:
            notice = f"The end must be after the start and within {MAX_SECONDS} seconds of it."
        else:
            return partial(prepare_youtube_jingle, upload["video_id"], start, timestamp)

    await _send_upload_prompt(bot, message, session, upload, user, notice)
    return None


async def _refresh_menu(
    bot: Bot,
    message: Message,
    menu_id: int,
    service: UsbutlerService,
    user: User,
    notice: str = "",
    *,
    user_id: int | None = None,
) -> None:
    try:
        if user_id is None:
            user_id = await _account_id(service, user)
        text, keyboard = _menu(user.id, await service.list_jingles(user_id), notice)
    except _USBUTLER_ERRORS as exc:
        text = "\n\n".join(filter(None, (notice, _error_text(exc))))
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[_button("View slots", user.id, "menu")]]
        )
    await _edit_jingle_message(bot, message, menu_id, text, keyboard)


@router.message(Command("jingle"))
@inject
async def jingle_handler(
    message: Message,
    bot: Bot,
    state: FSMContext,
    usbutler_service: FromDishka[UsbutlerService],
    user_record: UserRecord | None = None,
) -> None:
    user = message.from_user
    if user is None or message.sender_chat is not None:
        await message.reply("Send /jingle from your personal Telegram account.")
        return
    if not _can_manage_jingles(user_record):
        await message.reply(_ACCESS_DENIED)
        return
    session = _upload_context(state, message)
    async with _upload_events.lock(session.key):
        upload = await session.get_data()
        await session.clear()
        if (prompt_id := upload.get("prompt_id")) is not None:
            await _remove_prompt_buttons(bot, message, prompt_id)
        try:
            user_id = await _account_id(usbutler_service, user)
            text, keyboard = _menu(
                user.id, await usbutler_service.list_jingles(user_id)
            )
        except _USBUTLER_ERRORS as exc:
            await message.reply(_error_text(exc))
            return
        await message.reply(text, reply_markup=keyboard)


@router.callback_query(JingleAction.filter())
@inject
async def jingle_action_handler(
    callback: CallbackQuery,
    callback_data: JingleAction,
    bot: Bot,
    state: FSMContext,
    usbutler_service: FromDishka[UsbutlerService],
    user_record: UserRecord | None = None,
) -> None:
    message = callback.message
    user = callback.from_user
    if user.id != callback_data.owner_id:
        await callback.answer("Open /jingle to manage your own clips.", show_alert=True)
        return
    if not _can_manage_jingles(user_record):
        await callback.answer(_ACCESS_DENIED, show_alert=True)
        return
    if not isinstance(message, Message):
        await callback.answer("Open /jingle again to view your slots.", show_alert=True)
        return
    action = callback_data.action
    slot = callback_data.slot
    if action in ("replace", "preview", "delete") and slot not in SLOTS:
        await callback.answer("Choose a slot from 1 to 3.", show_alert=True)
        return
    await callback.answer()

    session = _upload_context(state, message)
    async with _upload_events.lock(session.key):
        if action in ("add", "replace"):
            previous = await session.get_data()
            upload = {
                "menu_id": message.message_id,
                "slot": slot if action == "replace" else None,
                "prompt_id": previous.get("prompt_id"),
            }
            await _send_upload_prompt(bot, message, session, upload, user)
            return

        if action == "cancel":
            upload = await session.get_data()
            if upload.get("prompt_id") != message.message_id:
                return
            await session.clear()
            await _edit_jingle_message(
                bot, message, message.message_id, "Jingle upload canceled."
            )
            return

        if action == "menu":
            await _refresh_menu(
                bot, message, message.message_id, usbutler_service, user
            )
            return

        notice = ""
        try:
            user_id = await _account_id(usbutler_service, user)
            if action == "preview":
                wav = await usbutler_service.get_jingle(user_id, slot)
                await message.reply_document(
                    BufferedInputFile(wav, filename=f"jingle-{slot}.wav")
                )
                return
            if action == "delete":
                await usbutler_service.delete_jingle(user_id, slot)
                notice = f"Deleted the jingle in slot {slot}."
        except _USBUTLER_ERRORS as exc:
            if (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == HTTPStatus.NOT_FOUND
                and action in ("preview", "delete")
            ):
                notice = f"Slot {slot} is empty."
            else:
                await message.reply(_error_text(exc))
                return

        await _refresh_menu(
            bot,
            message,
            message.message_id,
            usbutler_service,
            user,
            notice,
            user_id=user_id,
        )


@router.message(
    F.audio | F.voice | F.document | (F.text & ~F.text.startswith("/")),
    _awaiting_upload,
)
@inject
async def jingle_upload_handler(
    message: Message,
    bot: Bot,
    state: FSMContext,
    usbutler_service: FromDishka[UsbutlerService],
    user_record: UserRecord | None = None,
) -> None:
    session = _upload_context(state, message)
    async with _upload_events.lock(session.key):
        upload = await session.get_data()
        user = message.from_user
        attachment = _audio_attachment(message)
        if user is None or not _matches_prompt(message, upload):
            raise SkipHandler
        if not _can_manage_jingles(user_record):
            await session.clear()
            await message.reply(_ACCESS_DENIED)
            await _remove_prompt_buttons(bot, message, upload["prompt_id"])
            return
        if attachment is not None:
            upload.pop("video_id", None)
            upload.pop("start_ms", None)
            if (
                attachment.file_size is not None
                and attachment.file_size > MAX_UPLOAD_BYTES
            ):
                await _send_upload_prompt(
                    bot, message, session, upload, user, UPLOAD_LIMIT
                )
                return
        else:
            process_audio = await _select_youtube_clip(
                bot, message, session, upload, user
            )
            if process_audio is None:
                return

        status = await message.reply(
            "⏳ Processing your jingle…", disable_notification=True
        )
        status_id = status.message_id
        if attachment is not None:
            try:
                audio = await _download_upload(bot, attachment)
            except _UploadRejected as exc:
                await _edit_jingle_message(bot, message, status_id, str(exc))
                await _send_upload_prompt(bot, message, session, upload, user)
                return
            process_audio = partial(prepare_jingle, audio)

        try:
            user_id = await _account_id(usbutler_service, user)
        except _USBUTLER_ERRORS as exc:
            await _edit_jingle_message(bot, message, status_id, _error_text(exc))
            return

        try:
            async with _audio_slots:
                wav = await asyncio.to_thread(process_audio)
        except (YouTubeDownloadError, InvalidJingleAudio) as exc:
            error = UPLOAD_FORMAT
            if attachment is None:
                logger.info("YouTube jingle failed: %s", exc)
                error = (
                    "Couldn’t download audio for that clip. Check that the video is public "
                    "and the timestamps are within it."
                )
            await _edit_jingle_message(bot, message, status_id, error)
            await _send_upload_prompt(bot, message, session, upload, user)
            return
        except JingleAudioUnavailable:
            logger.exception("Jingle audio processing failed")
            await _edit_jingle_message(
                bot,
                message,
                status_id,
                "Audio processing is temporarily unavailable.",
            )
            await _send_upload_prompt(bot, message, session, upload, user)
            return

        try:
            clip = await usbutler_service.upload_jingle(
                user_id, wav, slot=upload["slot"]
            )
        except _USBUTLER_ERRORS as exc:
            notice = _error_text(exc)
            if notice in (UPLOAD_FORMAT, UPLOAD_LIMIT):
                await _edit_jingle_message(bot, message, status_id, notice)
                await _send_upload_prompt(bot, message, session, upload, user)
                return
        else:
            notice = (
                f"Saved a {clip.duration_seconds:g}-second jingle in slot {clip.slot}."
            )

        await session.clear()
        await _edit_jingle_message(bot, message, status_id, notice)
        await _remove_prompt_buttons(bot, message, upload["prompt_id"])
        await _refresh_menu(
            bot,
            message,
            upload["menu_id"],
            usbutler_service,
            user,
            user_id=user_id,
        )
