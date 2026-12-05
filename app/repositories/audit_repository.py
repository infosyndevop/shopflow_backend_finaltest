"""
Audit Repository
================

Handles all database persistence for `audit_logs` records using direct `asyncpg`
parameterized SQL.
"""

from datetime import datetime
import json
from typing import Any
from uuid import UUID, uuid4

from app.core.database import AsyncPGSession, RowModel, to_row_model


def _parse_audit_row(row: Any) -> RowModel:
    data = dict(row)
    for col in ("old_values", "new_values"):
        val = data.get(col)
        if isinstance(val, str):
            try:
                data[col] = json.loads(val)
            except Exception:
                pass
    return RowModel(data)


class AuditRepository:

    async def create(
        self,
        db: AsyncPGSession,
        audit_log: dict[str, Any] | RowModel,
        flush: bool = True,
    ) -> RowModel:
        """
        Insert an audit_logs row in the caller's transaction.
        Does NOT commit; caller owns the transaction.
        """
        data = audit_log.to_dict() if isinstance(audit_log, RowModel) else dict(audit_log)
        audit_id = data.get("id") or uuid4()
        old_vals = json.dumps(data["old_values"]) if data.get("old_values") is not None else None
        new_vals = json.dumps(data["new_values"]) if data.get("new_values") is not None else None

        row = await db.fetchrow(
            """
            INSERT INTO audit_logs (
                id, tenant_id, user_id, action, entity_type, entity_id,
                description, old_values, new_values, ip_address, user_agent, created_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10, $11, $12)
            RETURNING *
            """,
            audit_id,
            data["tenant_id"],
            data.get("user_id"),
            data["action"],
            data.get("entity_type"),
            data.get("entity_id"),
            data.get("description"),
            old_vals,
            new_vals,
            data.get("ip_address"),
            data.get("user_agent"),
            data.get("created_at") or datetime.utcnow(),
        )
        return _parse_audit_row(row) if row is not None else RowModel(data)

    async def create_batch(
        self,
        db: AsyncPGSession,
        audit_logs: list[dict[str, Any] | RowModel],
        flush: bool = False,
    ) -> list[RowModel]:
        """Insert multiple audit_logs rows in a single executemany call."""
        if not audit_logs:
            return []

        params = []
        results = []
        for item in audit_logs:
            data = item.to_dict() if isinstance(item, RowModel) else dict(item)
            audit_id = data.get("id") or uuid4()
            data["id"] = audit_id
            old_vals = json.dumps(data["old_values"]) if data.get("old_values") is not None else None
            new_vals = json.dumps(data["new_values"]) if data.get("new_values") is not None else None
            params.append((
                audit_id,
                data["tenant_id"],
                data.get("user_id"),
                data["action"],
                data.get("entity_type"),
                data.get("entity_id"),
                data.get("description"),
                old_vals,
                new_vals,
                data.get("ip_address"),
                data.get("user_agent"),
                data.get("created_at") or datetime.utcnow(),
            ))
            results.append(RowModel(data))

        await db.executemany(
            """
            INSERT INTO audit_logs (
                id, tenant_id, user_id, action, entity_type, entity_id,
                description, old_values, new_values, ip_address, user_agent, created_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9::jsonb, $10, $11, $12)
            """,
            params,
        )
        return results

    async def get_by_id(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        audit_id: UUID,
    ) -> RowModel | None:
        """Fetch a single audit log scoped to tenant_id."""
        row = await db.fetchrow(
            "SELECT * FROM audit_logs WHERE id = $1 AND tenant_id = $2 LIMIT 1",
            audit_id,
            tenant_id,
        )
        return _parse_audit_row(row) if row is not None else None

    def _build_filters(
        self,
        tenant_id: UUID,
        action: str | None,
        entity_type: str | None,
        entity_id: UUID | None,
        user_id: UUID | None,
        start_date: datetime | None,
        end_date: datetime | None,
    ) -> tuple[str, list[Any]]:
        clauses = ["tenant_id = $1"]
        args: list[Any] = [tenant_id]

        def add(col: str, op: str, val: Any):
            args.append(val)
            clauses.append(f"{col} {op} ${len(args)}")

        if action:
            add("action", "=", action)
        if entity_type:
            add("entity_type", "=", entity_type)
        if entity_id:
            add("entity_id", "=", entity_id)
        if user_id:
            add("user_id", "=", user_id)
        if start_date:
            add("created_at", ">=", start_date)
        if end_date:
            add("created_at", "<=", end_date)

        return " AND ".join(clauses), args

    async def list_by_tenant(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        user_id: UUID | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RowModel]:
        where_sql, args = self._build_filters(
            tenant_id, action, entity_type, entity_id, user_id, start_date, end_date
        )
        args.append(limit)
        limit_idx = len(args)
        args.append(offset)
        offset_idx = len(args)

        rows = await db.fetch(
            f"SELECT * FROM audit_logs WHERE {where_sql} ORDER BY created_at DESC LIMIT ${limit_idx} OFFSET ${offset_idx}",
            *args,
        )
        return [_parse_audit_row(r) for r in rows]

    async def count_by_tenant(
        self,
        db: AsyncPGSession,
        tenant_id: UUID,
        action: str | None = None,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        user_id: UUID | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> int:
        where_sql, args = self._build_filters(
            tenant_id, action, entity_type, entity_id, user_id, start_date, end_date
        )
        count = await db.fetchval(
            f"SELECT COUNT(id) FROM audit_logs WHERE {where_sql}",
            *args,
        )
        return int(count or 0)


audit_repository = AuditRepository()
