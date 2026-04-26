"""
CaféOS — Финансовые отчёты (P&L, Cash Flow) с детализацией транзакций
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, Date, cast
from datetime import date, datetime, timedelta
from typing import Optional
from pydantic import BaseModel

from database import get_db
from models import (
    Order, OrderStatus, PaymentMethod, Expense, FinanceTransaction,
    COGSEntry, CashBalance, Debt, SupplierInvoice, User, OrderItem
)
from routers.auth import get_current_user, require_manager_or_admin, require_permission

router = APIRouter()

class SetOpeningBalance(BaseModel):
    day: str
    amount: float

def get_or_create_cash_balance(db: Session, day: str, opening: float = None) -> CashBalance:
    balance = db.query(CashBalance).filter(CashBalance.date == day).first()
    if not balance:
        prev = db.query(CashBalance).filter(CashBalance.date < day).order_by(CashBalance.date.desc()).first()
        opening = opening if opening is not None else (prev.closing_balance if prev else 0.0)
        balance = CashBalance(date=day, opening_balance=opening, closing_balance=opening)
        db.add(balance)
        db.commit()
        db.refresh(balance)
    elif opening is not None:
        balance.opening_balance = opening
        db.commit()
    return balance

def recalculate_cash_balances(db: Session, from_date: str):
    # Получаем список уникальных дат из транзакций
    days = db.query(func.date(FinanceTransaction.created_at).label("day")).distinct().all()
    days = sorted(list(set(
        d[0].isoformat() if hasattr(d[0], 'isoformat') else str(d[0])
        for d in days if d[0]
    )))
    if from_date not in days:
        days.append(from_date)
        days.sort()
    try:
        idx = days.index(from_date)
    except ValueError:
        return

    prev_balance = 0.0
    if idx > 0:
        prev_day = days[idx-1]
        prev_rec = db.query(CashBalance).filter(CashBalance.date == prev_day).first()
        if prev_rec:
            prev_balance = prev_rec.closing_balance

    running = prev_balance
    for day in days[idx:]:
        day_transactions = db.query(FinanceTransaction).filter(
            func.date(FinanceTransaction.created_at) == day
        ).all()
        # service_fee — внутреннее начисление официанту, не реальное движение
        # денег: заказ уже учтён в order_income.
        day_income = sum(t.amount for t in day_transactions if t.type == "income" and t.category != "service_fee")
        day_expense = sum(t.amount for t in day_transactions if t.type == "expense" and t.category != "service_fee")
        day_net = day_income - day_expense
        running += day_net
        balance = get_or_create_cash_balance(db, day, running - day_net)
        balance.closing_balance = running
        db.commit()

def _generate_transaction_details(t: FinanceTransaction) -> str:
    """Генерирует читаемое описание транзакции на основе связей"""
    if t.comment and t.comment.strip():
        return t.comment.strip()

    parts = []
    # Сотрудник (аванс, зарплата, премия, штраф, сервисный сбор)
    if t.employee:
        emp = t.employee.full_name
        if t.category == "advance":
            parts.append(f"Аванс сотруднику: {emp}")
        elif t.category == "salary":
            parts.append(f"Зарплата сотруднику: {emp}")
        elif t.category == "bonus":
            parts.append(f"Премия сотруднику: {emp}")
        elif t.category == "penalty":
            parts.append(f"Штраф сотрудника: {emp}")
        elif t.category == "service_fee":
            parts.append(f"Сервисный сбор сотруднику: {emp}")
        else:
            parts.append(f"Сотрудник: {emp}")
    # Счёт поставщика (закупка товара)
    if t.supplier_invoice:
        inv = t.supplier_invoice
        supplier = inv.supplier or "Поставщик"
        parts.append(f"Поставщик: {supplier}")
        if inv.invoice_number:
            parts.append(f"Счёт №{inv.invoice_number}")
    # Долг клиента
    if t.debt:
        debt = t.debt
        client = debt.client_name or "Клиент"
        parts.append(f"Погашение долга клиента: {client}")
        if debt.order_id:
            order_num = debt.order.order_number if debt.order else debt.order_id
            parts.append(f"Заказ #{order_num}")
    # Заказ (оплата от клиента)
    if t.order:
        order = t.order
        client = order.client_name or "Клиент"
        parts.append(f"Оплата заказа #{order.order_number}")
        if client:
            parts.append(f"Клиент: {client}")
    # Расход (операционный)
    if t.expense:
        exp = t.expense
        parts.append(f"Расход: {exp.title}")
        if exp.supplier:
            parts.append(f"Поставщик: {exp.supplier}")

    if not parts:
        # Если ничего не нашли, возвращаем категорию
        cat_names = {
            "expense": "Расход",
            "product": "Закупка товара",
            "advance": "Аванс",
            "debt_payment": "Оплата долга",
            "debt_repayment": "Погашение долга клиента",
            "salary": "Зарплата",
            "bonus": "Премия",
            "penalty": "Штраф",
            "supplier_payment": "Оплата поставщику",
            "service_fee": "Сервисный сбор",
        }
        return cat_names.get(t.category, t.category)

    return "; ".join(parts)

@router.get("/pnl")
def get_pnl_report(
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("finance"))
):
    """
    Отчёт о прибылях и убытках (P&L) по стандартам бухучёта.
    
    ВЫРУЧКА (Revenue) = оплаченные заказы - скидки
    СЕБЕСТОИМОСТЬ (COGS) = стоимость ингредиентов проданных блюд
    ВАЛОВАЯ ПРИБЫЛЬ = Выручка - Себестоимость
    ОПЕРАЦИОННЫЕ РАСХОДЫ (OPEX) = зарплаты + аренда + коммуналка + прочее
    ЧИСТАЯ ПРИБЫЛЬ = Валовая прибыль - OPEX
    """
    # 1. ВЫРУЧКА — оплаченные заказы с учётом скидок.
    # ВАЖНО: бесплатные заказы (status=free) НЕ являются выручкой —
    # это угощения/комплименты, по ним не было оплаты, и их нельзя
    # включать в gross_revenue/налоговую базу. Они учитываются
    # отдельной строкой `freebies` для контроля.
    paid_orders = db.query(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status == OrderStatus.paid
    ).all()

    gross_revenue = sum(o.total_amount for o in paid_orders)
    total_discounts = sum(o.discount_amount or 0 for o in paid_orders)
    revenue = gross_revenue - total_discounts

    free_orders = db.query(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status == OrderStatus.free
    ).all()
    freebies_amount = sum((o.total_amount - (o.discount_amount or 0)) for o in free_orders)
    freebies_count = len(free_orders)

    # Долги клиентов (дебиторка — тоже выручка, но не наличные)
    debt_orders = db.query(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status == OrderStatus.debt
    ).all()
    debt_revenue = sum(o.total_amount - (o.discount_amount or 0) for o in debt_orders)

    # 2. СЕБЕСТОИМОСТЬ (COGS) — из таблицы cogs_entries
    cogs = db.query(func.sum(COGSEntry.cost)).join(OrderItem).join(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free])
    ).scalar() or 0.0

    # 3. ВАЛОВАЯ ПРИБЫЛЬ
    gross_profit = revenue + debt_revenue - cogs

    # 4. ОПЕРАЦИОННЫЕ РАСХОДЫ (OPEX) — из таблицы expenses
    expenses = db.query(Expense).filter(
        Expense.day_date >= date_from,
        Expense.day_date <= date_to,
        Expense.owner_withdrawal == False
    ).all()
    opex_expenses = sum(e.amount for e in expenses)

    # Зарплатные расходы из FinanceTransaction. Используем func.date вместо
    # func.cast(... Date) — первое корректно работает и в PostgreSQL, и в SQLite
    # (последнее нужно для локальных тестов и для маленьких инсталляций).
    salary_transactions = db.query(FinanceTransaction).filter(
        func.date(FinanceTransaction.created_at) >= date_from,
        func.date(FinanceTransaction.created_at) <= date_to,
        FinanceTransaction.type == "expense",
        FinanceTransaction.category.in_(["salary", "advance", "bonus"])
    ).all()
    salary_expense = sum(t.amount for t in salary_transactions)

    # Оплаты поставщикам из FinanceTransaction
    supplier_transactions = db.query(FinanceTransaction).filter(
        func.date(FinanceTransaction.created_at) >= date_from,
        func.date(FinanceTransaction.created_at) <= date_to,
        FinanceTransaction.type == "expense",
        FinanceTransaction.category == "supplier_payment"
    ).all()
    supplier_expense = sum(t.amount for t in supplier_transactions)

    total_opex = opex_expenses + salary_expense

    # 5. ЧИСТАЯ ПРИБЫЛЬ
    net_profit = gross_profit - total_opex

    # 6. Личные изъятия (отдельно — не влияют на прибыль)
    withdrawals = db.query(Expense).filter(
        Expense.day_date >= date_from,
        Expense.day_date <= date_to,
        Expense.owner_withdrawal == True
    ).all()
    owner_draw = sum(w.amount for w in withdrawals)

    # По способам оплаты — после скидки. paid_orders отфильтрованы по
    # status=paid (free НЕ учитываются здесь). Заказы, ещё не погашенные
    # из долга, сюда не попадают (status=debt); после полного погашения
    # они станут paid, но payment_method останется debt, поэтому
    # cash/card/transfer «задним числом» не двигается. Долги отражаются
    # отдельно через DebtPayment.method (см. /report/dashboard).
    cash_revenue = sum((o.total_amount - (o.discount_amount or 0))
                       for o in paid_orders if o.payment_method == PaymentMethod.cash)
    card_revenue = sum((o.total_amount - (o.discount_amount or 0))
                       for o in paid_orders if o.payment_method == PaymentMethod.card)
    transfer_revenue = sum((o.total_amount - (o.discount_amount or 0))
                           for o in paid_orders if o.payment_method == PaymentMethod.transfer)

    return {
        "period": {"from": date_from, "to": date_to},
        # Выручка
        "gross_revenue": round(gross_revenue, 2),
        "discounts": round(total_discounts, 2),
        "revenue": round(revenue, 2),
        "debt_revenue": round(debt_revenue, 2),
        "total_revenue": round(revenue + debt_revenue, 2),
        # Бесплатные заказы — отдельной строкой, не в выручке
        "freebies": round(freebies_amount, 2),
        "freebies_count": freebies_count,
        # Себестоимость
        "cogs": round(cogs, 2),
        "gross_profit": round(gross_profit, 2),
        # Расходы
        "opex_expenses": round(opex_expenses, 2),
        "salary_expense": round(salary_expense, 2),
        "supplier_payments": round(supplier_expense, 2),
        "opex": round(total_opex, 2),
        # Прибыль
        "net_profit": round(net_profit, 2),
        "owner_withdrawals": round(owner_draw, 2),
        # По оплате
        "cash": round(cash_revenue, 2),
        "card": round(card_revenue, 2),
        "transfer": round(transfer_revenue, 2),
    }

@router.get("/cashflow")
def get_cashflow_report(
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("finance"))
):
    start_balance = get_or_create_cash_balance(db, date_from).opening_balance

    # Загружаем транзакции со всеми связями для детализации
    transactions = db.query(FinanceTransaction).options(
        joinedload(FinanceTransaction.employee),
        joinedload(FinanceTransaction.supplier_invoice),
        joinedload(FinanceTransaction.debt).joinedload(Debt.order),
        joinedload(FinanceTransaction.order),
        joinedload(FinanceTransaction.expense)
    ).filter(
        FinanceTransaction.created_at >= f"{date_from} 00:00:00",
        FinanceTransaction.created_at <= f"{date_to} 23:59:59"
    ).order_by(FinanceTransaction.created_at).all()

    # «Сервисный сбор» — это начисление официанту, а не приход денег в
    # кассу. Кэш-флоу не должен задваиваться: касса уже получила всю
    # сумму заказа в категории `order_income`, а 10% от неё лишь
    # учитываются на счёте сотрудника как обязательство кафе. Поэтому
    # из cash-flow исключаем все FT с категорией `service_fee`.
    def _is_real_cashflow(t):
        return t.category != "service_fee"
    real_tx = [t for t in transactions if _is_real_cashflow(t)]

    income = sum(t.amount for t in real_tx if t.type == "income")
    expense = sum(t.amount for t in real_tx if t.type == "expense")
    net_cashflow = income - expense
    end_balance = start_balance + net_cashflow

    income_by_cat = {}
    expense_by_cat = {}
    for t in real_tx:
        if t.type == "income":
            income_by_cat[t.category] = income_by_cat.get(t.category, 0.0) + t.amount
        else:
            expense_by_cat[t.category] = expense_by_cat.get(t.category, 0.0) + t.amount

    return {
        "period": {"from": date_from, "to": date_to},
        "opening_balance": round(start_balance, 2),
        "total_income": round(income, 2),
        "total_expense": round(expense, 2),
        "net_cashflow": round(net_cashflow, 2),
        "closing_balance": round(end_balance, 2),
        "income_by_category": {k: round(v,2) for k,v in income_by_cat.items()},
        "expense_by_category": {k: round(v,2) for k,v in expense_by_cat.items()},
        "transactions": [
            {
                "id": t.id,
                "type": t.type,
                "category": t.category,
                "amount": t.amount,
                "comment": t.comment,
                "details": _generate_transaction_details(t),
                "created_at": t.created_at.isoformat() if t.created_at else None,
                # Дополнительные поля для диалога
                "employee_name": t.employee.full_name if t.employee else None,
                "supplier": t.supplier_invoice.supplier if t.supplier_invoice else (t.expense.supplier if t.expense else None),
                "invoice_number": t.supplier_invoice.invoice_number if t.supplier_invoice else None,
                "client_name": t.debt.client_name if t.debt else (t.order.client_name if t.order else None),
                "order_number": t.order.order_number if t.order else (t.debt.order.order_number if t.debt and t.debt.order else None),
            }
            for t in transactions
        ]
    }

@router.post("/cashflow/recalculate")
def recalculate_balances(
    from_date: str = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("finance"))
):
    start = from_date or date.today().isoformat()
    recalculate_cash_balances(db, start)
    return {"success": True, "message": f"Остатки пересчитаны начиная с {start}"}

@router.post("/cashflow/set-opening")
def set_opening_balance(
    data: SetOpeningBalance,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("finance"))
):
    balance = get_or_create_cash_balance(db, data.day, data.amount)
    recalculate_cash_balances(db, data.day)
    return {"success": True, "date": data.day, "opening": balance.opening_balance}