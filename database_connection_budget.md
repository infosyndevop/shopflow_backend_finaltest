# CRYVEX SHOPFLOW: Database Connection Budget & Pool Architecture

## 1. Database Connection Constraints

- **PostgreSQL Hard Limit**: `max_connections = 20`
- **Reserved Headroom**: Minimum 6 connections strictly reserved for:
  - Alembic database migrations.
  - PostgreSQL administrative connections (`psql`, maintenance, vacuums).
  - Monitoring, telemetry, and health probes.
  - Replication or auxiliary background workers.
- **Maximum Allocatable Application Connections**: 20 - 6 = **14 connections max**.

---

## 2. Connection Allocation per Application Worker

CRYVEX SHOPFLOW runs as an asynchronous FastAPI application on Uvicorn. In async SQLAlchemy, connections from the pool are only checked out during active database queries and returned immediately upon query completion or transaction commit/rollback.

### Configured Pool Settings:
- `DATABASE_POOL_SIZE = 5`
- `DATABASE_MAX_OVERFLOW = 2`
- `DATABASE_POOL_TIMEOUT = 15` seconds
- `DATABASE_POOL_RECYCLE = 1800` seconds (30 minutes)
- `DATABASE_POOL_PRE_PING = True`

### Maximum Theoretical Connections per Worker:
$$\text{Max Worker Connections} = \text{POOL\_SIZE} + \text{MAX\_OVERFLOW} = 5 + 2 = 7 \text{ connections}$$

---

## 3. Worker Topology and Total Connection Budget

| Component | Number of Instances | Pool Size per Instance | Max Overflow per Instance | Max Connections |
| :--- | :--- | :--- | :--- | :--- |
| **Primary Application Worker** | 1 | 5 | 2 | **7** |
| **Secondary Worker (Optional Scale)** | 1 | 5 | 2 | **7** |
| **Total Application Connections** | 1-2 | - | - | **7 - 14** |
| **Reserved for Migrations / Admin** | - | - | - | **6** |
| **PostgreSQL Hard Limit** | - | - | - | **20** |

### Single Worker Deployment (Default):
- Active Pool Size: 5
- Max Overflow: 2
- Total Possible App Connections: **7**
- Available Headroom for PostgreSQL: 20 - 7 = **13 connections** (exceeds requirement of >= 6).

### Dual Worker Deployment (Maximum Allowed):
- Active Pool Size: 5 x 2 = 10
- Max Overflow: 2 x 2 = 4
- Total Possible App Connections: **14**
- Available Headroom for PostgreSQL: 20 - 14 = **6 connections** (exact safe reserve threshold).

---

## 4. Pool Validation & Safety Rules

1. **Strict Upper Bound Validation**:
   The application validates on configuration load that:
   $$\text{DATABASE\_POOL\_SIZE} + \text{DATABASE\_MAX\_OVERFLOW} \le 14$$
   If this limit is exceeded, application startup is rejected with a descriptive error.

2. **Timeout & Pre-Ping Enforcement**:
   - `pool_timeout=15`: Requests waiting longer than 15 seconds for an available pool slot fail fast with `TimeoutError` rather than hanging indefinitely.
   - `pool_pre_ping=True`: Connections are verified before checkout, eliminating stale disconnected socket errors.
   - `pool_recycle=1800`: Long-lived connections are recycled after 30 minutes, preventing TCP silent drops or firewall timeouts.

3. **Lifecycle Management**:
   On application shutdown, `close_database_connections()` calls `engine.dispose()` to cleanly release all open pooled sockets to PostgreSQL.
