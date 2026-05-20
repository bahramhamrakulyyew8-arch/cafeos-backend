"""
Oguzon — Роутер заказов (с отменой позиций и учётом себестоимости)
"""

import asyncio
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from routers.auth import get_current_user
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, desc, text
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field
from datetime import datetime, date
from typing import Optional, List
import logging

from database import get_db

log = logging.getLogger("oguzon.orders")
from models import (
    Order, OrderItem, OrderStatus, OrderType, PaymentMethod, Table, TableStatus,
    Debt, Recipe, RecipeIngredient, StockItem, StockWriteOff, User, UserRole, COGSEntry,
    FinanceTransaction, Settings, MenuItem, Promotion, PortionProduct, PrinterDevice,
    PortionWriteOff, Receipt, PortionVariant,
)
from routers.auth import require_permission, require_any_permission, require_any_effective_permission, require_effective_permission, require_manager_or_admin, user_has_permission

router = APIRouter(dependencies=[Depends(get_current_user)])

from services.units import UNIT_TO_BASE as _UNIT_TO_BASE, convert_qty as _convert_qty, to_base as _to_base, normalize_unit as _normalize_unit
from services.kitchen_printer import build_kitchen_ticket, build_delta_ticket, print_direct


def _portion_deduct_qty(portion_size: float, portion_unit: str, stock_unit: str) -> float:
    """Вычисляет количество для списания из stock_quantity (в единицах stock_unit).

    Пример: portion_size=400, portion_unit='мл', stock_unit='л'
    → 400 мл / 1000 = 0.4 л списывается со склада.

    Если единицы одинаковые или не распознаны — возвращает portion_size без изменений.

    Raises ``ValueError`` если ``portion_unit`` пустой — аналогично
    ``_portion_metrics`` (аудит, проблема #1).
    """
    pu = _normalize_unit(portion_unit)
    if not pu:
        raise ValueError("portion_unit_missing")
    su = _normalize_unit(stock_unit)
    if not su or pu == su:
        return float(portion_size)
    if pu not in _UNIT_TO_BASE or su not in _UNIT_TO_BASE:
        return float(portion_size)
    base_val, pg = _to_base(float(portion_size), pu)
    sg, factor_stock = _UNIT_TO_BASE[su]   # sg=группа, factor_stock=множитель (мл на единицу)
    if pg != sg:  # разные группы (масса vs объём) — не конвертируем
        return float(portion_size)
    return base_val / factor_stock  # базовая единица → stock_unit


# ============================================================
# СЧЁТЧИК НОМЕРОВ ЗАКАЗОВ (сбрасывается каждый день)
# ============================================================

def _print_kitchen_enabled(db: Session) -> bool:
    """Включена ли автопечать на кухню (серверная настройка).

    Хранится в таблице ``settings`` под ключом ``print_kitchen``.
    Значение ``true`` / ``1`` / ``yes`` (любой регистр) — включено.
    """
    row = db.query(Settings).filter(Settings.key == "print_kitchen").first()
    if not row or not row.value:
        return False
    return str(row.value).strip().lower() in ("1", "true", "yes", "on")


async def _send_kitchen_print(ws_manager, db: Session, order: Order, source: str):
    """Кухонная печать с приоритетом серверной печати.

    Логика по типу соединения принтера:
      connection_type='network' → сервер сам печатает по TCP (CP866).
                                   Десктоп/POS не нужны.
      connection_type='system'  → WS-делегирование клиенту
                                   (assigned_client_id или broadcast).
                                   Нужен открытый Desktop/POS с USB-принтером.

    Если принтеров нет в таблице — старый broadcast (обратная совместимость).
    """
    from datetime import datetime as _dt
    kitchen_printers = db.query(PrinterDevice).filter(
        PrinterDevice.printer_type == "kitchen",
        PrinterDevice.is_active == True,
    ).all()

    print_id = str(uuid.uuid4())

    if not kitchen_printers:
        await ws_manager.broadcast({
            "event": "kitchen_print_request",
            "order_id": order.id,
            "order_number": order.order_number,
            "source": source,
            "print_id": print_id,
        })
        return

    # Размер шрифта кухонного талона
    kfs_row = db.query(Settings).filter(Settings.key == "kitchen_font_size").first()
    kitchen_font_size = (kfs_row.value if kfs_row and kfs_row.value else "normal")

    # Собираем позиции заказа
    items_data = []
    for oi in order.items:
        if oi.is_cancelled:
            continue
        mi = oi.menu_item
        items_data.append({
            "name": mi.name_ru if mi else f"item#{oi.menu_item_id}",
            "quantity": oi.quantity,
            "comment": oi.comment or "",
            "category": mi.category if mi else "food",
        })

    time_str = _dt.now().strftime("%H:%M")
    table_num = order.table.number if order.table else None
    waiter_name = order.waiter.full_name if order.waiter else None

    for printer in kitchen_printers:
        pid = f"{print_id}_{printer.id}"

        # Фильтр по категориям принтера
        cats = printer.categories
        filtered = [i for i in items_data if not cats or i["category"] in cats]
        if not filtered:
            continue

        if printer.connection_type == "network" and printer.ip:
            # ── Серверная прямая печать (ESC/POS TCP) ──────────────────
            # Работает даже если Desktop и POS закрыты.
            ticket = build_kitchen_ticket(
                order_number=order.order_number,
                table_number=table_num,
                waiter_name=waiter_name,
                time_str=time_str,
                items=filtered,
                order_type=order.order_type.value if order.order_type else None,
                font_size=kitchen_font_size,
            )
            ok = await print_direct(printer.ip, printer.port or 9100, ticket)
            if not ok:
                log.warning(
                    "[kitchen] не удалось напечатать на %s:%d (заказ #%d)",
                    printer.ip, printer.port or 9100, order.order_number,
                )
        else:
            # ── WS-делегирование (USB/системный принтер) ───────────────
            # Нужен открытый клиент (Desktop или POS).
            event = {
                "event": "kitchen_print_request",
                "order_id": order.id,
                "order_number": order.order_number,
                "source": source,
                "print_id": pid,
                "printer_id": printer.id,
                "printer_name": printer.name,
                "printer_ip": printer.ip,
                "printer_port": printer.port,
                "printer_connection_type": printer.connection_type,
                "printer_url": printer.printer_url,
                "table": table_num,
                "waiter": waiter_name,
                "items": filtered,
                "order_type": order.order_type.value if order.order_type else None,
            }
            if printer.assigned_client_id:
                await ws_manager.send_to(printer.assigned_client_id, event)
            else:
                await ws_manager.broadcast(event)


async def _send_kitchen_delta(
    ws_manager, db: Session, order: Order,
    changed_by: str,
    added: list, removed: list, qty_changed: list,
):
    """Дельта-талон с приоритетом серверной печати.

    Та же логика: network → сервер печатает сам, system → WS.
    """
    from datetime import datetime as _dt
    kitchen_printers = db.query(PrinterDevice).filter(
        PrinterDevice.printer_type == "kitchen",
        PrinterDevice.is_active == True,
    ).all()

    print_id = str(uuid.uuid4())

    if not kitchen_printers:
        await ws_manager.broadcast({
            "event": "kitchen_items_changed",
            "order_id": order.id,
            "order_number": order.order_number,
            "changed_by": changed_by,
            "waiter_name": order.waiter.full_name if order.waiter else None,
            "table": order.table.number if order.table else None,
            "added": added,
            "removed": removed,
            "qty_changed": qty_changed,
            "print_id": print_id,
        })
        return

    # Размер шрифта кухонного талона
    kfs_row = db.query(Settings).filter(Settings.key == "kitchen_font_size").first()
    kitchen_font_size = (kfs_row.value if kfs_row and kfs_row.value else "normal")

    def _filter_by_cats(items, cats):
        if not cats:
            return items
        return [i for i in items if i.get("category") in cats]

    time_str = _dt.now().strftime("%H:%M")
    table_num = order.table.number if order.table else None
    waiter_name = order.waiter.full_name if order.waiter else None

    for printer in kitchen_printers:
        cats = printer.categories
        f_added   = _filter_by_cats(added,       cats)
        f_removed = _filter_by_cats(removed,     cats)
        f_qty     = _filter_by_cats(qty_changed, cats)
        if not f_added and not f_removed and not f_qty:
            continue

        if printer.connection_type == "network" and printer.ip:
            # ── Серверная прямая печать ─────────────────────────────────
            ticket = build_delta_ticket(
                order_number=order.order_number,
                table_number=table_num,
                changed_by=changed_by,
                time_str=time_str,
                added=f_added,
                removed=f_removed,
                qty_changed=f_qty,
                waiter_name=waiter_name,
                font_size=kitchen_font_size,
            )
            ok = await print_direct(printer.ip, printer.port or 9100, ticket)
            if not ok:
                log.warning(
                    "[kitchen delta] не удалось напечатать на %s:%d (заказ #%d)",
                    printer.ip, printer.port or 9100, order.order_number,
                )
        else:
            # ── WS-делегирование ────────────────────────────────────────
            event = {
                "event": "kitchen_items_changed",
                "order_id": order.id,
                "order_number": order.order_number,
                "changed_by": changed_by,
                "waiter_name": waiter_name,
                "table": table_num,
                "added": f_added,
                "removed": f_removed,
                "qty_changed": f_qty,
                "print_id": f"{print_id}_{printer.id}",
                "printer_id": printer.id,
                "printer_name": printer.name,
                "printer_ip": printer.ip,
                "printer_port": printer.port,
                "printer_connection_type": printer.connection_type,
                "printer_url": printer.printer_url,
            }
            if printer.assigned_client_id:
                await ws_manager.send_to(printer.assigned_client_id, event)
            else:
                await ws_manager.broadcast(event)


def _recalc_promo_discount(db: Session, order: Order) -> str | None:
    """Пересчитать промо-скидку и applied_promotion_ids по текущим
    активным позициям заказа. Безопасен — при ошибке внутри расчёта
    ничего не меняет (и не валит вызывающий запрос).
    Возвращает строку-предупреждение при ошибке (P134), иначе None."""
    try:
        from routers.promotions import _do_calculate, CalcRequest, CalcItem
        active_items = [it for it in order.items if not it.is_cancelled]
        if not active_items:
            order.discount_amount = 0
            order.applied_promotion_ids = []
            return
        calc_items = []
        for it in active_items:
            mi = it.menu_item
            calc_items.append(CalcItem(
                menu_item_id=it.menu_item_id,
                quantity=it.quantity,
                price=it.price,
                category=(mi.category if mi else None),
            ))
        order_type_value = (
            order.order_type.value if hasattr(order.order_type, "value")
            else str(order.order_type)
        )
        calc = _do_calculate(
            CalcRequest(
                items=calc_items,
                is_birthday=getattr(order, 'is_birthday', False) or False,
                order_type=order_type_value,
                promotion_ids=order.applied_promotion_ids or None,
            ),
            db=db,
        )
        new_discount = calc.get("total_discount", 0) or 0
        # Никогда не позволяем скидке превысить итог (защита на случай
        # экзотических округлений).
        if new_discount > (order.total_amount or 0):
            new_discount = order.total_amount or 0
        order.discount_amount = new_discount
        order.applied_promotion_ids = calc.get("applied_promotion_ids") or []
        return None
    except Exception:
        log.exception("Ошибка при пересчёте промо-скидки заказа #%s", order.id)
        return f"Скидка не пересчитана: {order.id}"


def get_next_order_number(db: Session) -> int:
    """P130: атомарный счётчик номеров заказов на сегодня.

    Вместо advisory_xact_lock используем INSERT … ON CONFLICT + RETURNING,
    что гарантирует атомарный инкремент без блокировки всей таблицы.
    Таблица `order_day_seq` создаётся миграцией (см. database.py).
    На SQLite — fallback к SELECT MAX.
    """
    today = date.today()
    try:
        bind = db.get_bind()
        if getattr(bind, "name", "") == "postgresql":
            row = db.execute(text(
                "INSERT INTO order_day_seq (day_date, last_number) "
                "VALUES (:d, 1) "
                "ON CONFLICT (day_date) DO UPDATE SET last_number = order_day_seq.last_number + 1 "
                "RETURNING last_number"
            ), {"d": today.isoformat()}).fetchone()
            if row:
                return row[0]
    except Exception:
        pass
    last = db.query(Order).filter(
        Order.day_date == today
    ).order_by(desc(Order.order_number)).first()
    return (last.order_number + 1) if last else 1


# ============================================================
# СХЕМЫ
# ============================================================

class OrderItemIn(BaseModel):
    menu_item_id: int
    # D13 / D16: количество всегда строго больше нуля. Pydantic вернёт
    # 422, если клиент пришлёт 0 / отрицательное / nan.
    quantity: float = Field(default=1, gt=0)
    # Цена «снапшот» в момент заказа. Если клиент не передал — берём
    # актуальную цену из MenuItem (защита от стейльных клиентов и
    # автотестов; обычный POS всегда передаёт price).
    # D16: цена не может быть отрицательной (0 — допустимо, акция/бесплатно).
    price: Optional[float] = Field(default=None, ge=0)
    comment: Optional[str] = None


class OrderCreate(BaseModel):
    table_id: Optional[int] = None
    order_type: OrderType = OrderType.dine
    waiter_id: Optional[int] = None
    client_name: Optional[str] = None
    client_phone: Optional[str] = None
    comment: Optional[str] = None
    items: List[OrderItemIn] = []
    terminal_id: Optional[str] = None
    promotion_ids: Optional[List[int]] = None
    is_birthday: bool = False
    initial_status: Optional[str] = None


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


class OrderPayment(BaseModel):
    payment_method: PaymentMethod
    client_name: Optional[str] = None
    client_phone: Optional[str] = None
    comment: Optional[str] = None
    # Ручная скидка на момент оплаты. Переопределяет ранее посчитанную
    # промо-скидку (order.discount_amount). Указывается либо в абсолютной
    # сумме (m), либо в процентах от итоговой суммы заказа.
    discount_amount: Optional[float] = None
    discount_percent: Optional[float] = None


class CancelItemRequest(BaseModel):
    action: str  # 'return' или 'spoilage'
    reason_note: Optional[str] = None


def order_to_dict(order: Order) -> dict:
    return {
        "id": order.id,
        "order_number": order.order_number,
        # Поля `hall_name` и `zone_type` нужны фронту, чтобы для
        # кабинок (`zone_type == 'cabin'`) отрисовать в карточке
        # заказа просто «Кабинка X», а не «Стол №N (Кабинка X)».
        "table": (
            {
                "id": order.table.id,
                "number": order.table.number,
                "hall_name": order.table.hall.name if order.table.hall else None,
                "zone_type": (
                    getattr(order.table.hall, "zone_type", None) or "hall"
                    if order.table.hall else "hall"
                ),
            }
            if order.table else None
        ),
        "waiter": {
            "id": order.waiter.id,
            "full_name": order.waiter.full_name,
            "avatar_color": order.waiter.avatar_color
        } if order.waiter else None,
        "order_type": order.order_type.value if order.order_type else None,
        "status": order.status.value if order.status else None,
        "payment_method": order.payment_method.value if order.payment_method else None,
        "client_name": order.client_name,
        "client_phone": order.client_phone,
        "total_amount": order.total_amount,
        "discount_amount": order.discount_amount or 0,
        "service_fee": order.service_fee or 0,
        "applied_promotion_ids": order.applied_promotion_ids or [],
        "comment": order.comment,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "closed_at": order.closed_at.isoformat() if order.closed_at else None,
        "cancel_reason": order.cancel_reason,
        "terminal_id": order.terminal_id,
        "is_birthday": getattr(order, 'is_birthday', False) or False,
        # D20: сортируем позиции по `order_index` (как добавлялись
        # официантом), а внутри одного индекса — по id (стабильная
        # сортировка для старых заказов, где `order_index` мог быть
        # одинаков — например, после миграции бэкфилл выставил 0
        # по id, новые строки тоже могут быть с 0 при ошибке клиента).
        "items": [
            {
                "id": item.id,
                "menu_item_id": item.menu_item_id,
                "name": item.menu_item.name_ru if item.menu_item else "?",
                "category": item.menu_item.category if item.menu_item else "",
                "quantity": item.quantity,
                "price": item.price,
                "subtotal": item.quantity * item.price,
                "comment": item.comment,
                "is_cancelled": item.is_cancelled,
                "order_index": getattr(item, "order_index", 0) or 0,
            }
            for item in sorted(
                order.items,
                key=lambda it: (getattr(it, "order_index", 0) or 0, it.id or 0),
            )
        ],
        # P132: сумма только по активным позициям
        "subtotal_active": round(sum(
            (it.quantity or 0) * (it.price or 0)
            for it in order.items if not it.is_cancelled
        ), 2),
    }


# ============================================================
# ЭНДПОИНТЫ
# ============================================================

def _parse_iso_date(value: str, field: str) -> date:
    """Распарсить ``YYYY-MM-DD`` или вернуть 422.

    Закрывает D11: невалидная строка не должна приводить к 500.
    """
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=422,
            detail=f"Параметр {field} должен быть в формате YYYY-MM-DD"
        )


@router.get("/")
def get_orders(
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    waiter_id: Optional[int] = None,
    limit: int = 500,
    offset: int = 0,
    db: Session = Depends(get_db),
    # Доступ: либо явное право просмотра, либо роль умеет создавать/редактировать
    # заказы (мобильный официант видит только СВОИ — фильтр ниже).
    user: User = Depends(require_any_effective_permission("orders_view", "orders_create", "orders_edit"))
):
    """Список заказов с фильтрами и пагинацией.

    Возвращает ``total`` — общее количество строк, удовлетворяющих
    фильтрам, и ``orders`` — текущую страницу.

    B6: если ``date_from`` и ``date_to`` не заданы — выдаём только
    сегодняшние заказы (защита от случайной выгрузки всей истории
    на дашборд). Для исторических запросов клиент обязан указать
    диапазон дат явно. ``limit`` ограничен 1..2000.

    D11: невалидные даты и ``date_to < date_from`` → 422.
    """
    # D11: валидация диапазона дат.
    df: Optional[date] = None
    dt: Optional[date] = None
    if date_from:
        df = _parse_iso_date(date_from, "date_from")
    if date_to:
        dt = _parse_iso_date(date_to, "date_to")
    if df and dt and dt < df:
        raise HTTPException(
            status_code=422,
            detail="date_to не может быть раньше date_from"
        )

    # B6: ограничение пагинации.
    if limit < 1: limit = 1
    if limit > 2000: limit = 2000
    if offset < 0: offset = 0

    q = db.query(Order)

    if status:
        q = q.filter(Order.status == status)

    # B6: если клиент не задал диапазон дат — отдаём только сегодня.
    # Это нужно, чтобы дашборд при пустых фильтрах не вытягивал
    # всю историю и не блокировал БД.
    if df is None and dt is None:
        q = q.filter(Order.day_date == date.today())
    else:
        if df is not None:
            q = q.filter(Order.day_date >= df)
        if dt is not None:
            q = q.filter(Order.day_date <= dt)

    if waiter_id:
        q = q.filter(Order.waiter_id == waiter_id)

    # Видит все заказы если admin/manager или есть право orders_view_all
    can_view_all = user.role in [UserRole.admin, UserRole.manager] or user_has_permission(user, "orders_view_all")
    if not can_view_all:
        q = q.filter(Order.waiter_id == user.id)

    total = q.count()
    orders = q.order_by(desc(Order.created_at)).offset(offset).limit(limit).all()
    return {
        "orders": [order_to_dict(o) for o in orders],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/active")
def get_active_orders(
    db: Session = Depends(get_db),
    # Доступ: либо явное право просмотра, либо роль умеет создавать/редактировать
    # заказы (мобильный официант видит только СВОИ — фильтр ниже).
    user: User = Depends(require_any_effective_permission("orders_view", "orders_create", "orders_edit"))
):
    """Активные заказы."""
    active_statuses = [OrderStatus.new, OrderStatus.cooking, OrderStatus.ready]
    q = db.query(Order).filter(Order.status.in_(active_statuses))

    can_view_all = user.role in [UserRole.admin, UserRole.manager] or user_has_permission(user, "orders_view_all")
    if not can_view_all:
        q = q.filter(Order.waiter_id == user.id)

    orders = q.order_by(Order.created_at).all()
    return {"orders": [order_to_dict(o) for o in orders]}


@router.get("/{order_id}")
def get_order(
    order_id: int,
    db: Session = Depends(get_db),
    # Официант имеет право редактировать свой заказ — значит должен иметь
    # возможность открыть его карточку. Чужие заказы фильтруются ниже.
    user: User = Depends(require_any_effective_permission("orders_view", "orders_create", "orders_edit"))
):
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")
    can_view_all = user.role in [UserRole.admin, UserRole.manager] or user_has_permission(user, "orders_view_all", "orders_view")
    if not can_view_all and order.waiter_id != user.id:
        raise HTTPException(403, "Недостаточно прав для просмотра чужого заказа")
    return order_to_dict(order)


@router.post("/")
async def create_order(
    data: OrderCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("orders_create"))
):
    """Создать новый заказ"""
    today = date.today()

    # Проверить что касса открыта (любая открытая смена — даже если
    # она ещё со вчерашнего дня и не была закрыта).
    from models import CashShift
    shift = (
        db.query(CashShift)
        .filter(CashShift.is_open == True)
        .order_by(CashShift.opened_at.desc())
        .first()
    )
    if not shift:
        raise HTTPException(400, "Касса закрыта. Откройте кассу перед принятием заказов.")

    # Валидация позиций: пустых заказов быть не должно — они только
    # мусорят БД и ломают кассовые отчёты. Количество/цена позиций
    # уже валидируются Pydantic-схемой ``OrderItemIn`` (D13/D16).
    if not data.items:
        raise HTTPException(400, "Нельзя создать пустой заказ")

    init_status = OrderStatus.new
    if data.initial_status and data.initial_status in ("new", "cooking"):
        init_status = OrderStatus(data.initial_status)

    # Корректировка: если указан стол, тип заказа всегда «dine»
    resolved_order_type = data.order_type
    if data.table_id and resolved_order_type == OrderType.takeaway:
        resolved_order_type = OrderType.dine

    order = Order(
        order_number=get_next_order_number(db),
        table_id=data.table_id,
        waiter_id=data.waiter_id or user.id,
        order_type=resolved_order_type,
        status=init_status,
        client_name=data.client_name,
        client_phone=data.client_phone,
        comment=data.comment,
        day_date=today,
        terminal_id=data.terminal_id or None,
        is_birthday=data.is_birthday
    )
    db.add(order)
    db.flush()

    total = 0.0
    # Собираем категории и цены — если клиент не передал price, берём
    # из MenuItem (защита от стейльных клиентов).
    menu_cache = {}
    item_cats = {}
    for item_data in data.items:
        mi = db.query(MenuItem).filter(MenuItem.id == item_data.menu_item_id).first()
        menu_cache[item_data.menu_item_id] = mi
        item_cats[item_data.menu_item_id] = mi.category if mi else None

    # D20: order_index = позиция в массиве `data.items`, в каком порядке
    # официант их добавлял. Используется в order_to_dict для стабильной
    # сортировки и в кухонных талонах/чеках.
    for idx, item_data in enumerate(data.items):
        mi = menu_cache.get(item_data.menu_item_id)
        price = item_data.price
        if price is None:
            price = float(mi.price) if mi else 0.0
        item = OrderItem(
            order_id=order.id,
            menu_item_id=item_data.menu_item_id,
            quantity=item_data.quantity,
            price=price,
            comment=item_data.comment,
            order_index=idx,
        )
        db.add(item)
        total += round(item_data.quantity * price, 2)

    order.total_amount = round(total, 2)

    # Расчёт скидок через централизованную функцию
    try:
        from routers.promotions import _do_calculate, CalcRequest, CalcItem
        def _resolved_price(it):
            if it.price is not None:
                return it.price
            mi = menu_cache.get(it.menu_item_id)
            return float(mi.price) if mi else 0.0
        calc_items = [
            CalcItem(
                menu_item_id=it.menu_item_id,
                quantity=it.quantity,
                price=_resolved_price(it),
                category=item_cats.get(it.menu_item_id)
            )
            for it in data.items
        ]
        calc = _do_calculate(
            CalcRequest(
                items=calc_items,
                is_birthday=data.is_birthday,
                order_type=data.order_type.value if hasattr(data.order_type, "value") else str(data.order_type),
                promotion_ids=data.promotion_ids
            ),
            db=db
        )
        order.discount_amount = calc.get("total_discount", 0) or 0
        order.applied_promotion_ids = calc.get("applied_promotion_ids") or []
    except Exception as e:
        log.warning("[Promo calc on create warning]: %s", e, exc_info=True)
        order.discount_amount = 0
        order.applied_promotion_ids = []

    # Занять столик
    if data.table_id:
        table = db.query(Table).filter(Table.id == data.table_id).first()
        if table:
            table.status = TableStatus.occupied

    # Advisory lock в get_next_order_number должен предотвратить
    # дубликаты, но на всякий случай отлавливаем IntegrityError по
    # uq_orders_day_number и возвращаем понятную ошибку (фронт может
    # повторить запрос).
    try:
        db.commit()
    except IntegrityError as _ie:
        db.rollback()
        log.warning("[orders.create] IntegrityError: %s", _ie)
        raise HTTPException(
            409,
            "Конфликт номера заказа (дубликат). Повторите попытку."
        )
    db.refresh(order)

    # Авто-закрытие заказа на вынос (если включено в настройках)
    auto_closed = False
    if resolved_order_type == OrderType.takeaway:
        auto_close_raw = db.query(Settings).filter(
            Settings.key == "auto_close_takeaway"
        ).first()
        if auto_close_raw and auto_close_raw.value in ("true", "1", "yes", "on"):
            # D3: автозакрытие не должно молча списывать «отключённые»
            # порционные товары. Проверяем через PortionVariant.
            takeaway_menu_ids = [
                oi.menu_item_id for oi in order.items if not oi.is_cancelled
            ]
            inactive_variants = (
                db.query(PortionVariant)
                .join(PortionProduct)
                .filter(
                    PortionVariant.menu_item_id.in_(takeaway_menu_ids),
                    (PortionVariant.is_active == False) | (PortionProduct.is_active == False),
                )
                .all()
            ) if takeaway_menu_ids else []
            if inactive_variants:
                names = ", ".join(v.menu_item.name_ru if v.menu_item else str(v.id) for v in inactive_variants)
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Невозможно автозакрыть заказ навынос: "
                        f"порционные товары отключены: {names}"
                    ),
                )

            order.status = OrderStatus.paid
            order.payment_method = PaymentMethod.cash
            order.closed_at = datetime.utcnow()
            # Списание со склада через варианты
            try:
                variants_by_menu = {}
                if takeaway_menu_ids:
                    locked_variants = (
                        db.query(PortionVariant)
                        .filter(
                            PortionVariant.menu_item_id.in_(takeaway_menu_ids),
                            PortionVariant.is_active == True,
                        )
                        .options(joinedload(PortionVariant.product))
                        .all()
                    )
                    # Блокируем продукты по id для сериализуемости
                    product_ids = sorted({v.product_id for v in locked_variants})
                    if product_ids:
                        db.query(PortionProduct).filter(
                            PortionProduct.id.in_(product_ids),
                            PortionProduct.is_active == True,
                        ).order_by(PortionProduct.id).with_for_update().all()
                    for v in locked_variants:
                        variants_by_menu[v.menu_item_id] = v

                for order_item in order.items:
                    if order_item.is_cancelled:
                        continue
                    variant = variants_by_menu.get(order_item.menu_item_id)
                    if variant:
                        product = variant.product
                        try:
                            deduct_per = _portion_deduct_qty(
                                variant.portion_size or 1.0,
                                variant.portion_unit or '',
                                product.stock_unit or 'шт',
                            )
                        except ValueError:
                            raise HTTPException(
                                400,
                                f"У варианта порции не задана единица — "
                                "обратитесь к менеджеру."
                            )
                        deduct = deduct_per * order_item.quantity
                        product.stock_quantity = max(0, product.stock_quantity - deduct)
                        item_cost = round(deduct * (product.cost_price or 0), 2)
                        if item_cost > 0:
                            db.add(COGSEntry(order_item_id=order_item.id, cost=item_cost, source="portion"))
                        db.add(PortionWriteOff(
                            portion_product_id=product.id,
                            variant_id=variant.id,
                            order_item_id=order_item.id,
                            order_id=order.id,
                            quantity=deduct,
                            cost=item_cost,
                            reason="sale",
                            note=f"Авто-закрытие навынос #{order.order_number}",
                            created_by=user.id,
                        ))
                        continue
                    # Рецепты
                    recipe = db.query(Recipe).filter(Recipe.menu_item_id == order_item.menu_item_id).first()
                    if not recipe:
                        continue
                    ingredients = db.query(RecipeIngredient).filter(
                        RecipeIngredient.recipe_id == recipe.id
                    ).all()
                    item_cost = 0.0
                    for ing in ingredients:
                        stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
                        if not stock:
                            continue
                        stock_unit = (stock.unit or "кг").strip().lower()
                        ing_unit = (getattr(ing, "unit", None) or stock_unit).strip().lower()
                        raw_qty = ing.quantity * order_item.quantity
                        d = _convert_qty(raw_qty, ing_unit, stock_unit)
                        if d is None:
                            continue
                        stock.quantity = max(0, stock.quantity - d)
                        item_cost += round(d * (stock.price_per_unit or 0), 2)
                    if item_cost > 0:
                        db.add(COGSEntry(order_item_id=order_item.id, cost=round(item_cost, 2), source="recipe"))
            except Exception as e:
                log.warning("[auto_close_takeaway] stock deduction error: %s", e, exc_info=True)
            # Чек
            try:
                from routers.receipts import create_receipt_for_order
                net_total = round((order.total_amount or 0) - (order.discount_amount or 0), 2)
                create_receipt_for_order(db, order, "cash", discount=(order.discount_amount or 0))
            except Exception as e:
                log.warning("[auto_close_takeaway] receipt error: %s", e, exc_info=True)
            # Финансовая транзакция. D10: используем ту же категорию,
            # что и обычный ``pay_order`` — ``order_income`` — иначе
            # REP считал бы автозакрытые заказы по другой строке и
            # выручка дня могла бы расходиться. ``comment`` помечает
            # источник, чтобы аналитика могла отделить автозакрытие.
            try:
                net_total = round((order.total_amount or 0) - (order.discount_amount or 0), 2)
                if net_total > 0:
                    db.add(FinanceTransaction(
                        type="income",
                        category="order_income",
                        employee_id=order.waiter_id,
                        amount=net_total,
                        comment=f"Оплата заказа #{order.order_number} (авто-закрытие навынос)",
                        order_id=order.id,
                    ))
            except Exception as e:
                log.warning("[auto_close_takeaway] finance error: %s", e, exc_info=True)
            db.commit()
            db.refresh(order)
            auto_closed = True

    # Уведомить все терминалы через WebSocket
    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_created",
        "order_id": order.id,
        "order_number": order.order_number,
        "table": order.table.number if order.table else None,
        "waiter": order.waiter.full_name if order.waiter else None,
        "total": order.total_amount,
        "created_by": user.full_name,
        "auto_closed": auto_closed,
    })

    if auto_closed:
        await ws_manager.broadcast({"event": "stock_updated", "order_id": order.id})

    # Автопечать на кухню: если в настройках сервера включён `print_kitchen`
    # и заказ создан сразу в статусе "cooking" (т. е. ушёл на кухню), —
    # отправляем задание на печать через таргетированную маршрутизацию
    # (если настроены принтеры в printer_devices) или broadcast (fallback).
    if not auto_closed and init_status == OrderStatus.cooking and _print_kitchen_enabled(db):
        asyncio.create_task(
            _send_kitchen_print(ws_manager, db, order, "order_created")
        )

    return order_to_dict(order)


@router.patch("/{order_id}/status")
async def update_order_status(
    order_id: int,
    data: OrderStatusUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("orders_edit", "orders_close"))
):
    """Изменить статус заказа"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    # Валидация допустимых переходов статусов. Оплата (paid/debt/free)
    # делается через POST /{id}/pay, а отмена — через DELETE /{id}.
    ALLOWED_TRANSITIONS = {
        OrderStatus.new: [OrderStatus.cooking, OrderStatus.ready],
        OrderStatus.cooking: [OrderStatus.new, OrderStatus.ready],
        OrderStatus.ready: [OrderStatus.cooking],
    }
    allowed = ALLOWED_TRANSITIONS.get(order.status)
    if allowed is None:
        raise HTTPException(
            400,
            f"Заказ #{order.order_number} в статусе «{order.status.value}» нельзя изменить через этот эндпоинт"
        )
    if data.status not in allowed:
        raise HTTPException(
            400,
            f"Переход «{order.status.value}» → «{data.status.value}» недопустим. "
            f"Допустимые: {', '.join(s.value for s in allowed)}"
        )

    prev_status = order.status
    order.status = data.status
    db.commit()

    # Уведомить все терминалы
    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_status_changed",
        "order_id": order_id,
        "order_number": order.order_number,
        "status": data.status.value,
        "changed_by": user.full_name
    })

    # Автопечать на кухню при переходе "new → cooking" (заказ отправили
    # на кухню вручную). При cooking → ready и обратно повторно не печатаем.
    if (
        prev_status != OrderStatus.cooking
        and data.status == OrderStatus.cooking
        and _print_kitchen_enabled(db)
    ):
        asyncio.create_task(
            _send_kitchen_print(ws_manager, db, order, "status_changed")
        )

    return {"success": True, "status": data.status.value}


@router.post("/{order_id}/pay")
async def pay_order(
    order_id: int,
    data: OrderPayment,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("orders_close"))
):
    """Закрыть заказ (оплата)"""
    # Row-level lock: предотвращает race condition при параллельных
    # POST /{id}/pay — второй запрос будет ждать коммита первого,
    # а затем увидит уже изменённый статус и вернёт 409.
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    # Идемпотентность: повторный вызов pay_order не должен задваивать
    # списание со склада, COGS, FT, долг и сервисный сбор. Если заказ
    # уже закрыт — возвращаем 409.
    if order.status in (OrderStatus.paid, OrderStatus.debt, OrderStatus.free):
        raise HTTPException(
            409,
            f"Заказ #{order.order_number} уже закрыт ({order.status.value}). Повторная оплата не выполняется."
        )

    # Ручная скидка. Если передана — переопределяет промо-скидку.
    # Валидация: одна из двух (amount xor percent); процент 0..100;
    # сумма 0..total. Отрицательные — 400.
    if data.discount_amount is not None or data.discount_percent is not None:
        if data.discount_amount is not None and data.discount_percent is not None:
            raise HTTPException(400, "Укажите либо сумму скидки, либо процент, не оба сразу")
        total_before = order.total_amount or 0
        if data.discount_percent is not None:
            p = float(data.discount_percent)
            if p < 0 or p > 100:
                raise HTTPException(400, "Процент скидки должен быть в диапазоне 0..100")
            order.discount_amount = round(total_before * p / 100.0, 2)
        else:
            a = float(data.discount_amount)
            if a < 0:
                raise HTTPException(400, "Скидка не может быть отрицательной")
            if a > total_before:
                raise HTTPException(400, f"Скидка {a} превышает сумму заказа {total_before}")
            order.discount_amount = round(a, 2)

    # P040: скидка при оплате НЕ пересчитывается — используем
    # order.discount_amount, зафиксированную при создании/изменении заказа.
    # Защита от рассинхрона: discount никогда не должен превышать total.
    if (order.discount_amount or 0) > (order.total_amount or 0):
        order.discount_amount = order.total_amount or 0

    order.payment_method = data.payment_method
    order.status = OrderStatus.debt if data.payment_method == PaymentMethod.debt else OrderStatus.paid
    order.closed_at = datetime.utcnow()

    if data.payment_method == PaymentMethod.free:
        order.status = OrderStatus.free

    # Если в долг — создать запись долга (сумма = итог после скидки)
    if data.payment_method == PaymentMethod.debt:
        debt_amount = round((order.total_amount or 0) - (order.discount_amount or 0), 2)
        # v2 долгов: подцепляем/создаём контрагента-клиента
        from routers.debts import find_or_create_client
        cli = find_or_create_client(
            db,
            data.client_name or order.client_name or "Неизвестный",
            data.client_phone or order.client_phone,
        )
        debt = Debt(
            order_id=order.id,
            client_id=cli.id if cli else None,
            client_name=data.client_name or order.client_name or "Неизвестный",
            client_phone=data.client_phone or order.client_phone,
            amount=debt_amount
        )
        db.add(debt)

    # Освободить столик если нет других активных заказов
    if order.table_id:
        active_at_table = db.query(Order).filter(
            Order.table_id == order.table_id,
            Order.id != order_id,
            Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
        ).count()
        if active_at_table == 0:
            table = db.query(Table).filter(Table.id == order.table_id).first()
            if table:
                table.status = TableStatus.empty

    # Списать ингредиенты со склада по рецептам и сохранить себестоимость.
    # Калькуляция и склад опциональны: если у блюда нет рецепта — пропускаем
    # (никаких COGS-записей не создаётся, что важно для заведений без
    # калькуляции — отчёт о прибылях всё равно покажет выручку).
    #
    # Приоритет списания:
    #   1. PortionVariant → PortionProduct (через варианты)
    #   2. Recipe + StockItem (калькуляция)
    #   3. Ничего (блюдо без рецепта и без порции)
    #
    # D5: единый порядок блокировок ``PortionProduct`` — по возрастанию
    # ``id`` — гарантирует отсутствие deadlock-а при параллельной оплате
    # двух заказов с общим блюдом.
    menu_item_ids = [
        oi.menu_item_id for oi in order.items
        if not oi.is_cancelled and oi.menu_item_id is not None
    ]
    variants_by_menu: dict[int, PortionVariant] = {}
    if menu_item_ids:
        locked_variants = (
            db.query(PortionVariant)
            .filter(
                PortionVariant.menu_item_id.in_(menu_item_ids),
                PortionVariant.is_active == True,
            )
            .options(joinedload(PortionVariant.product))
            .all()
        )
        # Блокируем родительские продукты по id ASC
        product_ids_sorted = sorted({v.product_id for v in locked_variants})
        if product_ids_sorted:
            db.query(PortionProduct).filter(
                PortionProduct.id.in_(product_ids_sorted),
                PortionProduct.is_active == True,
            ).order_by(PortionProduct.id).with_for_update().all()
        for v in locked_variants:
            variants_by_menu[v.menu_item_id] = v

    try:
        for order_item in order.items:
            if order_item.is_cancelled:
                continue
            if not order_item.menu_item:
                continue

            # Проверяем привязку к варианту порционного товара
            variant = variants_by_menu.get(order_item.menu_item_id)
            if variant:
                product = variant.product
                try:
                    deduct_per = _portion_deduct_qty(
                        variant.portion_size or 1.0,
                        variant.portion_unit or '',
                        product.stock_unit or 'шт',
                    )
                except ValueError:
                    raise HTTPException(
                        400,
                        f"У варианта «{variant.menu_item.name_ru if variant.menu_item else variant.id}» "
                        "не задана единица порции — обратитесь к менеджеру."
                    )
                deduct = deduct_per * order_item.quantity
                new_qty = product.stock_quantity - deduct
                if new_qty < 0:
                    log.warning("[portion] negative qty for %s: was %s, needed %s → 0",
                                product.name, product.stock_quantity, deduct)
                    new_qty = 0
                product.stock_quantity = new_qty
                item_cost = round(deduct * (product.cost_price or 0), 2)
                if item_cost > 0:
                    cogs = COGSEntry(order_item_id=order_item.id, cost=item_cost, source="portion")
                    db.add(cogs)
                db.add(PortionWriteOff(
                    portion_product_id=product.id,
                    variant_id=variant.id,
                    order_item_id=order_item.id,
                    order_id=order.id,
                    quantity=deduct,
                    cost=item_cost,
                    reason="sale",
                    created_by=user.id,
                ))
                continue

            recipe = db.query(Recipe).filter(Recipe.menu_item_id == order_item.menu_item_id).first()
            if not recipe:
                continue

            item_cost = 0.0
            ingredients = db.query(RecipeIngredient).filter(
                RecipeIngredient.recipe_id == recipe.id
            ).all()
            for ing in ingredients:
                stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
                if not stock:
                    continue
                stock_unit = (stock.unit or "кг").strip().lower()
                ing_unit = (getattr(ing, "unit", None) or stock_unit).strip().lower()
                # Базовое количество в единице ингредиента, на всю позицию заказа
                raw_qty = ing.quantity * order_item.quantity

                # Перевод в единицу склада. Поддерживаем кг/г/л/мл/шт/порц.
                # Если ingredient.unit совпадает со stock.unit — без перевода.
                # Иначе пытаемся конвертировать через миллиграммовый/мл-эквивалент.
                deduct = _convert_qty(raw_qty, ing_unit, stock_unit)
                if deduct is None:
                    # Несовместимые единицы (например, recipe в "шт", stock в "кг").
                    # Списать нечем; логируем и пропускаем — это не должно
                    # ломать оплату заказа.
                    log.debug("[stock] skip %s: unit mismatch recipe=%s stock=%s",
                              stock.name, ing_unit, stock_unit)
                    continue

                new_qty = stock.quantity - deduct
                if new_qty < 0:
                    log.warning("[stock] negative qty for %s: was %s, needed %s → 0",
                                stock.name, stock.quantity, deduct)
                    new_qty = 0
                stock.quantity = new_qty
                item_cost += round(deduct * (stock.price_per_unit or 0), 2)

            # Сохраняем себестоимость только если она положительная.
            # При нулевой себест. (нет цен на ингредиенты) запись не нужна.
            if item_cost > 0:
                cogs = COGSEntry(order_item_id=order_item.id, cost=round(item_cost, 2), source="recipe")
                db.add(cogs)

    except Exception as e:
        # Не валим оплату заказа из-за проблем со складом.
        log.warning("[Stock deduction error]: %s", e, exc_info=True)

    # WS-уведомление об изменении остатков порций/склада
    try:
        ws = getattr(request.app.state, 'ws_manager', None)
        if ws:
            await ws.broadcast({"event": "stock_updated", "order_id": order_id})
    except Exception as e:
        log.warning("[stock_updated broadcast error]: %s", e)

    # Финансовая транзакция «доход с заказа». Не для отчёта P&L (там
    # используются Order.total_amount напрямую), а для cash-flow и
    # CashBalance: без этой записи кассовые остатки не сходятся —
    # выручка в кассе/карте/переводе нигде не учитывается.
    #
    # D2: «в долг» — отдельная категория ``debt_revenue``. Деньги в кассу
    # не пришли, но обязательство клиента зафиксировано. REP считает её
    # отдельно от ``order_income`` (см. F1/profit.py), поэтому касса
    # дня не «раздувается» долгами, а дашборд показывает дебиторку.
    paid_with_money = data.payment_method not in (PaymentMethod.debt, PaymentMethod.free)
    net_total = round((order.total_amount or 0) - (order.discount_amount or 0), 2)
    if paid_with_money and net_total > 0:
        # Защита от дублирования: при повторном вызове pay_order не
        # создавать второй FT для того же заказа.
        existing_ft = db.query(FinanceTransaction).filter(
            FinanceTransaction.order_id == order.id,
            FinanceTransaction.category == "order_income",
        ).first()
        if not existing_ft:
            db.add(FinanceTransaction(
                type="income",
                category="order_income",
                employee_id=order.waiter_id,
                amount=net_total,
                comment=f"Оплата заказа #{order.order_number} ({data.payment_method.value})",
                order_id=order.id,
            ))
    elif data.payment_method == PaymentMethod.debt and net_total > 0:
        # D2: фиксируем выручку «в долг» отдельной категорией, чтобы
        # её можно было отделить в отчётах от живых денег.
        existing_debt_ft = db.query(FinanceTransaction).filter(
            FinanceTransaction.order_id == order.id,
            FinanceTransaction.category == "debt_revenue",
        ).first()
        if not existing_debt_ft:
            db.add(FinanceTransaction(
                type="income",
                category="debt_revenue",
                employee_id=order.waiter_id,
                amount=net_total,
                comment=f"Заказ #{order.order_number} в долг ({data.client_name or order.client_name or 'клиент'})",
                order_id=order.id,
            ))

    # P041: сервисный сбор вычисляется ВСЕГДА (для чека), FT создаётся
    # только при реальной оплате (not debt/free).
    # B12+F4: процент берётся из расписания (с учётом дня недели,
    # времени и типа заказа), а не из глобальной настройки.
    service_amount = 0.0
    from services.service_fee import load_config as _svc_load, resolve_percent_for as _svc_resolve
    cfg = _svc_load(db)
    log.info(
        "[SF] order #%s: cfg.enabled=%s, cfg.mode=%s, cfg.percent=%.1f",
        order.order_number, cfg.enabled, cfg.mode, cfg.percent,
    )
    if cfg.enabled:
        # order.order_type — Enum или str (после .value); приводим к строке
        _ot = getattr(order, "order_type", None)
        _ot_str = _ot.value if hasattr(_ot, "value") else (str(_ot) if _ot else None)
        sf_percent = _svc_resolve(db, order_type=_ot_str)
        service_amount = round(
            (order.total_amount - (order.discount_amount or 0)) * sf_percent / 100.0,
            2,
        )
        log.info(
            "[SF] order #%s: order_type=%s, sf_percent=%.1f%%, "
            "total=%.2f, discount=%.2f, service_amount=%.2f",
            order.order_number, _ot_str, sf_percent,
            order.total_amount or 0, order.discount_amount or 0, service_amount,
        )
        if service_amount > 0 and paid_with_money:
            emp_id = order.waiter_id if cfg.accrues_to_waiter else None
            db.add(FinanceTransaction(
                type="income",
                category="service_fee",
                employee_id=emp_id,
                amount=service_amount,
                comment=f"{cfg.comment_prefix()} Сервисный сбор с заказа #{order.order_number}",
                order_id=order.id,
            ))
    else:
        log.info("[SF] order #%s: сервисный сбор ВЫКЛЮЧЕН", order.order_number)

    order.service_fee = round(service_amount, 2)

    # Создаём чек
    receipt_obj = None
    try:
        from routers.receipts import create_receipt_for_order
        receipt_obj = create_receipt_for_order(
            db, order,
            payment_method=data.payment_method.value,
            discount=order.discount_amount or 0,
            service_fee=service_amount,
        )
        db.flush()
    except Exception as e:
        log.warning("[Receipt creation warning]: %s", e)

    db.commit()

    # WebSocket уведомление (P133: total_paid с учётом скидки и сервисного сбора)
    total_paid = (order.total_amount or 0) - (order.discount_amount or 0) + (order.service_fee or 0)
    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_paid",
        "order_id": order_id,
        "order_number": order.order_number,
        "payment": data.payment_method.value,
        "total": order.total_amount,
        "total_paid": round(total_paid, 2),
        "closed_by": user.full_name
    })

    # WS: уведомление о создании чека (для журнала чеков)
    if receipt_obj is not None:
        await ws_manager.broadcast({
            "event": "receipt_created",
            "order_id": order_id,
            "receipt_id": receipt_obj.id,
            "receipt_number": receipt_obj.receipt_number,
        })

    return {"success": True, "order_number": order.order_number}


@router.post("/{order_id}/items/{item_id}/cancel")
async def cancel_order_item(
    order_id: int,
    item_id: int,
    data: CancelItemRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("orders_edit", "orders_create"))
):
    """Отменить позицию заказа с возвратом на склад или списанием в порчу"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    # Проверяем, можно ли редактировать заказ
    if order.status in [OrderStatus.paid, OrderStatus.debt, OrderStatus.free, OrderStatus.cancelled]:
        raise HTTPException(400, "Нельзя отменять позиции в закрытом или оплаченном заказе")

    item = db.query(OrderItem).filter(
        OrderItem.id == item_id,
        OrderItem.order_id == order_id
    ).first()
    if not item:
        raise HTTPException(404, "Позиция не найдена")
    if item.is_cancelled:
        raise HTTPException(400, "Позиция уже отменена")

    # Получаем рецепт блюда
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item.menu_item_id).first()
    ingredients = []
    if recipe:
        ingredients = db.query(RecipeIngredient).filter(RecipeIngredient.recipe_id == recipe.id).all()

    # Обработка действия.
    #
    # ВАЖНО по учёту склада: списание ингредиентов по рецепту происходит
    # только при ОПЛАТЕ заказа (см. pay_order ниже — there stock.quantity
    # -= …). До оплаты ингредиенты на складе ещё не тронуты. Поэтому:
    #
    #   • «return» — отмена без последствий для склада. Мы НЕ добавляем
    #     количество обратно (иначе каждая отмена раздувала бы остатки —
    #     складу на этой позиции ничего не списывали), и не создаём
    #     StockWriteOff: это чисто пользовательская отмена позиции.
    #
    #   • «spoilage» — кухня успела взять продукты и они испорчены.
    #     Тогда продукты действительно уходят со склада: уменьшаем
    #     остаток, пишем StockWriteOff(reason='spoilage') с посчитанной
    #     стоимостью и создаём Expense(category='spoilage'), чтобы сумма
    #     попала в OPEX (иначе порча «исчезала» из P&L).
    from models import Expense  # локальный импорт, чтобы не трогать шапку
    if data.action == "return":
        # Ничего со складом не делаем — см. комментарий выше.
        pass
    elif data.action == "spoilage":
        for ing in ingredients:
            stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
            if not stock:
                continue
            stock_unit = (stock.unit or "кг").strip().lower()
            ing_unit = (getattr(ing, "unit", None) or stock_unit).strip().lower()
            raw_qty = ing.quantity * item.quantity
            deduct = _convert_qty(raw_qty, ing_unit, stock_unit)
            if deduct is None:
                # Несовместимые единицы — пропускаем, не валим отмену.
                continue
            if deduct <= 0:
                continue
            # Уменьшаем остаток, но не уходим в минус.
            stock.quantity = max(0, stock.quantity - deduct)
            cost = round(deduct * (stock.price_per_unit or 0), 2)
            db.add(StockWriteOff(
                stock_item_id=stock.id,
                quantity=deduct,
                reason="spoilage",
                cost=cost,
                note=f"Порча по отмене позиции в заказе #{order.order_number}",
                created_by=user.id,
            ))
            # OPEX: создаём Expense, чтобы порча попала в отчёты
            # (Финансы → P&L → opex_expenses, Расходы → сводка).
            if cost > 0:
                db.add(Expense(
                    title=f"Списание (порча/недостача): {stock.name}",
                    amount=cost,
                    category="spoilage",
                    note=f"Отмена позиции в заказе #{order.order_number}",
                    day_date=date.today(),
                    created_by=user.id,
                ))
    else:
        raise HTTPException(400, "Неверное действие. Допустимые: 'return', 'spoilage'")

    # Помечаем позицию как отменённую
    item.is_cancelled = True
    item.cancelled_at = datetime.utcnow()
    item.cancelled_by = user.id

    # Пересчитываем сумму заказа целиком по оставшимся позициям.
    # Безопаснее чем вычитание: исключает ошибки накопления при
    # повторных отменах или порче данных.
    order.total_amount = round(sum(
        round((oi.price or 0) * (oi.quantity or 0), 2)
        for oi in order.items if not oi.is_cancelled
    ), 2)

    # Пересчёт промо-скидки по оставшимся позициям. Иначе discount останется
    # от старой базы и может превысить новый итог.
    promo_warn = _recalc_promo_discount(db, order)

    db.commit()

    # WebSocket уведомление
    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_item_cancelled",
        "order_id": order_id,
        "item_id": item_id,
        "action": data.action,
        "changed_by": user.full_name
    })

    # Дельта-талон на кухню: отменённая позиция.
    if _print_kitchen_enabled(db):
        mi = item.menu_item
        item_name = mi.name_ru if mi else f"item#{item.menu_item_id}"
        removed_item = {
            "menu_item_id": item.menu_item_id,
            "name": item_name,
            "quantity": item.quantity,
            "category": mi.category if mi else "food",
        }
        asyncio.create_task(_send_kitchen_delta(
            ws_manager, db, order,
            changed_by=user.full_name,
            added=[], removed=[removed_item], qty_changed=[],
        ))

    result = {"success": True, "new_total": order.total_amount}
    if promo_warn:
        result["warning"] = promo_warn
    return result


@router.put("/{order_id}/items")
async def update_order_items(
    order_id: int,
    items: List[OrderItemIn],
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("orders_edit", "orders_create"))
):
    """Обновить позиции заказа (полная замена).

    Количество/цена позиций валидируются Pydantic-схемой
    ``OrderItemIn`` (D13/D16) — клиент получит 422 при quantity≤0
    или price<0.
    """
    if not items:
        raise HTTPException(400, "Заказ не может быть пустым — передайте хотя бы одну позицию")

    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    if order.status in [OrderStatus.paid, OrderStatus.debt, OrderStatus.free, OrderStatus.cancelled]:
        raise HTTPException(400, "Нельзя редактировать закрытый или отменённый заказ")

    # Снимок старых позиций для вычисления дельты (KOT).
    # Теперь сохраняем и категорию для маршрутизации по принтерам.
    old_map: dict[int, tuple[float, str, str]] = {}
    for oi in order.items:
        if not oi.is_cancelled:
            mi = oi.menu_item
            old_map[oi.menu_item_id] = (
                oi.quantity,
                mi.name_ru if mi else f"item#{oi.menu_item_id}",
                mi.category if mi else "food",
            )

    # Удалить старые позиции
    db.query(OrderItem).filter(OrderItem.order_id == order_id).delete()

    total = 0.0
    new_map: dict[int, tuple[float, str, str]] = {}
    # D20: при апдейте полностью переписываем позиции, поэтому
    # `order_index` тоже задаём заново — порядок в массиве `items`
    # клиент уже передал так, как видит на экране.
    for idx, item_data in enumerate(items):
        price = item_data.price
        if price is None:
            mi = db.query(MenuItem).filter(MenuItem.id == item_data.menu_item_id).first()
            price = mi.price if mi else 0.0
        item = OrderItem(
            order_id=order_id,
            menu_item_id=item_data.menu_item_id,
            quantity=item_data.quantity,
            price=price,
            comment=item_data.comment,
            order_index=idx,
        )
        db.add(item)
        total += round(item_data.quantity * price, 2)
        mi_obj = db.query(MenuItem).filter(MenuItem.id == item_data.menu_item_id).first()
        new_map[item_data.menu_item_id] = (
            item_data.quantity,
            mi_obj.name_ru if mi_obj else f"item#{item_data.menu_item_id}",
            mi_obj.category if mi_obj else "food",
        )

    order.total_amount = round(total, 2)

    promo_warn = _recalc_promo_discount(db, order)

    db.commit()

    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_updated",
        "order_id": order_id,
        "order_number": order.order_number,
        "updated_by": user.full_name
    })

    # Вычисление дельты позиций для кухонного дельта-талона.
    added = []
    removed = []
    qty_changed = []
    for mid, (qty, name, cat) in new_map.items():
        if mid not in old_map:
            added.append({"menu_item_id": mid, "name": name, "quantity": qty, "category": cat})
        else:
            old_qty = old_map[mid][0]
            if qty != old_qty:
                qty_changed.append({
                    "menu_item_id": mid, "name": name,
                    "old_quantity": old_qty, "new_quantity": qty,
                    "category": cat,
                })
    for mid, (qty, name, cat) in old_map.items():
        if mid not in new_map:
            removed.append({"menu_item_id": mid, "name": name, "quantity": qty, "category": cat})

    has_delta = bool(added or removed or qty_changed)

    if has_delta and _print_kitchen_enabled(db):
        asyncio.create_task(_send_kitchen_delta(
            ws_manager, db, order,
            changed_by=user.full_name,
            added=added, removed=removed, qty_changed=qty_changed,
        ))

    result = {"success": True, "total": total}
    if promo_warn:
        result["warning"] = promo_warn
    return result


class CancelOrderRequest(BaseModel):
    reason: Optional[str] = None


@router.delete("/{order_id}")
async def cancel_order(
    order_id: int,
    request: Request,
    reason: Optional[str] = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("orders_close"))
):
    """Отменить заказ (только менеджер/админ).

    Для оплаченных/долговых/бесплатных заказов — возвращает
    порции через ``portion_write_offs`` (обратная операция).

    D1 (CRIT): при отмене закрытого заказа в той же транзакции
    выполняется реверс финансового результата:

      * сторно ``FinanceTransaction`` по ``order_id`` (income → expense,
        категория ``order_refund``) — выручка дня уменьшается на сумму
        заказа, сервисный сбор и долговая выручка тоже сторнируются;
      * удаление ``COGSEntry`` — себестоимость не остаётся в P&L;
      * удаление ``Receipt`` — старый чек теряет валидность;
      * закрытие ``Debt`` по этому заказу — дебиторка не висит.

    Возврат порций и ингредиентов остаётся как раньше — он не
    зависит от наличия FT (мы делаем его только если ``was_closed``).
    """
    # D1: блокируем заказ — две параллельные отмены одного заказа
    # больше не приведут к двойному сторно.
    order = (
        db.query(Order)
        .filter(Order.id == order_id)
        .with_for_update()
        .first()
    )
    if not order:
        raise HTTPException(404, "Заказ не найден")

    if order.status == OrderStatus.cancelled:
        raise HTTPException(400, "Заказ уже отменён")

    was_closed = order.status in [OrderStatus.paid, OrderStatus.debt, OrderStatus.free]
    was_paid_for_money = order.status == OrderStatus.paid
    was_debt = order.status == OrderStatus.debt

    # Возврат порций при отмене закрытого (оплаченного) заказа
    if was_closed:
        try:
            write_offs = db.query(PortionWriteOff).filter(
                PortionWriteOff.order_id == order_id,
                PortionWriteOff.reason == "sale",
            ).all()
            # D5-симметрично: блокируем порции по возрастанию id, чтобы
            # параллельная отмена двух заказов с общим блюдом не уходила
            # в deadlock с pay_order другого заказа.
            portion_ids_sorted = sorted({wo.portion_product_id for wo in write_offs})
            locked = {
                p.id: p
                for p in db.query(PortionProduct)
                .filter(PortionProduct.id.in_(portion_ids_sorted))
                .order_by(PortionProduct.id)
                .with_for_update()
                .all()
            }
            for wo in write_offs:
                portion = locked.get(wo.portion_product_id)
                if portion:
                    portion.stock_quantity += wo.quantity
                # Запись обратного движения
                db.add(PortionWriteOff(
                    portion_product_id=wo.portion_product_id,
                    order_item_id=wo.order_item_id,
                    order_id=order_id,
                    variant_id=wo.variant_id,
                    quantity=-wo.quantity,
                    cost=-wo.cost,
                    reason="order_cancel",
                    note=f"Возврат по отмене заказа #{order.order_number}",
                    created_by=user.id,
                ))
        except Exception as e:
            log.warning("[cancel_order] portion return error: %s", e, exc_info=True)

        # Возврат ингредиентов по рецептам при отмене закрытого заказа
        try:
            for order_item in order.items:
                if order_item.is_cancelled:
                    continue
                # Проверяем, было ли списание по рецепту (COGSEntry source="recipe")
                cogs = db.query(COGSEntry).filter(
                    COGSEntry.order_item_id == order_item.id,
                    COGSEntry.source == "recipe",
                ).first()
                if not cogs:
                    continue
                recipe = db.query(Recipe).filter(
                    Recipe.menu_item_id == order_item.menu_item_id
                ).first()
                if not recipe:
                    continue
                ingredients = db.query(RecipeIngredient).filter(
                    RecipeIngredient.recipe_id == recipe.id
                ).all()
                for ing in ingredients:
                    stock = db.query(StockItem).filter(
                        StockItem.id == ing.stock_item_id
                    ).with_for_update().first()
                    if not stock:
                        continue
                    stock_unit = (stock.unit or "кг").strip().lower()
                    ing_unit = (getattr(ing, "unit", None) or stock_unit).strip().lower()
                    raw_qty = ing.quantity * order_item.quantity
                    deduct = _convert_qty(raw_qty, ing_unit, stock_unit)
                    if deduct is None:
                        continue
                    stock.quantity += deduct
        except Exception as e:
            log.warning("[cancel_order] recipe return error: %s", e, exc_info=True)

        # D1: финансовый реверс. Сторно делаем по существующим FT этого
        # заказа — это даёт честный аудит-журнал (исходный приход остаётся
        # видимым, рядом появляется обратная запись). Категория ``order_refund``
        # позволяет REP вычесть её из выручки и не считать долговую запись
        # как «деньги поступили».
        order_fts = db.query(FinanceTransaction).filter(
            FinanceTransaction.order_id == order.id,
            FinanceTransaction.type == "income",
        ).all()
        refunded_total = 0.0
        for ft in order_fts:
            # Идемпотентность: если для этого FT уже есть симметричная
            # сторно-запись, пропускаем (повторный вызов cancel не
            # удвоит сторно).
            already_reverted = db.query(FinanceTransaction).filter(
                FinanceTransaction.order_id == order.id,
                FinanceTransaction.type == "expense",
                FinanceTransaction.category == "order_refund",
                FinanceTransaction.amount == ft.amount,
                FinanceTransaction.comment.like(f"%[ft#{ft.id}]%"),
            ).first()
            if already_reverted:
                continue
            db.add(FinanceTransaction(
                type="expense",
                category="order_refund",
                employee_id=ft.employee_id,
                amount=ft.amount,
                comment=(
                    f"Сторно по отмене заказа #{order.order_number} "
                    f"({ft.category}) [ft#{ft.id}]"
                ),
                order_id=order.id,
            ))
            refunded_total += ft.amount or 0

        # D1: COGS не должен оставаться в отчётах по отменённому заказу.
        order_item_ids = [oi.id for oi in order.items]
        if order_item_ids:
            db.query(COGSEntry).filter(
                COGSEntry.order_item_id.in_(order_item_ids)
            ).delete(synchronize_session=False)

        # D1: чек теряет валидность. В модели нет ``void`` — удаляем
        # запись целиком; история заказа всё равно сохраняется в
        # ``orders`` и ``order_items``.
        db.query(Receipt).filter(Receipt.order_id == order.id).delete(
            synchronize_session=False
        )

        # D1: закрываем долг по этому заказу. Реальные ``DebtPayment`` НЕ
        # трогаем — это были живые деньги, их сторно — отдельная операция
        # возврата кассой. Здесь только обнуляем «висящий» долг.
        if was_debt:
            debts = db.query(Debt).filter(
                Debt.order_id == order.id,
                Debt.is_paid == False,
            ).all()
            for d in debts:
                d.is_paid = True
                d.paid_at = datetime.utcnow()
                old_note = (d.note or "").strip()
                marker = f"[отменён вместе с заказом #{order.order_number}]"
                if marker not in old_note:
                    d.note = (f"{old_note} {marker}").strip()

        log.info(
            "[cancel_order] order #%s reversed: refunded %.2f across %d FT(s)",
            order.order_number, refunded_total, len(order_fts),
        )

    old_table_id = order.table_id
    order.status = OrderStatus.cancelled
    # P042: сохранить причину отмены
    if reason:
        order.cancel_reason = reason

    # Освободить столик, если нет других активных заказов
    if order.table_id:
        active_at_table = db.query(Order).filter(
            Order.table_id == order.table_id,
            Order.id != order_id,
            Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
        ).count()
        if active_at_table == 0:
            table = db.query(Table).filter(Table.id == order.table_id).first()
            if table:
                table.status = TableStatus.empty

    db.commit()

    # A3: WS broadcast при отмене заказа
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "order_updated", "order_id": order_id, "status": "cancelled"})
        if old_table_id:
            await ws.broadcast({"event": "table_status_changed", "table_id": old_table_id})
        if was_closed:
            await ws.broadcast({"event": "stock_updated", "order_id": order_id})

    return {"success": True}


class OrderTableChange(BaseModel):
    table_id: Optional[int] = None
    order_type: Optional[str] = None

@router.patch("/{order_id}/table")
async def change_order_table(order_id: int, data: OrderTableChange,
                       request: Request,
                       db: Session = Depends(get_db),
                       user: User = Depends(require_any_effective_permission("orders_edit", "orders_create"))):
    """Сменить столик и/или тип заказа"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order: raise HTTPException(404, "Заказ не найден")

    old_table_id = order.table_id

    # Освободить старый стол
    if order.table_id:
        old_table = db.query(Table).filter(Table.id == order.table_id).first()
        if old_table:
            other = db.query(Order).filter(
                Order.table_id == order.table_id,
                Order.id != order_id,
                Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
            ).count()
            if other == 0:
                old_table.status = TableStatus.empty

    # Назначить новый стол
    order.table_id = data.table_id
    if data.table_id:
        new_table = db.query(Table).filter(Table.id == data.table_id).first()
        if new_table:
            new_table.status = TableStatus.occupied

    # Сменить тип заказа
    if data.order_type:
        try:
            order.order_type = OrderType(data.order_type)
        except (ValueError, KeyError):
            pass
        if data.order_type == 'takeaway':
            order.table_id = None

    # Автокоррекция: если стол назначен, тип не может быть «takeaway»
    if order.table_id and order.order_type == OrderType.takeaway:
        order.order_type = OrderType.dine
    # И наоборот: если стол убран и тип не переопределён — ставим «takeaway»
    if not order.table_id and not data.order_type:
        order.order_type = OrderType.takeaway

    # Если поменяли тип заказа — нужно пересчитать промо-скидки. Бывают
    # акции с `order_for=dine`/`takeaway`, и без пересчёта они оставались
    # бы применёнными даже после смены типа на несовместимый.
    if data.order_type:
        _recalc_promo_discount(db, order)

    db.commit()

    # A4: WS broadcast при смене стола
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "order_updated", "order_id": order_id})
        if data.table_id:
            await ws.broadcast({"event": "table_status_changed", "table_id": data.table_id})
        if old_table_id and old_table_id != data.table_id:
            await ws.broadcast({"event": "table_status_changed", "table_id": old_table_id})

    return {"success": True}


# ============================================================
# Ручная печать на кухню через сервер
# ============================================================
@router.post("/{order_id}/kitchen-print")
async def kitchen_print_manual(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("orders_view", "orders_create", "orders_edit")),
):
    """Ручная печать заказа на кухонные принтеры.

    Использует ту же логику, что и автопечать при смене статуса:
      - network принтеры → сервер сам печатает по TCP;
      - system принтеры → WS-делегирование клиенту с assigned_client_id.

    Если ни одного активного кухонного принтера нет — 400 с понятным текстом.
    """
    order = db.query(Order).options(
        joinedload(Order.items).joinedload(OrderItem.menu_item),
        joinedload(Order.table),
        joinedload(Order.waiter),
    ).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    kitchen_printers = db.query(PrinterDevice).filter(
        PrinterDevice.printer_type == "kitchen",
        PrinterDevice.is_active == True,
    ).all()
    if not kitchen_printers:
        raise HTTPException(
            400,
            "Нет настроенных кухонных принтеров. "
            "Откройте «Настройки → Принтеры» и добавьте хотя бы один."
        )

    ws_manager = request.app.state.ws_manager
    await _send_kitchen_print(ws_manager, db, order, source="manual")
    log.info("[kitchen] ручная печать заказа #%d пользователем %s", order.order_number, user.username)
    return {"ok": True, "printers": len(kitchen_printers)}
