"""
Document Lifecycle & Customer Privacy Service for DropPrint Counter Server.
Enforces strict customer privacy:
- Automatically deletes printed customer files from disk 60 seconds (1 minute) after completion.
- Background sweeper cleans abandoned uploads (> 10 minutes) and lingering spool files.
- Strictly preserves database accounting rows (print_jobs, financial totals, event logs) for daily audits.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Set, Tuple

from app.core.config import settings
from app.core.database import get_db_connection
from app.state_machine import record_job_event_py

logger = logging.getLogger(__name__)

UPLOAD_DIR = settings.uploads_dir
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_CLEANUP_DELAY_SECONDS = settings.retention_seconds
DEFAULT_ABANDONED_TTL_SECONDS = settings.abandoned_ttl_seconds

TERMINAL_STATUSES = ("COMPLETED", "CANCELLED", "REJECTED", "FAILED")
ABANDONABLE_STATUSES = ("PENDING_PAYMENT", "UPLOADED")


class DocumentCleanupService:
    """Dedicated service for customer document lifecycle and privacy auto-purging."""

    _scheduled: Set[Tuple[str, Optional[str]]] = set()

    @classmethod
    async def _async_delete_file(
        cls,
        file_path: Path,
        delay_seconds: int = DEFAULT_CLEANUP_DELAY_SECONDS,
        job_id: Optional[str] = None,
    ) -> None:
        """Waits for delay_seconds then unlinks the customer document and associated spool files."""
        try:
            if delay_seconds > 0:
                await asyncio.sleep(delay_seconds)

            if file_path.exists():
                file_path.unlink(missing_ok=True)
                logger.info(
                    "🔒 [PRIVACY AUTO-PURGE] Customer file deleted after %ds: %s (job=%s)",
                    delay_seconds,
                    file_path.name,
                    job_id,
                )

            # Check and remove associated spool temporary files
            spool_candidates = [
                file_path.parent / f"spool_out_{file_path.stem}.pdf",
                file_path.parent / f"spool_out_{file_path.name}",
            ]
            for spool_file in spool_candidates:
                if spool_file.exists():
                    spool_file.unlink(missing_ok=True)
                    logger.info("🔒 [PRIVACY AUTO-PURGE] Removed spool temp file: %s", spool_file.name)

        except Exception as exc:
            logger.warning("Could not auto-delete customer file %s: %s", file_path, exc)
        finally:
            cls._scheduled.discard((str(file_path), job_id))

    @classmethod
    def schedule_cleanup(
        cls,
        file_path: Path | str,
        delay_seconds: int = DEFAULT_CLEANUP_DELAY_SECONDS,
        job_id: Optional[str] = None,
    ) -> None:
        """Schedules non-blocking file deletion after delay_seconds (default 60s)."""
        path_obj = Path(file_path)
        key = (str(path_obj), job_id)
        if key in cls._scheduled:
            return
        cls._scheduled.add(key)

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(cls._async_delete_file(path_obj, delay_seconds, job_id))
        except RuntimeError:
            # Fallback for synchronous threads
            t = threading.Timer(delay_seconds, lambda: path_obj.unlink(missing_ok=True))
            t.daemon = True
            t.start()

    @staticmethod
    def _upload_path(file_key: str) -> Path:
        return UPLOAD_DIR / Path(file_key).name

    @staticmethod
    def _age_seconds(timestamp: Optional[str]) -> int:
        if not timestamp:
            return 0
        try:
            if "T" in timestamp:
                dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            else:
                dt = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        except Exception:
            return 0

    @staticmethod
    def _unlink(path: Path) -> int:
        try:
            if path.is_file():
                path.unlink(missing_ok=True)
                return 1
        except OSError as exc:
            logger.warning("Could not delete %s: %s", path, exc)
        return 0

    @classmethod
    def _delete_spool_files(cls, disk_path: Path, min_age_seconds: float = 0) -> int:
        deleted = 0
        for name in (f"spool_out_{disk_path.name}", f"spool_out_{disk_path.stem}.pdf"):
            spool_file = disk_path.parent / name
            if not spool_file.is_file():
                continue
            # Respect the retention window so a print processor still writing
            # the virtual printer output is not cut off mid-job.
            if min_age_seconds and (time.time() - spool_file.stat().st_mtime) < min_age_seconds:
                continue
            deleted += cls._unlink(spool_file)
            logger.info("🔒 [SWEEPER PURGE] Removed associated spool out file: %s", spool_file.name)
        return deleted

    @classmethod
    def sweep_expired_files(
        cls,
        completed_delay: int = DEFAULT_CLEANUP_DELAY_SECONDS,
        abandoned_delay: int = DEFAULT_ABANDONED_TTL_SECONDS,
    ) -> int:
        """
        Sweeps file storage to auto-purge:
        1. Completed, Cancelled, Rejected, or Failed job files older than completed_delay seconds.
        2. Abandoned unprinted uploads (customer never paid) older than abandoned_delay;
           the job is auto-cancelled and its file removed.
        3. Orphaned upload/temp/spool output files with no job row, older than abandoned_delay.
        Database records remain 100% intact for accounting.
        """
        deleted_count = 0
        now = time.time()
        conn = None

        try:
            conn = get_db_connection()
            cur = conn.cursor()

            cur.execute(
                "SELECT id, status, file_r2_key, updated_at, created_at FROM print_jobs"
            )
            rows = cur.fetchall()

            referenced = {
                Path(row["file_r2_key"]).name
                for row in rows
                if row["file_r2_key"]
            }

            for row in rows:
                file_key = row["file_r2_key"]
                if not file_key:
                    continue

                disk_path = cls._upload_path(file_key)
                status = row["status"]

                if status in TERMINAL_STATUSES:
                    if disk_path.is_file() and (now - disk_path.stat().st_mtime) >= completed_delay:
                        deleted_count += cls._unlink(disk_path)
                        logger.info(
                            "🔒 [SWEEPER PURGE] Removed completed job file: %s (job %s)",
                            disk_path.name,
                            row["id"],
                        )
                    deleted_count += cls._delete_spool_files(disk_path, min_age_seconds=completed_delay)

                elif status in ABANDONABLE_STATUSES:
                    age = cls._age_seconds(row["updated_at"] or row["created_at"])
                    if age >= abandoned_delay:
                        cur.execute(
                            """UPDATE print_jobs
                               SET status = 'CANCELLED', error_message = ?, updated_at = datetime('now')
                               WHERE id = ?""",
                            ("Auto-cancelled: customer upload abandoned before counter payment", row["id"]),
                        )
                        record_job_event_py(
                            conn,
                            row["id"],
                            status,
                            "CANCELLED",
                            "system",
                            notes=f"Auto-cancelled abandoned upload after {abandoned_delay}s without payment",
                        )
                        deleted_count += cls._unlink(disk_path)
                        deleted_count += cls._delete_spool_files(disk_path)
                        logger.info(
                            "🔒 [SWEEPER PURGE] Auto-cancelled abandoned upload: %s (job %s)",
                            disk_path.name,
                            row["id"],
                        )

            # Orphaned files with no job row (uploaded but job never created)
            for entry in UPLOAD_DIR.iterdir():
                if not entry.is_file() or entry.name == ".gitkeep":
                    continue
                if entry.name in referenced or entry.name.startswith("spool_out_"):
                    continue
                if (now - entry.stat().st_mtime) >= abandoned_delay:
                    deleted_count += cls._unlink(entry)
                    logger.info("🔒 [SWEEPER PURGE] Removed orphaned upload: %s", entry.name)

            # Orphaned spool output files
            for orphan in UPLOAD_DIR.glob("spool_out_*.pdf"):
                if (now - orphan.stat().st_mtime) >= completed_delay:
                    deleted_count += cls._unlink(orphan)
                    logger.info("🔒 [SWEEPER PURGE] Removed orphaned spool file: %s", orphan.name)

            conn.commit()
        except Exception as exc:
            if conn is not None:
                conn.rollback()
            logger.warning("Document cleanup sweeper encountered an issue: %s", exc)
        finally:
            if conn is not None:
                conn.close()

        return deleted_count

    @classmethod
    async def background_sweeper_loop(cls, interval_seconds: int = 30) -> None:
        """Background coroutine running periodic file sweep while server is active."""
        while True:
            try:
                await asyncio.sleep(interval_seconds)
                cls.sweep_expired_files(
                    completed_delay=settings.retention_seconds,
                    abandoned_delay=settings.abandoned_ttl_seconds,
                )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Background sweeper exception: %s", exc)


# Backwards compatibility procedural bindings
def schedule_file_cleanup(file_path: Path | str, delay_seconds: int = 60, job_id: Optional[str] = None):
    return DocumentCleanupService.schedule_cleanup(file_path=file_path, delay_seconds=delay_seconds, job_id=job_id)


def sweep_expired_files(completed_delay: int = 60, abandoned_delay: int = 600) -> int:
    return DocumentCleanupService.sweep_expired_files(completed_delay=completed_delay, abandoned_delay=abandoned_delay)


async def background_sweeper_loop(interval_seconds: int = 30):
    return await DocumentCleanupService.background_sweeper_loop(interval_seconds=interval_seconds)
