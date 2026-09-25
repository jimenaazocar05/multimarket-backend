from calendar import monthrange
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import Date as SADate
from sqlalchemy import cast, func
from sqlalchemy.orm import Session

from app.db import get_db
from app.models.customer_credit import CustomerCreditMovement
from app.models.payable import Payable
from app.models.payment import Payment
from app.models.purchase_item import PurchaseItem
from app.models.sale import Sale
from app.schemas.monthly_report import (
    CashFlowOut,
    DueSoonItem,
    MonthlyKpisOut,
    ProfitLossOut,
    TopExpense,
)

router = APIRouter(prefix="/api/monthly-report", tags=["monthly-report"])


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    date_from = date(year, month, 1)
    date_to = date(year, month, monthrange(year, month)[1])
    return date_from, date_to


def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _period_bounds(
    year: Optional[int],
    month: Optional[int],
    from_: Optional[date],
    to: Optional[date],
) -> tuple[date, date]:
    if from_ and to:
        return from_, to
    if year and month:
        return _month_bounds(year, month)
    today = date.today()
    return _month_bounds(today.year, today.month)


def _no_purchase_items(db: Session):
    """Payables sin PurchaseItem asociado: son gastos operativos, no compras de mercadería."""
    return ~db.query(PurchaseItem.id).filter(PurchaseItem.payable_id == Payable.id).exists()


def _has_purchase_items(db: Session):
    return db.query(PurchaseItem.id).filter(PurchaseItem.payable_id == Payable.id).exists()


def _profit_loss(db: Session, date_from: date, date_to: date) -> ProfitLossOut:
    revenue, cogs = (
        db.query(
            func.coalesce(func.sum(Sale.total), 0),
            func.coalesce(func.sum(Sale.cost_total), 0),
        )
        .filter(cast(Sale.sale_date, SADate) >= date_from, cast(Sale.sale_date, SADate) <= date_to)
        .first()
    )
    revenue = float(revenue)
    cogs = float(cogs)
    gross_profit = revenue - cogs

    # Por ahora, solo lo efectivamente pagado cuenta como gasto operativo
    # (parcial incluido), no el monto total emitido.
    operating_expenses = float(
        db.query(func.coalesce(func.sum(Payable.amount_paid), 0))
        .filter(Payable.issue_date >= date_from, Payable.issue_date <= date_to)
        .filter(_no_purchase_items(db))
        .scalar()
    )

    net_profit = gross_profit - operating_expenses
    gross_margin_pct = (gross_profit / revenue * 100) if revenue else 0.0
    net_margin_pct = (net_profit / revenue * 100) if revenue else 0.0

    return ProfitLossOut(
        period_from=date_from,
        period_to=date_to,
        revenue=revenue,
        cogs=cogs,
        gross_profit=gross_profit,
        operating_expenses=operating_expenses,
        net_profit=net_profit,
        gross_margin_pct=gross_margin_pct,
        net_margin_pct=net_margin_pct,
    )


def _cash_flow(db: Session, date_from: date, date_to: date) -> CashFlowOut:
    # Cobrado en mostrador = lo pagado en cada venta menos lo que entró por
    # abonos (esos se cuentan abajo, en su fecha). Así una venta fiada que
    # termina pagada (status "paid") no se cuenta dos veces.
    payments_by_sale = (
        db.query(
            Payment.sale_id.label("sale_id"),
            func.sum(Payment.amount).label("paid_by_payments"),
        )
        .filter(Payment.kind == "receivable")
        .group_by(Payment.sale_id)
        .subquery()
    )
    cash_in_from_sales = float(
        db.query(
            func.coalesce(
                func.sum(Sale.amount_paid - func.coalesce(payments_by_sale.c.paid_by_payments, 0)),
                0,
            )
        )
        .outerjoin(payments_by_sale, payments_by_sale.c.sale_id == Sale.id)
        .filter(cast(Sale.sale_date, SADate) >= date_from, cast(Sale.sale_date, SADate) <= date_to)
        .scalar()
    )

    cash_in_from_receivables = float(
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .filter(Payment.kind == "receivable")
        # Los abonos tomados del saldo a favor no son dinero nuevo: ese dinero
        # ya se contó como depósito el día que el cliente pagó de más.
        .filter(Payment.from_credit.is_(False))
        .filter(Payment.payment_date >= date_from, Payment.payment_date <= date_to)
        .scalar()
    ) + float(
        db.query(func.coalesce(func.sum(CustomerCreditMovement.amount), 0))
        .filter(CustomerCreditMovement.kind == "deposit")
        .filter(CustomerCreditMovement.movement_date >= date_from, CustomerCreditMovement.movement_date <= date_to)
        .scalar()
    )

    cash_out_from_expenses = float(
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .join(Payable, Payment.payable_id == Payable.id)
        .filter(Payment.kind == "payable")
        .filter(Payment.payment_date >= date_from, Payment.payment_date <= date_to)
        .filter(_no_purchase_items(db))
        .scalar()
    )

    cash_out_from_purchases = float(
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .join(Payable, Payment.payable_id == Payable.id)
        .filter(Payment.kind == "payable")
        .filter(Payment.payment_date >= date_from, Payment.payment_date <= date_to)
        .filter(_has_purchase_items(db))
        .scalar()
    )

    cash_in = cash_in_from_sales + cash_in_from_receivables
    cash_out = cash_out_from_expenses + cash_out_from_purchases

    return CashFlowOut(
        period_from=date_from,
        period_to=date_to,
        cash_in=cash_in,
        cash_in_from_sales=cash_in_from_sales,
        cash_in_from_receivables=cash_in_from_receivables,
        cash_out=cash_out,
        cash_out_from_expenses=cash_out_from_expenses,
        cash_out_from_purchases=cash_out_from_purchases,
        net_cash_flow=cash_in - cash_out,
    )


@router.get("/profit-loss", response_model=ProfitLossOut)
def get_profit_loss(
    year: Optional[int] = Query(default=None),
    month: Optional[int] = Query(default=None),
    from_: Optional[date] = Query(default=None, alias="from"),
    to: Optional[date] = Query(default=None),
    db: Session = Depends(get_db),
):
    date_from, date_to = _period_bounds(year, month, from_, to)
    return _profit_loss(db, date_from, date_to)


@router.get("/cash-flow", response_model=CashFlowOut)
def get_cash_flow(
    year: Optional[int] = Query(default=None),
    month: Optional[int] = Query(default=None),
    from_: Optional[date] = Query(default=None, alias="from"),
    to: Optional[date] = Query(default=None),
    db: Session = Depends(get_db),
):
    date_from, date_to = _period_bounds(year, month, from_, to)
    return _cash_flow(db, date_from, date_to)


@router.get("/kpis", response_model=MonthlyKpisOut)
def get_kpis(
    year: Optional[int] = Query(default=None),
    month: Optional[int] = Query(default=None),
    from_: Optional[date] = Query(default=None, alias="from"),
    to: Optional[date] = Query(default=None),
    days: int = Query(default=7, ge=0),
    db: Session = Depends(get_db),
):
    date_from, date_to = _period_bounds(year, month, from_, to)
    profit_loss = _profit_loss(db, date_from, date_to)
    cash_flow = _cash_flow(db, date_from, date_to)

    prev_year, prev_month = _prev_month(date_from.year, date_from.month)
    prev_from, prev_to = _month_bounds(prev_year, prev_month)
    profit_loss_prev = _profit_loss(db, prev_from, prev_to)
    net_margin_change_pct = profit_loss.net_margin_pct - profit_loss_prev.net_margin_pct

    today = date.today()

    open_receivables_rows = (
        db.query(Sale.sale_date, Sale.total, Sale.amount_paid)
        .filter(Sale.status == "credit")
        .filter(Sale.total > Sale.amount_paid)
        .all()
    )
    open_receivables_total = sum(float(r.total - r.amount_paid) for r in open_receivables_rows)
    open_receivables_avg_days_old = (
        sum((today - r.sale_date.date()).days for r in open_receivables_rows) / len(open_receivables_rows)
        if open_receivables_rows
        else 0.0
    )

    open_payables_rows = (
        db.query(Payable.issue_date, Payable.amount, Payable.amount_paid)
        .filter(Payable.amount > Payable.amount_paid)
        .all()
    )
    open_payables_total = sum(float(r.amount - r.amount_paid) for r in open_payables_rows)
    open_payables_avg_days_old = (
        sum((today - r.issue_date).days for r in open_payables_rows if r.issue_date) / len(open_payables_rows)
        if open_payables_rows
        else 0.0
    )

    top_expense_rows = (
        db.query(Payable)
        .filter(Payable.issue_date >= date_from, Payable.issue_date <= date_to)
        .filter(_no_purchase_items(db))
        .order_by(Payable.amount.desc())
        .limit(5)
        .all()
    )
    top_expenses = [
        TopExpense(
            payable_id=p.id,
            concept=p.concept,
            supplier_name=p.supplier_name,
            amount=float(p.amount),
            issue_date=p.issue_date,
        )
        for p in top_expense_rows
    ]

    due_soon_rows = (
        db.query(Payable)
        .filter(Payable.amount > Payable.amount_paid)
        .filter(Payable.due_date.isnot(None))
        .filter(Payable.due_date <= today + timedelta(days=days))
        .order_by(Payable.due_date.asc())
        .all()
    )
    due_soon = [
        DueSoonItem(
            payable_id=p.id,
            concept=p.concept,
            supplier_name=p.supplier_name,
            balance=float(p.amount - p.amount_paid),
            due_date=p.due_date,
            days_until_due=(p.due_date - today).days,
        )
        for p in due_soon_rows
    ]

    return MonthlyKpisOut(
        period_from=date_from,
        period_to=date_to,
        profit_loss=profit_loss,
        profit_loss_prev=profit_loss_prev,
        cash_flow=cash_flow,
        net_margin_change_pct=net_margin_change_pct,
        open_receivables_total=open_receivables_total,
        open_receivables_avg_days_old=open_receivables_avg_days_old,
        open_payables_total=open_payables_total,
        open_payables_avg_days_old=open_payables_avg_days_old,
        top_expenses=top_expenses,
        due_soon=due_soon,
    )
