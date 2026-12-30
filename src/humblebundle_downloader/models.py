from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlparse

_INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_YEAR_PATTERN = re.compile(r"\b(19\d{2}|20\d{2}|21\d{2})\b")


@dataclass(frozen=True, slots=True)
class RemoteFile:
    order_key: str
    bundle_name: str
    item_machine_name: str
    item_name: str
    platform: str
    label: str
    filename: str
    md5: str | None
    url: str
    source_id: str
    relative_path: str


def sanitize_component(value: str) -> str:
    cleaned = _INVALID_PATH_CHARS.sub("_", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(".")
    return cleaned or "untitled"


def file_extension(filename: str) -> str:
    parts = filename.rsplit(".", 1)
    if len(parts) == 1:
        return ""
    return parts[1].lower()


def matches_filters(
    *,
    filename: str,
    platform: str,
    formats: tuple[str, ...],
    platforms: tuple[str, ...],
) -> bool:
    if formats and file_extension(filename) not in formats:
        return False
    if platforms and platform.lower() not in platforms:
        return False
    return True


def extract_order_key(value: str) -> str | None:
    candidate = value.strip()
    if not candidate or candidate.startswith("#"):
        return None

    parsed = urlparse(candidate)
    if parsed.scheme and parsed.netloc:
        query = parse_qs(parsed.query)
        for field in ("key", "s"):
            keys = query.get(field)
            if keys and keys[0].strip():
                return keys[0].strip()
        return None

    if re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
        return candidate

    return None


def parse_keys_text(contents: str) -> list[str]:
    keys: list[str] = []
    for line in contents.splitlines():
        key = extract_order_key(line)
        if key:
            keys.append(key)
    return keys


def _ensure_list(value: object) -> list[object]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _bundle_year(payload: dict[str, object], product: object) -> str | None:
    candidates: list[object] = [
        payload.get("orderdate"),
        payload.get("created"),
        payload.get("created_at"),
    ]
    if isinstance(product, dict):
        candidates.extend(
            [
                product.get("created"),
                product.get("created_at"),
            ]
        )

    for candidate in candidates:
        if not candidate:
            continue
        match = _YEAR_PATTERN.search(str(candidate))
        if match:
            return match.group(1)
    return None


def _source_id(
    order_key: str, item_machine_name: str, platform: str, label: str, filename: str
) -> str:
    return "|".join(
        [
            order_key,
            item_machine_name or sanitize_component(filename),
            platform.lower(),
            label.lower(),
            filename,
        ]
    )


def _append_to_stem(filename: str, suffix: str) -> str:
    stem, dot, extension = filename.rpartition(".")
    return f"{stem or filename}{suffix}{dot}{extension if dot else ''}"


def _with_unique_paths(files: list[RemoteFile]) -> list[RemoteFile]:
    name_counts = Counter(
        (file.bundle_name, file.item_name, file.filename) for file in files
    )

    updated: list[RemoteFile] = []
    used_paths: set[str] = set()
    for file in files:
        base_name = file.filename
        if name_counts[file.bundle_name, file.item_name, file.filename] > 1:
            label = sanitize_component(f"{file.platform}-{file.label}")
            base_name = _append_to_stem(base_name, f" [{label}]")

        folder = PurePosixPath(
            sanitize_component(file.bundle_name), sanitize_component(file.item_name)
        )
        filename = base_name
        counter = 2
        while str(folder / filename) in used_paths:
            filename = _append_to_stem(base_name, f" ({counter})")
            counter += 1

        relative_path = str(folder / filename)
        used_paths.add(relative_path)
        updated.append(replace(file, filename=filename, relative_path=relative_path))

    return updated


def parse_order_payload(
    order_key: str, payload: dict[str, object]
) -> tuple[str, list[RemoteFile]]:
    product = payload.get("product") or {}
    raw_bundle_name = str(
        getattr(product, "get", lambda *_: "")("human_name", "") or order_key
    )
    bundle_year = _bundle_year(payload, product)
    bundle_name = sanitize_component(
        f"{raw_bundle_name} ({bundle_year})" if bundle_year else raw_bundle_name
    )

    files: list[RemoteFile] = []
    for subproduct in _ensure_list(payload.get("subproducts")):
        if not isinstance(subproduct, dict):
            continue

        item_name = sanitize_component(str(subproduct.get("human_name") or "untitled"))
        item_machine_name = str(subproduct.get("machine_name") or item_name)
        downloads = _ensure_list(subproduct.get("downloads"))
        for download in downloads:
            if not isinstance(download, dict):
                continue
            platform = str(download.get("platform") or "unknown").lower()
            structures = _ensure_list(download.get("download_struct"))
            for structure in structures:
                if not isinstance(structure, dict):
                    continue

                url_info = structure.get("url")
                if not isinstance(url_info, dict) or not url_info.get("web"):
                    continue

                url = str(url_info["web"])
                filename = PurePosixPath(urlparse(url).path).name
                if not filename:
                    continue

                label = str(
                    structure.get("name") or file_extension(filename) or "download"
                ).lower()
                md5 = structure.get("md5")
                normalized_md5 = str(md5).lower() if md5 else None
                source_id = _source_id(
                    order_key, item_machine_name, platform, label, filename
                )

                files.append(
                    RemoteFile(
                        order_key=order_key,
                        bundle_name=bundle_name,
                        item_machine_name=item_machine_name,
                        item_name=item_name,
                        platform=platform,
                        label=label,
                        filename=filename,
                        md5=normalized_md5,
                        url=url,
                        source_id=source_id,
                        relative_path="",
                    )
                )

    return bundle_name, _with_unique_paths(files)
