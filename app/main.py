from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import inspect, text
from app.config import settings
from app.routers import products, customers, suppliers, sales, inventory, receivables, payables, dashboard, reports, monthly_report
from app.routers import auth, users
from app.db import Base, engine
import app.models  # noqa: F401 — registra todos los modelos (incluido User)

app = FastAPI(title="Multimarket API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_ORIGIN],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    """Crea las tablas que falten (no destructivo)."""
    Base.metadata.create_all(bind=engine)

    # Migración ligera: agrega la columna `role` a `users` si aún no existe
    # (el proyecto no usa Alembic; create_all no altera tablas existentes).
    inspector = inspect(engine)
    if "users" in inspector.get_table_names():
        columns = {c["name"] for c in inspector.get_columns("users")}
        if "role" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE users ADD COLUMN role VARCHAR NOT NULL DEFAULT 'vendedor'"))
                # El usuario "admin" existente debe quedar como administrador,
                # de lo contrario nadie podría acceder al nuevo panel de roles.
                conn.execute(text("UPDATE users SET role = 'admin' WHERE lower(username) = 'admin'"))

        # Migración única e idempotente: renombra el rol previo 'vendedor' a 'gerente'
        # sin afectar a futuros usuarios creados con el nuevo rol 'vendedor'.
        with engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    name VARCHAR PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """))
            already_applied = conn.execute(
                text("SELECT 1 FROM schema_migrations WHERE name = :name"),
                {"name": "2026_rename_vendedor_to_gerente"},
            ).first()
            if not already_applied:
                conn.execute(text("UPDATE users SET role = 'gerente' WHERE role = 'vendedor'"))
                conn.execute(
                    text("INSERT INTO schema_migrations (name) VALUES (:name)"),
                    {"name": "2026_rename_vendedor_to_gerente"},
                )

    # Migración ligera: marca de abonos tomados del saldo a favor del cliente.
    if "payments" in inspector.get_table_names():
        columns = {c["name"] for c in inspector.get_columns("payments")}
        if "from_credit" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE payments ADD COLUMN from_credit BOOLEAN NOT NULL DEFAULT false"))

    # Migración ligera: marca explícita de gastos (Punto de gastos) para
    # separarlos de las cuentas por pagar a proveedores.
    if "payables" in inspector.get_table_names():
        columns = {c["name"] for c in inspector.get_columns("payables")}
        if "is_expense" not in columns:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE payables ADD COLUMN is_expense BOOLEAN NOT NULL DEFAULT false"))
                # Los gastos ya existentes se reconocen por el flujo de contado
                # del Punto de gastos: sin productos, sin vencimiento y pagados
                # completos en el mismo momento en que se crearon.
                conn.execute(text("""
                    UPDATE payables p SET is_expense = true
                    WHERE p.due_date IS NULL
                      AND p.amount > 0
                      AND p.amount_paid = p.amount
                      AND NOT EXISTS (SELECT 1 FROM purchase_items i WHERE i.payable_id = p.id)
                      AND EXISTS (
                        SELECT 1 FROM payments pm
                        WHERE pm.payable_id = p.id AND pm.kind = 'payable'
                          AND pm.amount = p.amount
                          AND abs(extract(epoch FROM pm.created_at - p.created_at)) < 5
                      )
                """))


# --- Routers ---
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(products.router)
app.include_router(customers.router)
app.include_router(suppliers.router)
app.include_router(sales.router)
app.include_router(inventory.router)
app.include_router(receivables.router)
app.include_router(payables.router)
app.include_router(dashboard.router)
app.include_router(reports.router)
app.include_router(monthly_report.router)


# --- Health check ---
@app.get("/health")
def health():
    return {"status": "ok"}
