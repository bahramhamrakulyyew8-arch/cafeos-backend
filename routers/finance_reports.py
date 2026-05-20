"""
Oguzon — Финансовые отчёты (P&L, Cash Flow) с детализацией транзакций
"""

import logging
import os
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, Date, cast
from datetime import date, datetime, timedelta
from typing import Optional
from pydantic import BaseModel

from database import get_db
from models import (
    Order, OrderStatus, PaymentMethod, Expense, FinanceTransaction,
    COGSEntry, CashBalance, Debt, DebtPayment, SupplierInvoice, User, OrderItem,
    StockWriteOff,
)
from routers.auth import get_current_user, require_manager_or_admin, require_permission, require_any_effective_permission
from services.profit import ProfitInputs, gross_profit as _gross_profit, net_profit as _net_profit

_log = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_current_user)])

# B4: время в PostgreSQL хранится в UTC (``TIMESTAMP WITHOUT TIME ZONE``
# интерпретируется как UTC). Отчёты же рисуются в локальном
# времени кафе. Без TZ-обёртки ``func.date(col)`` обрезает UTC-дату
# и сдвигает границу дня для полуночных записей (Asia/Ashgabat = UTC+5).
APP_TZ = os.environ.get("APP_TZ", "Asia/Ashgabat")


def _local_date(col):
    """``date(timezone(APP_TZ, col))`` для PostgreSQL, ``date(col)`` для SQLite."""
    try:
        from database import engine as _engine
        dialect_name = _engine.dialect.name
    except Exception:
        dialect_name = "postgresql"
    if dialect_name == "postgresql":
        return func.date(func.timezone(APP_TZ, col))
    return func.date(col)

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
    # Получаем список уникальных дат из транзакций (в локальной TZ)
    days = db.query(_local_date(FinanceTransaction.created_at).label("day")).distinct().all()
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
            _local_date(FinanceTransaction.created_at) == day
        ).all()
        # service_fee: решение зависит от режима (см. services/service_fee.py).
        #   • `[on_cash]` (режимы `cash`/`both`) — деньги реально легли
        #     в кассу (клиент отдал total + SF наличными), поэтому это
        #     настоящий приход. Учитываем в cashflow.
        #   • `[off_cash]` (режим `waiter`) — сбор отдан официанту напрямую,
        #     мимо кассы. В cashflow не учитываем.
        # penalty — бумажная корректировка зарплаты, кассы не касается.
        # debt_revenue — «бумажная» выручка, фиксируемая при отгрузке в долг
        # (`pay_order`, `payment_method=debt`). Денег в кассу не поступает,
        # поэтому в cashflow и в пересчёте остатков не учитываем. Погашение
        # долга (`DebtPayment` → FT `category="debt_repayment"`) учитывается
        # отдельно и без запрета.
        from services.service_fee import is_on_cash_transaction as _is_on_cash
        def _real_cf(t: FinanceTransaction) -> bool:
            if t.category == "penalty":
                return False
            if t.category == "debt_revenue":
                return False
            if t.category == "service_fee":
                return _is_on_cash(t.comment)
            return True
        day_income = sum(t.amount for t in day_transactions if t.type == "income" and _real_cf(t))
        day_expense = sum(t.amount for t in day_transactions if t.type == "expense" and _real_cf(t))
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
        elif t.category == "service_payout":
            parts.append(f"Выплата сервисного сбора сотруднику: {emp}")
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
            "service_payout": "Выплата сервисного сбора",
        }
        return cat_names.get(t.category, t.category)

    return "; ".join(parts)

@router.get("/pnl")
def get_pnl_report(
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("finance", "finance_view"))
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

    gross_revenue = round(sum(o.total_amount for o in paid_orders), 2)
    total_discounts = round(sum(o.discount_amount or 0 for o in paid_orders), 2)
    revenue = round(gross_revenue - total_discounts, 2)

    # Сервисный сбор, физически ушедший в кассу (режимы `cash`/`both`),
    # — это настоящий приход денег, поэтому включаем его в выручку.
    # Сбор, отданный напрямую официанту (режим `waiter`, префикс
    # `[off_cash]`), в выручку не попадает — его получает официант, а
    # не кафе. См. services/service_fee.py.
    from services.service_fee import ON_CASH_PREFIX as _ON_CASH_PREFIX
    sf_cash_rows = db.query(FinanceTransaction).filter(
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
        _local_date(FinanceTransaction.created_at) >= date_from,
        _local_date(FinanceTransaction.created_at) <= date_to,
    ).all()
    service_fee_cash = round(sum(
        t.amount for t in sf_cash_rows
        if (t.comment or "").lstrip().startswith(_ON_CASH_PREFIX)
    ), 2)

    free_orders = db.query(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status == OrderStatus.free
    ).all()
    freebies_amount = round(sum(round(o.total_amount - (o.discount_amount or 0), 2) for o in free_orders), 2)
    freebies_count = len(free_orders)

    # Долги клиентов (дебиторка — тоже выручка, но не наличные)
    debt_orders = db.query(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status == OrderStatus.debt
    ).all()
    debt_revenue = round(sum(round(o.total_amount - (o.discount_amount or 0), 2) for o in debt_orders), 2)

    # 2. СЕБЕСТОИМОСТЬ (COGS).
    #    a) Авто-списание по рецептам — из таблицы cogs_entries.
    _cogs_base = db.query(func.sum(COGSEntry.cost)).join(OrderItem).join(Order).filter(
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free])
    )
    cogs_auto_total = _cogs_base.scalar() or 0.0

    # Раздельно: порции и рецепты (source='portion' / 'recipe' / NULL=legacy-recipe)
    cogs_portion = _cogs_base.filter(COGSEntry.source == "portion").scalar() or 0.0
    cogs_recipe_only = _cogs_base.filter(
        (COGSEntry.source == "recipe") | (COGSEntry.source == None)  # noqa: E711
    ).scalar() or 0.0
    # Для обратной совместимости ключ cogs_recipe = итого авто (порции + рецепты)
    cogs_recipe = round(cogs_auto_total, 2)

    #    b) Ручной расход в производство (consumption) — для заведений
    #    без калькуляции или для ингредиентов, не разнесённых по рецептам
    #    (соль/сахар/чай в пакетиках и т.п.). Эти суммы уже учтены при
    #    приходе как трата денег (FT/SupplierInvoice), поэтому повторно
    #    в кассе они не появляются — они только переходят из «остатков
    #    на складе» в «себестоимость проданного». Ровно это и есть COGS.
    cogs_manual = db.query(func.sum(StockWriteOff.cost)).filter(
        _local_date(StockWriteOff.created_at) >= date_from,
        _local_date(StockWriteOff.created_at) <= date_to,
        StockWriteOff.reason == "consumption"
    ).scalar() or 0.0

    cogs = round(cogs_auto_total + cogs_manual, 2)

    # 4. ОПЕРАЦИОННЫЕ РАСХОДЫ (OPEX) — из таблицы expenses
    expenses = db.query(Expense).filter(
        Expense.day_date >= date_from,
        Expense.day_date <= date_to,
        Expense.owner_withdrawal == False
    ).all()
    opex_expenses = round(sum(e.amount for e in expenses), 2)

    # Зарплатные расходы из FinanceTransaction. Дата обрезается в локальной TZ
    # (см. ``_local_date``) — иначе при UTC поздняя вечерняя операция
    # (после 19:00) уходит в следующий день и не попадает в отчёт.
    salary_transactions = db.query(FinanceTransaction).filter(
        _local_date(FinanceTransaction.created_at) >= date_from,
        _local_date(FinanceTransaction.created_at) <= date_to,
        FinanceTransaction.type == "expense",
        FinanceTransaction.category.in_(
            ["salary", "advance", "bonus", "service_payout"]
        )
    ).all()
    salary_expense = round(sum(t.amount for t in salary_transactions), 2)
    # F-PNL-BR: разбивка зарплатной строки по подкатегориям. По cash-basis
    # все 4 категории — это деньги, ушедшие из кассы сотрудникам, поэтому
    # сумма этих подкатегорий = ``salary_expense``. Разбивка нужна, чтобы
    # в UI можно было отдельно показывать «Оклад», «Аванс», «Премия»,
    # «Выплата сервисного сбора» без отдельных запросов.
    salary_breakdown = {
        "salary": round(
            sum(t.amount for t in salary_transactions if t.category == "salary"),
            2,
        ),
        "advance": round(
            sum(t.amount for t in salary_transactions if t.category == "advance"),
            2,
        ),
        "bonus": round(
            sum(t.amount for t in salary_transactions if t.category == "bonus"),
            2,
        ),
        "service_payout": round(
            sum(
                t.amount
                for t in salary_transactions
                if t.category == "service_payout"
            ),
            2,
        ),
    }

    # Оплаты поставщикам из FinanceTransaction
    supplier_transactions = db.query(FinanceTransaction).filter(
        _local_date(FinanceTransaction.created_at) >= date_from,
        _local_date(FinanceTransaction.created_at) <= date_to,
        FinanceTransaction.type == "expense",
        FinanceTransaction.category == "supplier_payment"
    ).all()
    supplier_expense = round(sum(t.amount for t in supplier_transactions), 2)

    total_opex = round(opex_expenses + salary_expense, 2)

    # 3 + 5. ВАЛОВАЯ И ЧИСТАЯ ПРИБЫЛЬ — единый расчёт через
    # services.profit (B1 + B15). Долги (debt_revenue) в эти формулы
    # НЕ входят — они идут справочным показателем в поле «debt_outstanding»,
    # пока деньги по ним физически не придут (DebtPayment) —
    # только тогда они превратятся в настоящую выручку (в букет cash/card/transfer).
    _pi = ProfitInputs(
        revenue_paid=revenue,
        service_fee_cash=service_fee_cash,
        cogs=cogs,
        opex=total_opex,
        debt_revenue=debt_revenue,
    )
    gross_profit = _gross_profit(_pi)
    net_profit = _net_profit(_pi)

    # 6. Личные изъятия (отдельно — не влияют на прибыль)
    withdrawals = db.query(Expense).filter(
        Expense.day_date >= date_from,
        Expense.day_date <= date_to,
        Expense.owner_withdrawal == True
    ).all()
    owner_draw = round(sum(w.amount for w in withdrawals), 2)

    # По способам оплаты — cash-basis за период.  В разрезе способов
    # оплаты суммируем:
    #   1) оплаты заказов (status=paid, payment_method in cash/card/transfer);
    #   2) фактические погашения долгов (DebtPayment.method) — именно
    #      в тот день, когда деньги зашли в кассу, независимо от того,
    #      когда был создан сам долг или заказ.
    # Это повторяет логику /report/dashboard и /report/day, чтобы суммы
    # по способам оплаты в P&L совпадали с тем, что кассир видит в дне.
    cash_orders = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
                      for o in paid_orders if o.payment_method == PaymentMethod.cash), 2)
    card_orders = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
                      for o in paid_orders if o.payment_method == PaymentMethod.card), 2)
    transfer_orders = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
                          for o in paid_orders if o.payment_method == PaymentMethod.transfer), 2)

    period_debt_payments = db.query(DebtPayment).filter(
        _local_date(DebtPayment.created_at) >= date_from,
        _local_date(DebtPayment.created_at) <= date_to,
    ).all()
    debt_cash = round(sum(p.amount for p in period_debt_payments if (p.method or "cash") == "cash"), 2)
    debt_card = round(sum(p.amount for p in period_debt_payments if p.method == "card"), 2)
    debt_transfer = round(sum(p.amount for p in period_debt_payments if p.method == "transfer"), 2)
    debt_repayments_total = round(sum(p.amount for p in period_debt_payments), 2)

    # Сервисный сбор по способам оплаты (только [on_cash]). SF идёт тем
    # же способом, что и оплата самого заказа. B3: если метод неизвестен
    # (заказ «вчерашний», попал в окно [date_from..date_to] только
    # через FT, а сам order — нет) — НЕ сливаем в cash, ведём предупреждение.
    sf_cash_method = {"cash": 0.0, "card": 0.0, "transfer": 0.0}
    paid_order_by_id = {o.id: o for o in paid_orders}
    for t in sf_cash_rows:
        if not (t.comment or "").lstrip().startswith(_ON_CASH_PREFIX):
            continue
        o = paid_order_by_id.get(t.order_id) if t.order_id else None
        if o is None and t.order_id:
            o = db.query(Order).get(t.order_id)
        method = o.payment_method if o else None
        if method == PaymentMethod.cash:
            sf_cash_method["cash"] += t.amount
        elif method == PaymentMethod.card:
            sf_cash_method["card"] += t.amount
        elif method == PaymentMethod.transfer:
            sf_cash_method["transfer"] += t.amount
        else:
            _log.warning(
                "service_fee FT id=%s order_id=%s: payment method unknown, "
                "skipping bucket distribution",
                t.id, t.order_id,
            )

    cash_revenue = round(cash_orders + debt_cash + sf_cash_method["cash"], 2)
    card_revenue = round(card_orders + debt_card + sf_cash_method["card"], 2)
    transfer_revenue = round(transfer_orders + debt_transfer + sf_cash_method["transfer"], 2)

    return {
        "period": {"from": date_from, "to": date_to},
        # Выручка
        "gross_revenue": round(gross_revenue, 2),
        "discounts": round(total_discounts, 2),
        "revenue": round(revenue, 2),
        "debt_revenue": round(debt_revenue, 2),
        # Сервисный сбор, который осел в кассе (режимы `cash`/`both`).
        # Уже включён в total_revenue и gross_profit.
        "service_fee_cash": round(service_fee_cash, 2),
        "total_revenue": round(revenue + debt_revenue + service_fee_cash, 2),
        # Бесплатные заказы — отдельной строкой, не в выручке
        "freebies": round(freebies_amount, 2),
        "freebies_count": freebies_count,
        # Себестоимость (с разбивкой: рецепты vs порции vs ручной расход)
        "cogs": round(cogs, 2),
        "cogs_recipe": round(cogs_recipe, 2),
        "cogs_recipe_only": round(cogs_recipe_only, 2),
        "cogs_portion": round(cogs_portion, 2),
        "cogs_manual": round(cogs_manual, 2),
        "gross_profit": round(gross_profit, 2),
        # Расходы
        "opex_expenses": round(opex_expenses, 2),
        "salary_expense": round(salary_expense, 2),
        # F-PNL-BR: подробная разбивка ``salary_expense`` по подкатегориям.
        # Сумма этих 4 полей == ``salary_expense``.
        "salary_breakdown": salary_breakdown,
        "supplier_payments": round(supplier_expense, 2),
        "opex": round(total_opex, 2),
        # Прибыль
        "net_profit": round(net_profit, 2),
        # B1: дебиторка отдельным полем (справочный показатель —
        # равен ``debt_revenue``, но подчёркивает, что в прибыль не включён).
        "debt_outstanding": round(debt_revenue, 2),
        "owner_withdrawals": round(owner_draw, 2),
        # По оплате (включая погашение долгов за период)
        "cash": round(cash_revenue, 2),
        "card": round(card_revenue, 2),
        "transfer": round(transfer_revenue, 2),
        # Разбивка: сколько из cash/card/transfer пришло от погашения
        # долгов, а не от новых заказов.
        "debt_repayments_total": round(debt_repayments_total, 2),
        "debt_repayments_cash": round(debt_cash, 2),
        "debt_repayments_card": round(debt_card, 2),
        "debt_repayments_transfer": round(debt_transfer, 2),
    }

@router.get("/cashflow")
def get_cashflow_report(
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("finance", "finance_view"))
):
    start_balance = get_or_create_cash_balance(db, date_from).opening_balance

    # Загружаем транзакции со всеми связями для детализации.
    # Фильтруем по локальной дате кафе (Asia/Ashgabat) — так же, как
    # это делает P&L (`_local_date(...)`). Иначе вечерние транзакции
    # с `created_at` после 19:00 UTC = после 00:00 локально выпадают
    # в другой день, и PnL перестаёт сходиться с Cashflow по одному
    # и тому же периоду.
    transactions = db.query(FinanceTransaction).options(
        joinedload(FinanceTransaction.employee),
        joinedload(FinanceTransaction.supplier_invoice),
        joinedload(FinanceTransaction.debt).joinedload(Debt.order),
        joinedload(FinanceTransaction.order),
        joinedload(FinanceTransaction.expense)
    ).filter(
        _local_date(FinanceTransaction.created_at) >= date_from,
        _local_date(FinanceTransaction.created_at) <= date_to,
    ).order_by(FinanceTransaction.created_at).all()

    # «Сервисный сбор»: если сбор физически лёг в кассу (режимы
    # `cash`/`both` — FT помечена префиксом `[on_cash]`), он учитывается
    # как настоящий приход. Если сбор отдан официанту напрямую мимо
    # кассы (режим `waiter`, префикс `[off_cash]`) — исключаем.
    # См. services/service_fee.py.
    #
    # «Штраф» сотруднику (category='penalty') — это бумажная
    # корректировка зарплаты (уменьшает, сколько мы должны сотруднику).
    # Касса при этом не меняется: денег из ящика не забирали.
    from services.service_fee import is_on_cash_transaction as _is_on_cash
    def _is_real_cashflow(t):
        if t.category == "service_fee":
            return _is_on_cash(t.comment)
        if t.category == "penalty":
            return False
        # "debt_revenue" — «бумажная» выручка от отгрузки в долг (FT
        # создаётся в `routers/orders.py::pay_order` при `payment_method=debt`).
        # Денег в кассу не поступает. Погашение долга (`DebtPayment` →
        # FT `category="debt_repayment"`) учётся отдельно.
        if t.category == "debt_revenue":
            return False
        return True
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
    user: User = Depends(require_any_effective_permission("finance", "finance_view"))
):
    start = from_date or date.today().isoformat()
    recalculate_cash_balances(db, start)
    return {"success": True, "message": f"Остатки пересчитаны начиная с {start}"}

@router.post("/cashflow/set-opening")
def set_opening_balance(
    data: SetOpeningBalance,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("finance", "finance_view"))
):
    balance = get_or_create_cash_balance(db, data.day, data.amount)
    recalculate_cash_balances(db, data.day)
    return {"success": True, "date": data.day, "opening": balance.opening_balance}
