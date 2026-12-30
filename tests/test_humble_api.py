from __future__ import annotations

import asyncio

import httpx
import pytest

from humblebundle_downloader.humble_api import (
    AuthError,
    HumbleApiClient,
    HumbleApiError,
    OrderKeyError,
    _extract_gamekeys,
)


def test_extract_gamekeys_reads_valid_entries() -> None:
    payload = [
        {"gamekey": "ABC123"},
        {"gamekey": "XYZ789"},
        {"ignored": "value"},
    ]

    assert _extract_gamekeys(payload) == ["ABC123", "XYZ789"]


def test_extract_gamekeys_rejects_unexpected_shape() -> None:
    with pytest.raises(HumbleApiError):
        _extract_gamekeys({"gamekey": "ABC123"})


def test_extract_gamekeys_allows_empty_list() -> None:
    assert _extract_gamekeys([]) == []


def _call(status: int, payload: object, method: str, *args: str) -> object:
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json=payload))

    async def run() -> object:
        async with HumbleApiClient("session", transport=transport) as client:
            return await getattr(client, method)(*args)

    return asyncio.run(run())


def test_discover_order_keys_returns_gamekeys() -> None:
    assert _call(200, [{"gamekey": "ABC123"}], "discover_order_keys") == ["ABC123"]


@pytest.mark.parametrize(
    ("method", "args", "status", "error", "message"),
    [
        ("test_auth", (), 401, AuthError, "HB_SESSION is invalid or expired."),
        ("test_auth", (), 500, HumbleApiError, "Failed to validate HB_SESSION (500)."),
        (
            "test_auth",
            (),
            200,
            HumbleApiError,
            "Unexpected response from /api/v1/user/order.",
        ),
        (
            "discover_order_keys",
            (),
            401,
            AuthError,
            "HB_SESSION is invalid or expired.",
        ),
        ("fetch_order", ("K",), 401, AuthError, "HB_SESSION is invalid or expired."),
        ("fetch_order", ("K",), 404, OrderKeyError, "Order key 'K' was not found."),
        (
            "fetch_order",
            ("K",),
            500,
            HumbleApiError,
            "Failed to fetch order 'K' (500).",
        ),
        (
            "fetch_order",
            ("K",),
            200,
            HumbleApiError,
            "Humble API returned an error for 'K'.",
        ),
    ],
)
def test_error_responses(
    method: str,
    args: tuple[str, ...],
    status: int,
    error: type[HumbleApiError],
    message: str,
) -> None:
    with pytest.raises(error) as excinfo:
        _call(status, {"_errors": "boom"}, method, *args)

    assert type(excinfo.value) is error
    assert str(excinfo.value) == message


def _run_with(handler, use) -> object:
    async def run() -> object:
        transport = httpx.MockTransport(handler)
        async with HumbleApiClient("SECRET", transport=transport) as client:
            return await use(client)

    return asyncio.run(run())


def test_session_cookie_is_only_sent_to_humblebundle() -> None:
    cookies: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        cookies[request.url.host] = request.headers.get("cookie")
        if request.url.host == "dl.humblebundle.com":
            return httpx.Response(302, headers={"location": "https://cdn.example.test"})
        return httpx.Response(200, json=[])

    async def use(client: HumbleApiClient) -> None:
        await client.test_auth()
        async with client.stream("https://dl.humblebundle.com/file.pdf"):
            pass

    _run_with(handler, use)

    assert cookies == {
        "www.humblebundle.com": "_simpleauth_sess=SECRET",
        "dl.humblebundle.com": "_simpleauth_sess=SECRET",
        "cdn.example.test": None,
    }


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (httpx.ConnectError("no route"), "no route"),
    ],
)
def test_network_errors_become_api_errors(error: Exception, reason: str) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(HumbleApiError) as excinfo:
        _run_with(handler, lambda client: client.test_auth())
    assert str(excinfo.value) == f"Failed to validate HB_SESSION: {reason}"

    _, errors = _run_with(handler, lambda client: client.fetch_orders(["K"]))
    assert errors == {"K": f"Failed to fetch order 'K': {reason}"}


def test_non_json_response_becomes_api_error() -> None:
    with pytest.raises(HumbleApiError, match="not valid JSON"):
        _run_with(
            lambda _: httpx.Response(200, text="<html>"),
            lambda client: client.test_auth(),
        )
