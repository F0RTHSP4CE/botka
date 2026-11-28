from __future__ import annotations

from http import HTTPStatus
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, TypeAdapter

from botka.config import Settings


class _UsbutlerUser(BaseModel):
    id: int


class Jingle(BaseModel):
    slot: Literal[1, 2, 3]
    duration_seconds: float


_JINGLE_LIST = TypeAdapter(list[Jingle])


class UsbutlerService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._base_url = (
            settings.usbutler_base_url.rstrip("/")
            if settings.usbutler_base_url
            else None
        )

    @property
    def is_configured(self) -> bool:
        return bool(self._base_url and self._settings.usbutler_token)

    async def open_door(self, door_id: int, on_behalf_of: str) -> bool:
        if not self.is_configured:
            return False
        response = await self._request(
            "POST", f"/doors/{door_id}/open", json={"on_behalf_of": on_behalf_of}
        )
        return response.is_success

    async def get_user_id(self, username: str) -> int | None:
        response = await self._request(
            "GET", f"/users/by-username/{quote(username, safe='')}"
        )
        if response.status_code == HTTPStatus.NOT_FOUND:
            return None
        return _UsbutlerUser.model_validate_json(response.raise_for_status().content).id

    async def list_jingles(self, user_id: int) -> list[Jingle]:
        response = await self._request("GET", f"/users/{user_id}/jingles")
        return _JINGLE_LIST.validate_json(response.raise_for_status().content)

    async def upload_jingle(
        self, user_id: int, audio: bytes, *, slot: int | None = None
    ) -> Jingle:
        path = f"/users/{user_id}/jingles"
        if slot is None:
            response = await self._request("POST", path, content=audio)
        else:
            response = await self._request("PUT", f"{path}/{slot}", content=audio)
        return Jingle.model_validate_json(response.raise_for_status().content)

    async def get_jingle(self, user_id: int, slot: int) -> bytes:
        response = await self._request("GET", f"/users/{user_id}/jingles/{slot}")
        return response.raise_for_status().content

    async def delete_jingle(self, user_id: int, slot: int) -> None:
        response = await self._request("DELETE", f"/users/{user_id}/jingles/{slot}")
        response.raise_for_status()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        timeout_seconds = self._settings.usbutler_timeout_seconds
        timeout = httpx.Timeout(timeout_seconds)
        headers = {"X-API-Key": self._settings.usbutler_token or ""}
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
            # The upload endpoint waits for the decoder before responding.
            timeout = httpx.Timeout(max(timeout_seconds, 60.0), connect=timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.request(
                method,
                f"{self._base_url}/api{path}",
                headers=headers,
                json=json,
                content=content,
            )
