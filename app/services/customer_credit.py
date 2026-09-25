from uuid import UUID
from sqlalchemy import func
from sqlalchemy.orm import Session
from app.models.customer import Customer
from app.models.customer_credit import CustomerCreditMovement
from app.models.payment import Payment
from app.models.sale import Sale


def lock_customer(db: Session, customer_id: UUID) -> Customer | None:
    """Bloquea la fila del cliente para serializar cambios a su saldo a favor."""
    return db.query(Customer).filter(Customer.id == customer_id).with_for_update().first()


def get_credit_balance(db: Session, customer_id: UUID) -> float:
    return float(
        db.query(func.coalesce(func.sum(CustomerCreditMovement.amount), 0))
        .filter(CustomerCreditMovement.customer_id == customer_id)
        .scalar()
    )


def apply_credit_to_sale(db: Session, sale: Sale) -> float:
    """Descuenta el saldo a favor del cliente de una venta fiada.

    No hace commit: corre dentro de la transacción de quien la llama.
    Devuelve el monto aplicado.
    """
    if sale.status != "credit" or sale.customer_id is None:
        return 0.0
    if not lock_customer(db, sale.customer_id):
        return 0.0

    credit_cents = round(get_credit_balance(db, sale.customer_id) * 100)
    due_cents = round((float(sale.total) - float(sale.amount_paid)) * 100)
    apply_cents = min(credit_cents, due_cents)
    if apply_cents <= 0:
        return 0.0

    amount = apply_cents / 100
    db.add(Payment(kind="receivable", sale_id=sale.id, amount=amount, from_credit=True, notes="Saldo a favor"))
    db.add(CustomerCreditMovement(
        customer_id=sale.customer_id, amount=-amount, kind="applied", sale_id=sale.id,
        notes="Aplicado a venta fiada",
    ))
    sale.amount_paid = float(sale.amount_paid) + amount
    if float(sale.amount_paid) >= float(sale.total):
        sale.status = "paid"
    return amount
