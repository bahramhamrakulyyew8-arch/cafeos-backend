"""
CaféOS — Роутер заказов (с отменой позиций и учётом себестоимости)
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy import func, desc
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


# ============================================================
# СЧЁТЧИК НОМЕРОВ ЗАКАЗОВ (сбрасывается каждый день)
# ============================================================

def get_next_order_number(db: Session) -> int:
    today = date.today().isoformat()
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
    price: float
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
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("orders_view"))
):
    """Список заказов с фильтрами"""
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

    orders = q.order_by(desc(Order.created_at)).limit(200).all()
    return {"orders": [order_to_dict(o) for o in orders]}


@router.get("/active")
def get_active_orders(
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("orders_view"))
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
    user: User = Depends(require_permission("orders_view"))
):
    order = db.query(Order).filter(Order.id == order_id).first()
    if not order:
        raise HTTPException(404, "Заказ не найден")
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
    # Собираем категории для расчёта скидок
    item_cats = {}
    for item_data in data.items:
        mi = db.query(MenuItem).filter(MenuItem.id == item_data.menu_item_id).first()
        item_cats[item_data.menu_item_id] = mi.category if mi else None

    for item_data in data.items:
        item = OrderItem(
            order_id=order.id,
            menu_item_id=item_data.menu_item_id,
            quantity=item_data.quantity,
            price=item_data.price,
            comment=item_data.comment
        )
        db.add(item)
        total += item_data.quantity * item_data.price

    order.total_amount = total

    # Расчёт скидок через централизованную функцию
    try:
        from routers.promotions import _do_calculate, CalcRequest, CalcItem
        calc_items = [
            CalcItem(
                menu_item_id=it.menu_item_id,
                quantity=it.quantity,
                price=it.price,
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

    db.commit()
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

    order.payment_method = data.payment_method
    order.status = OrderStatus.debt if data.payment_method == PaymentMethod.debt else OrderStatus.paid
    order.closed_at = datetime.utcnow()

    if data.payment_method == PaymentMethod.free:
        order.status = OrderStatus.free

    # Если в долг — создать запись долга
    if data.payment_method == PaymentMethod.debt:
        debt = Debt(
            order_id=order.id,
            client_name=data.client_name or order.client_name or "Неизвестный",
            client_phone=data.client_phone or order.client_phone,
            amount=order.total_amount
        )
        db.add(debt)

    # Освободить столик если нет других активных заказов
    if order.table_id:
        active_at_table = db.query(Order).filter(
            Order.table_id == order.table_id,
            Order.id != order_id,
            Order.status.in_([OrderStatus.new])
        ).count()
        if active_at_table == 0:
            table = db.query(Table).filter(Table.id == order.table_id).first()
            if table:
                table.status = TableStatus.empty

    # Списать ингредиенты со склада по рецептам и сохранить себестоимость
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
                if stock:
                    stock_unit = (stock.unit or "кг").strip().lower()
                    raw_qty = ing.quantity * order_item.quantity  # Всегда в граммах

                    if stock_unit in ("кг", "kg"):
                        deduct = raw_qty / 1000.0
                    elif stock_unit in ("л", "l"):
                        deduct = raw_qty / 1000.0
                    else:
                        deduct = raw_qty

                    stock.quantity = max(0, stock.quantity - deduct)
                    # Себестоимость: всегда в единице склада × цена за единицу
                    item_cost += deduct * (stock.price_per_kg or 0)

            # Сохраняем себестоимость
            if item_cost > 0:
                cogs = COGSEntry(order_item_id=order_item.id, cost=item_cost)
                db.add(cogs)

    except Exception as e:
        print(f"[Stock deduction error]: {e}")
        import traceback; traceback.print_exc()

    # Начисляем сервисный сбор официанту только если оплата не в долг
    service_amount = 0.0
    if data.payment_method != PaymentMethod.debt and order.waiter_id:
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
            service_fee=service_amount if (data.payment_method != PaymentMethod.debt and order.waiter_id) else 0,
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
        item = OrderItem(
            order_id=order_id,
            menu_item_id=item_data.menu_item_id,
            quantity=item_data.quantity,
            price=item_data.price,
            comment=item_data.comment
        )
        db.add(item)
        total += item_data.quantity * item_data.price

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