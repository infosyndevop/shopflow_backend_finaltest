"""
Cloudflare Python Workers Entrypoint for CRYVEX SHOPFLOW Backend.

Routes HTTP requests through FastAPI using Cloudflare's official `workers.asgi`
integration and executes scheduled maintenance jobs via Cloudflare Cron Triggers.
"""

import logging

try:
    from workers import WorkerEntrypoint, asgi  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - local CPython / IDE fallback outside workerd
    class WorkerEntrypoint:  # type: ignore[no-redef]
        def __init__(self, env=None):
            self.env = env

    asgi = None  # type: ignore[assignment]

from app.commands.cleanup_idempotency import run_cleanup as run_idempotency_cleanup
from app.core.bindings import reset_worker_env, set_worker_env
from app.main import app
from app.services.audit_cleanup_service import audit_cleanup_service

logger = logging.getLogger("shopflow.worker")


class Default(WorkerEntrypoint):
    """Cloudflare Python Worker entrypoint."""

    async def fetch(self, request):
        """Handle incoming HTTP requests via FastAPI ASGI."""
        if asgi is None:
            raise RuntimeError(
                "Cloudflare 'workers.asgi' runtime is unavailable in local CPython. "
                "Run via `uv run pywrangler dev` or deploy to Cloudflare Workers."
            )
        return await asgi.fetch(app, request, self.env)

    async def scheduled(self, controller, env, ctx):
        """
        Handle Cloudflare Cron Triggers for maintenance tasks:
        1. 3-day audit log retention cleanup (advisory-locked, batched).
        2. Expired COMPLETED idempotency record cleanup (SKIP LOCKED, batched).
        """
        token = set_worker_env(env)
        try:
            cron = getattr(controller, "cron", None)
            logger.info("Scheduled maintenance triggered (cron=%s)", cron)

            try:
                audit_result = await audit_cleanup_service.execute_cleanup(env=env)
                logger.info("Scheduled audit cleanup completed: %s", audit_result)
            except Exception:
                logger.exception("Scheduled audit cleanup failed")

            try:
                idempotency_deleted = await run_idempotency_cleanup(env=env)
                logger.info(
                    "Scheduled idempotency cleanup completed: deleted=%s",
                    idempotency_deleted,
                )
            except Exception:
                logger.exception("Scheduled idempotency cleanup failed")
        finally:
            reset_worker_env(token)
