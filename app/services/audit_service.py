"""
Audit Service
==============

A thin wrapper around :class:`AuditRepository`. It builds an
:class:`AuditLog` instance, normalises values to JSON‑safe types, and
flushes the record into the caller's transaction.

All callers **must** pass the same ``db`` session that they will later
``await db.commit()`` on. This guarantees atomicity – if the business
operation rolls back, the audit row is rolled back as well.
"""

import json
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import UUID, uuid4

from app.core.database import AsyncPGSession
from app.repositories.audit_repository import audit_repository


def _json_safe(value: Any) -> Any:
    """Convert Python values to JSON‑serialisable equivalents.

    * ``UUID`` → ``str``
    * ``datetime`` → ISO‑8601 string (UTC)
    * ``Decimal`` → ``str`` to avoid float rounding
    * ``Enum`` → ``value`` (usually a string or int)
    Anything else is returned unchanged – ``json.dumps`` will raise if
    something truly unsafe is passed.
    """
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.isoformat() + "Z"
        return value.astimezone(timezone.utc).isoformat()
    # ``Decimal`` is imported lazily to avoid a hard dependency on
    # ``decimal`` if the project never uses it.
    try:
        from decimal import Decimal
    except Exception:  # pragma: no cover – defensive only
        Decimal = None  # type: ignore
    if Decimal and isinstance(value, Decimal):
        return str(value)
    # Enums are usually subclassed from ``str`` or ``int``. ``value``
    # returns the underlying primitive.
    try:
        from enum import Enum
    except Exception:  # pragma: no cover
        Enum = None  # type: ignore
    if Enum and isinstance(value, Enum):
        return value.value
    return value


SENSITIVE_FIELD_SUBSTRINGS = {
    "password",
    "password_hash",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "jwt",
    "authorization",
    "credentials",
    "api_key",
}

MAX_SNAPSHOT_BYTES = 4096
MAX_STRING_LENGTH = 512
MAX_DESC_LENGTH = 255
MAX_USER_AGENT_LENGTH = 128


def _is_sensitive_key(key: str) -> bool:
    """Check if field name suggests sensitive information."""
    key_lower = key.lower()
    return any(sub in key_lower for sub in SENSITIVE_FIELD_SUBSTRINGS)


def _json_safe(value: Any, max_str_len: int = MAX_STRING_LENGTH) -> Any:
    """Convert Python values to JSON‑serialisable equivalents with size safety.

    * ``UUID`` → ``str``
    * ``datetime`` → ISO‑8601 string (UTC)
    * ``Decimal`` → ``str`` to avoid float rounding
    * ``Enum`` → ``value``
    * Strings longer than max_str_len are safely truncated.
    """
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.isoformat() + "Z"
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        if len(value) > max_str_len:
            return value[:max_str_len] + "...[truncated]"
        return value

    try:
        from decimal import Decimal
    except Exception:  # pragma: no cover
        Decimal = None  # type: ignore
    if Decimal and isinstance(value, Decimal):
        return str(value)

    try:
        from enum import Enum
    except Exception:  # pragma: no cover
        Enum = None  # type: ignore
    if Enum and isinstance(value, Enum):
        return value.value

    if isinstance(value, (list, tuple, set)):
        # Truncate lists if too long
        capped = list(value)[:20]
        return [_json_safe(x, max_str_len=max_str_len) for x in capped]

    if isinstance(value, dict):
        return _prepare_snapshot(value)

    # Check for ORM instances or Pydantic models
    if hasattr(value, "model_dump") and callable(getattr(value, "model_dump")):
        return _prepare_snapshot(value.model_dump())
    if hasattr(value, "dict") and callable(getattr(value, "dict")):
        return _prepare_snapshot(value.dict())
    if hasattr(value, "__mapper__"):
        # Avoid storing entire ORM rows
        res = {}
        for col in getattr(value, "__table__", None).columns if hasattr(value, "__table__") else []:
            if not _is_sensitive_key(col.name):
                res[col.name] = _json_safe(getattr(value, col.name, None))
        return res

    return value


def _prepare_snapshot(data: Mapping[str, Any] | None) -> dict | None:
    """Return a JSON‑safe, sanitized, minimal ``dict`` from a mapping.

    - Sensitive fields are redacted to ``[REDACTED]``.
    - Non-essential large ORM instances are stripped.
    - JSON payload is strictly bounded to MAX_SNAPSHOT_BYTES.
    """
    if data is None:
        return None

    sanitized = {}
    for k, v in data.items():
        key_str = str(k)
        if _is_sensitive_key(key_str):
            sanitized[key_str] = "[REDACTED]"
        else:
            safe_val = _json_safe(v)
            sanitized[key_str] = safe_val

    # Size control: ensure snapshot does not exceed MAX_SNAPSHOT_BYTES
    try:
        raw = json.dumps(sanitized)
        if len(raw) > MAX_SNAPSHOT_BYTES:
            # Keep only the primary scalar keys
            truncated = {}
            for k, v in sanitized.items():
                if isinstance(v, (str, int, float, bool)) or v is None:
                    truncated[k] = v
            sanitized = truncated
    except Exception:
        pass

    return sanitized


async def log(
    *,
    db: AsyncPGSession,
    tenant_id: UUID,
    user_id: UUID | None = None,
    action: str,
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    description: str | None = None,
    old_values: Mapping[str, Any] | None = None,
    new_values: Mapping[str, Any] | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    flush: bool = True,
) -> None:
    """Create a new audit log entry in the caller's transaction."""
    safe_desc = description[:MAX_DESC_LENGTH] if description else None
    safe_ua = user_agent[:MAX_USER_AGENT_LENGTH] if user_agent else None

    audit = {
        "id": uuid4(),
        "tenant_id": tenant_id,
        "user_id": user_id,
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "description": safe_desc,
        "old_values": _prepare_snapshot(old_values),
        "new_values": _prepare_snapshot(new_values),
        "ip_address": ip_address,
        "user_agent": safe_ua,
        "created_at": datetime.now(timezone.utc),
    }
    await audit_repository.create(db, audit, flush=flush)


# Export singletons for convenient import elsewhere.

__all__ = ["log"]
