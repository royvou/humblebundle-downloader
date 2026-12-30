from __future__ import annotations

import asyncio
import hashlib
import signal
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest

from humblebundle_downloader import downloader
from humblebundle_downloader.downloader import download_pending, verify_files
from humblebundle_downloader.humble_api import HumbleApiClient
from humblebundle_downloader.models import RemoteFile
from humblebundle_downloader.state import StateStore, StoredFile

CONTENT = b"file contents"
CONTENT_MD5 = hashlib.md5(CONTENT).hexdigest()


def _order_payload(files: dict[str, str | None]) -> dict[str, object]:
    return {
        "product": {"human_name": "Bundle"},
        "subproducts": [
            {
                "human_name": "Item",
                "machine_name": "item",
                "downloads": [
                    {
                        "platform": "ebook",
                        "download_struct": [
                            {
                                "name": name,
                                "md5": md5,
                                "url": {"web": f"https://cdn.example.test/{name}"},
                            }
                            for name, md5 in files.items()
                        ],
                    }
                ],
            }
        ],
    }


class Harness:
    """A store synced with one order, plus a fake Humble server and CDN."""

    def __init__(self, tmp_path: Path) -> None:
        self.output_dir = tmp_path / "downloads"
        self.store = StateStore(tmp_path / "hb.sqlite3")
        self.payload: dict[str, object] = {}
        self.cdn_requests: list[str] = []
        self.cdn_responses: list[httpx.Response] = []
        self.broken_orders: set[str] = set()
        self.broken_response = httpx.Response(404)
        self.order_errors: dict[str, str] = {}

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.humblebundle.com":
            if request.url.path.rsplit("/", 1)[1] in self.broken_orders:
                return self.broken_response
            return httpx.Response(200, json=self.payload)
        self.cdn_requests.append(request.url.path)
        if self.cdn_responses:
            return self.cdn_responses.pop(0)
        return httpx.Response(200, content=CONTENT)

    def sync(self, files: dict[str, str | None]) -> None:
        self.payload = _order_payload(files)

        async def run() -> None:
            async with self.client() as client:
                await downloader.sync_orders(
                    client=client,
                    store=self.store,
                    order_keys=["KEY"],
                    output_dir=self.output_dir,
                )

        asyncio.run(run())

    def client(self) -> HumbleApiClient:
        return HumbleApiClient("session", transport=httpx.MockTransport(self._handle))

    def download(
        self, *, formats: tuple[str, ...] = (), concurrency: int = 2
    ) -> tuple[int, int]:
        async def run() -> tuple[int, int, dict[str, str]]:
            async with self.client() as client:
                return await download_pending(
                    client=client,
                    store=self.store,
                    output_dir=self.output_dir,
                    formats=formats,
                    platforms=(),
                    concurrency=concurrency,
                )

        completed, failed, self.order_errors = asyncio.run(run())
        return completed, failed

    def verify(
        self, *, formats: tuple[str, ...] = (), concurrency: int = 1
    ) -> tuple[int, int]:
        return verify_files(
            store=self.store,
            output_dir=self.output_dir,
            formats=formats,
            platforms=(),
            concurrency=concurrency,
        )

    def path(self, name: str) -> Path:
        return self.output_dir / "Bundle" / "Item" / name

    def write(self, name: str, contents: bytes) -> None:
        self.path(name).parent.mkdir(parents=True, exist_ok=True)
        self.path(name).write_bytes(contents)

    def stored(self, name: str) -> StoredFile:
        return next(file for file in self.store.list_files() if file.filename == name)


@pytest.fixture
def harness(tmp_path: Path, monkeypatch):
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(downloader.asyncio, "sleep", no_sleep)
    harness = Harness(tmp_path)
    yield harness
    harness.store.close()


def test_download_writes_file_and_marks_complete(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5, "b.pdf": None})

    assert harness.download() == (2, 0)

    assert harness.path("a.pdf").read_bytes() == CONTENT
    assert harness.path("b.pdf").read_bytes() == CONTENT
    assert harness.store.status_counts() == {"complete": 2}
    assert not list(harness.output_dir.rglob("*.part"))


def test_download_only_touches_files_matching_filters(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5, "b.epub": CONTENT_MD5})

    assert harness.download(formats=("pdf",)) == (1, 0)

    assert harness.cdn_requests == ["/a.pdf"]
    assert harness.stored("b.epub").status == "pending"


def test_download_reuses_valid_existing_files(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5, "no-md5.pdf": None})
    harness.write("a.pdf", CONTENT)
    harness.write("no-md5.pdf", b"anything")

    assert harness.download() == (2, 0)

    assert harness.cdn_requests == []
    assert harness.store.status_counts() == {"complete": 2}
    assert harness.path("no-md5.pdf").read_bytes() == b"anything"


def test_download_replaces_existing_file_with_wrong_md5(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})
    harness.write("a.pdf", b"corrupt")

    assert harness.download() == (1, 0)

    assert harness.path("a.pdf").read_bytes() == CONTENT


def test_download_fails_file_missing_from_order_metadata(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5, "gone.pdf": CONTENT_MD5})
    harness.payload = _order_payload({"a.pdf": CONTENT_MD5})

    assert harness.download() == (1, 1)

    assert harness.stored("gone.pdf").status == "failed"
    assert (
        harness.stored("gone.pdf").last_error
        == "File is no longer present in the synced order metadata."
    )


def test_download_recovers_after_transient_failure(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})
    harness.cdn_responses = [httpx.Response(503), httpx.Response(200, content=b"bad")]

    assert harness.download() == (1, 0)

    assert len(harness.cdn_requests) == 3
    assert harness.path("a.pdf").read_bytes() == CONTENT


@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"status_code": 503}, "Download failed with status 503."),
        ({"status_code": 408}, "Download failed with status 408."),
        ({"status_code": 429}, "Download failed with status 429."),
        (
            {"status_code": 200, "content": b"bad"},
            "Downloaded file failed MD5 verification.",
        ),
    ],
)
def test_download_marks_failed_after_three_attempts(
    harness: Harness, response: dict, message: str
) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})
    harness.cdn_responses = [httpx.Response(**response) for _ in range(3)]

    assert harness.download() == (0, 1)

    assert len(harness.cdn_requests) == 3
    assert harness.stored("a.pdf").status == "failed"
    assert harness.stored("a.pdf").last_error == message
    assert not harness.path("a.pdf").exists()
    assert not list(harness.output_dir.rglob("*.part"))


@pytest.mark.parametrize("concurrency", [1, 4])
def test_verify_requeues_missing_and_corrupt_files(
    harness: Harness, concurrency: int
) -> None:
    harness.sync(
        {
            "good.pdf": CONTENT_MD5,
            "no-md5.pdf": None,
            "corrupt.pdf": CONTENT_MD5,
            "missing.pdf": CONTENT_MD5,
            "filtered.epub": CONTENT_MD5,
        }
    )
    harness.write("good.pdf", CONTENT)
    harness.write("no-md5.pdf", b"anything")
    harness.write("corrupt.pdf", b"corrupt")

    assert harness.verify(formats=("pdf",), concurrency=concurrency) == (4, 2)

    assert harness.stored("good.pdf").status == "complete"
    assert harness.stored("no-md5.pdf").status == "complete"
    corrupt = harness.stored("corrupt.pdf")
    assert (corrupt.status, corrupt.last_error) == (
        "pending",
        "Local file failed MD5 verification.",
    )
    missing = harness.stored("missing.pdf")
    assert (missing.status, missing.last_error) == (
        "pending",
        "Local file is missing.",
    )
    assert harness.stored("filtered.epub").last_error is None


@pytest.mark.parametrize("concurrency", [1, 4])
def test_verify_keeps_results_when_interrupted(
    harness: Harness, monkeypatch, concurrency: int
) -> None:
    harness.sync({"a.pdf": CONTENT_MD5, "b.pdf": CONTENT_MD5})
    harness.write("a.pdf", CONTENT)
    harness.write("b.pdf", CONTENT)

    def interrupt_on_b(path: Path) -> str:
        if path.name == "b.pdf":
            raise KeyboardInterrupt
        return CONTENT_MD5

    monkeypatch.setattr(downloader, "md5_for_file", interrupt_on_b)

    with pytest.raises(KeyboardInterrupt):
        harness.verify(concurrency=concurrency)

    assert harness.stored("a.pdf").status == "complete"
    assert harness.stored("b.pdf").status == "pending"


def test_download_concurrency_limits_hashing_of_existing_files(
    harness: Harness, monkeypatch
) -> None:
    names = [f"{number}.pdf" for number in range(8)]
    harness.sync(dict.fromkeys(names, CONTENT_MD5))
    for name in names:
        harness.write(name, CONTENT)

    lock = threading.Lock()
    active = 0
    peak = 0

    def slow_md5(_: Path) -> str:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return CONTENT_MD5

    monkeypatch.setattr(downloader, "md5_for_file", slow_md5)

    assert harness.download(concurrency=2) == (8, 0)
    assert peak <= 2


@pytest.mark.parametrize("status", [403, 404, 410])
def test_download_does_not_retry_permanent_errors(
    harness: Harness, status: int
) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})
    harness.cdn_responses = [httpx.Response(status)]

    assert harness.download() == (0, 1)

    assert len(harness.cdn_requests) == 1
    assert (
        harness.stored("a.pdf").last_error == f"Download failed with status {status}."
    )


@pytest.mark.parametrize("md5", [CONTENT_MD5, None])
def test_download_continues_past_unreadable_existing_file(
    harness: Harness, md5: str | None
) -> None:
    harness.sync({"a.pdf": md5, "b.pdf": CONTENT_MD5})
    harness.path("a.pdf").mkdir(parents=True)

    assert harness.download() == (1, 1)

    assert harness.stored("a.pdf").status == "failed"
    assert harness.stored("a.pdf").last_error
    assert harness.stored("b.pdf").status == "complete"


def test_download_records_error_type_when_message_is_empty(
    harness: Harness, monkeypatch
) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})

    def time_out(*_: object) -> None:
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(HumbleApiClient, "stream", time_out)

    assert harness.download() == (0, 1)
    assert harness.stored("a.pdf").last_error == "ReadTimeout"


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(404), "Order key 'BROKEN' was not found."),
        (
            httpx.Response(200, text="null"),
            "Failed to fetch order 'BROKEN': unexpected response.",
        ),
    ],
)
def test_download_skips_only_orders_that_cannot_be_fetched(
    harness: Harness, response: httpx.Response, message: str
) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})
    harness.store.upsert_order_files(
        "BROKEN",
        "Other",
        [
            RemoteFile(
                order_key="BROKEN",
                bundle_name="Other",
                item_machine_name="item",
                item_name="Item",
                platform="ebook",
                label="pdf",
                filename="b.pdf",
                md5=None,
                url="https://cdn.example.test/b.pdf",
                source_id="BROKEN|b",
                relative_path="Other/Item/b.pdf",
            )
        ],
    )
    harness.broken_orders = {"BROKEN"}
    harness.broken_response = response

    assert harness.download() == (1, 0)

    assert harness.order_errors == {"BROKEN": message}
    assert harness.stored("a.pdf").status == "complete"
    assert harness.stored("b.pdf").status == "pending"


def test_verify_does_not_overwrite_newer_sync(harness: Harness, monkeypatch) -> None:
    harness.sync({"a.pdf": CONTENT_MD5, "b.pdf": CONTENT_MD5})
    harness.write("a.pdf", CONTENT)
    harness.write("b.pdf", CONTENT)

    def sync_while_hashing_b(path: Path) -> str:
        if path.name == "b.pdf":
            harness.sync({"a.pdf": "newer", "b.pdf": CONTENT_MD5})
        return CONTENT_MD5

    monkeypatch.setattr(downloader, "md5_for_file", sync_while_hashing_b)

    assert harness.verify() == (2, 0)

    assert harness.stored("a.pdf").status == "pending"
    assert harness.stored("b.pdf").status == "complete"


def test_verify_concurrency_hashes_files_in_parallel(
    harness: Harness, monkeypatch
) -> None:
    names = [f"{number}.pdf" for number in range(6)]
    harness.sync(dict.fromkeys(names, CONTENT_MD5))
    for name in names:
        harness.write(name, CONTENT)

    # Every hash waits for a second one, so this only passes with real overlap.
    pair = threading.Barrier(2, timeout=5)
    lock = threading.Lock()
    active = 0
    peak = 0

    def paired_md5(_: Path) -> str:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        pair.wait()
        with lock:
            active -= 1
        return CONTENT_MD5

    monkeypatch.setattr(downloader, "md5_for_file", paired_md5)

    assert harness.verify(concurrency=2) == (6, 0)
    assert peak == 2


def test_parallel_verify_keeps_finished_results_on_ctrl_c(
    harness: Harness, monkeypatch
) -> None:
    harness.sync(dict.fromkeys(["a.pdf", "b.pdf", "c.pdf"], CONTENT_MD5))
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        harness.write(name, CONTENT)
    main_thread = threading.main_thread().ident
    assert main_thread is not None

    def md5(path: Path) -> str:
        if path.name == "a.pdf":
            time.sleep(0.3)
        if path.name == "c.pdf":
            # b.pdf is done, but the first file is still being hashed.
            signal.pthread_kill(main_thread, signal.SIGINT)
        return CONTENT_MD5

    monkeypatch.setattr(downloader, "md5_for_file", md5)

    # SIGINT is ignored when the tests run as a background job.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            harness.verify(concurrency=2)
    finally:
        signal.signal(signal.SIGINT, previous)

    assert harness.store.status_counts() == {"complete": 3}


def test_parallel_verify_stops_hashing_when_the_database_fails(
    harness: Harness, monkeypatch
) -> None:
    names = [f"{number:02}.pdf" for number in range(25)]
    harness.sync(dict.fromkeys(names, CONTENT_MD5))
    for name in names[1:]:
        harness.write(name, CONTENT)
    failed = threading.Event()
    hashed: list[str] = []

    def md5(path: Path) -> str:
        hashed.append(path.name)
        assert failed.wait(5)
        return CONTENT_MD5

    def fail(*_: object) -> None:
        failed.set()
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(downloader, "md5_for_file", md5)
    monkeypatch.setattr(harness.store, "mark_pending", fail)
    monkeypatch.setattr(harness.store, "mark_verified", fail)
    before = threading.active_count()

    with pytest.raises(sqlite3.OperationalError):
        harness.verify(concurrency=2)

    assert threading.active_count() == before
    assert len(hashed) < 24


def test_download_stops_on_database_errors(harness: Harness, monkeypatch) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})

    def locked(_: int) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(harness.store, "mark_downloading", locked)

    with pytest.raises(sqlite3.OperationalError):
        harness.download()

    assert harness.stored("a.pdf").status == "pending"


def test_sync_keeps_files_when_response_is_not_an_order(harness: Harness) -> None:
    harness.sync({"a.pdf": CONTENT_MD5})
    harness.payload = {"message": "service unavailable"}

    async def run() -> dict[str, str]:
        async with harness.client() as client:
            *_, errors = await downloader.sync_orders(
                client=client,
                store=harness.store,
                order_keys=["KEY"],
                output_dir=harness.output_dir,
            )
            return errors

    assert asyncio.run(run()) == {
        "KEY": "Failed to fetch order 'KEY': unexpected response."
    }
    assert [file.filename for file in harness.store.list_files()] == ["a.pdf"]
