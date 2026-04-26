"""
CaféOS — Роутер заказов (с отменой позиций и учётом себестоимости)
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import func, desc, text
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel
from datetime import datetime, date
from typing import Optional, List

from database import get_db
from models import (
    Order, OrderItem, OrderStatus, OrderType, PaymentMethod, Table, TableStatus,
    Debt, Recipe, RecipeIngredient, StockItem, StockWriteOff, User, UserRole, COGSEntry,
    FinanceTransaction, Settings, MenuItem, Promotion
)
from routers.auth import require_permission, require_any_permission, require_manager_or_admin, user_has_permission

router = APIRouter()


# Множители для приведения единицы измерения к «грамм»/«мл»/«шт».
# Если две единицы попадают в одну категорию, можно конвертировать
# через общий множитель. Это нужно для смешанных рецептов: ингредиент
# может быть в "г", а склад — в "кг" того же продукта.
_UNIT_TO_BASE = {
    # масса → грамм
    "г": ("mass", 1.0),
    "g": ("mass", 1.0),
    "гр": ("mass", 1.0),
    "кг": ("mass", 1000.0),
    "kg": ("mass", 1000.0),
    "мг": ("mass", 0.001),
    # объём → мл
    "мл": ("volume", 1.0),
    "ml": ("volume", 1.0),
    "л": ("volume", 1000.0),
    "l": ("volume", 1000.0),
    # штучные / порционные
    "шт": ("count", 1.0),
    "pcs": ("count", 1.0),
    "порц": ("count", 1.0),
    "порция": ("count", 1.0),
}


def _convert_qty(qty: float, from_unit: str, to_unit: str):
    """Конвертирует количество ``qty`` из одной единицы в другую.

    Возвращает ``None``, если единицы несовместимы (например, нельзя
    перевести «шт» в «кг» без знания массы 1 шт). Это сигнал вызвавшему
    коду пропустить списание со склада, а не упасть.
    """
    fu = (from_unit or "").strip().lower()
    tu = (to_unit or "").strip().lower()
    if fu == tu:
        return float(qty)
    fr = _UNIT_TO_BASE.get(fu)
    to = _UNIT_TO_BASE.get(tu)
    if not fr or not to:
        return None
    if fr[0] != to[0]:
        return None
    base = qty * fr[1]
    return base / to[1]


# ============================================================
# СЧЁТЧИК НОМЕРОВ ЗАКАЗОВ (сбрасывается каждый день)
# ============================================================

def get_next_order_number(db: Session) -> int:
    """Возвращает следующий номер заказа на сегодня.

    Чтобы избежать race condition (две одновременные сессии видят
    одинаковый max+1), берём advisory transaction lock в Postgres,
    привязанный к хэшу строки даты. Лок снимается автоматически в
    конце транзакции. На SQLite (локальные тесты) advisory нет —
    fallback к простому SELECT MAX (его покрывает уникальный индекс
    + retry на стороне create_order).
    """
    today = date.today().isoformat()
    try:
        bind = db.get_bind()
        if getattr(bind, "name", "") == "postgresql":
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"order_number:{today}"},
            )
    except Exception:
        # Не валим выдачу номера, если advisory lock не сработал —
        # уникальный индекс всё равно не даст дубль.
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
    quantity: int = 1
    # Цена «снапшот» в момент заказа. Если клиент не передал — берём
    # актуальную цену из MenuItem (защита от стейльных клиентов и
    # автотестов; обычный POS всегда передаёт price).
    price: Optional[float] = None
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
        "table": {"id": order.table.id, "number": order.table.number} if order.table else None,
        "waiter": {
            "id": order.waiter.id,
            "full_name": order.waiter.full_name,
            "avatar_color": order.waiter.avatar_color
        } if order.waiter else None,
        "order_type": order.order_type.value if order.order_type else None,
        "status": order.status.value if order.status else None,
        "payment_method": order.payment_method.value if order.payment_method else None,
        "client_name": order.client_name,
        "total_amount": order.total_amount,
        "discount_amount": order.discount_amount or 0,
        "applied_promotion_ids": order.applied_promotion_ids or [],
        "comment": order.comment,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "closed_at": order.closed_at.isoformat() if order.closed_at else None,
        "terminal_id": order.terminal_id,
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
                "is_cancelled": item.is_cancelled
            }
            for item in order.items
        ]
    }


# ============================================================
# ЭНДПОИНТЫ
# ============================================================

@router.get("/")
def get_orders(
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    waiter_id: Optional[int] = None,
    limit: int = 200,
    offset: int = 0,
    db: Session = Depends(get_db),
    # Доступ: либо явное право просмотра, либо роль умеет создавать/редактировать
    # заказы (мобильный официант видит только СВОИ — фильтр ниже).
    user: User = Depends(require_any_permission("orders_view", "orders_create", "orders_edit"))
):
    """Список заказов с фильтрами и пагинацией.

    Возвращает `total` — общее количество строк, удовлетворяющих
    фильтрам, и `orders` — текущую страницу. limit ограничен 1..1000.
    """
    if limit < 1: limit = 1
    if limit > 1000: limit = 1000
    if offset < 0: offset = 0

    q = db.query(Order)

    if status:
        q = q.filter(Order.status == status)
    if date_from:
        q = q.filter(Order.day_date >= date_from)
    if date_to:
        q = q.filter(Order.day_date <= date_to)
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
    user: User = Depends(require_any_permission("orders_view", "orders_create", "orders_edit"))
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
    user: User = Depends(require_any_permission("orders_view", "orders_create", "orders_edit"))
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
    user: User = Depends(require_permission("orders_create"))
):
    """Создать новый заказ"""
    today = date.today().isoformat()

    # Проверить что касса открыта
    from models import CashShift
    shift = db.query(CashShift).filter(
        CashShift.day_date == today, CashShift.is_open == True
    ).first()
    if not shift:
        raise HTTPException(400, "Касса закрыта. Откройте кассу перед принятием заказов.")

    # Валидация позиций: пустых заказов и отрицательных количеств быть
    # не должно — они только мусорят БД и ломают кассовые отчёты.
    if not data.items:
        raise HTTPException(400, "Нельзя создать пустой заказ")
    for it in data.items:
        if it.quantity <= 0:
            raise HTTPException(400, f"Количество позиции должно быть положительным (получено {it.quantity})")
        if it.price is not None and it.price < 0:
            raise HTTPException(400, f"Цена позиции не может быть отрицательной (получено {it.price})")

    order = Order(
        order_number=get_next_order_number(db),
        table_id=data.table_id,
        waiter_id=data.waiter_id or user.id,
        order_type=data.order_type,
        status=OrderStatus.new,
        client_name=data.client_name,
        client_phone=data.client_phone,
        comment=data.comment,
        day_date=today,
        terminal_id=data.terminal_id or "desktop"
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

    for item_data in data.items:
        mi = menu_cache.get(item_data.menu_item_id)
        price = item_data.price
        if price is None:
            price = float(mi.price) if mi else 0.0
        item = OrderItem(
            order_id=order.id,
            menu_item_id=item_data.menu_item_id,
            quantity=item_data.quantity,
            price=price,
            comment=item_data.comment
        )
        db.add(item)
        total += item_data.quantity * price

    order.total_amount = total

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
        print(f"[Promo calc on create warning]: {e}")
        import traceback; traceback.print_exc()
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
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            409,
            "Конфликт номера заказа (дубликат). Повторите попытку."
        )
    db.refresh(order)

    # Уведомить все терминалы через WebSocket
    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_created",
        "order_id": order.id,
        "order_number": order.order_number,
        "table": order.table.number if order.table else None,
        "waiter": order.waiter.full_name if order.waiter else None,
        "total": order.total_amount,
        "created_by": user.full_name
    })

    return order_to_dict(order)


@router.patch("/{order_id}/status")
async def update_order_status(
    order_id: int,
    data: OrderStatusUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_permission("orders_edit", "orders_close"))
):
    """Изменить статус заказа"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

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
    order = db.query(Order).filter(Order.id == order_id).first()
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

    order.payment_method = data.payment_method
    order.status = OrderStatus.debt if data.payment_method == PaymentMethod.debt else OrderStatus.paid
    order.closed_at = datetime.utcnow()

    if data.payment_method == PaymentMethod.free:
        order.status = OrderStatus.free

    # Если в долг — создать запись долга (сумма = итог после скидки)
    if data.payment_method == PaymentMethod.debt:
        debt_amount = (order.total_amount or 0) - (order.discount_amount or 0)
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
    try:
        for order_item in order.items:
            if order_item.is_cancelled:
                continue
            if not order_item.menu_item:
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
                ing_unit = (getattr(ing, "unit", None) or "г").strip().lower()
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
                    print(f"[stock] skip {stock.name}: unit mismatch "
                          f"recipe={ing_unit} stock={stock_unit}")
                    continue

                new_qty = stock.quantity - deduct
                if new_qty < 0:
                    print(f"[stock] negative qty for {stock.name}: "
                          f"was {stock.quantity}, needed {deduct} → 0")
                    new_qty = 0
                stock.quantity = new_qty
                # Себестоимость: переводим списанное количество в единицу,
                # за которую назначена цена (price_per_kg — за кг/л).
                # Без перевода для "г"/"мл" cost получался завышен в 1000 раз.
                _to_base = {"кг": 1.0, "г": 0.001, "л": 1.0, "мл": 0.001,
                            "шт": 1.0, "порц": 1.0}
                _factor = _to_base.get(stock_unit, 1.0)
                item_cost += deduct * _factor * (stock.price_per_kg or 0)

            # Сохраняем себестоимость только если она положительная.
            # При нулевой себест. (нет цен на ингредиенты) запись не нужна.
            if item_cost > 0:
                cogs = COGSEntry(order_item_id=order_item.id, cost=item_cost)
                db.add(cogs)

    except Exception as e:
        # Не валим оплату заказа из-за проблем со складом.
        print(f"[Stock deduction error]: {e}")
        import traceback; traceback.print_exc()

    # Финансовая транзакция «доход с заказа». Не для отчёта P&L (там
    # используются Order.total_amount напрямую), а для cash-flow и
    # CashBalance: без этой записи кассовые остатки не сходятся —
    # выручка в кассе/карте/переводе нигде не учитывается.
    paid_with_money = data.payment_method not in (PaymentMethod.debt, PaymentMethod.free)
    net_total = (order.total_amount or 0) - (order.discount_amount or 0)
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

    # Начисляем сервисный сбор официанту только при реальной оплате (не долг, не бесплатно)
    service_amount = 0.0
    if paid_with_money and order.waiter_id:
        service_fee_percent = 10.0
        setting = db.query(Settings).filter(Settings.key == "service_fee_percent").first()
        if setting:
            try:
                service_fee_percent = float(setting.value)
            except:
                pass
        service_amount = (order.total_amount - (order.discount_amount or 0)) * service_fee_percent / 100.0
        if service_amount > 0:
            trans = FinanceTransaction(
                type="income",
                category="service_fee",
                employee_id=order.waiter_id,
                amount=service_amount,
                comment=f"Сервисный сбор с заказа #{order.order_number}",
                order_id=order.id
            )
            db.add(trans)

    # Создаём чек
    try:
        from routers.receipts import create_receipt_for_order
        create_receipt_for_order(
            db, order,
            payment_method=data.payment_method.value,
            discount=order.discount_amount or 0,
            service_fee=service_amount,
        )
    except Exception as e:
        print(f"[Receipt creation warning]: {e}")

    db.commit()

    # WebSocket уведомление
    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_paid",
        "order_id": order_id,
        "order_number": order.order_number,
        "payment": data.payment_method.value,
        "total": order.total_amount,
        "closed_by": user.full_name
    })

    return {"success": True, "order_number": order.order_number}


@router.post("/{order_id}/items/{item_id}/cancel")
async def cancel_order_item(
    order_id: int,
    item_id: int,
    data: CancelItemRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_permission("orders_edit", "orders_create"))
):
    """Отменить позицию заказа с возвратом на склад или списанием в порчу"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    # Проверяем, можно ли редактировать заказ
    if order.status in [OrderStatus.paid, OrderStatus.debt, OrderStatus.cancelled]:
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

    # Обработка действия
    if data.action == "return":
        # Возвращаем ингредиенты на склад
        for ing in ingredients:
            stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
            if stock:
                stock_unit = (stock.unit or "кг").strip().lower()
                raw_qty = ing.quantity * item.quantity
                if stock_unit in ("кг", "kg"):
                    add_qty = raw_qty / 1000.0
                elif stock_unit in ("л", "l"):
                    add_qty = raw_qty / 1000.0
                else:
                    add_qty = raw_qty
                stock.quantity += add_qty
                # Создаём запись в StockWriteOff с отрицательным количеством (оприходование)
                write_off = StockWriteOff(
                    stock_item_id=stock.id,
                    quantity=-add_qty,  # отрицательное — оприходование
                    reason="order_cancel",
                    note=f"Возврат по отмене позиции в заказе #{order.order_number}",
                    created_by=user.id
                )
                db.add(write_off)
    elif data.action == "spoilage":
        # Списываем ингредиенты в порчу (заказ не оплачен, склад не тронут)
        for ing in ingredients:
            stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
            if stock:
                stock_unit = (stock.unit or "кг").strip().lower()
                raw_qty = ing.quantity * item.quantity
                if stock_unit in ("кг", "kg"):
                    deduct = raw_qty / 1000.0
                elif stock_unit in ("л", "l"):
                    deduct = raw_qty / 1000.0
                else:
                    deduct = raw_qty
                # Списать со склада
                stock.quantity = max(0, stock.quantity - deduct)
                write_off = StockWriteOff(
                    stock_item_id=stock.id,
                    quantity=deduct,
                    reason="spoilage",
                    note=f"Порча по отмене позиции в заказе #{order.order_number}",
                    created_by=user.id
                )
                db.add(write_off)
    else:
        raise HTTPException(400, "Неверное действие. Допустимые: 'return', 'spoilage'")

    # Помечаем позицию как отменённую
    item.is_cancelled = True
    item.cancelled_at = datetime.utcnow()
    item.cancelled_by = user.id

    # Пересчитываем сумму заказа (уменьшаем на стоимость отменённой позиции)
    order.total_amount -= (item.price * item.quantity)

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

    return {"success": True, "new_total": order.total_amount}


@router.put("/{order_id}/items")
async def update_order_items(
    order_id: int,
    items: List[OrderItemIn],
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_any_permission("orders_edit", "orders_create"))
):
    """Обновить позиции заказа (полная замена)"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    if order.status in [OrderStatus.paid, OrderStatus.debt]:
        raise HTTPException(400, "Нельзя редактировать закрытый заказ")

    # Удалить старые позиции
    db.query(OrderItem).filter(OrderItem.order_id == order_id).delete()

    total = 0.0
    for item_data in items:
        # Если клиент не прислал price (как в POST /orders/), берём
        # актуальную цену из MenuItem — иначе total = qty * None упадёт 500.
        price = item_data.price
        if price is None:
            mi = db.query(MenuItem).filter(MenuItem.id == item_data.menu_item_id).first()
            price = mi.price if mi else 0.0
        item = OrderItem(
            order_id=order_id,
            menu_item_id=item_data.menu_item_id,
            quantity=item_data.quantity,
            price=price,
            comment=item_data.comment
        )
        db.add(item)
        total += item_data.quantity * price

    order.total_amount = total
    db.commit()

    ws_manager = request.app.state.ws_manager
    await ws_manager.broadcast({
        "event": "order_updated",
        "order_id": order_id,
        "order_number": order.order_number,
        "updated_by": user.full_name
    })

    return {"success": True, "total": total}


@router.delete("/{order_id}")
def cancel_order(
    order_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("orders_close"))
):
    """Отменить заказ (только менеджер/админ)"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")

    order.status = OrderStatus.cancelled
    db.commit()
    return {"success": True}


class OrderTableChange(BaseModel):
    table_id: Optional[int] = None
    order_type: Optional[str] = None

@router.patch("/{order_id}/table")
def change_order_table(order_id: int, data: OrderTableChange,
                       db: Session = Depends(get_db),
                       user: User = Depends(require_any_permission("orders_edit", "orders_create"))):
    """Сменить столик и/или тип заказа"""
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order: raise HTTPException(404, "Заказ не найден")

    # Освободить старый стол
    if order.table_id:
        old_table = db.query(Table).filter(Table.id == order.table_id).first()
        if old_table:
            other = db.query(Order).filter(
                Order.table_id == order.table_id,
                Order.id != order_id,
                Order.status == OrderStatus.new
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
        except:
            pass
        if data.order_type == 'takeaway':
            order.table_id = None

    db.commit()
    return {"success": True}