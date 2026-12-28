from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from datetime import date
from app.db import get_db
from app.models.sale import Sale
from app.models.payment import Payment
from app.models.customer_credit import CustomerCreditMovement
from app.schemas.finance import ReceivablePay, ReceivableOut, CustomerPay, CustomerPayOut
from app.services.customer_credit import lock_customer, get_credit_balance
from app.security import require_manager

router = APIRouter(prefix="/api/receivables", tags=["receivables"], dependencies=[Depends(require_manager)])


@router.get("", response_model=list[ReceivableOut])
def list_receivables(db: Session = Depends(get_db)):
    sales = (
        db.query(Sale)
        .filter(Sale.status == "credit")
        .filter(Sale.total > Sale.amount_paid)
        .order_by(Sale.sale_date.asc())
        .all()
    )
    today = date.today()
    return [
        ReceivableOut(
            id=s.id,
            sale_date=s.sale_date,
            customer_id=s.customer_id,
            customer_name=s.customer_name,
            total=float(s.total),
            amount_paid=float(s.amount_paid),
            balance=float(s.total - s.amount_paid),
            days_old=(today - s.sale_date.date()).days,
        )
        for s in sales
    ]


@router.post("/pay", response_model=ReceivableOut)
def pay_receivable(payload: ReceivablePay, db: Session = Depends(get_db)):
    # Bloqueo de fila — dos abonos simultáneos a la misma venta
    # no deben pisarse ni sobrepasar el saldo juntos.
    sale = (
        db.query(Sale)
        .filter(Sale.id == payload.sale_id)
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(404, "Venta no encontrada")

    balance = float(sale.total - sale.amount_paid)
    if payload.amount > balance:
        raise HTTPException(422, f"El abono ({payload.amount}) excede el saldo pendiente ({balance})")

    try:
        db.add(Payment(kind="receivable", sale_id=sale.id, amount=payload.amount))
        sale.amount_paid = float(sale.amount_paid) + payload.amount
        if sale.amount_paid >= sale.total:
            sale.status = "paid"
        db.commit()
        db.refresh(sale)
    except Exception:
        db.rollback()
        raise

    today = date.today()
    return ReceivableOut(
        id=sale.id, sale_date=sale.sale_date, customer_id=sale.customer_id,
        customer_name=sale.customer_name, total=float(sale.total),
        amount_paid=float(sale.amount_paid), balance=float(sale.total - sale.amount_paid),
        days_old=(today - sale.sale_date.date()).days,
    )


@router.post("/pay-customer", response_model=CustomerPayOut)
def pay_customer(payload: CustomerPay, db: Session = Depends(get_db)):
    """Abono a la deuda total de un cliente.

    Se reparte primero en las ventas fiadas más antiguas; si el monto supera
    la deuda, el excedente queda como saldo a favor del cliente y se descuenta
    automáticamente en su próxima venta fiada.
    """
    if not lock_customer(db, payload.customer_id):
        raise HTTPException(404, "Cliente no encontrado")

    sales = (
        db.query(Sale)
        .filter(Sale.customer_id == payload.customer_id)
        .filter(Sale.status == "credit")
        .filter(Sale.total > Sale.amount_paid)
        .order_by(Sale.sale_date.asc(), Sale.created_at.asc())
        .with_for_update()
        .all()
    )

    remaining_cents = round(payload.amount * 100)
    applied_cents = 0
    try:
        for sale in sales:
            if remaining_cents <= 0:
                break
            due_cents = round((float(sale.total) - float(sale.amount_paid)) * 100)
            apply_cents = min(remaining_cents, due_cents)
            if apply_cents <= 0:
                continue
            amount = apply_cents / 100
            db.add(Payment(kind="receivable", sale_id=sale.id, amount=amount))
            sale.amount_paid = float(sale.amount_paid) + amount
            if float(sale.amount_paid) >= float(sale.total):
                sale.status = "paid"
            remaining_cents -= apply_cents
            applied_cents += apply_cents

        if remaining_cents > 0:
            db.add(CustomerCreditMovement(
                customer_id=payload.customer_id, amount=remaining_cents / 100, kind="deposit",
                notes="Excedente de abono",
            ))
        db.flush()
        balance = get_credit_balance(db, payload.customer_id)
        db.commit()
    except Exception:
        db.rollback()
        raise

    return CustomerPayOut(
        applied=applied_cents / 100,
        credit_added=max(remaining_cents, 0) / 100,
        credit_balance=balance,
    )
