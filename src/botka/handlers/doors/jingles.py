from __future__ import annotations

import logging
from http import HTTPStatus
from io import BytesIO

import httpx
from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import Audio, BufferedInputFile, Document, Message, Voice
from aiohttp import ClientError
from dishka.integrations.aiogram import FromDishka, inject
from pydantic import ValidationError

from botka.handlers.doors.utils import usbutler_username
from botka.services.usbutler_service import UsbutlerService

router = Router(name=__name__)
logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10_000_000  # USButler's upload limit.
UPLOAD_LIMIT = "Jingle files must be 10 MB or smaller."
UPLOAD_FORMAT = "Use an audio-only WAV, MP3, or Ogg file (up to 10 MB)."
USAGE = (
    "Use /jingle to list your slots.\n"
    "Send a file with /jingle add in its caption, or reply to audio with that command.\n"
    "Use /jingle replace 2 the same way to choose a slot.\n"
    "Use /jingle preview 2 or /jingle delete 2 for a saved clip.\n\n"
    "Slots are numbered 1 to 3. Adding to a full set replaces the oldest clip. "
    "USButler keeps the first 10 seconds."
)


class _UploadBuffer(BytesIO):
    def write(self, data: bytes, /) -> int:
        if self.tell() + len(data) > MAX_UPLOAD_BYTES:
            raise OverflowError(UPLOAD_LIMIT)
        return super().write(data)


def _audio_attachment(message: Message) -> Audio | Voice | Document | None:
    return message.audio or message.voice or message.document


async def _download_upload(
    bot: Bot, message: Message, attachment: Audio | Voice | Document
) -> bytes | None:
    if attachment.file_size is not None and attachment.file_size > MAX_UPLOAD_BYTES:
        await message.reply(UPLOAD_LIMIT)
        return None

    try:
        with _UploadBuffer() as buffer:
            await bot.download(attachment, destination=buffer)
            audio = buffer.getvalue()
    except OverflowError:
        await message.reply(UPLOAD_LIMIT)
        return None
    except (TelegramAPIError, ClientError, TimeoutError):
        await message.reply(
            "Telegram couldn’t deliver that audio file. Try sending it again."
        )
        return None

    if not audio:
        await message.reply("The audio file was empty.")
        return None
    return audio


@router.message(Command("jingle"))
@inject
async def jingle_handler(
    message: Message,
    command: CommandObject,
    bot: Bot,
    usbutler_service: FromDishka[UsbutlerService],
) -> None:
    if message.from_user is None or message.sender_chat is not None:
        await message.reply("Send /jingle from your personal Telegram account.")
        return
    if not usbutler_service.is_configured:
        await message.reply("USButler is not configured.")
        return

    parts = (command.args or "").lower().split()
    match parts:
        case [] | ["list"]:
            action, slot = "list", None
        case ["add"]:
            action, slot = "add", None
        case ["replace" | "preview" | "delete" as action, "1" | "2" | "3" as position]:
            slot = int(position)
        case _:
            await message.reply(USAGE)
            return

    attachment = None
    if action in ("add", "replace"):
        attachment = _audio_attachment(message)
        if attachment is None and message.reply_to_message is not None:
            attachment = _audio_attachment(message.reply_to_message)
        if attachment is None:
            await message.reply(
                "Put the command in the file caption or reply to an audio message. "
                + UPLOAD_FORMAT
            )
            return

    try:
        user_id = await usbutler_service.get_user_id(
            usbutler_username(message.from_user)
        )
        if user_id is None:
            await message.reply(
                "USButler couldn’t find a user matching your Telegram account."
            )
            return

        if attachment is not None:
            audio = await _download_upload(bot, message, attachment)
            if audio is not None:
                clip = await usbutler_service.upload_jingle(user_id, audio, slot=slot)
                await message.reply(
                    f"Saved a {clip.duration_seconds:g}-second jingle in slot {clip.slot}."
                )
        elif slot is None:
            clips = {
                clip.slot: clip for clip in await usbutler_service.list_jingles(user_id)
            }
            slots = [
                f"{number}. {clips[number].duration_seconds:g} seconds"
                if number in clips
                else f"{number}. Empty"
                for number in (1, 2, 3)
            ]
            await message.reply(
                "Your door jingles\n" + "\n".join(slots) + "\n\n" + USAGE
            )
        elif action == "preview":
            wav = await usbutler_service.get_jingle(user_id, slot)
            await message.reply_document(
                BufferedInputFile(wav, filename=f"jingle-{slot}.wav")
            )
        else:
            await usbutler_service.delete_jingle(user_id, slot)
            await message.reply(f"Deleted the jingle in slot {slot}.")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == HTTPStatus.NOT_FOUND and action in ("preview", "delete"):
            await message.reply(f"Slot {slot} is empty.")
        elif status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE:
            await message.reply(UPLOAD_LIMIT)
        elif status in (
            HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
            HTTPStatus.UNPROCESSABLE_ENTITY,
        ):
            await message.reply(UPLOAD_FORMAT)
        else:
            logger.warning("USButler jingle %s returned HTTP %d", action, status)
            await message.reply(
                "USButler couldn’t complete your jingle request. Try again later."
            )
    except (httpx.RequestError, ValidationError) as exc:
        logger.warning("USButler jingle %s failed: %s", action, type(exc).__name__)
        await message.reply(
            "USButler couldn’t confirm the request. Use /jingle to check your slots."
        )
