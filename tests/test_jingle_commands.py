from functools import partial
from itertools import count
from unittest.mock import AsyncMock

import httpx
from aiogram import Bot, Dispatcher
from aiogram.methods import SendDocument, SendMessage
from dishka.integrations.aiogram import setup_dishka

from botka.di.container import build_container
from botka.handlers.doors.jingles import UPLOAD_LIMIT, router
from botka.handlers.help.commands import get_bot_commands


async def test_jingle_commands_use_the_senders_usbutler_account(settings, monkeypatch):
    settings.usbutler_base_url = "http://usbutler.test/"
    settings.usbutler_token = "test-key"
    requests = []
    audio = b"source audio"
    wav = b"normalized WAV"

    def usbutler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == "test-key"
        path = request.url.path
        requests.append((request.method, path))
        if path == "/api/users/by-username/Alice":
            return httpx.Response(200, json={"id": 42})
        if path == "/api/users/by-username/1001":
            return httpx.Response(404)

        assert path in ("/api/users/42/jingles", "/api/users/42/jingles/2")
        if request.method in ("POST", "PUT"):
            assert request.headers["Content-Type"] == "application/octet-stream"
            assert request.content == audio
            return httpx.Response(
                201 if request.method == "POST" else 200,
                json={"slot": 2, "duration_seconds": 10},
            )
        if request.method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/2"):
            return httpx.Response(
                200, content=wav, headers={"Content-Type": "audio/wav"}
            )
        return httpx.Response(200, json=[{"slot": 2, "duration_seconds": 1.5}])

    monkeypatch.setattr(
        "botka.services.usbutler_service.httpx.AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(usbutler)),
    )
    dispatcher = Dispatcher()
    monkeypatch.setattr(router, "_parent_router", None)
    dispatcher.include_router(router)
    container = build_container(settings)
    setup_dishka(container, dispatcher)

    chat = {"id": 1001, "type": "private"}
    sender = {"id": 1001, "is_bot": False, "first_name": "Alice", "username": "Alice"}
    audio_file = {
        "file_id": "audio",
        "file_unique_id": "audio",
        "file_size": len(audio),
    }
    sequence = count(1)

    async def download(_file, *, destination):
        destination.write(audio)

    try:
        async with Bot("123:fake-token") as bot:
            send = AsyncMock()
            monkeypatch.setattr(bot.session, "make_request", send)
            monkeypatch.setattr(bot, "download", AsyncMock(side_effect=download))

            async def dispatch(**fields) -> SendDocument | SendMessage:
                send.reset_mock()
                message_id = next(sequence)
                message = {
                    "message_id": message_id,
                    "date": 0,
                    "chat": chat,
                    "from": sender,
                }
                await dispatcher.feed_raw_update(
                    bot, {"update_id": message_id, "message": message | fields}
                )
                return send.await_args.args[1]

            assert any(command.command == "jingle" for command in get_bot_commands())
            reply = await dispatch(text="/jingle")
            assert "1. Empty\n2. 1.5 seconds\n3. Empty" in reply.text

            reply = await dispatch(caption="/jingle add", document=audio_file)
            assert "Saved a 10-second jingle in slot 2." == reply.text
            reply = await dispatch(
                text="/jingle replace 2",
                reply_to_message={
                    "message_id": 1,
                    "date": 0,
                    "chat": chat,
                    "voice": {**audio_file, "duration": 1},
                },
            )
            assert "Saved a 10-second jingle in slot 2." == reply.text

            reply = await dispatch(text="/jingle preview 2")
            assert isinstance(reply, SendDocument)
            assert reply.document.filename == "jingle-2.wav"
            assert reply.document.data == wav

            reply = await dispatch(text="/jingle delete 2")
            assert "Deleted the jingle in slot 2." == reply.text
            assert requests == [
                ("GET", "/api/users/by-username/Alice"),
                ("GET", "/api/users/42/jingles"),
                ("GET", "/api/users/by-username/Alice"),
                ("POST", "/api/users/42/jingles"),
                ("GET", "/api/users/by-username/Alice"),
                ("PUT", "/api/users/42/jingles/2"),
                ("GET", "/api/users/by-username/Alice"),
                ("GET", "/api/users/42/jingles/2"),
                ("GET", "/api/users/by-username/Alice"),
                ("DELETE", "/api/users/42/jingles/2"),
            ]

            requests.clear()
            reply = await dispatch(text="/jingle delete 2 @another_user")
            assert "Use /jingle to list your slots." in reply.text
            assert not requests

            sender.pop("username")
            reply = await dispatch(text="/jingle delete 2")
            assert "matching your Telegram account" in reply.text
            assert requests == [("GET", "/api/users/by-username/1001")]

            sender["username"] = "Alice"
            monkeypatch.setattr("botka.handlers.doors.jingles.MAX_UPLOAD_BYTES", 1)
            reply = await dispatch(
                caption="/jingle add", document={**audio_file, "file_size": None}
            )
            assert reply.text == UPLOAD_LIMIT
            assert requests[-1] == ("GET", "/api/users/by-username/Alice")
    finally:
        await container.close()
