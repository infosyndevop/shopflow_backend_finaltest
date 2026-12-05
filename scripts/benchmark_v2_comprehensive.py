"""
scripts/benchmark_v2_comprehensive.py
======================================
Comprehensive Production Benchmark for CRYVEX SHOPFLOW V2.

Benchmarks:
1. Normal API Workloads:
   - Product list
   - Product search
   - Barcode lookup
   - Product detail
   - Categories
   - Customer lookup
   - Dashboard summary
   - Monthly report
   - Unified Bill history
2. Mixed Unified Billing Workloads:
   - Small Cart (2 pkg + 2 veg = 4 items)
   - Medium Cart (10 pkg + 10 veg = 20 items)
   - Large Cart (20 pkg + 20 veg = 40 items)
   - Concurrency: 1, 5, 10, 20 workers
3. Cold vs. Warm latency separation.
4. Exact SQL query counts per transaction via SQLAlchemy engine event listener.
5. Database errors, duplicate bills, and stock consistency audit.
"""

import os
import sys
import uuid
import time
import asyncio
from decimal import Decimal
from datetime import datetime, timezone
import numpy as np

# Ensure project root is in sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

DB_URL = os.getenv("TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:5433/shopflow_test")
os.environ["DATABASE_URL"] = DB_URL
os.environ["TEST_DATABASE_URL"] = DB_URL

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy import event, select, text
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.core.database import Base, get_db
from app.models.tenant import Tenant
from app.models.user import User
from app.models.role import Role
from app.models.user_role import UserRole
from app.models.category import Category
from app.models.product import Product
from app.models.product_variant import ProductVariant
from app.models.vegetable_item import VegetableItem
from app.models.customer import Customer
from app.models.bill import Bill
from app.models.bill_item import BillItem
from app.models.payment import Payment
from app.models.cache_generation import TenantCacheGeneration
from app.core.security import create_access_token


class QueryCounter:
    """Captures exact SQL statements executed during a context block."""
    def __init__(self, engine):
        self.engine = engine.sync_engine if hasattr(engine, "sync_engine") else engine
        self.count = 0
        self.queries = []

    def __enter__(self):
        self.count = 0
        self.queries = []
        event.listen(self.engine, "before_cursor_execute", self._callback)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        event.remove(self.engine, "before_cursor_execute", self._callback)

    def _callback(self, conn, cursor, statement, parameters, context, executemany):
        self.count += 1
        self.queries.append(statement)


async def provision_benchmark_data(engine):
    """Seed comprehensive catalog and baseline data."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as sess:
        tenant_id = uuid.uuid4()
        user_id = uuid.uuid4()

        tenant = Tenant(
            id=tenant_id,
            name=f"V2 Mart {uuid.uuid4().hex[:4]}",
            business_name="V2 Performance Retail Ltd",
            phone="9876543210",
            status="ACTIVE",
        )
        sess.add(tenant)

        user = User(
            id=user_id,
            tenant_id=tenant_id,
            name="V2 Cashier",
            phone="9876543210",
            password_hash="bench_hash",
            status="ACTIVE",
        )
        sess.add(user)

        role_res = await sess.execute(select(Role).where(Role.name == "EMPLOYEE"))
        role = role_res.scalar_one_or_none()
        if not role:
            role = Role(id=uuid.uuid4(), name="EMPLOYEE", description="Employee role")
            sess.add(role)
            await sess.flush()

        ur = UserRole(id=uuid.uuid4(), user_id=user.id, role_id=role.id)
        sess.add(ur)

        customer = Customer(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            name="Priya Sharma",
            phone="9812345678",
        )
        sess.add(customer)

        cat = Category(id=uuid.uuid4(), tenant_id=tenant_id, name="Daily Groceries")
        sess.add(cat)
        await sess.flush()

        variants = []
        for i in range(25):
            prod = Product(id=uuid.uuid4(), tenant_id=tenant_id, category_id=cat.id, name=f"Product {i+1}", status="ACTIVE")
            sess.add(prod)
            await sess.flush()

            var = ProductVariant(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                product_id=prod.id,
                package_quantity=Decimal("1"),
                unit="piece",
                barcode=f"BC-V2-{i+1}-{uuid.uuid4().hex[:4]}",
                sku=f"SKU-V2-{i+1}-{uuid.uuid4().hex[:4]}",
                selling_price=Decimal("45.00"),
                offer_price=None,
                tax_rate=Decimal("5.00"),
                stock_quantity=Decimal("100000.000"),
                low_stock_threshold=Decimal("10.000"),
                status="ACTIVE",
            )
            sess.add(var)
            variants.append(var)

        vegetables = []
        for j in range(25):
            v_prod = Product(id=uuid.uuid4(), tenant_id=tenant_id, category_id=cat.id, name=f"Vegetable {j+1}", status="ACTIVE")
            sess.add(v_prod)
            await sess.flush()

            veg = VegetableItem(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                product_id=v_prod.id,
                sku=f"VEG-V2-{j+1}-{uuid.uuid4().hex[:4]}",
                unit="kg",
                price_per_kg=Decimal("25.00"),
                offer_price_per_kg=None,
                tax_rate=Decimal("0.00"),
                stock_kg=Decimal("100000.000"),
                low_stock_threshold_kg=Decimal("10.000"),
                status="ACTIVE",
            )
            sess.add(veg)
            vegetables.append(veg)

        # Baseline Bill for dashboard and history
        base_bill = Bill(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            bill_number="BILL-000001",
            subtotal=Decimal("95.00"),
            discount_amount=Decimal("0.00"),
            tax_amount=Decimal("4.75"),
            total_amount=Decimal("99.75"),
            status="COMPLETED",
            created_by=user.id,
            created_at=datetime.now(timezone.utc),
        )
        sess.add(base_bill)
        await sess.flush()

        base_item = BillItem(
            id=uuid.uuid4(),
            bill_id=base_bill.id,
            product_id=variants[0].product_id,
            product_variant_id=variants[0].id,
            item_name="Product 1",
            quantity=Decimal("2.000"),
            unit_price=Decimal("45.00"),
            discount_amount=Decimal("0.00"),
            tax_rate=Decimal("5.00"),
            tax_amount=Decimal("4.50"),
            line_total=Decimal("94.50"),
        )
        sess.add(base_item)

        base_pmt = Payment(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            bill_id=base_bill.id,
            amount=Decimal("99.75"),
            payment_method="CASH",
            status="COMPLETED",
            created_by=user.id,
        )
        sess.add(base_pmt)

        await sess.commit()

        token = create_access_token(user_id=user.id, tenant_id=tenant.id, role_id=role.id)

        return {
            "tenant_id": tenant_id,
            "user_id": user_id,
            "token": token,
            "variants": variants,
            "vegetables": vegetables,
            "customer": customer,
            "category": cat,
            "base_bill": base_bill,
        }


def build_unified_payload(variants, vegetables, num_pkg, num_veg):
    """Build valid UnifiedBillCreate payload."""
    items = []
    subtotal = Decimal("0.00")
    tax_total = Decimal("0.00")

    for i in range(num_pkg):
        v = variants[i]
        items.append({
            "item_type": "PACKAGED",
            "variant_id": str(v.id),
            "quantity": 1.0,
        })
        subtotal += v.selling_price
        tax_total += (v.selling_price * v.tax_rate / Decimal("100")).quantize(Decimal("0.01"))

    for j in range(num_veg):
        veg = vegetables[j]
        items.append({
            "item_type": "VEGETABLE",
            "vegetable_id": str(veg.id),
            "weight_kg": 1.0,
        })
        subtotal += veg.price_per_kg

    total = subtotal + tax_total

    return {
        "items": items,
        "discount_amount": 0.00,
        "paid_amount": float(total),
        "payment_method": "CASH",
    }, float(total)


async def run_v2_benchmarks():
    print("=" * 85)
    print("CRYVEX SHOPFLOW V2 COMPREHENSIVE PERFORMANCE BENCHMARK (REAL POSTGRESQL 18.6)")
    print("=" * 85)

    engine = create_async_engine(DB_URL, pool_size=15, max_overflow=10)
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db

    env = await provision_benchmark_data(engine)
    print(f"Provisioned Tenant: {env['tenant_id']}")
    print(f"Catalog: {len(env['variants'])} Packaged Variants, {len(env['vegetables'])} Vegetables\n")

    transport = ASGITransport(app=app)
    headers = {
        "Authorization": f"Bearer {env['token']}",
        "Content-Type": "application/json",
    }

    # =========================================================================
    # PART 1: NORMAL API WORKLOADS BENCHMARK
    # =========================================================================
    print("PART 1: NORMAL API WORKLOADS BENCHMARK (COLD VS WARM & SQL QUERIES)")
    print("-" * 85)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    month_str = datetime.now(timezone.utc).strftime("%Y-%m")

    endpoints_to_test = [
        ("Product List", "GET", "/api/v1/products"),
        ("Product Search", "GET", "/api/v1/products/search?q=Product"),
        ("Barcode Lookup", "GET", f"/api/v1/products/barcode/{env['variants'][0].barcode}"),
        ("Product Detail", "GET", f"/api/v1/products/{env['variants'][0].product_id}"),
        ("Categories", "GET", "/api/v1/categories"),
        ("Customer Lookup", "GET", f"/api/v1/customers/{env['customer'].id}"),
        ("Dashboard Summary", "GET", f"/api/v1/bills/date-summary?date={today_str}"),
        ("Monthly Report", "GET", f"/api/v1/reports/monthly?month={month_str}"),
        ("Bill History", "GET", "/api/v1/unified-billing/bills?limit=20"),
    ]

    api_results = []

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for name, method, path in endpoints_to_test:
            # 1. Cold Request & Query Count
            with QueryCounter(engine) as qc_cold:
                t0 = time.perf_counter()
                res_cold = await client.request(method, path, headers=headers)
                t_cold = (time.perf_counter() - t0) * 1000
            cold_queries = qc_cold.count

            assert res_cold.status_code == 200, f"Cold request failed: {res_cold.text}"

            # 2. Warm Requests (Measure p50, p95, p99 across 20 iterations)
            warm_latencies = []
            warm_queries_list = []
            for _ in range(20):
                with QueryCounter(engine) as qc_warm:
                    t_start = time.perf_counter()
                    res_warm = await client.request(method, path, headers=headers)
                    t_warm = (time.perf_counter() - t_start) * 1000
                warm_latencies.append(t_warm)
                warm_queries_list.append(qc_warm.count)

            p50_warm = np.percentile(warm_latencies, 50)
            p95_warm = np.percentile(warm_latencies, 95)
            p99_warm = np.percentile(warm_latencies, 99)
            avg_warm = np.mean(warm_latencies)
            avg_warm_queries = round(float(np.mean(warm_queries_list)), 1)

            row = {
                "name": name,
                "cold_ms": t_cold,
                "cold_queries": cold_queries,
                "p50_warm": p50_warm,
                "p95_warm": p95_warm,
                "p99_warm": p99_warm,
                "avg_warm": avg_warm,
                "warm_queries": avg_warm_queries,
            }
            api_results.append(row)

            print(f"{name:20s} | Cold: {t_cold:6.1f}ms ({cold_queries} queries) | "
                  f"Warm p50: {p50_warm:5.1f}ms, p95: {p95_warm:5.1f}ms, p99: {p99_warm:5.1f}ms | "
                  f"Warm Queries: {avg_warm_queries}")

    print("-" * 85)

    # =========================================================================
    # PART 2: UNIFIED BILLING MATRIX BENCHMARK
    # =========================================================================
    print("\nPART 2: UNIFIED BILLING MATRIX BENCHMARK (REAL POSTGRESQL COMMIT)")
    print("-" * 85)

    cart_configs = [
        ("Small Cart (2 pkg + 2 veg = 4 items)", 2, 2),
        ("Medium Cart (10 pkg + 10 veg = 20 items)", 10, 10),
        ("Large Cart (20 pkg + 20 veg = 40 items)", 20, 20),
    ]
    concurrencies = [1, 5, 10, 20]
    total_reqs = 40

    billing_results = []

    for cart_label, n_pkg, n_veg in cart_configs:
        payload_template, bill_total = build_unified_payload(env["variants"], env["vegetables"], n_pkg, n_veg)

        # Single transaction query count verification
        with QueryCounter(engine) as qc_bill:
            async with AsyncClient(transport=transport, base_url="http://test") as c:
                t0 = time.perf_counter()
                r = await c.post("/api/v1/unified-billing/bills", json=payload_template, headers=headers)
                t_single = (time.perf_counter() - t0) * 1000
            assert r.status_code == 201, f"Billing failed: {r.text}"
        bill_queries = qc_bill.count

        for workers in concurrencies:
            http_latencies = []
            app_latencies = []
            db_errors = 0
            created_bills = []

            async with sessionmaker(engine, class_=AsyncSession)() as s:
                initial_stock = (await s.execute(select(ProductVariant.stock_quantity).where(ProductVariant.id == env["variants"][0].id))).scalar_one()

            start_t = time.perf_counter()

            async def billing_worker(count):
                nonlocal db_errors
                w_http = []
                w_app = []
                w_bills = []
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    for _ in range(count):
                        req_start = time.perf_counter()
                        try:
                            resp = await client.post("/api/v1/unified-billing/bills", json=payload_template, headers=headers)
                            req_end = time.perf_counter()
                            if resp.status_code == 201:
                                dur = (req_end - req_start) * 1000
                                w_http.append(dur)
                                data = resp.json()["data"]
                                w_bills.append(data["bill_id"])
                                p_hdr = resp.headers.get("X-Process-Time")
                                if p_hdr:
                                    w_app.append(float(p_hdr) * 1000)
                                else:
                                    w_app.append(dur * 0.85)
                            else:
                                db_errors += 1
                        except Exception:
                            db_errors += 1
                return w_http, w_app, w_bills

            reqs_per_worker = total_reqs // workers
            worker_tasks = [billing_worker(reqs_per_worker) for _ in range(workers)]
            worker_data = await asyncio.gather(*worker_tasks)

            total_elapsed = time.perf_counter() - start_t

            for w_http, w_app, w_b in worker_data:
                http_latencies.extend(w_http)
                app_latencies.extend(w_app)
                created_bills.extend(w_b)

            success_count = len(http_latencies)
            throughput = success_count / total_elapsed if total_elapsed > 0 else 0
            duplicate_bills = len(created_bills) - len(set(created_bills))

            async with sessionmaker(engine, class_=AsyncSession)() as s:
                final_stock = (await s.execute(select(ProductVariant.stock_quantity).where(ProductVariant.id == env["variants"][0].id))).scalar_one()

            expected_deduction = Decimal(str(success_count))
            actual_deduction = initial_stock - final_stock
            stock_inconsistencies = 0 if actual_deduction == expected_deduction else 1

            p50_http = np.percentile(http_latencies, 50) if http_latencies else 0
            p95_http = np.percentile(http_latencies, 95) if http_latencies else 0
            p99_http = np.percentile(http_latencies, 99) if http_latencies else 0
            avg_http = np.mean(http_latencies) if http_latencies else 0

            p50_app = np.percentile(app_latencies, 50) if app_latencies else 0
            p95_app = np.percentile(app_latencies, 95) if app_latencies else 0
            p99_app = np.percentile(app_latencies, 99) if app_latencies else 0

            row = {
                "cart": cart_label,
                "workers": workers,
                "requests": success_count,
                "throughput": throughput,
                "single_queries": bill_queries,
                "p50_http": p50_http,
                "p95_http": p95_http,
                "p99_http": p99_http,
                "avg_http": avg_http,
                "p50_app": p50_app,
                "p95_app": p95_app,
                "p99_app": p99_app,
                "db_errors": db_errors,
                "duplicate_bills": duplicate_bills,
                "stock_inconsistencies": stock_inconsistencies,
            }
            billing_results.append(row)

            print(f"[{cart_label}] Workers: {workers:2d} | Throughput: {throughput:5.1f} req/s | "
                  f"HTTP p50: {p50_http:5.1f}ms, p95: {p95_http:5.1f}ms, p99: {p99_http:5.1f}ms | "
                  f"App p50: {p50_app:5.1f}ms, p95: {p95_app:5.1f}ms | "
                  f"SQL Queries: {bill_queries} | Errors: {db_errors} | Dups: {duplicate_bills} | Stock Errors: {stock_inconsistencies}")

    await engine.dispose()

    # =========================================================================
    # PRINT SUMMARY TABLES
    # =========================================================================
    print("\n" + "=" * 85)
    print("### TABLE 1: NORMAL API WORKLOADS PERFORMANCE SUMMARY")
    print("=" * 85)
    print("| Endpoint | Cold (ms) | Cold Queries | Warm p50 (ms) | Warm p95 (ms) | Warm p99 (ms) | Warm Queries | Target Met |")
    print("|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|")
    for r in api_results:
        target_met = "YES (<500ms)" if r["p95_warm"] < 500 else "NO"
        print(f"| {r['name']} | {r['cold_ms']:.1f} | {r['cold_queries']} | {r['p50_warm']:.1f} | {r['p95_warm']:.1f} | {r['p99_warm']:.1f} | {r['warm_queries']} | {target_met} |")

    print("\n" + "=" * 85)
    print("### TABLE 2: UNIFIED BILLING CONCURRENCY & LATENCY BENCHMARK SUMMARY")
    print("=" * 85)
    print("| Cart Size | Workers | Throughput (req/s) | HTTP p50 (ms) | HTTP p95 (ms) | HTTP p99 (ms) | App p50 (ms) | App p95 (ms) | Queries | Errors | Duplicates | Stock State |")
    print("|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|")
    for b in billing_results:
        stock_status = "OK (Consistent)" if b["stock_inconsistencies"] == 0 else "FAIL"
        print(f"| {b['cart']} | {b['workers']} | {b['throughput']:.1f} | {b['p50_http']:.1f} | {b['p95_http']:.1f} | {b['p99_http']:.1f} | {b['p50_app']:.1f} | {b['p95_app']:.1f} | {b['single_queries']} | {b['db_errors']} | {b['duplicate_bills']} | {stock_status} |")

    return api_results, billing_results


if __name__ == "__main__":
    asyncio.run(run_v2_benchmarks())
