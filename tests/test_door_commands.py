from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from botka.db.models import UserTier
from botka.handlers.doors.callbacks import open_door_callback
from botka.handlers.doors.commands import menu_open_message, open_main_door_handler
from botka.handlers.doors.utils import DOOR_MAIN_ID


@pytest.mark.parametrize(
    ("handler", "tier"),
    [
        (open_main_door_handler, UserTier.resident),
        (menu_open_message, UserTier.member),
    ],
)
async def test_open_confirmation_only_opens_main_door(handler, tier) -> None:
    telegram_user = SimpleNamespace(id=101, username="alice")
    user_record = SimpleNamespace(tier=tier)
    message = SimpleNamespace(reply=AsyncMock(), from_user=telegram_user)

    await handler(message, user_record=user_record)

    reply = message.reply.await_args
    assert reply.args == ("Confirm opening the main door.",)
    [[button]] = reply.kwargs["reply_markup"].inline_keyboard
    assert button.text == "Open main door"
    callback = SimpleNamespace(
        data=button.callback_data,
        from_user=telegram_user,
        answer=AsyncMock(),
        message=SimpleNamespace(edit_reply_markup=AsyncMock(), edit_text=AsyncMock()),
    )
    service = SimpleNamespace(is_configured=True, open_door=AsyncMock(return_value=True))

    await open_door_callback.__dishka_orig_func__(callback, service, user_record)

    service.open_door.assert_awaited_once_with(DOOR_MAIN_ID, "alice")
    callback.message.edit_text.assert_awaited_once_with(
        "✅ Main door opened.", reply_markup=None
    )


async def test_old_combined_confirmation_opens_neither_door() -> None:
    callback = SimpleNamespace(
        data="door_open:12",
        from_user=SimpleNamespace(id=101, username="alice"),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_reply_markup=AsyncMock(), edit_text=AsyncMock()),
    )
    service = SimpleNamespace(is_configured=True, open_door=AsyncMock(return_value=True))
    user_record = SimpleNamespace(tier=UserTier.resident)

    await open_door_callback.__dishka_orig_func__(callback, service, user_record)

    service.open_door.assert_not_awaited()
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs["show_alert"] is True
