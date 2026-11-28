from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, User

DOOR_MAIN_ID = 1
DOOR_GATE_ID = 2

DOOR_LABELS = {
    DOOR_MAIN_ID: "main door",
    DOOR_GATE_ID: "gate",
}


def usbutler_username(user: User) -> str:
    return user.username or str(user.id)


def build_open_keyboard(door_id: int) -> InlineKeyboardMarkup:
    label = DOOR_LABELS[door_id]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"Open {label}",
                    callback_data=f"door_open:{door_id}",
                )
            ]
        ]
    )
