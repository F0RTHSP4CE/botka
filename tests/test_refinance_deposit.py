from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Chat, Dice, Message, Update, User
from dishka import Provider, Scope, make_async_container
from dishka.integrations.aiogram import setup_dishka

from botka.db.models import UserTier
from botka.db.session import create_sessionmaker
from botka.handlers import menu
from botka.handlers.refinance import commands, menu as refinance_menu
from botka.handlers.refinance.callbacks import (
    deposit_payment_callback,
    invoice_deposit_callback,
)
from botka.handlers.refinance.commands import _do_deposit, deposit_handler
from botka.handlers.refinance.dialogs import DepositDialog
from botka.middlewares.user_sync import UserSyncMiddleware
from botka.services.refinance_client import RefinanceClient
from botka.services.user_service import UserService


def _message(chat_type: str) -> MagicMock:
    message = MagicMock(spec=Message)
    message.from_user = SimpleNamespace(id=1001, username="alice")
    message.chat = SimpleNamespace(type=chat_type)
    message.reply = AsyncMock()
    return message


@pytest.mark.asyncio
async def test_private_deposit_without_arguments_starts_amount_dialog() -> None:
    message = _message("private")
    state = SimpleNamespace(set_state=AsyncMock())
    refinance = SimpleNamespace(is_configured=True)

    await deposit_handler.__dishka_orig_func__(
        message,
        SimpleNamespace(args=None),
        refinance,
        state,
    )

    state.set_state.assert_awaited_once_with(DepositDialog.waiting_amount)
    message.reply.assert_awaited_once()
    assert "Enter the amount and currency" in message.reply.await_args.args[0]
    assert "/cancel" in message.reply.await_args.args[0]
    assert "reply_markup" not in message.reply.await_args.kwargs


@pytest.mark.asyncio
async def test_group_deposit_without_arguments_keeps_compact_usage_hint() -> None:
    message = _message("group")
    state = SimpleNamespace(set_state=AsyncMock())
    refinance = SimpleNamespace(is_configured=True)

    await deposit_handler.__dishka_orig_func__(
        message,
        SimpleNamespace(args=None),
        refinance,
        state,
    )

    state.set_state.assert_not_awaited()
    message.reply.assert_awaited_once_with("Usage: <code>/deposit 10 GEL</code>")


async def test_private_deposit_text_only_sends_payment_picker(
    engine, session, settings, monkeypatch
) -> None:
    user = User(id=2002, is_bot=False, first_name="Alice", username="alice")
    user_service = UserService(session, settings)
    await user_service.ensure_user(1001, "admin")
    assert await user_service.set_tier(1001, user.id, UserTier.resident)

    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
    )
    provider = Provider()
    provider.provide(lambda: refinance, provides=RefinanceClient, scope=Scope.APP)
    container = make_async_container(provider)
    dispatcher = Dispatcher()
    for router in (menu.router, commands.router, refinance_menu.router):
        monkeypatch.setattr(router, "_parent_router", None)
        dispatcher.include_router(router)
    setup_dishka(container, dispatcher)
    dispatcher.message.middleware(
        UserSyncMiddleware(create_sessionmaker(engine), settings)
    )
    telegram_api = AsyncMock()
    bot = Bot("42:test", session=telegram_api)

    async def send(update_id: int, text: str | None) -> None:
        message = Message(
            message_id=update_id,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user.id, type="private"),
            from_user=user,
            text=text,
            dice=Dice(emoji="🎲", value=1) if text is None else None,
        )
        await dispatcher.feed_update(bot, Update(update_id=update_id, message=message))

    try:
        await send(1, "/deposit")
        telegram_api.assert_awaited_once()

        await send(2, "10 gel")
        assert telegram_api.await_count == 2
        payment_picker = telegram_api.await_args.args[1]
        assert payment_picker.text == "Choose a payment method for <b>10 GEL</b>:"
        keyboard = payment_picker.reply_markup
        assert [button.text for button in keyboard.inline_keyboard[0]] == [
            "🇬🇪 Keepz",
            "💳 Stripe",
        ]

        await send(3, "/menu")
        main_menu = telegram_api.await_args.args[1]
        assert "tier: resident" in main_menu.text
        assert main_menu.reply_markup == menu.main_menu_kb()

        await send(4, "/deposit")
        await send(5, None)
        assert telegram_api.await_count == 4
        await send(6, "/cancel")
        assert telegram_api.await_args.args[1].text == "Deposit canceled."
        await send(7, "20 gel")
        assert telegram_api.await_count == 5
        refinance.get_or_link_entity.assert_awaited_once_with(user.id, user.username)
    finally:
        await container.close()


@pytest.mark.asyncio
async def test_invoice_deposit_button_asks_for_method_for_recommended_amount() -> None:
    message = _message("private")
    callback = SimpleNamespace(
        data="rfi:d:785:1001",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    refinance = SimpleNamespace(
        get_or_link_entity=AsyncMock(return_value={"id": 200, "name": "alice"}),
        get_invoice=AsyncMock(
            return_value={
                "id": 785,
                "status": "pending",
                "from_entity_id": 200,
                "from_entity": {"auth": {"telegram_id": 1001}},
            }
        ),
        get_recommended_deposit=AsyncMock(
            return_value={"entity_id": 200, "currency": "usd", "amount": "330.56"}
        ),
        create_keepz_deposit=AsyncMock(
            return_value={
                "id": 91,
                "details": {"keepz": {"payment_url": "https://pay.example/91"}},
            }
        ),
        is_configured=True,
    )
    state = SimpleNamespace(
        set_state=AsyncMock(), clear=AsyncMock(), update_data=AsyncMock()
    )

    await invoice_deposit_callback.__dishka_orig_func__(
        callback,
        refinance,
        state,
    )

    refinance.get_recommended_deposit.assert_awaited_once_with(200)
    refinance.create_keepz_deposit.assert_not_awaited()
    state.clear.assert_awaited_once_with()
    state.set_state.assert_awaited_once_with(None)
    assert "<b>330.56 USD</b>" in message.reply.await_args.args[0]
    assert [
        b.text
        for b in message.reply.await_args.kwargs["reply_markup"].inline_keyboard[0]
    ] == ["🇬🇪 Keepz", "💳 Stripe"]
    callback.answer.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_invoice_deposit_falls_back_to_amount_dialog_without_recommendation() -> (
    None
):
    message = _message("private")
    callback = SimpleNamespace(
        data="rfi:d:785:1001",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    refinance = SimpleNamespace(
        get_or_link_entity=AsyncMock(return_value={"id": 200, "name": "alice"}),
        get_invoice=AsyncMock(
            return_value={
                "id": 785,
                "status": "pending",
                "from_entity_id": 200,
                "from_entity": {"auth": {"telegram_id": 1001}},
            }
        ),
        get_recommended_deposit=AsyncMock(
            return_value={"entity_id": 200, "currency": None, "amount": None}
        ),
    )
    state = SimpleNamespace(set_state=AsyncMock(), clear=AsyncMock())

    await invoice_deposit_callback.__dishka_orig_func__(
        callback,
        refinance,
        state,
    )

    state.set_state.assert_awaited_once_with(DepositDialog.waiting_amount)
    state.clear.assert_not_awaited()
    assert "Enter the amount and currency" in message.reply.await_args.args[0]


@pytest.mark.asyncio
async def test_stripe_inactive_card_charge_and_repeated_tap() -> None:
    message = _message("private")
    message.edit_text = AsyncMock()
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
        get_stripe_cards=AsyncMock(
            return_value=[
                {"id": 7, "active": False, "card_brand": "visa", "card_last4": "4242"}
            ]
        ),
        create_stripe_setup=AsyncMock(
            return_value={
                "checkout_session_id": "cs_1",
                "checkout_session_url": "https://stripe.test/setup",
            }
        ),
        charge_stripe_card=AsyncMock(return_value={"id": 91}),
    )
    await _do_deposit(message, refinance, 1001, "alice", "10", "USD", state)
    token = (await state.get_data())["deposit"]["token"]
    callback = SimpleNamespace(
        data=f"rf_pay:{token}:stripe",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    keyboard = message.edit_text.await_args.kwargs["reply_markup"]
    assert "4242 (inactive)" in keyboard.inline_keyboard[0][0].text
    assert "Add a new card" in keyboard.inline_keyboard[1][0].text
    assert keyboard.inline_keyboard[1][0].url == "https://stripe.test/setup"
    callback.data = f"rf_pay:{token}:card:7"

    async def charge(*args):
        await asyncio.sleep(0.01)
        return {"id": 91}

    refinance.charge_stripe_card.side_effect = charge
    await asyncio.gather(
        deposit_payment_callback.__dishka_orig_func__(callback, refinance, state),
        deposit_payment_callback.__dishka_orig_func__(callback, refinance, state),
    )
    refinance.charge_stripe_card.assert_awaited_once_with(200, 7, "10", "USD")
    assert "completed" in message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_keepz_choice_creates_deposit_only_for_owner() -> None:
    message = _message("private")
    message.edit_text = AsyncMock()
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
        create_keepz_deposit=AsyncMock(
            return_value={
                "id": 91,
                "details": {"keepz": {"payment_url": "https://pay.example/91"}},
            }
        ),
    )
    await _do_deposit(message, refinance, 1001, "alice", "10", "GEL", state)
    token = (await state.get_data())["deposit"]["token"]
    callback = SimpleNamespace(
        data=f"rf_pay:{token}:keepz",
        message=message,
        from_user=SimpleNamespace(id=999),
        answer=AsyncMock(),
    )
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    refinance.create_keepz_deposit.assert_not_awaited()
    callback.from_user = message.from_user
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    refinance.create_keepz_deposit.assert_awaited_once_with(
        entity_id=200, amount="10", currency="GEL"
    )
    assert (
        message.reply.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url
        == "https://pay.example/91"
    )


@pytest.mark.asyncio
async def test_add_card_setup_can_refresh_card_list() -> None:
    message = _message("private")
    message.edit_text = AsyncMock()
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
        create_stripe_setup=AsyncMock(
            return_value={
                "checkout_session_id": "cs_1",
                "checkout_session_url": "https://stripe.test/setup",
            }
        ),
        sync_stripe_setup=AsyncMock(return_value={"id": 7}),
        get_stripe_cards=AsyncMock(
            return_value=[{"id": 7, "active": True, "card_last4": "4242"}]
        ),
    )
    await _do_deposit(message, refinance, 1001, "alice", "10", "USD", state)
    token = (await state.get_data())["deposit"]["token"]
    callback = SimpleNamespace(
        data=f"rf_pay:{token}:stripe",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    keyboard = message.edit_text.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[1][0].url == "https://stripe.test/setup"
    assert keyboard.inline_keyboard[2][0].callback_data == f"rf_pay:{token}:refresh"
    callback.data = f"rf_pay:{token}:refresh"
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    refinance.sync_stripe_setup.assert_awaited_once_with(200, "cs_1")
    assert (
        "4242"
        in message.edit_text.await_args.kwargs["reply_markup"]
        .inline_keyboard[0][0]
        .text
    )


@pytest.mark.asyncio
async def test_deposit_rejects_fractional_cents() -> None:
    message = _message("private")
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    refinance = SimpleNamespace(
        is_configured=True, get_or_link_entity=AsyncMock(return_value={"id": 200})
    )
    await _do_deposit(message, refinance, 1001, "alice", "1.234", "USD", state)
    assert "at most two decimal places" in message.reply.await_args.args[0]
    assert not await state.get_data()


@pytest.mark.asyncio
async def test_group_card_setup_link_is_sent_privately() -> None:
    message = _message("group")
    message.edit_text = AsyncMock()
    message.bot.send_message = AsyncMock()
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=5, user_id=1001))
    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
        create_stripe_setup=AsyncMock(
            return_value={
                "checkout_session_id": "cs_1",
                "checkout_session_url": "https://stripe.test/setup",
            }
        ),
        get_stripe_cards=AsyncMock(return_value=[]),
    )
    await _do_deposit(message, refinance, 1001, "alice", "10", "USD", state)
    token = (await state.get_data())["deposit"]["token"]
    callback = SimpleNamespace(
        data=f"rf_pay:{token}:stripe",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    private_message = message.bot.send_message.await_args.kwargs
    assert private_message["chat_id"] == 1001
    assert (
        private_message["reply_markup"].inline_keyboard[0][0].url
        == "https://stripe.test/setup"
    )
    assert message.edit_text.await_args.kwargs["reply_markup"] is None
    private_state = FSMContext(
        state.storage, StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    assert (await private_state.get_data())["deposit"]["token"] == token
    assert (await state.get_data())["deposit"] is None


@pytest.mark.asyncio
async def test_group_card_picker_preserves_private_dialog_when_dm_fails() -> None:
    message = _message("group")
    message.edit_text = AsyncMock()
    message.bot.send_message = AsyncMock(side_effect=RuntimeError("DM unavailable"))
    storage = MemoryStorage()
    state = FSMContext(storage, StorageKey(bot_id=1, chat_id=5, user_id=1001))
    private_state = FSMContext(
        storage, StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    await private_state.set_state("existing-dialog")
    await private_state.set_data({"deposit": {"token": "previous"}})
    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
        get_stripe_cards=AsyncMock(return_value=[]),
        create_stripe_setup=AsyncMock(
            return_value={
                "checkout_session_id": "cs_1",
                "checkout_session_url": "https://stripe.test/setup",
            }
        ),
    )
    await _do_deposit(message, refinance, 1001, "alice", "10", "USD", state)
    token = (await state.get_data())["deposit"]["token"]
    callback = SimpleNamespace(
        data=f"rf_pay:{token}:stripe",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    assert (await private_state.get_data())["deposit"]["token"] == "previous"
    assert await private_state.get_state() == "existing-dialog"
    assert (await state.get_data())["deposit"]["token"] == token
    callback.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_saved_cards_remain_available_when_setup_is_unavailable() -> None:
    message = _message("private")
    message.edit_text = AsyncMock()
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1001, user_id=1001)
    )
    refinance = SimpleNamespace(
        is_configured=True,
        get_or_link_entity=AsyncMock(return_value={"id": 200}),
        get_stripe_cards=AsyncMock(
            return_value=[{"id": 7, "active": True, "card_last4": "4242"}]
        ),
        create_stripe_setup=AsyncMock(side_effect=RuntimeError("unavailable")),
    )
    await _do_deposit(message, refinance, 1001, "alice", "10", "USD", state)
    token = (await state.get_data())["deposit"]["token"]
    callback = SimpleNamespace(
        data=f"rf_pay:{token}:stripe",
        message=message,
        from_user=message.from_user,
        answer=AsyncMock(),
    )
    await deposit_payment_callback.__dishka_orig_func__(callback, refinance, state)
    keyboard = message.edit_text.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == f"rf_pay:{token}:card:7"
    assert keyboard.inline_keyboard[1][0].callback_data == f"rf_pay:{token}:stripe"
    assert "unavailable" in message.edit_text.await_args.args[0]
