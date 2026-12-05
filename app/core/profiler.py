import logging
import time
from typing import Any, Optional
from uuid import UUID

logger = logging.getLogger("shopflow.billing.perf")


class BillingStageProfiler:
    """
    Structured high-resolution performance stage profiler for billing operations.
    Measures individual stages using monotonic time (time.perf_counter).
    Strictly avoids logging PII, phone numbers, passwords, or sensitive financial tokens.
    """

    def __init__(self, endpoint_name: str, tenant_id: UUID | str):
        self.endpoint_name = endpoint_name
        self.tenant_id = str(tenant_id)
        self.start_time = time.perf_counter()
        self.stages: dict[str, float] = {}
        self._current_stage: Optional[str] = None
        self._stage_start: float = self.start_time

    def start_stage(self, name: str) -> None:
        now = time.perf_counter()
        if self._current_stage is not None:
            self.stages[self._current_stage] = round((now - self._stage_start) * 1000.0, 3)
        self._current_stage = name
        self._stage_start = now

    def end_stage(self) -> None:
        now = time.perf_counter()
        if self._current_stage is not None:
            self.stages[self._current_stage] = round((now - self._stage_start) * 1000.0, 3)
            self._current_stage = None

    def finish(self, log_result: bool = True) -> dict[str, float]:
        now = time.perf_counter()
        if self._current_stage is not None:
            self.stages[self._current_stage] = round((now - self._stage_start) * 1000.0, 3)
            self._current_stage = None
        self.stages["total_duration_ms"] = round((now - self.start_time) * 1000.0, 3)

        if log_result and logger.isEnabledFor(logging.INFO):
            logger.info(
                "BILLING_STAGE_PERF | endpoint=%s tenant_id=%s total_ms=%.2f | stages=%s",
                self.endpoint_name,
                self.tenant_id,
                self.stages["total_duration_ms"],
                self.stages,
            )

        return self.stages


class BillingHttpRequestProfiler:
    """
    Monitors the full end-to-end HTTP request lifecycle for billing endpoints.
    Measures:
    1. Request pre-validation
    2. Billing service execution (DB queries, locks, mutations, commit)
    3. Database operations
    4. Database commit
    5. Redis cache invalidation
    6. Response model construction
    7. Response JSON serialization
    8. Complete HTTP request duration
    Strictly preserves confidentiality: never logs customer phone numbers,
    JWT tokens, or sensitive financial secrets.
    """

    def __init__(self, endpoint_name: str, tenant_id: UUID | str):
        self.endpoint_name = endpoint_name
        self.tenant_id = str(tenant_id)
        self.http_start = time.perf_counter()
        self.service_duration_ms: float = 0.0
        self.redis_invalidation_ms: float = 0.0
        self.response_construction_ms: float = 0.0
        self.stages: dict[str, float] = {}

    def record_service_execution(
        self,
        service_ms: float,
        service_stages: Optional[dict[str, float]] = None,
    ) -> None:
        self.service_duration_ms = round(service_ms, 3)
        self.stages["billing_service_execution_ms"] = self.service_duration_ms
        if service_stages:
            for k, v in service_stages.items():
                if k != "total_duration_ms":
                    self.stages[f"service.{k}"] = v

    def record_redis_invalidation(self, ms: float) -> None:
        self.redis_invalidation_ms = round(ms, 3)
        self.stages["redis_invalidation_ms"] = self.redis_invalidation_ms

    def record_response_construction(self, ms: float) -> None:
        self.response_construction_ms = round(ms, 3)
        self.stages["response_construction_ms"] = self.response_construction_ms

    def finish_http(self, log_result: bool = True) -> dict[str, Any]:
        now = time.perf_counter()
        total_http_ms = round((now - self.http_start) * 1000.0, 3)
        self.stages["total_http_duration_ms"] = total_http_ms

        if log_result and logger.isEnabledFor(logging.INFO):
            logger.info(
                "BILLING_HTTP_PERF | endpoint=%s tenant_id=%s service_ms=%.2f redis_ms=%.2f total_http_ms=%.2f | stages=%s",
                self.endpoint_name,
                self.tenant_id,
                self.service_duration_ms,
                self.redis_invalidation_ms,
                total_http_ms,
                self.stages,
            )

        return {
            "endpoint": self.endpoint_name,
            "tenant_id": self.tenant_id,
            "service_duration_ms": self.service_duration_ms,
            "redis_invalidation_ms": self.redis_invalidation_ms,
            "response_construction_ms": self.response_construction_ms,
            "total_http_duration_ms": total_http_ms,
            "stages": self.stages,
        }
