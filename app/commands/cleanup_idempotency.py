"""
app/commands/cleanup_idempotency.py
===================================
Production-safe standalone command to purge expired COMPLETED idempotency records:
- Uses an independent asyncpg database session.
- Employs FOR UPDATE SKIP LOCKED to prevent lock contention across multiple workers.
- Deletes only eligible records where status == 'COMPLETED' and expires_at <= NOW().
- Never deletes active or unresolved PENDING records.
- Processes in bounded batches (default: 100 per batch).

Usage:
    python -m app.commands.cleanup_idempotency [--batch-size 100] [--max-batches 10]
"""

import argparse
import asyncio
import logging
import sys
from typing import Any, Optional

from app.core.database import open_db_session
from app.services.billing_service import billing_service

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("shopflow.commands.cleanup_idempotency")


async def run_cleanup(
    batch_size: int = 100,
    max_batches: int = 10,
    env: Optional[Any] = None,
) -> int:
    """
    Execute bounded cleanup of expired COMPLETED idempotency records.
    Returns total number of deleted records.
    """
    total_deleted = 0
    logger.info(
        f"Starting idempotency record cleanup (batch_size={batch_size}, max_batches={max_batches})..."
    )

    async with open_db_session(env=env) as session:
        for batch_num in range(1, max_batches + 1):
            deleted = await billing_service.cleanup_expired_idempotency_records(
                db=session,
                batch_size=batch_size,
            )
            total_deleted += deleted
            if deleted == 0:
                logger.info(f"No more expired completed records to delete after batch {batch_num - 1}.")
                break
            logger.info(f"Batch {batch_num}: successfully purged {deleted} expired records.")

    logger.info(f"Cleanup finished. Total records purged: {total_deleted}")
    return total_deleted


def main():
    parser = argparse.ArgumentParser(
        description="Clean up expired COMPLETED idempotency records from PostgreSQL."
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Number of records to delete per batch (default: 100)",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=10,
        help="Maximum number of batches to run in one execution (default: 10)",
    )

    args = parser.parse_args()

    try:
        asyncio.run(run_cleanup(batch_size=args.batch_size, max_batches=args.max_batches))
        sys.exit(0)
    except Exception as exc:
        logger.error(f"Fatal error during idempotency cleanup command: {exc}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
