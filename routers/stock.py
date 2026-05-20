"""
Oguzon — Роутер склада (профессиональный учёт закупок)
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional
from datetime import date, datetime, timedelta

from database import get_db
from models import (
    StockItem, StockReceipt, StockWriteOff, FinanceTransaction, Expense,
    User, SupplierInvoice, Supplier, SupplierPayment
)
from routers.debts import find_or_create_supplier
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission
)
from services.stock_reasons import (
    STOCK_WRITEOFF_REASONS,
    validate_reason,
)


# ─── Утилиты пересчёта единиц/стоимости ─────────────────────────────────────
# Семантика `StockItem.price_per_unit`: «цена за одну единицу склада».
# То есть если единица склада "г", поле хранит цену за 1 грамм; если "кг" —
# за 1 кг; "шт" — за 1 шт. Именно такую цену UI показывает подписью
# «N m / {unit}» и именно в такой форме пользователь её вводит.
# Поэтому ни при списании, ни при расчёте COGS множитель 1000 не нужен —
# стоимость = qty_in_stock_unit * price_per_stock_unit. Множитель `_TO_BASE`
# оставлен только для совместимости с импортами из других модулей (orders),
# где он теперь тоже равен 1.0.
_TO_BASE = {"кг": 1.0, "kg": 1.0,
            "г": 1.0, "g": 1.0,
            "л": 1.0, "l": 1.0,
            "мл": 1.0, "ml": 1.0,
            "шт": 1.0, "pc": 1.0, "pcs": 1.0,
            "порц": 1.0}


def _calc_cost(stock: StockItem, qty_in_stock_unit: float) -> float:
    """Денежная оценка операции: qty_in_stock_unit * price_per_stock_unit.

    Поле `stock.price_per_unit` хранит цену за ОДНУ единицу склада
    (за грамм, за шт. и т.д.) — ровно так, как её вводит пользователь в UI.
    """
    return round(qty_in_stock_unit * (stock.price_per_unit or 0), 2)


# Бэк-маппинг старых ключей причины (присылаемых старыми клиентами)
# в новый канонический словарь ``services.stock_reasons``. Применяется
# только на входе API — данные в БД не мигрируются.
_REASON_ALIASES: dict[str, str] = {
    # 'consumption' (ручной COGS) исторически шёл без Expense — теперь
    # он соответствует канону 'sale' (списание по продаже).
    "consumption": "sale",
    # 'inventory' раньше означал корректировку остатка — каноник 'correction'.
    "inventory":   "correction",
}

# Причины, при которых создавать Expense НЕ нужно: операция уже
# учтена как COGS в P&L (см. services/profit.py — он суммирует
# stock_write_offs.cost по reason='sale').
_COGS_REASONS: frozenset[str] = frozenset({"sale"})

router = APIRouter(dependencies=[Depends(get_current_user)])


class StockItemCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    unit: str = Field(default="г", max_length=16)
    quantity: float = Field(default=0.0, ge=0)
    min_quantity: float = Field(default=0.0, ge=0)
    price_per_unit: float = Field(default=0.0, ge=0)


class ReceiptCreate(BaseModel):
    stock_item_id: int
    quantity: float = Field(..., gt=0)
    price_per_unit: Optional[float] = Field(default=None, ge=0)
    supplier: Optional[str] = Field(default=None, max_length=255)
    note: Optional[str] = Field(default=None, max_length=1000)
    is_debt: bool = False   # True = в долг, False = оплачено сразу
    invoice_number: Optional[str] = Field(default=None, max_length=64)


@router.get("/")
def get_stock(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view"))
):
    items = db.query(StockItem).order_by(StockItem.name).all()
    return {
        "items": [
            {
                "id": i.id,
                "name": i.name,
                "unit": i.unit,
                "quantity": i.quantity,
                "min_quantity": i.min_quantity,
                "price_per_unit": i.price_per_unit,
                "is_low": i.quantity <= i.min_quantity
            }
            for i in items
        ]
    }


@router.post("/")
async def create_stock_item(
    data: StockItemCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock"))
):
    item = StockItem(**data.dict())
    db.add(item)
    db.commit()
    db.refresh(item)
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "stock_item_id": item.id})
    except Exception:
        pass
    return {"id": item.id, "name": item.name}


@router.post("/receipt")
async def add_receipt(
    data: ReceiptCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock"))
):
    """Приход товара на склад с созданием счёта поставщика и, при необходимости, кассовой транзакции."""
    # SELECT … FOR UPDATE — берём row-level lock, чтобы параллельные приходы
    # на одну позицию склада не теряли друг друга (см. F.7 в TEST_PLAN.md).
    stock = (db.query(StockItem)
               .filter(StockItem.id == data.stock_item_id)
               .with_for_update()
               .first())
    if not stock:
        raise HTTPException(404, "Продукт не найден")

    total_cost = round(data.quantity * (data.price_per_unit or 0), 2)

    # 1. Находим/создаём поставщика-контрагента (v2 долгов)
    sup = find_or_create_supplier(db, data.supplier) if data.supplier else None

    # 2. Создаём счёт поставщика (SupplierInvoice)
    invoice = SupplierInvoice(
        supplier_id=sup.id if sup else None,
        supplier=data.supplier,
        invoice_number=data.invoice_number,
        amount=total_cost,
        paid_amount=0.0 if data.is_debt else total_cost,
        is_paid=not data.is_debt,
        note=data.note,
        created_by=user.id,
        paid_at=None if data.is_debt else datetime.utcnow()
    )
    db.add(invoice)
    db.flush()  # получаем invoice.id

    # 2. Запись прихода (StockReceipt)
    receipt = StockReceipt(
        stock_item_id=data.stock_item_id,
        quantity=data.quantity,
        price_per_unit=data.price_per_unit,
        supplier=data.supplier,
        note=data.note,
        created_by=user.id,
        is_debt=data.is_debt,
        invoice_id=invoice.id
    )
    db.add(receipt)

    # 3. Обновляем остатки на складе (средневзвешенная цена — WAC)
    old_qty = max(stock.quantity, 0)  # игнорируем отрицательный остаток для WAC
    old_price = stock.price_per_unit or 0
    stock.quantity += data.quantity
    if data.price_per_unit is not None and stock.quantity > 0:
        stock.price_per_unit = round(
            (old_qty * old_price + data.quantity * data.price_per_unit)
            / stock.quantity, 4
        )

    # 4. Если оплачено сразу — создаём кассовую транзакцию и SupplierPayment
    if not data.is_debt:
        trans = FinanceTransaction(
            type="expense",
            category="supplier_payment",
            employee_id=None,
            amount=total_cost,
            comment=f"Оплата поставщику: {stock.name} ({data.quantity} {stock.unit})"
        )
        db.add(trans)
        db.flush()

        # P029: создаём запись в журнале платежей поставщикам
        sp = SupplierPayment(
            supplier_invoice_id=invoice.id,
            amount=total_cost,
            method="cash",
            paid_by_user_id=user.id,
            finance_transaction_id=trans.id,
        )
        db.add(sp)

    db.commit()
    db.refresh(stock)

    msg = f"Приход сохранён. Остаток: {stock.quantity:.2f} {stock.unit}"
    if not data.is_debt:
        msg += f". Оплачено: {total_cost:.2f} m"
    else:
        msg += f". В долг: {total_cost:.2f} m"

    # P108: WS broadcast
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "stock_changed", "stock_item_id": stock.id})

    return {
        "success": True,
        "message": msg,
        "new_quantity": stock.quantity,
        "invoice_id": invoice.id
    }


@router.get("/low")
def get_low_stock(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view"))
):
    items = db.query(StockItem).filter(StockItem.quantity <= StockItem.min_quantity).all()
    return {
        "items": [
            {
                "id": i.id,
                "name": i.name,
                "quantity": i.quantity,
                "min_quantity": i.min_quantity,
                "unit": i.unit
            }
            for i in items
        ]
    }


@router.get("/receipts")
def list_receipts(
    stock_item_id: Optional[int] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view"))
):
    """История закупок (приходов) с ценами — для анализа динамики цен."""
    q = db.query(StockReceipt).order_by(StockReceipt.created_at.desc())
    if stock_item_id:
        q = q.filter(StockReceipt.stock_item_id == stock_item_id)
    if date_from:
        q = q.filter(StockReceipt.created_at >= f"{date_from}T00:00:00")
    if date_to:
        try:
            _to_dt = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            q = q.filter(
                StockReceipt.created_at < _to_dt.strftime("%Y-%m-%dT%H:%M:%S")
            )
        except ValueError:
            q = q.filter(StockReceipt.created_at <= f"{date_to}T23:59:59.999999")
    rows = q.limit(max(1, min(limit, 1000))).all()

    out = []
    for r in rows:
        item = r.stock_item
        out.append({
            "id":            r.id,
            "stock_item_id": r.stock_item_id,
            "stock_name":    item.name if item else None,
            "stock_unit":    item.unit if item else None,
            "quantity":      r.quantity,
            "price_per_unit": r.price_per_unit,
            "total_cost":    round(r.quantity * (r.price_per_unit or 0), 2),
            "supplier":      r.supplier,
            "note":          r.note,
            "is_debt":       r.is_debt,
            "created_at":    r.created_at.isoformat() if r.created_at else None,
        })
    return {"receipts": out}


class StockItemUpdate(BaseModel):
    name: Optional[str] = None
    unit: Optional[str] = None
    quantity: Optional[float] = None
    min_quantity: Optional[float] = None
    price_per_unit: Optional[float] = None


@router.put("/{item_id}")
async def update_stock_item(
    item_id: int,
    data: StockItemUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock"))
):
    item = db.query(StockItem).filter(StockItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Продукт не найден")
    for field, val in data.dict(exclude_unset=True).items():
        if val is not None:
            setattr(item, field, val)
    db.commit()
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "stock_item_id": item.id})
    except Exception:
        pass
    return {"id": item.id, "name": item.name}


@router.delete("/{item_id}")
async def delete_stock_item(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock"))
):
    from models import RecipeIngredient
    item = db.query(StockItem).filter(StockItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Продукт не найден")
    # P059: проверка связей с рецептами
    linked = db.query(RecipeIngredient).filter(
        RecipeIngredient.stock_item_id == item_id
    ).count()
    if linked > 0:
        raise HTTPException(
            400,
            f"Нельзя удалить — продукт используется в {linked} рецепте(ах). "
            "Сначала уберите его из рецептов."
        )
    db.delete(item)
    db.commit()
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "stock_item_id": item_id})
    except Exception:
        pass
    return {"success": True}


class WriteOffRequest(BaseModel):
    """Списание/расход со склада.

    ``reason`` обязан принадлежать словарю
    :pydata:`services.stock_reasons.STOCK_WRITEOFF_REASONS`.
    Любые другие значения отбрасываются (422).

    Правило по P&L:
      • ``sale`` — COGS (себестоимость по продаже). Expense НЕ создаётся,
        стоимость учтётся в gross_profit по сумме StockWriteOff.cost.
      • все остальные канонические причины (``spoilage``, ``expired``,
        ``loss``, ``theft``, ``damage``, ``internal_use``, ``tasting``,
        ``training``, ``correction``, ``order_cancel``, ``other``) —
        OPEX, создаётся Expense с ``category='spoilage'``.
    """
    stock_item_id: int
    quantity: float = Field(..., gt=0,
        description="Количество к списанию (> 0). Закрывает D21.")
    unit: Optional[str] = None
    reason: str = Field(default="spoilage",
        description="Канонический ключ из STOCK_WRITEOFF_REASONS.")
    note: Optional[str] = None


@router.post("/write-off")
async def write_off_stock(
    data: WriteOffRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock"))
):
    """Универсальное списание со склада.

    Закрывает D21 (положительное количество) и B5 (строгая валидация reason).
    """
    # D21: Pydantic уже гарантирует gt=0 на уровне схемы и вернёт 422,
    # но на случай прямого вызова (минуя Pydantic) дублируем проверку.
    if data.quantity is None or data.quantity <= 0:
        raise HTTPException(
            status_code=422,
            detail="quantity должен быть строго положительным"
        )

    # B5: маппим устаревшие алиасы и валидируем строго по канону F4.
    raw_reason = (data.reason or "").strip().lower()
    reason = _REASON_ALIASES.get(raw_reason, raw_reason)
    reason = validate_reason(reason)  # 422 если не из словаря

    stock = (db.query(StockItem)
               .filter(StockItem.id == data.stock_item_id)
               .with_for_update()
               .first())
    if not stock:
        raise HTTPException(404, "Продукт не найден")

    # P060: конверсия единиц если указана другая единица
    qty_to_deduct = data.quantity
    if data.unit and data.unit.strip().lower() != (stock.unit or "").strip().lower():
        from services.units import convert_qty
        converted = convert_qty(data.quantity, data.unit, stock.unit or "кг")
        if converted is None:
            raise HTTPException(
                400,
                f"Невозможно конвертировать «{data.unit}» → «{stock.unit}»"
            )
        qty_to_deduct = converted

    if stock.quantity < qty_to_deduct:
        raise HTTPException(400, "Недостаточно остатка для списания")

    cost = _calc_cost(stock, qty_to_deduct)
    note = (data.note or "").strip() or None

    # 1. Уменьшаем остаток
    stock.quantity -= qty_to_deduct

    # 2. Запись в журнал движений склада (всегда — для аудита и инвентаризации)
    write_off = StockWriteOff(
        stock_item_id=stock.id,
        quantity=qty_to_deduct,
        reason=reason,
        cost=cost,
        note=note,
        created_by=user.id,
    )
    db.add(write_off)

    # 3. Бухгалтерская проводка
    expense_id: Optional[int] = None
    if reason in _COGS_REASONS:
        # COGS: стоимость уже учтётся в gross_profit (см. F1/profit.py),
        # отдельный Expense не создаём — иначе будет двойной счёт.
        # Касса не затрагивается: деньги ушли при приходе товара.
        pass
    else:
        # Все остальные канонические причины — OPEX (Expense).
        # Используем человекочитаемые заголовки из словаря F4, чтобы
        # отчёты показывали полное название причины.
        label = STOCK_WRITEOFF_REASONS.get(reason, reason)
        expense = Expense(
            title=f"Списание ({label}): {stock.name}",
            amount=cost,
            category="spoilage",
            note=note,
            day_date=date.today(),
            created_by=user.id,
            cost_type="variable",
            cost_allocation="direct"
        )
        db.add(expense)
        db.flush()
        expense_id = expense.id

    db.commit()

    # P108: WS broadcast
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "stock_changed", "stock_item_id": data.stock_item_id})

    return {
        "success": True,
        "new_quantity": stock.quantity,
        "cost": round(cost, 2),
        "reason": reason,
        "expense_id": expense_id,
        "movement_id": write_off.id,
    }


@router.get("/movements")
def list_stock_movements(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    stock_item_id: Optional[int] = None,
    reason: Optional[str] = None,
    limit: int = 200,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view"))
):
    """Журнал движений по складу (списания/расходы/возвраты).

    Возвращает StockWriteOff отсортированными от новых к старым.
    B5: фильтр по ``reason`` валидируется по F4 — неизвестный
    ключ возвращает 422 (вместо тихого пустого ответа).
    """
    # B5: пустая строка/None допустима (без фильтра); чужой ключ → 422.
    if reason is not None and reason != "":
        raw = reason.strip().lower()
        reason = _REASON_ALIASES.get(raw, raw)
        reason = validate_reason(reason)

    q = db.query(StockWriteOff).order_by(StockWriteOff.created_at.desc())
    if date_from:
        q = q.filter(StockWriteOff.created_at >= f"{date_from}T00:00:00")
    if date_to:
        # Полуинтервал [from, to+1day): не теряем записи с долями секунды
        # (`23:59:59.500000` и т.п.).
        try:
            _to_dt = datetime.strptime(date_to, "%Y-%m-%d") + timedelta(days=1)
            q = q.filter(
                StockWriteOff.created_at < _to_dt.strftime("%Y-%m-%dT%H:%M:%S")
            )
        except ValueError:
            q = q.filter(StockWriteOff.created_at <= f"{date_to}T23:59:59.999999")
    if stock_item_id:
        q = q.filter(StockWriteOff.stock_item_id == stock_item_id)
    if reason:
        q = q.filter(StockWriteOff.reason == reason)
    rows = q.limit(max(1, min(limit, 1000))).all()

    out = []
    for w in rows:
        item = w.stock_item
        out.append({
            "id":            w.id,
            "stock_item_id": w.stock_item_id,
            "stock_name":    item.name if item else None,
            "stock_unit":    item.unit if item else None,
            "quantity":      w.quantity,
            "reason":        w.reason,
            "cost":          w.cost or 0,
            "note":          w.note,
            "created_by":    w.created_by,
            "created_at":    w.created_at.isoformat() if w.created_at else None,
        })
    return {"movements": out}
