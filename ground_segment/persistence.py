"""Durable SQLite state across Azure revisions.

The Container App filesystem is wiped on every new revision. At boot the last blob snapshot is restored over
an absent local DB; while running, a consistent copy of the live DB is re-uploaded every SNAPSHOT_INTERVAL_S
(and once more on shutdown). `db_snapshot_url` is the full blob URL including a container SAS (read/create/write).
Every failure is fail-open: the supervisor keeps running on its local DB.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .config import GroundConfig

log = logging.getLogger("spacerace.persistence")

SNAPSHOT_INTERVAL_S = 15.0
# Workflows in an older snapshot no longer match the game (uploads were failing or the app was down):
# restoring them would re-dispatch spends for steps that already ran. Start empty instead.
SNAPSHOT_MAX_AGE_S = 300.0
RESTORE_ATTEMPTS = 3
RESTORE_RETRY_S = 2.0
_HEADERS = {"x-ms-version": "2021-08-06"}
# Newer boot wins: during a revision cutover the old replica keeps running for a while and must not
# overwrite its successor's snapshot (it would be restored as stale state on the next restart).
_BOOT_STAMP = time.time_ns()
_BOOT_META = "x-ms-meta-boot"


class _DropBlobRequestLogs(logging.Filter):
    """httpx logs every request URL at INFO, and the snapshot URL carries the SAS."""

    def filter(self, record: logging.LogRecord) -> bool:
        return ".blob.core.windows.net" not in record.getMessage()


logging.getLogger("httpx").addFilter(_DropBlobRequestLogs())


class SupersededError(RuntimeError):
    """A replica that booted later owns the snapshot blob."""


class SnapshotError(RuntimeError):
    """Blob request failed. Carries no URL: httpx messages include it, and the URL holds the SAS."""


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    return type(exc).__name__


def enabled(config: GroundConfig) -> bool:
    return config.db_snapshot_url.startswith("https://")


def _is_sound(path: Path) -> bool:
    try:
        conn = sqlite3.connect(path)
        try:
            return conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            conn.close()
    except sqlite3.Error:
        return False


async def restore_snapshot(config: GroundConfig) -> bool:
    """Download the last snapshot when no local DB exists. Must run before GroundDB opens the file."""
    db_path = Path(config.db_path)
    if not enabled(config) or db_path.exists():
        return False
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=8.0)) as http:
            for attempt in range(1, RESTORE_ATTEMPTS + 1):
                try:
                    r = await http.get(config.db_snapshot_url, headers=_HEADERS)
                    if r.status_code != 404:
                        r.raise_for_status()
                    break
                except httpx.HTTPError as exc:
                    log.warning("DB snapshot restore attempt %d/%d failed: %s", attempt, RESTORE_ATTEMPTS, _describe(exc))
                    if attempt == RESTORE_ATTEMPTS:
                        raise
                    await asyncio.sleep(RESTORE_RETRY_S)
        if r.status_code == 404:
            log.info("No DB snapshot in blob storage; starting with an empty DB")
            return False
        age_s = time.time() - parsedate_to_datetime(r.headers["Last-Modified"]).timestamp()
        if age_s > SNAPSHOT_MAX_AGE_S:
            log.warning("DB snapshot is %.0fs old (> %.0fs); starting with an empty DB", age_s, SNAPSHOT_MAX_AGE_S)
            return False
        db_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = db_path.with_name(db_path.name + ".restore")
        tmp.write_bytes(r.content)
        if not _is_sound(tmp):
            tmp.unlink()
            log.error("DB snapshot failed quick_check (%d bytes); starting with an empty DB", len(r.content))
            return False
        os.replace(tmp, db_path)
        log.info("Restored DB snapshot from blob storage (%d bytes, %.0fs old)", len(r.content), age_s)
        return True
    except Exception as exc:
        log.error("DB snapshot restore failed (%s); starting with an empty DB", _describe(exc))
        return False


def _snapshot_bytes(db_path: str) -> bytes:
    src = sqlite3.connect(db_path, timeout=15.0)
    dst = sqlite3.connect(":memory:")
    try:
        src.backup(dst)  # one read transaction: consistent copy, WAL writers are not blocked
        return dst.serialize()
    finally:
        dst.close()
        src.close()


async def upload_snapshot(config: GroundConfig) -> int:
    """Upload a consistent copy of the live DB; returns its size in bytes. Raises SupersededError once a newer replica owns the blob."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=8.0)) as http:
            head = await http.head(config.db_snapshot_url, headers=_HEADERS)
            if head.status_code == 200 and int(head.headers.get(_BOOT_META) or 0) > _BOOT_STAMP:
                raise SupersededError("a newer replica owns the DB snapshot")
            data = await asyncio.to_thread(_snapshot_bytes, config.db_path)
            r = await http.put(
                config.db_snapshot_url,
                content=data,
                headers={**_HEADERS, "x-ms-blob-type": "BlockBlob", _BOOT_META: str(_BOOT_STAMP)},
            )
            r.raise_for_status()
    except httpx.HTTPError as exc:
        raise SnapshotError(_describe(exc)) from None
    return len(data)


async def run_snapshot_loop(config: GroundConfig) -> None:
    failures = 0
    while True:
        await asyncio.sleep(SNAPSHOT_INTERVAL_S)
        try:
            size = await upload_snapshot(config)
            if failures:
                log.info("DB snapshot upload recovered (%d bytes)", size)
            failures = 0
        except SupersededError as exc:
            log.warning("DB snapshot loop stopped: %s", exc)
            return
        except Exception as exc:
            failures += 1
            if failures in (1, 10) or failures % 100 == 0:
                log.warning("DB snapshot upload failed (%d in a row): %s", failures, exc)
