import uuid
from datetime import datetime
from sqlalchemy import DateTime, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TenantCacheGeneration(Base):
    """
    PostgreSQL-backed durable cache generation tracking per tenant and resource.
    Guarantees that cache versions are monotonic and survive Redis restarts/outages,
    preventing permanently stale cache data from resurfacing upon Redis recovery.
    """
    __tablename__ = "tenant_cache_generations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "resource_type",
            name="uq_tenant_cache_resource",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        index=True,
    )

    resource_type: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="products",
    )

    generation: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
