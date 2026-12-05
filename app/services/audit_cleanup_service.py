"""
app/services/audit_cleanup_service.py
======================================
Automated 3-day log retention and cleanup service for CRYVEX SHOPFLOW.

Cloudflare Workers Architecture:
- Executed via Cloudflare Cron Triggers in `worker.py` (`scheduled()` handler)
  or manually via `POST /api/v1/audit-logs/cleanup` (OWNER only).
- Does NOT use an infinite `while True` background loop.
- Uses PostgreSQL distributed advisory lock (`pg_try_advisory_lock`) and
  bounded batched deletion committed per batch.
"""

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from app.core.database import AsyncPGSession, open_db_session

logger = logging.getLogger("shopflow.audit_cleanup")

AUDIT_CLEANUP_ADVISORY_LOCK_ID = 982347101
DEFAULT_RETENTION_DAYS = 3
DEFAULT_BATCH_SIZE = 2000
MAX_BATCHES_PER_RUN = 50


class AuditCleanupService:
    """
    Manages automated and administrative audit log retention lifecycle.
    """

    def __init__(self):
        self._last_run_timestamp: Optional[datetime] = None
        self._last_deleted_count: int = 0
        self._last_duration_seconds: float = 0.0
        self._last_status: str = "NEVER_RUN"
        self._last_error: Optional[str] = None
        self._is_running: bool = False

    def get_status(self) -> dict[str, Any]:
        """Return diagnostic metrics for audit log retention."""
        return {
            "last_run_timestamp": (
                self._last_run_timestamp.isoformat()
                if self._last_run_timestamp
                else None
            ),
            "last_deleted_count": self._last_deleted_count,
            "last_duration_seconds": round(self._last_duration_seconds, 3),
            "last_status": self._last_status,
            "last_error": self._last_error,
            "retention_days": DEFAULT_RETENTION_DAYS,
            "batch_size": DEFAULT_BATCH_SIZE,
            "is_running": self._is_running,
        }

    async def execute_cleanup(
        self,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        batch_size: int = DEFAULT_BATCHES_PER_RUN if False else DEFAULT_BATCH_SIZE,
        max_batches: int = MAX_BATCHES_PER_RUN,
        db: Optional[AsyncPGSession] = None,
        env: Optional[Any] = None,
    ) -> dict[str, Any]:
        """
        Execute batched deletion of audit logs older than retention_days.
        Safe for concurrent invocation across multiple Worker instances via
        PostgreSQL distributed advisory locks.
        """
        if db is not None:
            return await self._run_with_session(
                session=db,
                retention_days=retention_days,
                batch_size=batch_size,
                max_batches=max_batches,
            )

        async with open_db_session(env=env) as session:
            return await self._run_with_session(
                session=session,
                retention_days=retention_days,
                batch_size=batch_size,
                max_batches=max_batches,
            )

    async def _run_with_session(
        self,
        session: AsyncPGSession,
        retention_days: int,
        batch_size: int,
        max_batches: int,
    ) -> dict[str, Any]:
        start_time = time.perf_counter()
        cutoff_utc = datetime.now(timezone.utc) - timedelta(days=retention_days)
        total_deleted = 0
        lock_acquired = False

        try:
            self._is_running = True

            # 1. Acquire PostgreSQL distributed advisory lock
            try:
                lock_val = await session.fetchval(
                    "SELECT pg_try_advisory_lock($1)",
                    AUDIT_CLEANUP_ADVISORY_LOCK_ID,
                )
                lock_acquired = bool(lock_val)
            except Exception as lock_err:
                logger.warning(
                    f"PostgreSQL advisory lock probe failed (falling back to single-instance execution): {lock_err}"
                )
                lock_acquired = True

            if not lock_acquired:
                logger.info(
                    "Audit log cleanup skipped: another instance currently holds the advisory lock."
                )
                return {
                    "status": "SKIPPED_LOCK_HELD",
                    "deleted_count": 0,
                    "cutoff": cutoff_utc.isoformat(),
                    "duration_seconds": round(time.perf_counter() - start_time, 3),
                }

            logger.info(
                f"Starting audit log retention cleanup: purging logs created before {cutoff_utc.isoformat()} in batches of {batch_size}"
            )

            # 2. Batched CTE deletion loop, committing each batch independently
            delete_sql = """
                WITH target AS (
                    SELECT id FROM audit_logs
                    WHERE created_at < $1
                    ORDER BY created_at ASC
                    LIMIT $2
                )
                DELETE FROM audit_logs
                WHERE id IN (SELECT id FROM target)
                RETURNING id
            """

            for _ in range(1, max_batches + 1):
                async with session.transaction():
                    deleted_rows = await session.fetch(delete_sql, cutoff_utc, batch_size)
                    deleted_in_batch = len(deleted_rows)
                total_deleted += deleted_in_batch

                if deleted_in_batch < batch_size:
                    break

            elapsed = time.perf_counter() - start_time
            self._last_run_timestamp = datetime.now(timezone.utc)
            self._last_deleted_count = total_deleted
            self._last_duration_seconds = elapsed
            self._last_status = "SUCCESS"
            self._last_error = None

            logger.info(
                f"Audit log retention cleanup completed successfully: {total_deleted} rows purged in {elapsed:.3f}s"
            )

            return {
                "status": "SUCCESS",
                "deleted_count": total_deleted,
                "cutoff": cutoff_utc.isoformat(),
                "duration_seconds": round(elapsed, 3),
            }

        except Exception as exc:
            elapsed = time.perf_counter() - start_time
            self._last_status = "FAILED"
            self._last_error = str(exc)
            self._last_duration_seconds = elapsed
            logger.error(f"Audit log retention cleanup failed: {exc}", exc_info=True)
            raise

        finally:
            self._is_running = False
            if lock_acquired:
                try:
                    await session.fetchval(
                        "SELECT pg_advisory_unlock($1)",
                        AUDIT_CLEANUP_ADVISORY_LOCK_ID,
                    )
                except Exception as unlock_err:
                    logger.debug(f"Error releasing advisory lock: {unlock_err}")


audit_cleanup_service = AuditCleanupService()
