from pydantic import BaseModel
from typing import Optional
from uuid import UUID
from datetime import date


class ProfitLossOut(BaseModel):
    period_from: date
    period_to: date
    revenue: float
    cogs: float
    gross_profit: float
    operating_expenses: float
    net_profit: float
    gross_margin_pct: float
    net_margin_pct: float


class CashFlowOut(BaseModel):
    period_from: date
    period_to: date
    cash_in: float
    cash_in_from_sales: float
    cash_in_from_receivables: float
    cash_out: float
    cash_out_from_expenses: float
    cash_out_from_purchases: float
    net_cash_flow: float


class TopExpense(BaseModel):
    payable_id: UUID
    concept: str
    supplier_name: Optional[str]
    amount: float
    issue_date: date


class DueSoonItem(BaseModel):
    payable_id: UUID
    concept: str
    supplier_name: Optional[str]
    balance: float
    due_date: date
    days_until_due: int


class MonthlyKpisOut(BaseModel):
    period_from: date
    period_to: date
    profit_loss: ProfitLossOut
    profit_loss_prev: ProfitLossOut
    cash_flow: CashFlowOut
    net_margin_change_pct: float
    open_receivables_total: float
    open_receivables_avg_days_old: float
    open_payables_total: float
    open_payables_avg_days_old: float
    top_expenses: list[TopExpense]
    due_soon: list[DueSoonItem]
