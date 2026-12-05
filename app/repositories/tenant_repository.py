import uuid
from typing import Sequence

from app.core.database import AsyncPGSession, RowModel


class TenantRepository:
    """
    Repository for tenant-related operations using direct asyncpg.
    """

    async def get_tenant_users_with_roles(
        self,
        db: AsyncPGSession,
        tenant_id: uuid.UUID,
    ) -> Sequence[tuple[RowModel, RowModel]]:
        """
        Fetch all users belonging to a tenant along with their roles.
        Performs an explicit join to avoid N+1 queries.
        """
        rows = await db.fetch(
            """
            SELECT
                u.id AS u_id,
                u.tenant_id AS u_tenant_id,
                u.name AS u_name,
                u.email AS u_email,
                u.phone AS u_phone,
                u.status AS u_status,
                u.created_at AS u_created_at,
                r.id AS r_id,
                r.name AS r_name,
                r.description AS r_description
            FROM users u
            JOIN user_roles ur ON ur.user_id = u.id
            JOIN roles r ON r.id = ur.role_id
            WHERE u.tenant_id = $1
            """,
            tenant_id,
        )
        results = []
        for row in rows:
            u = RowModel({
                "id": row["u_id"],
                "tenant_id": row["u_tenant_id"],
                "name": row["u_name"],
                "email": row["u_email"],
                "phone": row["u_phone"],
                "status": row["u_status"],
                "created_at": row["u_created_at"],
            })
            r = RowModel({
                "id": row["r_id"],
                "name": row["r_name"],
                "description": row["r_description"],
            })
            results.append((u, r))
        return results


tenant_repository = TenantRepository()
