from functools import partial
from itertools import count
from unittest.mock import AsyncMock

import httpx
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendDocument
from dishka.integrations.aiogram import setup_dishka

from botka.di.container import build_container
from botka.handlers.doors.jingles import UPLOAD_LIMIT, router
from botka.handlers.help.commands import get_bot_commands


async def test_jingle_buttons_manage_the_senders_slots(settings, monkeypatch):
    settings.usbutler_base_url = "http://usbutler.test/"
    settings.usbutler_token = "test-key"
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
            assert request.url.params == httpx.QueryParams(fade="false")
            assert request.content == wav
            slot = 1 if slot is None else slot
            slots[slot] = {"slot": slot, "duration_seconds": 10}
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

    private = {"id": 1001, "type": "private"}
    group = {"id": -1001002, "type": "supergroup"}
    alice = {"id": 1001, "is_bot": False, "first_name": "Alice", "username": "Alice"}
    other_user = {"id": 1002, "is_bot": False, "first_name": "Other"}
    audio_file = {"file_id": "clip", "file_unique_id": "clip", "file_size": len(audio)}
    sequence = count(1)

    async def download(_file, *, destination):
        destination.write(audio)

    try:
        async with Bot("123:fake-token") as bot:
            telegram = AsyncMock()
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

            def menu_message(menu, chat, menu_id):
                return {
                    "message_id": menu_id,
                    "date": 1,
                    "chat": chat,
                    "from": {"id": bot.id, "first_name": "Botka", "is_bot": True},
                    "text": menu.text,
                }

            async def tap(menu, label, *, chat=private, menu_id=100, sender=alice):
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
                        "message": menu_message(menu, chat, menu_id),
                        "data": button.callback_data,
                    }
                )

            assert any(command.command == "jingle" for command in get_bot_commands())
            [menu] = await send(text="/jingle")
            assert "1. Empty\n2. 1.5 seconds\n3. Empty" in menu.text
            assert await send(document=audio_file) == []

            _, prompt = await tap(menu, "Add jingle")
            assert isinstance(prompt, EditMessageText)
            assert "Send an audio file or voice message" in prompt.text
            [menu] = await send(document=audio_file)
            assert menu.message_id == 100
            assert "Saved a 10-second jingle in slot 1." in menu.text
            assert ("POST", "/api/users/42/jingles") in requests

            [group_menu] = await send(text="/jingle", chat=group)
            request_count = len(requests)
            [denied] = await tap(group_menu, "Delete 2", chat=group, sender=other_user)
            assert isinstance(denied, AnswerCallbackQuery)
            assert denied.show_alert
            assert len(requests) == request_count

            _, prompt = await tap(group_menu, "Replace 2", chat=group, menu_id=200)
            assert "Reply to this message" in prompt.text
            assert await send(chat=group, document=audio_file) == []
            assert await send(document=audio_file) == []
            reply = menu_message(prompt, group, 200)
            assert (
                await send(
                    chat=group,
                    sender=other_user,
                    document=audio_file,
                    reply_to_message=reply,
                )
                == []
            )
            [group_menu] = await send(
                chat=group, voice={**audio_file, "duration": 1}, reply_to_message=reply
            )
            assert group_menu.message_id == 200
            assert "Saved a 10-second jingle in slot 2." in group_menu.text
            assert ("PUT", "/api/users/42/jingles/2") in requests

            _, preview = await tap(group_menu, "Preview 2", chat=group, menu_id=200)
            assert isinstance(preview, SendDocument)
            assert preview.document.filename == "jingle-2.wav"
            assert preview.document.data == wav

            _, group_menu = await tap(group_menu, "Delete 2", chat=group, menu_id=200)
            assert "2. Empty" in group_menu.text
            assert "Deleted the jingle in slot 2." in group_menu.text
            assert ("DELETE", "/api/users/42/jingles/2") in requests

            _, prompt = await tap(menu, "Upload to 3")
            with monkeypatch.context() as patch:
                patch.setattr("botka.handlers.doors.jingles.MAX_UPLOAD_BYTES", 1)
                [rejected] = await send(document={**audio_file, "file_size": None})
            assert rejected.text == UPLOAD_LIMIT
            _, menu = await tap(prompt, "Cancel")
            assert "3. Empty" in menu.text
            assert await send(document=audio_file) == []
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
    finally:
        await container.close()
