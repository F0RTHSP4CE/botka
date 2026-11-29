from functools import partial
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    SendDocument,
    SendMessage,
)
from dishka.integrations.aiogram import setup_dishka
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker

from botka.db.models import User, UserTier
from botka.di.container import build_container
from botka.handlers.doors.jingles import UPLOAD_FORMAT, UPLOAD_LIMIT, router
from botka.handlers.help.commands import get_bot_commands
from botka.middlewares import UserSyncMiddleware
from botka.services.jingle_audio import InvalidJingleAudio
from botka.services.jingle_youtube import YouTubeDownloadError


@pytest.mark.parametrize("tier", [UserTier.member, UserTier.resident])
async def test_jingle_buttons_manage_the_senders_slots(
    settings, monkeypatch, engine, tier
):
    settings.usbutler_base_url = "http://usbutler.test/"
    settings.usbutler_token = "test-key"
    settings.bootstrap_resident_ids = []
    requests = []
    slots = {2: {"slot": 2, "duration_seconds": 1.5}}
    audio = b"source audio"
    wav = b"normalized WAV"

    def prepare(source):
        assert source == audio
        return wav

    monkeypatch.setattr("botka.handlers.doors.jingles.prepare_jingle", prepare)

    def usbutler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "test-key"
        path = request.url.path
        requests.append((request.method, path))
        if path == "/api/users/by-username/Alice":
            return httpx.Response(200, json={"id": 42})
        if path == "/api/users/by-username/1001":
            return httpx.Response(404)

        assert path.startswith("/api/users/42/jingles")
        operation = request.method
        slot = int(path[-1]) if path[-1].isdigit() else None
        if operation in ("POST", "PUT"):
            assert request.headers["Content-Type"] == "audio/wav"
            assert request.content == wav
            slot = 1 if slot is None else slot
            slots[slot] = {"slot": slot, "duration_seconds": 15}
            return httpx.Response(201 if operation == "POST" else 200, json=slots[slot])
        if slot is None:
            return httpx.Response(200, json=list(slots.values()))
        if slot not in slots:
            return httpx.Response(404)
        if operation == "DELETE":
            del slots[slot]
            return httpx.Response(204)
        return httpx.Response(200, content=wav, headers={"Content-Type": "audio/wav"})

    monkeypatch.setattr(
        "botka.services.usbutler_service.httpx.AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(usbutler)),
    )
    dispatcher = Dispatcher()
    monkeypatch.setattr(router, "_parent_router", None)
    dispatcher.include_router(router)
    container = build_container(settings)
    setup_dishka(container, dispatcher)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    user_sync = UserSyncMiddleware(sessions, settings)
    dispatcher.message.middleware(user_sync)
    dispatcher.callback_query.middleware(user_sync)

    private = {"id": 1001, "type": "private"}
    group = {"id": -1001002, "type": "supergroup"}
    alice = {"id": 1001, "is_bot": False, "first_name": "Alice", "username": "Alice"}
    other_user = {"id": 1002, "is_bot": False, "first_name": "Other"}
    audio_file = {"file_id": "clip", "file_unique_id": "clip", "file_size": len(audio)}
    sequence = count(1)
    access_denied = "Only residents and members can manage door jingles."
    processing = "⏳ Processing your jingle…"
    sent_ids = {}

    async with sessions.begin() as session:
        session.add(
            User(telegram_id=alice["id"], username=alice["username"], tier=tier)
        )

    async def download(_file, *, destination):
        status = telegram.await_args.args[1]
        assert isinstance(status, SendMessage) and status.text == processing
        destination.write(audio)

    try:
        async with Bot("123:fake-token") as bot:

            async def make_request(_bot, method, **_kwargs):
                if isinstance(method, SendMessage):
                    sent_ids[id(method)] = next(sequence)
                    return SimpleNamespace(message_id=sent_ids[id(method)])
                return True

            telegram = AsyncMock(side_effect=make_request)
            monkeypatch.setattr(bot.session, "make_request", telegram)
            monkeypatch.setattr(bot, "download", AsyncMock(side_effect=download))

            async def dispatch(**update):
                telegram.reset_mock()
                await dispatcher.feed_raw_update(
                    bot, {"update_id": next(sequence), **update}
                )
                return [call.args[1] for call in telegram.await_args_list]

            async def send(*, chat=private, sender=alice, **fields):
                return await dispatch(
                    message={
                        "message_id": next(sequence),
                        "date": 1,
                        "chat": chat,
                        "from": sender,
                        **fields,
                    }
                )

            def message_id(method):
                if isinstance(method, EditMessageText):
                    return method.message_id
                return sent_ids[id(method)]

            def bot_message(method, chat):
                return {
                    "message_id": message_id(method),
                    "date": 1,
                    "chat": chat,
                    "from": {"id": bot.id, "first_name": "Botka", "is_bot": True},
                    "text": method.text,
                }

            def next_prompt(methods, previous):
                prompt, cleanup = methods
                assert isinstance(prompt, SendMessage)
                assert message_id(prompt) != message_id(previous)
                assert isinstance(cleanup, EditMessageReplyMarkup)
                assert cleanup.message_id == message_id(previous)
                assert cleanup.reply_markup is None
                return prompt

            async def tap(menu, label, *, chat=private, sender=alice):
                button = next(
                    button
                    for row in menu.reply_markup.inline_keyboard
                    for button in row
                    if button.text == label
                )
                return await dispatch(
                    callback_query={
                        "id": str(next(sequence)),
                        "from": sender,
                        "chat_instance": "test",
                        "message": bot_message(menu, chat),
                        "data": button.callback_data,
                    }
                )

            assert any(command.command == "jingle" for command in get_bot_commands())
            [denied] = await send(text="/jingle", chat=group, sender=other_user)
            assert denied.text == access_denied
            assert requests == []
            [menu] = await send(text="/jingle")
            assert "1. Empty\n2. 1.5 seconds\n3. Empty" in menu.text
            assert await send(document=audio_file) == []

            _, prompt = await tap(menu, "Add jingle")
            assert isinstance(prompt, SendMessage)
            assert prompt.reply_parameters.message_id == message_id(menu)
            assert "Send an audio file or voice message" in prompt.text
            assert "The first 15 seconds are kept." in prompt.text

            def reject_audio(_audio):
                raise InvalidJingleAudio

            with monkeypatch.context() as patch:
                patch.setattr(
                    "botka.handlers.doors.jingles.prepare_jingle", reject_audio
                )
                status, rejected, *retry = await send(document=audio_file)
            assert status.text == processing
            assert (
                rejected.message_id == message_id(status)
                and rejected.text == UPLOAD_FORMAT
            )
            prompt = next_prompt(retry, prompt)
            assert ("POST", "/api/users/42/jingles") not in requests

            status, saved, cleanup, updated_menu = await send(document=audio_file)
            assert status.text == processing and status.disable_notification
            assert saved.message_id == message_id(status)
            assert saved.text == "Saved a 15-second jingle in slot 1."
            assert cleanup.message_id == message_id(prompt)
            assert updated_menu.message_id == message_id(menu)
            menu = updated_menu
            assert "1. 15 seconds" in menu.text
            assert ("POST", "/api/users/42/jingles") in requests

            [group_menu] = await send(text="/jingle", chat=group)
            request_count = len(requests)
            [denied] = await tap(group_menu, "Delete 2", chat=group, sender=other_user)
            assert isinstance(denied, AnswerCallbackQuery)
            assert denied.show_alert
            assert len(requests) == request_count

            _, prompt = await tap(group_menu, "Replace 2", chat=group)
            assert isinstance(prompt, SendMessage)
            assert "Reply to this message" in prompt.text
            assert await send(chat=group, document=audio_file) == []
            assert await send(document=audio_file) == []
            reply = bot_message(prompt, group)
            assert (
                await send(
                    chat=group,
                    sender=other_user,
                    document=audio_file,
                    reply_to_message=reply,
                )
                == []
            )
            status, saved, cleanup, updated_menu = await send(
                chat=group, voice={**audio_file, "duration": 1}, reply_to_message=reply
            )
            assert status.text == processing and status.chat_id == group["id"]
            assert saved.message_id == message_id(status)
            assert saved.text == "Saved a 15-second jingle in slot 2."
            assert cleanup.message_id == message_id(prompt)
            assert updated_menu.message_id == message_id(group_menu)
            group_menu = updated_menu
            assert "2. 15 seconds" in group_menu.text
            assert ("PUT", "/api/users/42/jingles/2") in requests

            _, preview = await tap(group_menu, "Preview 2", chat=group)
            assert isinstance(preview, SendDocument)
            assert preview.document.filename == "jingle-2.wav"
            assert preview.document.data == wav

            _, group_menu = await tap(group_menu, "Delete 2", chat=group)
            assert "2. Empty" in group_menu.text
            assert "Deleted the jingle in slot 2." in group_menu.text
            assert ("DELETE", "/api/users/42/jingles/2") in requests

            _, youtube_prompt = await tap(group_menu, "Upload to 2", chat=group)
            assert isinstance(youtube_prompt, SendMessage)
            assert "YouTube video link" in youtube_prompt.text
            reply = bot_message(youtube_prompt, group)
            link = "https://youtu.be/aqz-KE-bpKQ?si=share&list=playlist"
            youtube = Mock(side_effect=[YouTubeDownloadError("unavailable"), wav])
            monkeypatch.setattr(
                "botka.handlers.doors.jingles.prepare_youtube_jingle", youtube
            )

            assert await send(chat=group, text=link) == []
            assert (
                await send(
                    chat=group, text=link, sender=other_user, reply_to_message=reply
                )
                == []
            )
            source_retry = next_prompt(
                await send(
                    chat=group,
                    text="https://youtube.com.example.org/watch?v=aqz-KE-bpKQ",
                    reply_to_message=reply,
                ),
                youtube_prompt,
            )
            assert "couldn’t be read as a YouTube video link" in source_retry.text
            link_id = next(sequence)
            start = next_prompt(
                await send(
                    chat=group,
                    text=link,
                    message_id=link_id,
                    reply_to_message=bot_message(source_retry, group),
                ),
                source_retry,
            )
            assert "Reply to this message with the start timestamp" in start.text
            assert start.reply_parameters.message_id == link_id
            assert await send(chat=group, text="1:02.5", reply_to_message=reply) == []
            start_retry = next_prompt(
                await send(
                    chat=group, text="0:60", reply_to_message=bot_message(start, group)
                ),
                start,
            )
            assert "That timestamp couldn’t be read" in start_retry.text
            end = next_prompt(
                await send(
                    chat=group,
                    text="1:02.5",
                    reply_to_message=bot_message(start_retry, group),
                ),
                start_retry,
            )
            assert "Reply to this message with the end timestamp" in end.text
            [stale_cancel] = await tap(start, "Cancel", chat=group)
            assert isinstance(stale_cancel, AnswerCallbackQuery)
            assert (
                await send(
                    chat=group,
                    text="1:17.5",
                    reply_to_message=bot_message(start_retry, group),
                )
                == []
            )
            for time in ("1:02.5", "1:01", "1:17.501"):
                end = next_prompt(
                    await send(
                        chat=group, text=time, reply_to_message=bot_message(end, group)
                    ),
                    end,
                )
                assert "within 15 seconds" in end.text
            youtube.assert_not_called()

            download_count = bot.download.await_count
            request_count = len(requests)
            status, failed, *retry = await send(
                chat=group, text="1:17.5", reply_to_message=bot_message(end, group)
            )
            assert status.text == processing
            assert "Couldn’t download audio" in failed.text
            end = next_prompt(retry, end)
            assert "Reply to this message with the end timestamp" in end.text
            assert ("PUT", "/api/users/42/jingles/2") not in requests[request_count:]
            status, saved, cleanup, updated_menu = await send(
                chat=group, text="1:17.5", reply_to_message=bot_message(end, group)
            )
            assert saved.text == "Saved a 15-second jingle in slot 2."
            assert cleanup.message_id == message_id(end)
            assert updated_menu.message_id == message_id(group_menu)
            assert (
                requests[request_count:].count(("PUT", "/api/users/42/jingles/2")) == 1
            )
            assert youtube.call_args_list == [call("aqz-KE-bpKQ", 62500, 77500)] * 2
            assert bot.download.await_count == download_count
            assert (
                await send(
                    chat=group, text="1:17.5", reply_to_message=bot_message(end, group)
                )
                == []
            )

            _, prompt = await tap(menu, "Upload to 3")
            with monkeypatch.context() as patch:
                patch.setattr("botka.handlers.doors.jingles.MAX_UPLOAD_BYTES", 1)
                status, rejected, *retry = await send(
                    document={**audio_file, "file_size": None}
                )
            assert status.text == processing
            assert (
                rejected.message_id == message_id(status)
                and rejected.text == UPLOAD_LIMIT
            )
            prompt = next_prompt(retry, prompt)
            prompt = next_prompt(await send(text=link), prompt)
            assert "start timestamp" in prompt.text
            assert await send(text="/visit") == []
            prompt = next_prompt(await send(text="2"), prompt)
            assert "end timestamp" in prompt.text
            _, canceled = await tap(prompt, "Cancel")
            assert canceled.message_id == message_id(prompt)
            assert canceled.text == "Jingle upload canceled."
            assert await send(document=audio_file) == []
            assert await send(text="3") == []
            assert ("PUT", "/api/users/42/jingles/3") not in requests

            request_count = len(requests)
            [menu] = await send(caption="/jingle add", document=audio_file)
            assert "Your door jingles" in menu.text
            assert requests[request_count:] == [
                ("GET", "/api/users/by-username/Alice"),
                ("GET", "/api/users/42/jingles"),
            ]

            sender = {key: value for key, value in alice.items() if key != "username"}
            [missing] = await send(text="/jingle", sender=sender)
            assert "matching your Telegram account" in missing.text
            assert requests[-1] == ("GET", "/api/users/by-username/1001")

            _, prompt = await tap(menu, "Upload to 3")
            async with sessions.begin() as session:
                await session.execute(
                    update(User)
                    .where(User.telegram_id == alice["id"])
                    .values(tier=UserTier.guest)
                )

            request_count = len(requests)
            download_count = bot.download.await_count
            denied, cleanup = await send(document=audio_file)
            assert denied.text == access_denied
            assert cleanup.message_id == message_id(prompt)
            assert await send(document=audio_file) == []
            assert bot.download.await_count == download_count
            for label in ("Add jingle", "Replace 1", "Preview 1", "Delete 1"):
                [denied] = await tap(menu, label)
                assert denied.show_alert and denied.text == access_denied
            [denied] = await tap(prompt, "Cancel")
            assert denied.show_alert and denied.text == access_denied
            assert len(requests) == request_count
    finally:
        await container.close()
