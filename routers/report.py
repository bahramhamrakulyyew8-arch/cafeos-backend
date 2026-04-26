"""CaféOS — Роутер отчётов и кассовых смен"""
import logging
import traceback

from fastapi import APIRouter, Depends, HTTPException, Request

_log = logging.getLogger("cafeos.backup")
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from datetime import date, datetime
from database import get_db
from models import (
    Order, OrderStatus, OrderType, PaymentMethod, OrderItem, MenuItem,
    User, Debt, DebtPayment, Expense, CashShift, Table, TableStatus, Hall,
    SupplierInvoice, UserRole
)
from routers.auth import (
    get_current_user, require_manager_or_admin, require_permission,
    require_effective_permission,
)
from models import User as UserModel
from pydantic import BaseModel, Field
from typing import List, Optional

from services import backup_service

router = APIRouter()


# ── Кассовая смена ───────────────────────────────────────────────

class CashboxOpen(BaseModel):
    opening_cash: float = 0
    note: Optional[str] = None

class CashboxClose(BaseModel):
    closing_cash: float = 0
    note: Optional[str] = None


@router.get("/cashbox/status")
def cashbox_status(db: Session = Depends(get_db), user: UserModel = Depends(get_current_user)):
    """Статус кассы — открыта или закрыта"""
    today = date.today().isoformat()
    shift = db.query(CashShift).filter(
        CashShift.day_date == today, CashShift.is_open == True
    ).first()
    return {
        "is_open": shift is not None,
        "shift_id": shift.id if shift else None,
        "opened_by": shift.opener.full_name if shift and shift.opener else None,
        "opened_at": shift.opened_at.isoformat() if shift and shift.opened_at else None,
        "day_date": today,
    }


@router.post("/cashbox/open")
def cashbox_open(
    data: CashboxOpen,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("cashbox_open"))
):
    """Открыть кассу"""
    today = date.today().isoformat()
    existing = db.query(CashShift).filter(
        CashShift.day_date == today, CashShift.is_open == True
    ).first()
    if existing:
        raise HTTPException(400, f"Касса уже открыта (открыл {existing.opener.full_name if existing.opener else '?'})")

    shift = CashShift(
        opened_by=user.id,
        day_date=today,
        is_open=True,
        opening_cash=data.opening_cash,
        note=data.note,
    )
    db.add(shift)
    db.commit()
    return {"success": True, "message": f"Касса открыта. Наличные: {data.opening_cash:.0f} m", "shift_id": shift.id}


@router.post("/cashbox/close")
def cashbox_close(
    data: CashboxClose,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("cashbox_close"))
):
    """Закрыть кассу"""
    today = date.today().isoformat()
    shift = db.query(CashShift).filter(
        CashShift.day_date == today, CashShift.is_open == True
    ).first()
    if not shift:
        raise HTTPException(400, "Касса не открыта")

    # Проверить незакрытые заказы
    open_orders = db.query(Order).filter(
        Order.day_date == today,
        Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
    ).all()
    if open_orders:
        nums = [f"#{o.order_number}" for o in open_orders[:5]]
        more = f" и ещё {len(open_orders)-5}" if len(open_orders) > 5 else ""
        raise HTTPException(400, f"Есть незакрытые заказы: {', '.join(nums)}{more}")

    shift.is_open = False
    shift.closed_by = user.id
    shift.closed_at = datetime.utcnow()
    shift.closing_cash = data.closing_cash
    if data.note:
        shift.note = (shift.note or "") + f" | Закрытие: {data.note}"
    db.commit()
    return {"success": True, "message": f"Касса закрыта. Наличные: {data.closing_cash:.0f} m"}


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

    active_orders_q = db.query(Order).options(
        joinedload(Order.waiter), joinedload(Order.table), joinedload(Order.items)
    ).filter(Order.day_date == today, Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready]))

    # Фильтрация — показать все заказы если admin/manager или есть право orders_view_all
    from routers.auth import user_has_permission
    can_view_all = user.role in [UserRole.admin, UserRole.manager] or user_has_permission(user, "orders_view_all")
    if not can_view_all:
        active_orders_q = active_orders_q.filter(Order.waiter_id == user.id)

    active_list = active_orders_q.order_by(Order.created_at).all()

    revenue = sum((o.total_amount - (o.discount_amount or 0)) for o in orders if o.status == OrderStatus.paid)
    debt_total = sum((o.total_amount - (o.discount_amount or 0)) for o in orders if o.status == OrderStatus.debt)
    discounts = sum((o.discount_amount or 0) for o in orders)
    paid_orders = [o for o in orders if o.status == OrderStatus.paid]
    avg_check = (revenue / len(paid_orders)) if paid_orders else 0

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
    cash = sum((o.total_amount - (o.discount_amount or 0))
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.cash)
    card = sum((o.total_amount - (o.discount_amount or 0))
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.card)
    transfer = sum((o.total_amount - (o.discount_amount or 0))
                   for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.transfer)

    # Платежи по долгам за сегодня (по фактической дате платежа, а не дате
    # выписки долга). Работают как самостоятельный кассовый поток.
    today_debt_payments = db.query(DebtPayment).filter(
        func.date(DebtPayment.created_at) == today
    ).all()
    debt_cash = sum(p.amount for p in today_debt_payments if (p.method or "cash") == "cash")
    debt_card = sum(p.amount for p in today_debt_payments if p.method == "card")
    debt_transfer = sum(p.amount for p in today_debt_payments if p.method == "transfer")
    cash += debt_cash
    card += debt_card
    transfer += debt_transfer

    # 2. Расходы за день
    day_expenses = db.query(Expense).filter(Expense.day_date == today, Expense.owner_withdrawal == False).all()
    total_expenses = sum(e.amount for e in day_expenses)

    # 3. Столы + залы
    tables = db.query(Table).options(joinedload(Table.hall)).order_by(Table.number).all()
    halls = db.query(Hall).order_by(Hall.sort_order).all()

    tables_data = []
    for t in tables:
        active_order = None
        for ao in active_list:
            if ao.table_id == t.id:
                active_order = ao
                break
        tables_data.append({
            "id": t.id, "number": t.number, "name": t.name, "capacity": t.capacity,
            "status": t.status.value, "hall_id": t.hall_id,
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

    # 5. Касса
    shift = db.query(CashShift).filter(CashShift.day_date == today, CashShift.is_open == True).first()

    # Активные заказы в формате dict
    from routers.orders import order_to_dict
    active_dicts = [order_to_dict(o) for o in active_list]

    return {
        "report": {
            "date": today,
            "orders_count": len(orders),
            "active_orders": len(active_list),
            "total_revenue": round(revenue, 2),
            "total_debt": round(debt_total, 2),
            "total_discounts": round(discounts, 2),
            "grand_total": round(revenue + debt_total, 2),
            "avg_check": round(avg_check, 2),
            "cash": round(cash, 2), "card": round(card, 2), "transfer": round(transfer, 2),
            "total_expenses": round(total_expenses, 2),
            "net_profit": round(revenue - total_expenses, 2),
        },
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
        Order.status.in_([OrderStatus.new])
    ).all()

    total_revenue = sum(
        (o.total_amount - (o.discount_amount or 0)) for o in orders if o.status == OrderStatus.paid
    )
    total_debt = sum(
        (o.total_amount - (o.discount_amount or 0)) for o in orders if o.status == OrderStatus.debt
    )
    total_free = sum(
        o.total_amount for o in orders if o.status == OrderStatus.free
    )
    total_discounts = sum(
        (o.discount_amount or 0) for o in orders
    )

    # По способам оплаты — только оплаченные заказы, после скидки. Заказы
    # в статусе debt сюда не попадают (станут paid после полного погашения,
    # см. routers/debts.py: запись в FinanceTransaction формирует фактический
    # кэш-флоу на день получения денег).
    cash = sum((o.total_amount - (o.discount_amount or 0))
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.cash)
    card = sum((o.total_amount - (o.discount_amount or 0))
               for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.card)
    transfer = sum((o.total_amount - (o.discount_amount or 0))
                   for o in orders if o.status == OrderStatus.paid and o.payment_method == PaymentMethod.transfer)

    # По типам
    dine_count = sum(1 for o in orders if o.order_type == OrderType.dine)
    takeaway_count = sum(1 for o in orders if o.order_type == OrderType.takeaway)

    # Средний чек
    paid_orders = [o for o in orders if o.status == OrderStatus.paid]
    avg_check = (total_revenue / len(paid_orders)) if paid_orders else 0

    # По официантам
    waiters = {}
    for o in orders:
        if o.waiter:
            wid = o.waiter_id
            if wid not in waiters:
                waiters[wid] = {"name": o.waiter.full_name, "orders": 0, "revenue": 0.0}
            waiters[wid]["orders"] += 1
            if o.status == OrderStatus.paid:
                waiters[wid]["revenue"] += o.total_amount

    # Топ блюд
    dish_counts = {}
    for o in orders:
        for item in o.items:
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
    total_expenses = sum(e.amount for e in day_expenses)

    # Сервисный сбор за день (из FinanceTransaction)
    from models import FinanceTransaction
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

    return {
        "date": day,
        "orders_count": len(orders),
        "total_orders": len(orders) + len(active_orders),
        "active_orders": len(active_orders),
        "dine_count": dine_count,
        "takeaway_count": takeaway_count,
        "total_revenue": round(total_revenue, 2),
        "service_fee_total": round(service_fee_total, 2),
        "gross_revenue": round(total_revenue + service_fee_total, 2),
        "total_debt": round(total_debt, 2),
        "total_free": round(total_free, 2),
        "total_discounts": round(total_discounts, 2),
        "grand_total": round(total_revenue + total_debt, 2),
        "avg_check": round(avg_check, 2),
        "cash": round(cash, 2),
        "card": round(card, 2),
        "transfer": round(transfer, 2),
        "total_expenses": round(total_expenses, 2),
        "net_profit": round(total_revenue - total_expenses, 2),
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
        ]
    }


@router.post("/close-day")
def close_day(db: Session = Depends(get_db),
              user: UserModel = Depends(require_permission("cashbox_close"))):
    """Закрытие кассы (обратная совместимость — вызывает cashbox/close)"""
    return cashbox_close(CashboxClose(), db=db, user=user)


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
        Order.status == OrderStatus.new
    ).all()

    revenue = sum(o.total_amount for o in orders if o.status == OrderStatus.paid)
    debt_total = sum(o.total_amount for o in orders if o.status == OrderStatus.debt)
    tables_served = len(set(o.table_id for o in orders if o.table_id))

    return {
        "date": day,
        "waiter": user.full_name,
        "closed_orders": len(orders),
        "active_orders": len(active),
        "revenue": round(revenue, 2),
        "debt_total": round(debt_total, 2),
        "tables_served": tables_served,
        "total_items": sum(
            sum(i.quantity for i in o.items if not i.is_cancelled)
            for o in orders
        ),
    }


# ── Бекап БД ─────────────────────────────────────────────────

class BackupRequest(BaseModel):
    admin_password: str
    # Список ключей групп (см. services/backup_service.BACKUP_GROUPS).
    # ``None`` или пусто — все группы.
    groups: Optional[List[str]] = None


def _get_db_credentials() -> tuple[str, str, str, str, str]:
    import os
    try:
        from database import DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASS
        return DB_HOST, str(DB_PORT), DB_NAME, DB_USER, DB_PASS
    except ImportError:
        return (
            os.getenv("DB_HOST", "localhost"),
            str(os.getenv("DB_PORT", "5432")),
            os.getenv("DB_NAME", "cafeos"),
            os.getenv("DB_USER", "postgres"),
            os.getenv("DB_PASS", ""),
        )


def _backup_dir() -> str:
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "backups")
    os.makedirs(path, exist_ok=True)
    return path


def _check_admin(user: UserModel, password: str) -> None:
    from routers.auth import verify_password
    if user.role.value != 'admin':
        raise HTTPException(403, "Только администратор может выполнять эту операцию")
    if not verify_password(password, user.password):
        raise HTTPException(403, "Неверный пароль")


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
def create_backup(
    data: BackupRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("settings")),
):
    """Создать бекап БД (требует пароль администратора).

    Можно указать ``groups`` (список ключей групп) — будут забэкаплены
    только выбранные. Если ``groups`` пуст или не передан — бэкап всей
    БД.
    """
    import os
    _check_admin(user, data.admin_password)

    db_host, db_port, db_name, db_user, db_pass = _get_db_credentials()
    filename = backup_service.build_backup_filename()
    filepath = os.path.join(_backup_dir(), filename)

    try:
        meta = backup_service.create_backup_file(
            db=db,
            filepath=filepath,
            groups=data.groups,
            db_host=db_host,
            db_port=db_port,
            db_name=db_name,
            db_user=db_user,
            db_pass=db_pass,
        )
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
):
    """Восстановить БД из бэкапа.

    Файл выполняется одной транзакцией (``psql --single-transaction``
    с ``ON_ERROR_STOP=1``). Если ``psql`` недоступен в PATH — то же
    выполняется через SQLAlchemy.
    """
    import os
    _check_admin(user, data.admin_password)

    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(400, "Некорректное имя файла")

    db_host, db_port, db_name, db_user, db_pass = _get_db_credentials()
    filepath = os.path.join(_backup_dir(), filename)
    if not os.path.exists(filepath):
        raise HTTPException(404, f"Файл бекапа не найден: {filename}")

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
):
    """Очистка БД (требует пароль администратора).

    Можно указать ``groups`` — будут очищены только выбранные группы.
    Если ``groups`` пуст или не передан, очищаются группы по умолчанию
    (заказы, финансы, склад, кадры, долги). Группы ``users``, ``menu``,
    ``settings`` по умолчанию **не** очищаются — их можно явно указать
    в ``groups``.
    """
    _check_admin(user, data.admin_password)

    try:
        cleared, errors = backup_service.clear_database(
            db, data.groups, preserve_user_id=user.id,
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
