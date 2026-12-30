from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager

import httpx

_API_HOST = "www.humblebundle.com"
_SESSION_COOKIE = "_simpleauth_sess"


class HumbleApiError(RuntimeError):
    """Raised for Humble API failures."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class NoUsableResponseError(HumbleApiError):
    """Raised when a request fails in transit or returns something unreadable."""


class AuthError(HumbleApiError):
    """Raised when the configured session is invalid."""


class OrderKeyError(HumbleApiError):
    """Raised when an order key is missing or invalid."""


def _extract_gamekeys(payload: object) -> list[str]:
    if not isinstance(payload, list):
        raise HumbleApiError("Unexpected response from /api/v1/user/order.")

    gamekeys: list[str] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        gamekey = entry.get("gamekey")
        if isinstance(gamekey, str) and gamekey.strip():
            gamekeys.append(gamekey.strip())
    return gamekeys


async def _withhold_session(request: httpx.Request) -> None:
    """Drop the session cookie from requests that don't go to the API over HTTPS.

    httpx calls this for redirects too. The cookie's domain isn't enough, because the
    server can replace the cookie with one that is valid for every subdomain.
    """
    if request.url.scheme == "https" and request.url.host == _API_HOST:
        return
    cookies = request.headers.pop("cookie", "").split("; ")
    others = [c for c in cookies if c and not c.startswith(f"{_SESSION_COOKIE}=")]
    if others:
        request.headers["cookie"] = "; ".join(others)


class HumbleApiClient:
    def __init__(
        self, session: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=f"https://{_API_HOST}",
            cookies={_SESSION_COOKIE: session},
            event_hooks={"request": [_withhold_session]},
            follow_redirects=True,
            timeout=httpx.Timeout(60.0),
            headers={
                "user-agent": "humblebundle-downloader/0.1.0",
                "accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            },
            transport=transport,
        )

    async def __aenter__(self) -> "HumbleApiClient":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def stream(self, url: str) -> AbstractAsyncContextManager[httpx.Response]:
        return self._client.stream("GET", url)

    async def _get_json(
        self, path: str, *, action: str, params: dict[str, str] | None = None
    ) -> object:
        try:
            response = await self._client.get(path, params=params)
        except httpx.RequestError as exc:
            # Timeouts usually carry no message, so fall back to the error type.
            reason = str(exc) or type(exc).__name__
            raise NoUsableResponseError(f"Failed to {action}: {reason}") from exc

        if response.status_code == 401:
            raise AuthError("HB_SESSION is invalid or expired.")
        if response.status_code >= 400:
            raise HumbleApiError(
                f"Failed to {action} ({response.status_code}).",
                status_code=response.status_code,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise NoUsableResponseError(
                f"Failed to {action}: the response is not valid JSON."
            ) from exc

    async def test_auth(self) -> None:
        await self.discover_order_keys()

    async def discover_order_keys(self) -> list[str]:
        """Return the account's order keys, validating HB_SESSION along the way."""
        payload = await self._get_json(
            "/api/v1/user/order", action="validate HB_SESSION"
        )
        return _extract_gamekeys(payload)

    async def fetch_order(self, order_key: str) -> dict[str, object]:
        try:
            payload = await self._get_json(
                f"/api/v1/order/{order_key}",
                action=f"fetch order '{order_key}'",
                params={"all_tpkds": "true"},
            )
        except HumbleApiError as exc:
            if exc.status_code == 404:
                raise OrderKeyError(f"Order key '{order_key}' was not found.") from exc
            raise

        unexpected = f"Failed to fetch order '{order_key}': unexpected response."
        if not isinstance(payload, dict):
            raise NoUsableResponseError(unexpected)
        if payload.get("_errors"):
            raise HumbleApiError(f"Humble API returned an error for '{order_key}'.")
        if "product" not in payload and "subproducts" not in payload:
            # Syncing this as an empty order would delete the order's known files.
            raise HumbleApiError(unexpected)
        return payload

    async def fetch_orders(
        self, order_keys: list[str], *, concurrency: int = 2
    ) -> tuple[dict[str, dict[str, object]], dict[str, HumbleApiError]]:
        semaphore = asyncio.Semaphore(concurrency)
        results: dict[str, dict[str, object]] = {}
        errors: dict[str, HumbleApiError] = {}

        async def fetch_one(order_key: str) -> None:
            async with semaphore:
                try:
                    results[order_key] = await self.fetch_order(order_key)
                except HumbleApiError as exc:
                    errors[order_key] = exc

        await asyncio.gather(*(fetch_one(order_key) for order_key in order_keys))
        return results, errors
