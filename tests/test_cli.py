from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from typer.testing import CliRunner

from humblebundle_downloader import cli
from humblebundle_downloader.cli import app
from humblebundle_downloader.humble_api import HumbleApiClient
from humblebundle_downloader.models import RemoteFile
from humblebundle_downloader.state import StateStore


@pytest.fixture(autouse=True)
def no_local_filters(monkeypatch) -> None:
    monkeypatch.setenv("HB_FORMATS", "")
    monkeypatch.setenv("HB_PLATFORMS", "")


def test_sync_requires_keys(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_SESSION", "session")
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))

    runner = CliRunner()
    with (
        patch("humblebundle_downloader.cli.HumbleApiClient.test_auth", new=AsyncMock()),
        patch(
            "humblebundle_downloader.cli.HumbleApiClient.discover_order_keys",
            new=AsyncMock(return_value=["ABC123"]),
        ),
        patch(
            "humblebundle_downloader.cli.sync_orders",
            new=AsyncMock(return_value=(0, 0, 0, 0, {})),
        ),
    ):
        result = runner.invoke(app, ["sync"])

    assert result.exit_code == 0
    assert "Discovered 1 order key(s)" in result.output


def test_sync_rejects_empty_keys_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_SESSION", "session")
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))
    keys_file = tmp_path / "keys.txt"
    keys_file.write_text(
        "# Add one order key or full downloads URL per line.\n",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(app, ["sync", "--keys-file", str(keys_file)])

    assert result.exit_code != 0
    assert "No valid order keys found" in result.output


def test_status_runs_with_empty_database(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))

    runner = CliRunner()
    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0
    assert "Orders" in result.output
    assert "0" in result.output


def test_init_creates_env_and_keys_files(tmp_path: Path) -> None:
    runner = CliRunner()
    env_file = tmp_path / ".env"
    keys_file = tmp_path / "keys.txt"

    result = runner.invoke(
        app,
        [
            "init",
            "--env-file",
            str(env_file),
            "--keys-file",
            str(keys_file),
        ],
    )

    assert result.exit_code == 0
    assert env_file.exists()
    assert keys_file.exists()
    assert "HB_SESSION" in env_file.read_text(encoding="utf-8")
    assert "downloads?key" in keys_file.read_text(encoding="utf-8")


def test_init_does_not_overwrite_without_force(tmp_path: Path) -> None:
    runner = CliRunner()
    env_file = tmp_path / ".env"
    keys_file = tmp_path / "keys.txt"
    env_file.write_text("HB_SESSION=original\n", encoding="utf-8")
    keys_file.write_text("ABC123\n", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "init",
            "--env-file",
            str(env_file),
            "--keys-file",
            str(keys_file),
        ],
    )

    assert result.exit_code == 0
    assert env_file.read_text(encoding="utf-8") == "HB_SESSION=original\n"
    assert keys_file.read_text(encoding="utf-8") == "ABC123\n"
    assert "exists" in result.output


def test_sync_accepts_positional_keys_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_SESSION", "session")
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))
    keys_file = tmp_path / "keys.txt"
    keys_file.write_text("ABC123\n", encoding="utf-8")

    runner = CliRunner()
    with (
        patch("humblebundle_downloader.cli.HumbleApiClient.test_auth", new=AsyncMock()),
        patch(
            "humblebundle_downloader.cli.sync_orders",
            new=AsyncMock(return_value=(0, 0, 0, 0, {})),
        ),
    ):
        result = runner.invoke(app, ["sync", str(keys_file)])

    assert result.exit_code == 0
    assert "Synced 1 order(s)." in result.output


def test_sync_uses_account_discovery_when_keys_are_omitted(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("HB_SESSION", "session")
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))

    runner = CliRunner()
    with (
        patch("humblebundle_downloader.cli.HumbleApiClient.test_auth", new=AsyncMock()),
        patch(
            "humblebundle_downloader.cli.HumbleApiClient.discover_order_keys",
            new=AsyncMock(return_value=["ABC123", "XYZ789"]),
        ),
        patch(
            "humblebundle_downloader.cli.sync_orders",
            new=AsyncMock(return_value=(4, 0, 0, 0, {})),
        ),
    ):
        result = runner.invoke(app, ["sync"])

    assert result.exit_code == 0
    assert "Discovered 2 order key(s)" in result.output
    assert "Inserted 4 file record(s)" in result.output


def test_download_rejects_invalid_concurrency(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_SESSION", "session")
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))

    runner = CliRunner()
    result = runner.invoke(app, ["download", "--concurrency", "0"])

    assert result.exit_code != 0
    assert "--concurrency must be at least 1" in result.output


def _use_fake_server(monkeypatch, tmp_path: Path, handler) -> list[str]:
    """Route the CLI's API client to handler and record the requested paths."""
    requests: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return handler(request)

    monkeypatch.setenv("HB_SESSION", "session")
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))
    monkeypatch.setenv("HB_OUTPUT_DIR", str(tmp_path / "downloads"))
    monkeypatch.setattr(
        cli,
        "HumbleApiClient",
        lambda session: HumbleApiClient(session, transport=httpx.MockTransport(record)),
    )
    return requests


@pytest.mark.parametrize("command", [["auth", "test"], ["sync"], ["download"]])
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "HB_SESSION is invalid or expired."),
        (500, "Failed to validate HB_SESSION (500)."),
    ],
)
def test_api_errors_are_reported_with_exit_code_1(
    tmp_path: Path, monkeypatch, command: list[str], status: int, message: str
) -> None:
    _use_fake_server(monkeypatch, tmp_path, lambda _: httpx.Response(status))

    result = CliRunner().invoke(app, command)

    assert result.exit_code == 1
    assert result.output.strip() == message


def test_auth_test_reports_valid_session(tmp_path: Path, monkeypatch) -> None:
    _use_fake_server(monkeypatch, tmp_path, lambda _: httpx.Response(200, json=[]))

    result = CliRunner().invoke(app, ["auth", "test"])

    assert result.exit_code == 0
    assert "HB_SESSION is valid." in result.output


def test_sync_reports_account_without_orders(tmp_path: Path, monkeypatch) -> None:
    _use_fake_server(monkeypatch, tmp_path, lambda _: httpx.Response(200, json=[]))

    result = CliRunner().invoke(app, ["sync"])

    assert result.exit_code == 1
    assert "No order keys were discovered for this account." in result.output


def test_sync_deduplicates_keys_in_order(tmp_path: Path, monkeypatch) -> None:
    keys_file = tmp_path / "keys.txt"
    keys_file.write_text("B\nC\nA\n", encoding="utf-8")
    sync_orders = AsyncMock(return_value=(0, 0, 0, 0, {}))
    monkeypatch.setattr(cli, "sync_orders", sync_orders)
    requests = _use_fake_server(
        monkeypatch, tmp_path, lambda _: httpx.Response(200, json=[])
    )

    result = CliRunner().invoke(
        app, ["sync", "--key", "A", "--key", "B", str(keys_file)]
    )

    assert result.exit_code == 0
    assert sync_orders.await_args.kwargs["order_keys"] == ["A", "B", "C"]
    assert requests == ["/api/v1/user/order"]


def test_download_reports_metadata_refresh_failure(tmp_path: Path, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/user/order":
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    _use_fake_server(monkeypatch, tmp_path, handler)
    with StateStore(tmp_path / "hb.sqlite3") as store:
        store.upsert_order_files(
            "KEY",
            "Bundle",
            [
                RemoteFile(
                    order_key="KEY",
                    bundle_name="Bundle",
                    item_machine_name="item",
                    item_name="Item",
                    platform="ebook",
                    label="pdf",
                    filename="a.pdf",
                    md5=None,
                    url="https://cdn.example.test/a.pdf",
                    source_id="KEY|a",
                    relative_path="Bundle/Item/a.pdf",
                )
            ],
        )

    result = CliRunner().invoke(app, ["download"])

    assert result.exit_code == 1
    assert "KEY: Order key 'KEY' was not found." in result.output


def test_status_lists_at_most_ten_recent_failures(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))
    files = [
        RemoteFile(
            order_key="KEY",
            bundle_name="B",
            item_machine_name="item",
            item_name="I",
            platform="ebook",
            label="pdf",
            filename=f"f{number:02}.pdf",
            md5=None,
            url="https://cdn.example.test/f.pdf",
            source_id=f"KEY|{number}",
            relative_path=f"B/I/f{number:02}.pdf",
        )
        for number in range(12)
    ]
    with StateStore(tmp_path / "hb.sqlite3") as store:
        store.upsert_order_files("KEY", "B", files)
        for file in store.list_files():
            store.mark_failed(file.id, "boom")

    result = CliRunner().invoke(app, ["status"])

    assert result.exit_code == 0
    assert "f09.pdf" in result.output
    assert "f10.pdf" not in result.output


def test_sync_discovery_requests_order_list_once(tmp_path: Path, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/user/order":
            return httpx.Response(200, json=[{"gamekey": "ABC123"}])
        return httpx.Response(200, json={"product": {"human_name": "Bundle"}})

    requests = _use_fake_server(monkeypatch, tmp_path, handler)

    result = CliRunner().invoke(app, ["sync"])

    assert result.exit_code == 0
    assert requests == ["/api/v1/user/order", "/api/v1/order/ABC123"]


def test_verify_rejects_invalid_concurrency(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HB_DB_PATH", str(tmp_path / "hb.sqlite3"))

    result = CliRunner().invoke(app, ["verify", "--concurrency", "0"])

    assert result.exit_code == 2


def test_download_reports_skipped_orders(tmp_path: Path, monkeypatch) -> None:
    _use_fake_server(monkeypatch, tmp_path, lambda _: httpx.Response(200, json=[]))
    monkeypatch.setattr(
        cli, "download_pending", AsyncMock(return_value=(3, 0, {"KEY": "not found"}))
    )

    result = CliRunner().invoke(app, ["download"])

    assert result.exit_code == 0
    assert "Completed 3 download(s)." in result.output
    assert "Skipped 1 order(s)" in result.output
    assert "KEY: not found" in result.output


@pytest.mark.parametrize("failure", ["timeout", "html", "null", "bad-url"])
def test_sync_fails_when_an_order_has_no_usable_response(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/user/order":
            return httpx.Response(200, json=[{"gamekey": "GOOD"}, {"gamekey": "BAD"}])
        if request.url.path.endswith("GOOD"):
            return httpx.Response(200, json={"product": {"human_name": "Bundle"}})
        if failure == "timeout":
            raise httpx.ReadTimeout("")
        download = {"url": {"web": "https://[broken/a.pdf"}}
        bodies = {
            "html": "<html>",
            "null": "null",
            "bad-url": json.dumps(
                {"subproducts": [{"downloads": [{"download_struct": [download]}]}]}
            ),
        }
        return httpx.Response(200, text=bodies[failure])

    _use_fake_server(monkeypatch, tmp_path, handler)

    result = CliRunner().invoke(app, ["sync"])

    assert result.exit_code == 1
    assert "Failed to fetch order 'BAD'" in result.output
    assert "Synced" not in result.output
