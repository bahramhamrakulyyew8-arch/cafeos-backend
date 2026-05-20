"""Oguzon — Роутер отчётов и кассовых смен"""
import logging
import os
import traceback

from fastapi import APIRouter, Depends, Header, HTTPException, Request

_log = logging.getLogger("oguzon.backup")
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from datetime import date, datetime, timedelta
from database import get_db
from models import (
    Order, OrderStatus, OrderType, PaymentMethod, OrderItem, MenuItem,
    User, Debt, DebtPayment, Expense, CashShift, Table, TableStatus, Hall,
    SupplierInvoice, UserRole, COGSEntry, StockWriteOff, FinanceTransaction,
)
from routers.auth import (
    get_current_user, require_manager_or_admin, require_permission,
    require_effective_permission,
    verify_admin_password as _auth_verify_admin_password,
    require_admin_password as _auth_require_admin_password,
)
from models import User as UserModel
from pydantic import BaseModel, Field
from typing import List, Optional

from services import backup_service
from services.profit import ProfitInputs, gross_profit, net_profit

router = APIRouter(dependencies=[Depends(get_current_user)])


# ── TZ-aware date helpers (B4) ───────────────────────────────────
# Все «дневные» агрегации (по DebtPayment.created_at,
# FinanceTransaction.created_at и т.п.) должны нарезаться по
# локальному дню кафе, а не по UTC. По умолчанию ``Asia/Ashgabat``,
# но можно переопределить через ENV.
APP_TZ = os.environ.get("APP_TZ", "Asia/Ashgabat")


def _local_date(col):
    """``date(timezone(APP_TZ, col))`` для PostgreSQL, ``date(col)`` для SQLite.

    В PostgreSQL ``created_at`` хранится как ``TIMESTAMP WITHOUT TIME ZONE``
    (фактически UTC). Без TZ-обёртки ``func.date(col)`` обрезает UTC-дату
    и заказ, оплаченный в 23:50 по Ашхабаду (~18:50 UTC), уезжал на
    предыдущий день. SQLite-движок в тестах не понимает ``timezone()`` —
    там даты пишутся как naive локальные, и обычный ``func.date()`` уже
    корректен. Поэтому ветвимся по диалекту bind-engine.
    """
    bind = getattr(col, "bind", None)
    dialect = getattr(getattr(col, "table", None), "bind", None)
    # У SQLAlchemy column вне сессии нет bind — используем эвристику:
    # пробуем взять диалект из самого выражения, иначе из default engine.
    try:
        from database import engine as _engine  # type: ignore
        dialect_name = _engine.dialect.name
    except Exception:
        dialect_name = "postgresql"
    if dialect_name == "postgresql":
        return func.date(func.timezone(APP_TZ, col))
    return func.date(col)


# ── D15: проверка пароля админа ──────────────────────────────────
# Полноценный путь — заголовок ``X-Admin-Password`` + bcrypt-сверка
# + единый rate-limit. Логика и зависимость живут в ``routers/auth.py``
# (``verify_admin_password``/``require_admin_password``), мы их
# реэкспортируем здесь под старым именем, чтобы импортные пути
# не сломались.
require_admin_password = _auth_require_admin_password


def _day_cogs_and_salary(db: Session, day):
    """COGS + зарплатные расходы за указанный день.

    Используется и в ``/report/dashboard``, и в ``/report/day``,
    чтобы чистая прибыль считалась по той же формуле, что в
    ``/finance/pnl`` (см. finance_reports._get_pnl):
        net = revenue + debt_revenue + service_fee_cash − cogs − opex − salary
    """
    cogs_recipe = db.query(func.sum(COGSEntry.cost)).join(OrderItem).join(Order).filter(
        Order.day_date == day,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free]),
    ).scalar() or 0.0
    cogs_manual = db.query(func.sum(StockWriteOff.cost)).filter(
        _local_date(StockWriteOff.created_at) == day,
        StockWriteOff.reason == "consumption",
    ).scalar() or 0.0
    salary_expense = db.query(
        func.coalesce(func.sum(FinanceTransaction.amount), 0.0)
    ).filter(
        _local_date(FinanceTransaction.created_at) == day,
        FinanceTransaction.type == "expense",
        FinanceTransaction.category.in_(
            ["salary", "advance", "bonus", "service_payout"]
        ),
    ).scalar() or 0.0
    return float(cogs_recipe) + float(cogs_manual), float(salary_expense)


def _day_service_fee_cash(db: Session, day):
    """Сервисный сбор, осевший в кассе за день (режимы cash/both).

    Выбирает FT category=service_fee с префиксом `[on_cash]` —
    это сбор, который физически поступил в кассу от клиента.
    В режиме `waiter` (`[off_cash]`) сбор идёт напрямую официанту
    мимо кассы и здесь не учитывается.
    """
    from services.service_fee import ON_CASH_PREFIX as _ON
    rows = db.query(FinanceTransaction).filter(
        _local_date(FinanceTransaction.created_at) == day,
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
    ).all()
    return float(sum(
        t.amount for t in rows
        if (t.comment or "").lstrip().startswith(_ON)
    ))


# ── Кассовая смена ───────────────────────────────────────────────

class CashboxOpen(BaseModel):
    opening_cash: float = 0
    note: Optional[str] = None

class CashboxClose(BaseModel):
    # closing_cash, который мог передать клиент, **игнорируется** — расчёт
    # делается на сервере, чтобы кассир не мог "подогнать" сумму.
    closing_cash: Optional[float] = None
    note: Optional[str] = None




def _compute_expected_cash(db: Session, shift: CashShift) -> float:
    """Расчётный остаток наличных в кассе для открытой/закрываемой смены.

        expected_cash = opening_cash + Σ cash_in − Σ cash_out

    Период: ``[shift.opened_at, shift.closed_at or now]``. Считаются
    только cash-операции:

    cash_in:
      * Order.status=paid, payment_method=cash, closed_at в окне смены —
        ``total_amount − discount_amount``.
      * DebtPayment.method=cash в окне смены.
      * SupplierPayment.method=cash → НЕ income (это сторно поставщика,
        не приходит в кассу); считается в cash_out ниже.
      * FinanceTransaction(category=service_fee, comment начинается с
        ``[on_cash]``) в окне смены — оплата сервисного сбора наличными.

    cash_out:
      * FinanceTransaction.type=expense в окне смены — все траты,
        проходящие через кассу: ``expense``, ``owner_withdrawal``,
        ``supplier_payment``, ``salary``, ``advance``, ``bonus``,
        ``service_payout``. ``penalty`` исключаем (это internal).

    Возвращает округлённое до 0.01 значение.
    """
    from services.service_fee import ON_CASH_PREFIX as _ON_CASH

    opened = shift.opened_at
    closed = shift.closed_at

    def _within(col):
        if opened is None:
            return True
        if closed is None:
            return col >= opened
        return (col >= opened) & (col <= closed)

    # 1) Cash-оплаты заказов
    orders_q = db.query(Order).filter(
        Order.status == OrderStatus.paid,
        Order.payment_method == PaymentMethod.cash,
    )
    if opened is not None:
        orders_q = orders_q.filter(Order.closed_at.isnot(None))
        if closed is None:
            orders_q = orders_q.filter(Order.closed_at >= opened)
        else:
            orders_q = orders_q.filter(
                Order.closed_at >= opened, Order.closed_at <= closed
            )
    cash_orders = orders_q.all()
    cash_in = sum(
        round((o.total_amount or 0) - (o.discount_amount or 0), 2)
        for o in cash_orders
    )

    # 2) Cash-погашения долгов
    debt_q = db.query(DebtPayment).filter(DebtPayment.method == "cash")
    if opened is not None:
        if closed is None:
            debt_q = debt_q.filter(DebtPayment.created_at >= opened)
        else:
            debt_q = debt_q.filter(
                DebtPayment.created_at >= opened,
                DebtPayment.created_at <= closed,
            )
    cash_in += sum((p.amount or 0) for p in debt_q.all())

    # 3) Сервисный сбор (on_cash) — попавший в кассу
    sf_q = db.query(FinanceTransaction).filter(
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
    )
    if opened is not None:
        if closed is None:
            sf_q = sf_q.filter(FinanceTransaction.created_at >= opened)
        else:
            sf_q = sf_q.filter(
                FinanceTransaction.created_at >= opened,
                FinanceTransaction.created_at <= closed,
            )
    for t in sf_q.all():
        if (t.comment or "").lstrip().startswith(_ON_CASH):
            cash_in += t.amount or 0

    # 4) Кассовые выплаты (все expense-FT за период смены)
    cash_out = 0.0
    out_categories = (
        "expense", "owner_withdrawal", "supplier_payment",
        "salary", "advance", "bonus", "service_payout",
    )
    out_q = db.query(FinanceTransaction).filter(
        FinanceTransaction.type == "expense",
        FinanceTransaction.category.in_(out_categories),
    )
    if opened is not None:
        if closed is None:
            out_q = out_q.filter(FinanceTransaction.created_at >= opened)
        else:
            out_q = out_q.filter(
                FinanceTransaction.created_at >= opened,
                FinanceTransaction.created_at <= closed,
            )
    cash_out = sum((t.amount or 0) for t in out_q.all())

    expected = (shift.opening_cash or 0) + cash_in - cash_out
    return round(expected, 2)


@router.get("/cashbox/status")
def cashbox_status(db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)):
    """Статус кассы — открыта или закрыта.

    ВАЖНО: смена считается открытой до тех пор, пока её явно не
    закрыли (cashbox/close). День начала смены может отличаться от
    «сегодня» (свет отключился ночью, перезапустили сервер на
    следующий день, вышли в долгие выходные — смена остаётся
    открытой). Поэтому фильтруем только по ``is_open=True`` без
    привязки к ``day_date``. Это критично, чтобы кассир, забывший
    закрыть смену, мог в первую очередь её закрыть, а не потерял
    данные «магически закрытой» смены.

    Дополнительно возвращаем:
      * ``expected_cash`` — расчётный остаток наличных в открытой смене
        (для предзаполнения диалога закрытия и UI-индикатора).
      * ``active_orders_count`` / ``active_order_numbers`` — короткая
        сводка незакрытых заказов: касса не может быть закрыта, пока
        есть незакрытые заказы; UI должен дизейблить кнопку закрытия.
    """
    today = date.today()
    shift = (
        db.query(CashShift)
        .filter(CashShift.is_open == True)
        .order_by(CashShift.opened_at.desc())
        .first()
    )

    expected_cash = None
    active_count = 0
    active_numbers = []
    if shift is not None:
        expected_cash = _compute_expected_cash(db, shift)
        # Незакрытые заказы — учитываем все, не только за день смены,
        # чтобы UI всегда видел реальную картину блокировки.
        open_orders = (
            db.query(Order)
            .filter(
                Order.status.in_(
                    [OrderStatus.new, OrderStatus.cooking, OrderStatus.ready]
                )
            )
            .order_by(Order.created_at)
            .all()
        )
        active_count = len(open_orders)
        active_numbers = [o.order_number for o in open_orders[:20]]

    shift_day = shift.day_date if shift else today
    # day_date может быть строкой, если миграция P201 ещё не применена
    if isinstance(shift_day, str):
        shift_day = date.fromisoformat(shift_day)
    return {
        "is_open": shift is not None,
        "shift_id": shift.id if shift else None,
        "opened_by": shift.opener.full_name if shift and shift.opener else None,
        "opened_at": shift.opened_at.isoformat() if shift and shift.opened_at else None,
        "day_date": shift_day.isoformat(),
        "is_stale": bool(shift and shift_day != today),
        "opening_cash": float(shift.opening_cash or 0) if shift else 0.0,
        "expected_cash": expected_cash,
        "active_orders_count": active_count,
        "active_order_numbers": active_numbers,
    }


@router.post("/cashbox/open")
async def cashbox_open(
    data: CashboxOpen,
    request: Request,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_effective_permission("cashbox_open"))
):
    """Открыть кассу.

    Открыть новую смену нельзя, если уже есть любая открытая смена
    (даже за вчерашний день — её нужно сначала закрыть).
    """
    today = date.today()
    existing = (
        db.query(CashShift)
        .filter(CashShift.is_open == True)
        .order_by(CashShift.opened_at.desc())
        .first()
    )
    if existing:
        opener = existing.opener.full_name if existing.opener else "?"
        existing_day = existing.day_date
        if isinstance(existing_day, str):
            existing_day = date.fromisoformat(existing_day)
        if existing_day != today:
            raise HTTPException(400, f"Открыта смена за {existing_day.isoformat()} (открыл {opener}). Сначала закройте её.")
        raise HTTPException(400, f"Касса уже открыта (открыл {opener})")

    shift = CashShift(
        opened_by=user.id,
        day_date=today,
        is_open=True,
        opening_cash=data.opening_cash,
        note=data.note,
    )
    db.add(shift)
    db.commit()
    # P108: WS broadcast
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "shift_opened", "shift_id": shift.id})
    return {"success": True, "message": f"Касса открыта. Наличные: {data.opening_cash:.0f} m", "shift_id": shift.id}


@router.post("/cashbox/close")
async def cashbox_close(
    data: CashboxClose,
    request: Request,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_effective_permission("cashbox_close"))
):
    """Закрыть кассу.

    Закрываем самую свежую открытую смену независимо от ``day_date``
    — если кассир забыл закрыть смену вчера, мы должны позволить
    закрыть её сегодня (а не отвечать «касса не открыта»).
    """
    shift = (
        db.query(CashShift)
        .filter(CashShift.is_open == True)
        .order_by(CashShift.opened_at.desc())
        .first()
    )
    if not shift:
        raise HTTPException(400, "Касса не открыта")

    # Проверить незакрытые заказы — все, а не только за день смены.
    # Если вчерашний заказ остался в cooking — его тоже нужно закрыть
    # перед закрытием кассы, иначе он выпадет из отчётов.
    open_orders = db.query(Order).filter(
        Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
    ).order_by(Order.created_at).all()
    if open_orders:
        nums = [f"#{o.order_number}" for o in open_orders[:5]]
        more = f" и ещё {len(open_orders)-5}" if len(open_orders) > 5 else ""
        raise HTTPException(
            400,
            f"Есть незакрытые заказы: {', '.join(nums)}{more}. Сначала закройте их.",
        )

    # Расчётный остаток наличных — считаем НА СЕРВЕРЕ. Клиентский
    # data.closing_cash игнорируем (нельзя "подогнать" ручками).
    expected_cash = _compute_expected_cash(db, shift)

    shift.is_open = False
    shift.closed_by = user.id
    shift.closed_at = datetime.utcnow()
    shift.closing_cash = expected_cash
    if data.note:
        shift.note = (shift.note or "") + f" | Закрытие: {data.note}"
    db.commit()
    # P108: WS broadcast
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "shift_closed"})
    return {
        "success": True,
        "message": f"Касса закрыта. Расчётный остаток: {expected_cash:.2f} m",
        "expected_cash": expected_cash,
    }


@router.get("/dashboard")
def get_dashboard_data(
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_effective_permission("dashboard"))
):
    """Все данные для дашборда за 1 запрос (оптимизация — вместо 6 отдельных)"""
    today = date.today().isoformat()

    # 1. Отчёт за день
    closed_statuses = [OrderStatus.paid, OrderStatus.debt, OrderStatus.free]
    orders = db.query(Order).options(
        joinedload(Order.waiter), joinedload(Order.table), joinedload(Order.items)
    ).filter(Order.day_date == today, Order.status.in_(closed_statuses)).all()

    # Активные заказы: НЕ фильтруем по «сегодня». Если заказ
    # введён вчера и всё ещё не закрыт (напр. свет отключился),
    # он должен виднеться на дашборде и в списке заказов, иначе касса
    # не сможет его закрыть и потеряет отчётность.
    active_orders_q = db.query(Order).options(
        joinedload(Order.waiter), joinedload(Order.table), joinedload(Order.items)
    ).filter(Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready]))

    # Фильтрация — показать все заказы если admin/manager или есть право orders_view_all
    from routers.auth import user_has_permission
    can_view_all = user.role in [UserRole.admin, UserRole.manager] or user_has_permission(user, "orders_view_all")
    if not can_view_all:
        active_orders_q = active_orders_q.filter(Order.waiter_id == user.id)

    active_list = active_orders_q.order_by(Order.created_at).all()

    revenue = round(sum(round(o.total_amount - (o.discount_amount or 0), 2) for o in orders if o.status == OrderStatus.paid), 2)
    debt_total = round(sum(round(o.total_amount - (o.discount_amount or 0), 2) for o in orders if o.status == OrderStatus.debt), 2)
    discounts = round(sum((o.discount_amount or 0) for o in orders), 2)
    paid_orders = [o for o in orders if o.status == OrderStatus.paid]
    avg_check = round(revenue / len(paid_orders), 2) if paid_orders else 0

    # Суммы по способам оплаты — это «касса за день» по cash-basis:
    # 1) обычные оплаты заказа (status=paid, payment_method != debt) —
    #    сумма чека за вычетом скидки;
    # 2) погашения долгов (DebtPayment.method, по фактической дате
    #    платежа) — реальные деньги, полученные сегодня, даже если
    #    заказ выписан в долг ранее.
    # ВАЖНО: cash+card+transfer != total_revenue в общем случае —
    # выручка считается по начислению (день создания заказа),
    # а денежные потоки — по факту прихода. Это нормально и
    # соответствует разделению accrual/cash basis в бухучёте.
    cash = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.cash), 2)
    card = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.card), 2)
    transfer = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
                   for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.transfer), 2)

    # Платежи по долгам за сегодня (по фактической дате платежа, а не дате
    # выписки долга). Работают как самостоятельный кассовый поток.
    today_debt_payments = db.query(DebtPayment).filter(
        _local_date(DebtPayment.created_at) == today
    ).all()
    debt_cash = round(sum(p.amount for p in today_debt_payments if (p.method or "cash") == "cash"), 2)
    debt_card = round(sum(p.amount for p in today_debt_payments if p.method == "card"), 2)
    debt_transfer = round(sum(p.amount for p in today_debt_payments if p.method == "transfer"), 2)
    cash += debt_cash
    card += debt_card
    transfer += debt_transfer

    # Сервисный сбор, физически осевший в кассе (режимы `cash`/`both`),
    # разложенный по способу оплаты заказа. В режиме `waiter` сбор
    # идёт мимо кассы и здесь не учитывается.
    from services.service_fee import ON_CASH_PREFIX as _ON_CASH
    sf_today_rows = db.query(FinanceTransaction).filter(
        _local_date(FinanceTransaction.created_at) == today,
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
    ).all()
    orders_by_id = {o.id: o for o in orders}
    for t in sf_today_rows:
        if not (t.comment or "").lstrip().startswith(_ON_CASH):
            continue
        o = orders_by_id.get(t.order_id) if t.order_id else None
        if o is None and t.order_id:
            o = db.query(Order).get(t.order_id)
        method = o.payment_method if o else None
        if method == PaymentMethod.cash:
            cash += t.amount
        elif method == PaymentMethod.card:
            card += t.amount
        elif method == PaymentMethod.transfer:
            transfer += t.amount
        else:
            _log.warning(
                "service_fee FT id=%s order_id=%s: payment method unknown, "
                "skipping bucket distribution",
                t.id, t.order_id,
            )

    # 2. Расходы за день
    day_expenses = db.query(Expense).filter(Expense.day_date == today, Expense.owner_withdrawal == False).all()
    total_expenses = round(sum(e.amount for e in day_expenses), 2)

    # 3. Столы + залы. Фильтр `is_active == True` обязателен — иначе
    # удалённые залы и столы продолжают «висеть» на дашборде, потому
    # что delete-эндпоинты помечают их `is_active=False`, а не удаляют
    # физически.
    tables = (
        db.query(Table)
        .options(joinedload(Table.hall))
        .filter(Table.is_active == True)  # noqa: E712
        .order_by(Table.number)
        .all()
    )
    halls = (
        db.query(Hall)
        .filter(Hall.is_active == True)  # noqa: E712
        .order_by(Hall.sort_order)
        .all()
    )

    tables_data = []
    tables_changed = False
    for t in tables:
        active_order = None
        for ao in active_list:
            if ao.table_id == t.id:
                active_order = ao
                break
        # Self-heal — см. routers/tables.py: если в БД статус столика
        # рассинхронизирован (например, после ребоота программы с
        # открытой кассой), приводим его к реальности, иначе на
        # дашборде стол с активным заказом подсветится «свободным».
        effective_status = t.status
        if active_order is not None and t.status != TableStatus.occupied:
            effective_status = TableStatus.occupied
            t.status = TableStatus.occupied
            tables_changed = True
        elif active_order is None and t.status == TableStatus.occupied:
            effective_status = TableStatus.empty
            t.status = TableStatus.empty
            tables_changed = True
        tables_data.append({
            "id": t.id, "number": t.number, "name": t.name, "capacity": t.capacity,
            "status": effective_status.value, "hall_id": t.hall_id,
            "hall_name": t.hall.name if t.hall else None,
            "zone_type": (
                getattr(t.hall, "zone_type", None) or "hall"
                if t.hall else "hall"
            ),
            "active_order_id": active_order.id if active_order else None,
            "active_order_total": active_order.total_amount if active_order else None,
            "active_order_number": active_order.order_number if active_order else None,
            "reserved_for": getattr(t, "reserved_for", None),
            "reserved_phone": getattr(t, "reserved_phone", None),
            "reserved_at": t.reserved_at,
        })

    # 4. Долги
    client_debts = db.query(Debt).filter(Debt.is_paid == False).all()
    supplier_debts = db.query(SupplierInvoice).filter(SupplierInvoice.is_paid == False).all()

    # 5. Касса — по факту открытия, без фильтра по ``today``
    # (см. комментарий в cashbox_status).
    shift = (
        db.query(CashShift)
        .filter(CashShift.is_open == True)
        .order_by(CashShift.opened_at.desc())
        .first()
    )

    # Активные заказы в формате dict
    from routers.orders import order_to_dict
    active_dicts = [order_to_dict(o) for o in active_list]

    # Если поправили статусы столов — фиксируем в БД, чтобы остальные
    # эндпоинты тоже видели актуальное состояние.
    if tables_changed:
        try:
            db.commit()
        except Exception:
            db.rollback()

    # Список реально-онлайн сотрудников. «Онлайн» = есть активная сессия,
    # которая ещё не истекла, и за последние ONLINE_TTL_SECONDS пришёл
    # хотя бы один heartbeat. Это важно для админ-панели в мобильном —
    # раньше backend не отдавал эти поля и плитка «Сотрудников онлайн»
    # всегда показывала 0, даже если 2 терминала работают.
    from models import UserSession
    from routers.auth import ONLINE_TTL_SECONDS
    now_utc = datetime.utcnow()
    online_cutoff = now_utc - timedelta(seconds=ONLINE_TTL_SECONDS)
    online_sessions = (
        db.query(UserSession)
        .filter(
            UserSession.is_active == True,  # noqa: E712
            UserSession.expires_at > now_utc,
            UserSession.last_seen.isnot(None),
            UserSession.last_seen >= online_cutoff,
        )
        .all()
    )
    # Уникальные сотрудники по user_id (один и тот же может быть на
    # нескольких терминалах — считать его один раз).
    online_user_ids = {s.user_id for s in online_sessions}
    online_users_list = []
    if online_user_ids:
        users_online = (
            db.query(User).filter(User.id.in_(online_user_ids)).all()
        )
        online_users_list = [
            {
                "id": u.id,
                "username": u.username,
                "full_name": u.full_name,
                "role": u.role.value,
            }
            for u in users_online
        ]

    # COGS + зарплата + sf-в-кассе за сегодня — чтобы net_profit
    # совпадал с PnL и включал сбор из режимов `cash`/`both`.
    cogs_today, salary_today = _day_cogs_and_salary(db, today)
    sf_cash_today = _day_service_fee_cash(db, today)

    # B1 + B15: единый расчёт прибыли через services.profit.
    # Долги (``debt_total``) в gross/net profit НЕ входят — они идут
    # справочным полем ``debt_outstanding`` и не должны раздувать
    # «прибыль дня», пока деньги не пришли в кассу.
    _pi = ProfitInputs(
        revenue_paid=revenue,
        service_fee_cash=sf_cash_today,
        cogs=cogs_today,
        opex=total_expenses + salary_today,
        debt_revenue=debt_total,
    )

    return {
        "report": {
            "date": today,
            "orders_count": len(orders),
            "active_orders": len(active_list),
            "total_revenue": round(revenue, 2),
            "total_debt": round(debt_total, 2),
            # B1: дебиторка отдельным полем (то же значение, что
            # ``total_debt`` — оставлено для обратной совместимости).
            "debt_outstanding": round(debt_total, 2),
            "total_discounts": round(discounts, 2),
            "grand_total": round(revenue + debt_total, 2),
            "avg_check": round(avg_check, 2),
            "cash": round(cash, 2), "card": round(card, 2), "transfer": round(transfer, 2),
            "total_expenses": round(total_expenses, 2),
            "cogs": round(cogs_today, 2),
            "salary_expense": round(salary_today, 2),
            "service_fee_cash": round(sf_cash_today, 2),
            "gross_profit": gross_profit(_pi),
            "net_profit": net_profit(_pi),
            # Сколько сотрудников реально подключено в данный момент.
            # Используется плиткой «Сотрудников онлайн» в админке.
            "online_users": len(online_user_ids),
            "online_terminals": len(online_sessions),
        },
        "online_employees": online_users_list,
        "orders": active_dicts,
        "tables": tables_data,
        "halls": [
            {
                "id": h.id,
                "name": h.name,
                "sort_order": h.sort_order,
                "description": h.description,
                "zone_type": getattr(h, "zone_type", None) or "hall",
                "tables_count": h.tables_count or 0,
            }
            for h in halls
        ],
        "debts": {
            "clients": [{"id": d.id, "client_name": d.client_name, "amount": d.amount, "paid_amount": d.paid_amount} for d in client_debts],
            "suppliers": [{"id": s.id, "supplier": s.supplier, "amount": s.amount, "paid_amount": s.paid_amount} for s in supplier_debts],
            "client_total": round(sum(d.amount - d.paid_amount for d in client_debts), 2),
            "supplier_total": round(sum(s.amount - s.paid_amount for s in supplier_debts), 2),
        },
        "expenses_summary": {
            "total": round(total_expenses, 2),
            "by_category": {},
        },
        "cashbox": {
            "is_open": shift is not None,
            "opened_by": shift.opener.full_name if shift and shift.opener else None,
        },
    }


@router.get("/day")
def get_day_report(
    report_date: str = None,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_effective_permission("reports_day"))
):
    """Отчёт за день"""
    day = report_date or date.today().isoformat()

    closed_statuses = [OrderStatus.paid, OrderStatus.debt, OrderStatus.free]
    orders = db.query(Order).filter(
        Order.day_date == day,
        Order.status.in_(closed_statuses)
    ).all()

    # Также считаем активные заказы
    active_orders = db.query(Order).filter(
        Order.day_date == day,
        Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
    ).all()

    # Отменённые заказы за день
    cancelled_orders = db.query(Order).filter(
        Order.day_date == day,
        Order.status == OrderStatus.cancelled
    ).all()

    total_revenue = round(sum(
        round(o.total_amount - (o.discount_amount or 0), 2) for o in orders if o.status == OrderStatus.paid
    ), 2)
    total_debt = round(sum(
        round(o.total_amount - (o.discount_amount or 0), 2) for o in orders if o.status == OrderStatus.debt
    ), 2)
    total_free = round(sum(
        round(o.total_amount - (o.discount_amount or 0), 2) for o in orders if o.status == OrderStatus.free
    ), 2)
    total_discounts = round(sum(
        (o.discount_amount or 0) for o in orders
    ), 2)

    # По способам оплаты — cash-basis за день:
    # 1) обычные оплаты заказов (status=paid, payment_method != debt);
    # 2) погашения долгов (DebtPayment.method) — реальные деньги,
    #    полученные в этот день, даже если заказ был выписан в долг ранее
    #    или долг — ручной/без заказа.
    # Логика повторяет /report/dashboard, чтобы экраны «Дашборд» и «Отчёты»
    # показывали одинаковые суммы по способам оплаты.
    cash = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.cash), 2)
    card = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.card), 2)
    transfer = round(sum(round(o.total_amount - (o.discount_amount or 0), 2)
                   for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.transfer), 2)

    # Платежи по долгам за этот день (по фактической дате DebtPayment).
    day_debt_payments = db.query(DebtPayment).filter(
        _local_date(DebtPayment.created_at) == day
    ).all()
    debt_cash = round(sum(p.amount for p in day_debt_payments if (p.method or "cash") == "cash"), 2)
    debt_card = round(sum(p.amount for p in day_debt_payments if p.method == "card"), 2)
    debt_transfer = round(sum(p.amount for p in day_debt_payments if p.method == "transfer"), 2)
    debt_repayments_total = round(sum(p.amount for p in day_debt_payments), 2)
    cash += debt_cash
    card += debt_card
    transfer += debt_transfer

    # Сервисный сбор, осевший в кассе за этот день (режимы `cash`/`both`),
    # разложенный по способу оплаты заказа. Режим `waiter` (`[off_cash]`)
    # не учитываем — сбор не проходит через кассу.
    from services.service_fee import ON_CASH_PREFIX as _ON_CASH_SF
    sf_day_rows = db.query(FinanceTransaction).filter(
        _local_date(FinanceTransaction.created_at) == day,
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
    ).all()
    orders_by_id = {o.id: o for o in orders}
    for t in sf_day_rows:
        if not (t.comment or "").lstrip().startswith(_ON_CASH_SF):
            continue
        o = orders_by_id.get(t.order_id) if t.order_id else None
        if o is None and t.order_id:
            o = db.query(Order).get(t.order_id)
        method = o.payment_method if o else None
        if method == PaymentMethod.cash:
            cash += t.amount
        elif method == PaymentMethod.card:
            card += t.amount
        elif method == PaymentMethod.transfer:
            transfer += t.amount
        else:
            _log.warning(
                "service_fee FT id=%s order_id=%s: payment method unknown, "
                "skipping bucket distribution",
                t.id, t.order_id,
            )

    # По типам
    dine_count = sum(1 for o in orders if o.order_type == OrderType.dine)
    takeaway_count = sum(1 for o in orders if o.order_type == OrderType.takeaway)

    # Средний чек
    paid_orders = [o for o in orders if o.status == OrderStatus.paid]
    avg_check = round(total_revenue / len(paid_orders), 2) if paid_orders else 0

    # По официантам
    waiters = {}
    for o in orders:
        if o.waiter:
            wid = o.waiter_id
            if wid not in waiters:
                waiters[wid] = {"name": o.waiter.full_name, "orders": 0, "revenue": 0.0}
            waiters[wid]["orders"] += 1
            if o.status == OrderStatus.paid:
                waiters[wid]["revenue"] += round(o.total_amount - (o.discount_amount or 0), 2)

    # Топ блюд (отменённые позиции не учитываются)
    dish_counts = {}
    for o in orders:
        for item in o.items:
            if item.is_cancelled:
                continue
            name = item.menu_item.name_ru if item.menu_item else "?"
            cat = item.menu_item.category if item.menu_item else "food"
            key = (name, cat)
            dish_counts[key] = dish_counts.get(key, 0) + item.quantity

    top_dishes = sorted(
        [{"name": k[0], "category": k[1], "count": v} for k, v in dish_counts.items()],
        key=lambda x: x["count"], reverse=True
    )

    # Расходы за день
    day_expenses = db.query(Expense).filter(
        Expense.day_date == day,
        Expense.owner_withdrawal == False
    ).all()
    total_expenses = round(sum(e.amount for e in day_expenses), 2)

    # Сервисный сбор за день (из FinanceTransaction)
    from datetime import datetime as _dt, timedelta as _td
    try:
        day_dt = _dt.fromisoformat(day) if isinstance(day, str) else _dt.combine(day, _dt.min.time())
    except Exception:
        day_dt = _dt.combine(date.today(), _dt.min.time())
    service_fee_total = db.query(func.coalesce(func.sum(FinanceTransaction.amount), 0.0)).filter(
        FinanceTransaction.category == "service_fee",
        FinanceTransaction.created_at >= day_dt,
        FinanceTransaction.created_at < day_dt + _td(days=1)
    ).scalar() or 0.0

    # COGS + зарплата + sf-в-кассе за день — для чистой прибыли по
    # формуле PnL (включая режимы `cash`/`both`, где сбор — доход кафе).
    cogs_day, salary_day = _day_cogs_and_salary(db, day)
    sf_cash_day = _day_service_fee_cash(db, day)

    # B1 + B15: единый расчёт прибыли через services.profit.
    # Долги (``total_debt``) больше НЕ входят в gross/net profit — они
    # справочный показатель (debt_outstanding) до фактического
    # погашения через DebtPayment.
    _pi_day = ProfitInputs(
        revenue_paid=total_revenue,
        service_fee_cash=sf_cash_day,
        cogs=cogs_day,
        opex=total_expenses + salary_day,
        debt_revenue=total_debt,
    )

    return {
        "date": day,
        "orders_count": len(orders),
        "total_orders": len(orders) + len(active_orders),
        "active_orders": len(active_orders),
        "dine_count": dine_count,
        "takeaway_count": takeaway_count,
        "total_revenue": round(total_revenue, 2),
        "service_fee_total": round(service_fee_total, 2),
        # gross_revenue = выручка ДО вычета скидок (аналогично P&L).
        "gross_revenue": round(sum(
            o.total_amount for o in orders if o.status == OrderStatus.paid
        ), 2),
        "total_debt": round(total_debt, 2),
        # B1: дебиторка отдельным полем (то же значение, что
        # ``total_debt`` — оставлено для обратной совместимости).
        "debt_outstanding": round(total_debt, 2),
        "total_free": round(total_free, 2),
        "total_discounts": round(total_discounts, 2),
        "grand_total": round(total_revenue + total_debt, 2),
        "avg_check": round(avg_check, 2),
        "cash": round(cash, 2),
        "card": round(card, 2),
        "transfer": round(transfer, 2),
        # Отдельно — сколько из cash/card/transfer приходится на погашения
        # долгов (чтобы UI мог показать «из них долги: …» и не спутать
        # с выручкой дня).
        "debt_repayments_total": round(debt_repayments_total, 2),
        "debt_repayments_cash": round(debt_cash, 2),
        "debt_repayments_card": round(debt_card, 2),
        "debt_repayments_transfer": round(debt_transfer, 2),
        "total_expenses": round(total_expenses, 2),
        "cogs": round(cogs_day, 2),
        "salary_expense": round(salary_day, 2),
        "service_fee_cash": round(sf_cash_day, 2),
        # B1: чистая прибыль БЕЗ долгов = revenue + sf_cash − cogs − opex.
        "gross_profit": gross_profit(_pi_day),
        "net_profit": net_profit(_pi_day),
        "by_waiter": list(waiters.values()),
        "top_dishes": top_dishes[:10],
        "orders": [
            {
                "id": o.id, "number": o.order_number,
                "table": o.table.number if o.table else None,
                "waiter": o.waiter.full_name if o.waiter else None,
                "total": o.total_amount, "status": o.status.value,
                "payment": o.payment_method.value if o.payment_method else None,
                "type": o.order_type.value if o.order_type else None,
                "items_count": sum(i.quantity for i in o.items if not getattr(i, 'is_cancelled', False)),
                "created_at": o.created_at.isoformat() if o.created_at else None,
                "closed_at": o.closed_at.isoformat() if o.closed_at else None
            }
            for o in orders
        ],
        "cancelled_count": len(cancelled_orders),
        "cancelled_total": round(sum(round(o.total_amount - (o.discount_amount or 0), 2) for o in cancelled_orders), 2),
        "cancelled_orders": [
            {
                "id": o.id, "number": o.order_number,
                "total": round(o.total_amount - (o.discount_amount or 0), 2),
                "reason": o.cancel_reason,
                "waiter": o.waiter.full_name if o.waiter else None,
                "type": o.order_type.value if o.order_type else None,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in cancelled_orders
        ],
    }


@router.post("/close-day")
async def close_day(request: Request, db: Session = Depends(get_db),
              user: UserModel = Depends(require_effective_permission("cashbox_close"))):
    """Закрытие кассы (обратная совместимость — вызывает cashbox/close)"""
    return await cashbox_close(CashboxClose(), request=request, db=db, user=user)


@router.get("/my-sales")
def get_my_sales(
    report_date: str = None,
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user)
):
    """Мини-отчёт официанта — его продажи за день"""
    day = report_date or date.today().isoformat()

    orders = db.query(Order).filter(
        Order.waiter_id == user.id,
        Order.day_date == day,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free])
    ).all()

    active = db.query(Order).filter(
        Order.waiter_id == user.id,
        Order.day_date == day,
        Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
    ).all()

    revenue = sum((o.total_amount - (o.discount_amount or 0)) for o in orders if o.status == OrderStatus.paid)
    debt_total = sum((o.total_amount - (o.discount_amount or 0)) for o in orders if o.status == OrderStatus.debt)
    tables_served = len(set(o.table_id for o in orders if o.table_id))

    return {
        "date": day,
        "waiter": user.full_name,
        "closed_orders": len(orders),
        "active_orders": len(active),
        "revenue": round(revenue, 2),
        "debt_total": round(debt_total, 2),
        "tables_served": tables_served,
        # quantity хранится как Float в БД → sum() даёт float (напр. 3.0).
        # Dart-клиент делает `as int?` → TypeError. Приводим к int.
        "total_items": int(round(sum(
            sum(i.quantity for i in o.items if not i.is_cancelled)
            for o in orders
        ))),
    }


# ── Бекап БД ─────────────────────────────────────────────────

class BackupRequest(BaseModel):
    admin_password: str
    # Список ключей групп (см. services/backup_service.BACKUP_GROUPS).
    # ``None`` или пусто — все группы.
    groups: Optional[List[str]] = None
    # Разрешить очистку групп с safe_to_clear=False (меню, настройки, юзеры).
    force: bool = False


def _get_db_credentials() -> tuple[str, str, str, str, str]:
    import os
    try:
        from database import DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASS
        return DB_HOST, str(DB_PORT), DB_NAME, DB_USER, DB_PASS
    except ImportError:
        return (
            os.getenv("DB_HOST", "localhost"),
            str(os.getenv("DB_PORT", "5432")),
            os.getenv("DB_NAME", "oguzon"),
            os.getenv("DB_USER", "postgres"),
            os.getenv("DB_PASS", ""),
        )


def _backup_dir() -> str:
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "backups")
    os.makedirs(path, exist_ok=True)
    return path


def _rotate_backups(db: Session) -> int:
    """P113: удаляет бэкапы старше backup_keep_days из настроек.
    Возвращает количество удалённых файлов."""
    import os
    from models import Settings
    row = db.query(Settings).filter(Settings.key == "backup_keep_days").first()
    keep_days = int(row.value) if row and row.value else 0
    if keep_days <= 0:
        return 0
    bdir = _backup_dir()
    cutoff = datetime.utcnow() - timedelta(days=keep_days)
    removed = 0
    for fname in os.listdir(bdir):
        fpath = os.path.join(bdir, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            mtime = datetime.utcfromtimestamp(os.path.getmtime(fpath))
            if mtime < cutoff:
                os.remove(fpath)
                removed += 1
        except Exception:
            pass
    if removed:
        _log.info("Backup rotation: removed %d old backup(s)", removed)
    return removed


import time as _time

_backup_attempts = {"count": 0, "locked_until": 0.0}
_BACKUP_MAX_ATTEMPTS = 5
_BACKUP_LOCKOUT_SECONDS = 300


def _check_admin(
    user: UserModel,
    password: str,
    x_admin_password: Optional[str] = None,
) -> None:
    """Проверка прав админа + bcrypt-сверки пароля.

    D15: пароль теперь предпочтительно берётся из HTTP-заголовка
    ``X-Admin-Password``. Поле ``data.admin_password`` оставлено
    как fallback для обратной совместимости с UI, который ещё
    не перешёл на заголовок.

    Сама bcrypt-сверка и rate-limit живут в
    ``routers.auth.verify_admin_password`` (единый счётчик попыток
    на процесс).
    """
    effective = x_admin_password or password or ""
    _auth_verify_admin_password(user, effective)


@router.get("/backup/groups")
def list_backup_groups(user: UserModel = Depends(require_permission("settings"))):
    """Доступные группы данных для выборочного бэкапа/очистки."""
    return {
        "groups": [
            {
                "key": g.key,
                "label": g.label,
                "description": g.description,
                "tables": list(g.tables),
                "safe_to_clear": g.safe_to_clear,
            }
            for g in backup_service.BACKUP_GROUPS
        ],
        "default_clear": backup_service.default_clear_groups(),
    }


@router.post("/backup/create")
async def create_backup(
    data: BackupRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("settings")),
    x_admin_password: Optional[str] = Header(default=None, alias="X-Admin-Password"),
):
    """Создать бекап БД (требует пароль администратора).

    Можно указать ``groups`` (список ключей групп) — будут забэкаплены
    только выбранные. Если ``groups`` пуст или не передан — бэкап всей
    БД.

    P112: pg_dump/SQLAlchemy бэкап выполняется в потоке, чтобы не
    блокировать event-loop FastAPI.

    D15: пароль предпочтительно передавать в заголовке
    ``X-Admin-Password``; поле ``data.admin_password`` оставлено как
    fallback для обратной совместимости.
    """
    import asyncio
    import os
    _check_admin(user, data.admin_password, x_admin_password=x_admin_password)

    db_host, db_port, db_name, db_user, db_pass = _get_db_credentials()
    filename = backup_service.build_backup_filename()
    filepath = os.path.join(_backup_dir(), filename)

    def _run_backup():
        return backup_service.create_backup_file(
            db=db,
            filepath=filepath,
            groups=data.groups,
            db_host=db_host,
            db_port=db_port,
            db_name=db_name,
            db_user=db_user,
            db_pass=db_pass,
        )

    try:
        meta = await asyncio.get_event_loop().run_in_executor(None, _run_backup)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        _log.exception("create_backup failed")
        tb = traceback.format_exc(limit=3)
        raise HTTPException(
            500,
            f"Ошибка при создании бекапа: {type(e).__name__}: {e}\n{tb}",
        )

    size_mb = (
        round(os.path.getsize(filepath) / (1024 * 1024), 2)
        if os.path.exists(filepath) else 0
    )

    # P113: ротация старых бэкапов
    try:
        _rotate_backups(db)
    except Exception:
        _log.warning("Backup rotation failed", exc_info=True)

    return {
        "success": True,
        "filename": filename,
        "path": filepath,
        "size_mb": size_mb,
        "groups": meta.selected_groups,
        "tables": meta.selected_tables,
    }


@router.post("/backup/restore")
def restore_backup(
    data: BackupRequest,
    filename: str = "",
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("settings")),
    x_admin_password: Optional[str] = Header(default=None, alias="X-Admin-Password"),
):
    """Восстановить БД из бэкапа.

    Файл выполняется одной транзакцией (``psql --single-transaction``
    с ``ON_ERROR_STOP=1``). Если ``psql`` недоступен в PATH — то же
    выполняется через SQLAlchemy.

    D15: пароль предпочтительно передавать в заголовке
    ``X-Admin-Password``; поле ``data.admin_password`` оставлено как
    fallback для обратной совместимости.
    """
    import os
    _check_admin(user, data.admin_password, x_admin_password=x_admin_password)

    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "Некорректное имя файла")

    db_host, db_port, db_name, db_user, db_pass = _get_db_credentials()
    filepath = os.path.join(_backup_dir(), filename)
    if not os.path.exists(filepath):
        raise HTTPException(404, f"Файл бекапа не найден: {filename}")

    # P107: создаём pre-backup перед восстановлением
    pre_backup_name = f"pre_restore_{backup_service.build_backup_filename()}"
    pre_backup_path = os.path.join(_backup_dir(), pre_backup_name)
    try:
        backup_service.create_backup_file(
            db=db,
            filepath=pre_backup_path,
            groups=None,
            db_host=db_host,
            db_port=db_port,
            db_name=db_name,
            db_user=db_user,
            db_pass=db_pass,
        )
        _log.info("Pre-restore backup created: %s", pre_backup_name)
    except Exception as e:
        _log.warning("Pre-restore backup failed (proceeding anyway): %s", e)

    try:
        msg = backup_service.restore_backup_file(
            db=db,
            filepath=filepath,
            db_host=db_host,
            db_port=db_port,
            db_name=db_name,
            db_user=db_user,
            db_pass=db_pass,
        )
    except FileNotFoundError:
        raise HTTPException(404, f"Файл бекапа не найден: {filename}")
    except RuntimeError as e:
        _log.exception("restore_backup failed")
        raise HTTPException(500, f"Ошибка восстановления бекапа: {e}")
    except Exception as e:
        _log.exception("restore_backup failed")
        tb = traceback.format_exc(limit=3)
        raise HTTPException(
            500,
            f"Ошибка восстановления бекапа: {type(e).__name__}: {e}\n{tb}",
        )

    return {
        "success": True,
        "message": f"Бекап {filename} восстановлен",
        "details": msg,
    }


@router.get("/backup/download/{filename}")
def download_backup(
    filename: str,
    user: UserModel = Depends(require_permission("settings"))
):
    """Скачать файл бекапа."""
    import os
    from fastapi.responses import FileResponse
    if "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "Некорректное имя файла")
    backup_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "backups")
    filepath = os.path.join(backup_dir, filename)
    if not os.path.exists(filepath):
        raise HTTPException(404, "Файл бекапа не найден")
    return FileResponse(filepath, media_type="application/sql", filename=filename)


@router.post("/backup/upload")
async def upload_backup(
    request: Request,
    user: UserModel = Depends(require_permission("settings"))
):
    """Загрузить файл бекапа с компьютера пользователя на сервер."""
    import os
    from fastapi import UploadFile
    form = await request.form()
    upload: UploadFile = form.get("file")  # type: ignore
    if upload is None:
        raise HTTPException(400, "Файл не передан")
    backup_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "backups")
    os.makedirs(backup_dir, exist_ok=True)
    safe_name = os.path.basename(upload.filename or "uploaded.sql")
    if not safe_name.endswith(".sql"):
        safe_name += ".sql"
    filepath = os.path.join(backup_dir, safe_name)
    content = await upload.read()
    with open(filepath, "wb") as f:
        f.write(content)
    size_mb = round(os.path.getsize(filepath) / (1024 * 1024), 2)
    return {"success": True, "filename": safe_name, "size_mb": size_mb}


@router.get("/backup/list")
def list_backups(user: UserModel = Depends(require_permission("settings"))):
    """Список доступных бекапов"""
    import os
    backup_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "backups")
    if not os.path.exists(backup_dir):
        return {"backups": []}
    files = []
    for f in sorted(os.listdir(backup_dir), reverse=True):
        if f.endswith(".sql"):
            path = os.path.join(backup_dir, f)
            size_mb = os.path.getsize(path) / (1024 * 1024)
            files.append({"filename": f, "size_mb": round(size_mb, 2)})
    return {"backups": files}


@router.post("/backup/clear-db")
def clear_database_endpoint(
    data: BackupRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("settings")),
    x_admin_password: Optional[str] = Header(default=None, alias="X-Admin-Password"),
):
    """Очистка БД (требует пароль администратора).

    Можно указать ``groups`` — будут очищены только выбранные группы.
    Если ``groups`` пуст или не передан, очищаются группы по умолчанию
    (заказы, финансы, склад, кадры, долги). Группы ``users``, ``menu``,
    ``settings`` по умолчанию **не** очищаются — их можно явно указать
    в ``groups``.

    D15: пароль предпочтительно передавать в заголовке
    ``X-Admin-Password``.
    """
    _check_admin(user, data.admin_password, x_admin_password=x_admin_password)

    try:
        cleared, errors = backup_service.clear_database(
            db, data.groups, preserve_user_id=user.id,
            force=data.force,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        _log.exception("clear_database failed")
        tb = traceback.format_exc(limit=3)
        raise HTTPException(
            500,
            f"Ошибка очистки БД: {type(e).__name__}: {e}\n{tb}",
        )

    msg = f"База данных очищена ({len(cleared)} таблиц)"
    if errors:
        msg += f". Предупреждения: {'; '.join(errors[:3])}"
    return {
        "success": True,
        "message": msg,
        "cleared": cleared,
        "errors": errors,
    }


@router.post("/backup/clear-all")
def clear_all_database_endpoint(
    data: BackupRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("settings")),
    x_admin_password: Optional[str] = Header(default=None, alias="X-Admin-Password"),
):
    """Полная очистка БД: все группы включая меню, настройки, пользователей.

    Первый админ и текущий пользователь сохраняются.
    Требует пароль администратора и `force=true`.

    D15: пароль предпочтительно передавать в заголовке
    ``X-Admin-Password``.
    """
    _check_admin(user, data.admin_password, x_admin_password=x_admin_password)

    try:
        cleared, errors = backup_service.clear_database(
            db,
            backup_service.all_group_keys(),
            preserve_user_id=user.id,
            force=True,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        _log.exception("clear_all failed")
        tb = traceback.format_exc(limit=3)
        raise HTTPException(
            500,
            f"Ошибка полной очистки БД: {type(e).__name__}: {e}\n{tb}",
        )

    msg = f"Полная очистка БД завершена ({len(cleared)} таблиц)"
    if errors:
        msg += f". Предупреждения: {'; '.join(errors[:3])}"
    return {
        "success": True,
        "message": msg,
        "cleared": cleared,
        "errors": errors,
    }
