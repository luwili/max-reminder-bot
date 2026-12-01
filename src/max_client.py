from __future__ import annotations

from typing import Any

import httpx


class MaxApiError(RuntimeError):
    """Raised when MAX Bot API returns an error status."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"MAX API error {status_code}: {message}")
        self.status_code = status_code
        self.message = message


def inline_keyboard(rows: list[list[dict[str, str]]]) -> dict[str, Any]:
    """Build a MAX inline_keyboard attachment."""
    buttons: list[list[dict[str, str]]] = []
    for row in rows:
        out_row: list[dict[str, str]] = []
        for btn in row:
            if "web_app" in btn:
                out_row.append(
                    {
                        "type": "open_app",
                        "text": btn["text"],
                        "web_app": btn["web_app"],
                    }
                )
            elif "url" in btn:
                out_row.append({"type": "link", "text": btn["text"], "url": btn["url"]})
            else:
                out_row.append(
                    {
                        "type": "callback",
                        "text": btn["text"],
                        "payload": btn["payload"],
                    }
                )
        buttons.append(out_row)
    return {"type": "inline_keyboard", "payload": {"buttons": buttons}}


class MaxClient:
    """Async client for MAX Bot API (https://platform-api2.max.ru)."""

    def __init__(
        self,
        token: str,
        base_url: str = "https://platform-api2.max.ru",
        ssl_verify: bool | str = True,
        timeout: float = 40.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": token},
            verify=ssl_verify,
            timeout=timeout,
            transport=transport,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> MaxClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self._client.request(method, path, params=params, json=json_body)
        if response.status_code >= 400:
            raise MaxApiError(response.status_code, response.text)
        if not response.content:
            return {}
        return response.json()

    async def get_me(self) -> dict[str, Any]:
        """Fetch bot profile info."""
        return await self._request("GET", "/me")

    async def set_my_commands(self, commands: list[dict[str, str]]) -> dict[str, Any]:
        """Register bot commands menu via PATCH /me."""
        return await self._request("PATCH", "/me", json_body={"commands": commands})

    async def get_updates(
        self,
        marker: int | None = None,
        timeout: int = 30,
        types: list[str] | None = None,
    ) -> dict[str, Any]:
        """Long-poll incoming updates."""
        params: dict[str, Any] = {"timeout": timeout}
        if marker is not None:
            params["marker"] = marker
        if types:
            params["types"] = ",".join(types)
        return await self._request("GET", "/updates", params=params)

    async def send_message(
        self,
        text: str,
        *,
        user_id: int | None = None,
        chat_id: int | None = None,
        attachments: list[dict[str, Any]] | None = None,
        text_format: str | None = "markdown",
    ) -> dict[str, Any]:
        """Send a message to a user (1-on-1) or a group chat."""
        if user_id is None and chat_id is None:
            raise ValueError("Either user_id or chat_id must be provided.")
        params: dict[str, Any] = {}
        if user_id is not None:
            params["user_id"] = user_id
        if chat_id is not None:
            params["chat_id"] = chat_id

        body: dict[str, Any] = {"text": text}
        if attachments:
            body["attachments"] = attachments
        if text_format:
            body["format"] = text_format
        return await self._request("POST", "/messages", params=params, json_body=body)

    async def answer_callback(
        self,
        callback_id: str,
        *,
        notification: str | None = None,
        message: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Respond to an inline button callback."""
        body: dict[str, Any] = {}
        if notification is not None:
            body["notification"] = notification
        if message is not None:
            body["message"] = message
        return await self._request(
            "POST",
            "/answers",
            params={"callback_id": callback_id},
            json_body=body,
        )
