from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from .humble_api import HumbleApiClient, HumbleApiError, NoUsableResponseError
from .models import RemoteFile, matches_filters, parse_order_payload
from .state import PathMigration, StateStore, StoredFile


class PermanentDownloadError(RuntimeError):
    """Raised when retrying the same download cannot help."""


def md5_for_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "md5").hexdigest()


def _list_matching_files(
    store: StateStore,
    *,
    formats: tuple[str, ...],
    platforms: tuple[str, ...],
    statuses: tuple[str, ...] | None = None,
) -> list[StoredFile]:
    return [
        file
        for file in store.list_files(statuses=statuses)
        if matches_filters(
            filename=file.filename,
            platform=file.platform,
            formats=formats,
            platforms=platforms,
        )
    ]


async def _fetch_order_files(
    client: HumbleApiClient, order_keys: list[str]
) -> tuple[dict[str, tuple[str, list[RemoteFile]]], dict[str, HumbleApiError]]:
    """Return each order's bundle name and files, plus errors for orders that failed."""
    payloads, errors = await client.fetch_orders(order_keys, concurrency=2)
    orders: dict[str, tuple[str, list[RemoteFile]]] = {}
    for order_key, payload in payloads.items():
        try:
            orders[order_key] = parse_order_payload(order_key, payload)
        except ValueError as exc:
            errors[order_key] = NoUsableResponseError(
                f"Failed to fetch order '{order_key}': {exc}"
            )
    return orders, errors


async def sync_orders(
    *,
    client: HumbleApiClient,
    store: StateStore,
    order_keys: list[str],
    output_dir: Path,
) -> tuple[int, int, int, int, dict[str, str]]:
    orders, errors = await _fetch_order_files(client, order_keys)
    for error in errors.values():
        if isinstance(error, NoUsableResponseError):
            raise error
    inserted = 0
    updated = 0
    migrated = 0
    skipped = 0
    for order_key, (bundle_name, remote_files) in orders.items():
        order_inserted, order_updated, migrations = store.upsert_order_files(
            order_key, bundle_name, remote_files
        )
        inserted += order_inserted
        updated += order_updated
        order_migrated, order_skipped = apply_path_migrations(
            store=store,
            output_dir=output_dir,
            migrations=migrations,
        )
        migrated += order_migrated
        skipped += order_skipped
    messages = {order_key: str(error) for order_key, error in errors.items()}
    return inserted, updated, migrated, skipped, messages


def apply_path_migrations(
    *,
    store: StateStore,
    output_dir: Path,
    migrations: list[PathMigration],
) -> tuple[int, int]:
    moved = 0
    skipped = 0
    for migration in migrations:
        source = output_dir / migration.old_relative_path
        destination = output_dir / migration.new_relative_path

        if not source.exists():
            continue
        if destination.exists():
            skipped += 1
            continue

        destination.parent.mkdir(parents=True, exist_ok=True)
        source.replace(destination)
        _remove_empty_parents(source.parent, output_dir)
        moved += 1

        if migration.restore_complete:
            store.mark_complete(migration.file_id)

    return moved, skipped


def _remove_empty_parents(path: Path, stop_at: Path) -> None:
    current = path
    stop_at = stop_at.resolve()
    while True:
        try:
            current_resolved = current.resolve()
        except OSError:
            break

        if current_resolved == stop_at:
            break

        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


async def _refresh_remote_files(
    client: HumbleApiClient, order_keys: list[str]
) -> tuple[dict[str, RemoteFile], dict[str, str]]:
    """Return remote files by source ID, plus errors for orders that failed."""
    orders, errors = await _fetch_order_files(client, order_keys)
    if errors and not orders:
        sample = "; ".join(f"{key}: {errors[key]}" for key in sorted(errors))
        raise RuntimeError(sample)

    remote_by_source = {
        remote_file.source_id: remote_file
        for _, remote_files in orders.values()
        for remote_file in remote_files
    }
    messages = {order_key: str(error) for order_key, error in errors.items()}
    return remote_by_source, messages


async def download_pending(
    *,
    client: HumbleApiClient,
    store: StateStore,
    output_dir: Path,
    formats: tuple[str, ...],
    platforms: tuple[str, ...],
    concurrency: int,
) -> tuple[int, int, dict[str, str]]:
    """Download pending files; files of orders that can't be fetched stay pending."""
    output_dir.mkdir(parents=True, exist_ok=True)
    store.reset_incomplete_downloads()

    candidates = _list_matching_files(
        store, formats=formats, platforms=platforms, statuses=("pending",)
    )
    if not candidates:
        return 0, 0, {}

    remote_by_source, order_errors = await _refresh_remote_files(
        client, sorted({file.order_key for file in candidates})
    )

    candidates = [file for file in candidates if file.order_key not in order_errors]

    semaphore = asyncio.Semaphore(concurrency)
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        transient=False,
    )
    completed = 0
    failed = 0

    with progress:
        task_id = progress.add_task("Overall", total=len(candidates))

        async def fetch(file: StoredFile) -> None:
            remote_file = remote_by_source.get(file.source_id)
            if remote_file is None:
                raise RuntimeError(
                    "File is no longer present in the synced order metadata."
                )

            destination = output_dir / file.relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                if not file.md5:
                    # Nothing to compare, but it must at least be a readable file.
                    destination.open("rb").close()
                    return
                if await asyncio.to_thread(md5_for_file, destination) == file.md5:
                    return

            store.mark_downloading(file.id)
            file_task_id = progress.add_task(file.filename, total=None)
            try:
                await _download_to_path(
                    client, remote_file, destination, progress, file_task_id
                )
            finally:
                progress.update(file_task_id, visible=False)

        async def process(file: StoredFile) -> None:
            nonlocal completed, failed
            try:
                async with semaphore:
                    await fetch(file)
            except sqlite3.Error:
                raise  # The database failed, not this file.
            except Exception as exc:  # noqa: BLE001
                store.mark_failed(file.id, str(exc) or type(exc).__name__)
                failed += 1
            else:
                store.mark_complete(file.id)
                completed += 1
            progress.advance(task_id)

        await asyncio.gather(*(process(file) for file in candidates))

    return completed, failed, order_errors


async def _download_to_path(
    client: HumbleApiClient,
    remote_file: RemoteFile,
    destination: Path,
    progress: Progress,
    task_id: int,
) -> None:
    part_path = destination.with_name(f"{destination.name}.part")
    part_path.unlink(missing_ok=True)

    async def attempt() -> None:
        async with client.stream(remote_file.url) as response:
            status = response.status_code
            if status != 200:
                message = f"Download failed with status {status}."
                if 400 <= status < 500 and status not in (408, 429):
                    raise PermanentDownloadError(message)
                raise RuntimeError(message)
            total = response.headers.get("content-length")
            progress.update(
                task_id, total=int(total) if total and total.isdigit() else None
            )
            with part_path.open("wb") as handle:
                async for chunk in response.aiter_bytes(1024 * 64):
                    handle.write(chunk)
                    progress.advance(task_id, len(chunk))

        if remote_file.md5:
            digest = await asyncio.to_thread(md5_for_file, part_path)
            if digest != remote_file.md5:
                raise RuntimeError("Downloaded file failed MD5 verification.")
        part_path.replace(destination)

    for retry_delay in (1, 2, None):
        try:
            progress.update(task_id, completed=0)
            await attempt()
            return
        except Exception as exc:  # noqa: BLE001
            part_path.unlink(missing_ok=True)
            if retry_delay is None or isinstance(exc, PermanentDownloadError):
                raise
        await asyncio.sleep(retry_delay)


def verify_files(
    *,
    store: StateStore,
    output_dir: Path,
    formats: tuple[str, ...],
    platforms: tuple[str, ...],
    concurrency: int = 1,
) -> tuple[int, int]:
    files = _list_matching_files(store, formats=formats, platforms=platforms)
    valid_files: list[StoredFile] = []
    repaired = 0

    def check(file: StoredFile) -> tuple[StoredFile, str | None]:
        path = output_dir / file.relative_path
        if not path.exists():
            return file, "Local file is missing."
        if file.md5 and md5_for_file(path) != file.md5:
            return file, "Local file failed MD5 verification."
        valid_files.append(file)
        return file, None

    executor = ThreadPoolExecutor(concurrency) if concurrency > 1 else None
    try:
        try:
            if executor:
                futures = [executor.submit(check, file) for file in files]
                results = (future.result() for future in as_completed(futures))
            else:
                results = map(check, files)
            for file, problem in results:
                if problem:
                    store.mark_pending(file.id, problem)
                    repaired += 1
        finally:
            if executor:
                executor.shutdown(cancel_futures=True)
    finally:
        # One commit per valid file can take longer than hashing it, so commit them
        # together, including when the run is interrupted.
        store.mark_verified(valid_files)

    return len(files), repaired
