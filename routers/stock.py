"""
CaféOS — Роутер склада (профессиональный учёт закупок)
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from datetime import date, datetime

from database import get_db
from models import (
    StockItem, StockReceipt, FinanceTransaction, Expense,
    User, SupplierInvoice, Supplier
)
from routers.debts import find_or_create_supplier
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission
)

router = APIRouter()


class StockItemCreate(BaseModel):
    name: str
    unit: str = "г"
    quantity: float = 0.0
    min_quantity: float = 0.0
    price_per_kg: float = 0.0


class ReceiptCreate(BaseModel):
    stock_item_id: int
    quantity: float
    price_per_unit: Optional[float] = None
    supplier: Optional[str] = None
    note: Optional[str] = None
    is_debt: bool = False   # True = в долг, False = оплачено сразу
    invoice_number: Optional[str] = None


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
                "price_per_kg": i.price_per_kg,
                "is_low": i.quantity <= i.min_quantity
            }
            for i in items
        ]
    }


@router.post("/")
def create_stock_item(
    data: StockItemCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("stock"))
):
    item = StockItem(**data.dict())
    db.add(item)
    db.commit()
    db.refresh(item)
    return {"id": item.id, "name": item.name}


@router.post("/receipt")
def add_receipt(
    data: ReceiptCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("stock"))
):
    """Приход товара на склад с созданием счёта поставщика и, при необходимости, кассовой транзакции."""
    stock = db.query(StockItem).filter(StockItem.id == data.stock_item_id).first()
    if not stock:
        raise HTTPException(404, "Продукт не найден")

    total_cost = data.quantity * (data.price_per_unit or 0)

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

    # 3. Обновляем остатки на складе
    stock.quantity += data.quantity
    if data.price_per_unit:
        stock.price_per_kg = data.price_per_unit

    # 4. Если оплачено сразу — создаём кассовую транзакцию (не операционный расход!)
    if not data.is_debt:
        trans = FinanceTransaction(
            type="expense",
            category="supplier_payment",   # новая категория — оплата поставщику
            employee_id=None,
            amount=total_cost,
            comment=f"Оплата поставщику: {stock.name} ({data.quantity} {stock.unit})"
        )
        db.add(trans)

    db.commit()
    db.refresh(stock)

    msg = f"Приход сохранён. Остаток: {stock.quantity:.2f} {stock.unit}"
    if not data.is_debt:
        msg += f". Оплачено: {total_cost:.2f} m"
    else:
        msg += f". В долг: {total_cost:.2f} m"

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


class StockItemUpdate(BaseModel):
    name: Optional[str] = None
    unit: Optional[str] = None
    quantity: Optional[float] = None
    min_quantity: Optional[float] = None
    price_per_kg: Optional[float] = None


@router.put("/{item_id}")
def update_stock_item(
    item_id: int,
    data: StockItemUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("stock"))
):
    item = db.query(StockItem).filter(StockItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Продукт не найден")
    for field, val in data.dict(exclude_unset=True).items():
        if val is not None:
            setattr(item, field, val)
    db.commit()
    return {"id": item.id, "name": item.name}


@router.delete("/{item_id}")
def delete_stock_item(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("stock"))
):
    item = db.query(StockItem).filter(StockItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Продукт не найден")
    db.delete(item)
    db.commit()
    return {"success": True}


class WriteOffRequest(BaseModel):
    stock_item_id: int
    quantity: float
    reason: Optional[str] = "Порча / недостача"


@router.post("/write-off")
def write_off_stock(
    data: WriteOffRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("stock"))
):
    stock = db.query(StockItem).filter(StockItem.id == data.stock_item_id).first()
    if not stock:
        raise HTTPException(404, "Продукт не найден")
    if stock.quantity < data.quantity:
        raise HTTPException(400, "Недостаточно остатка для списания")

    stock.quantity -= data.quantity
    # quantity хранится в stock.unit (г/мл/шт), а price_per_kg — за кг/л.
    # Нужен перевод, иначе списание граммовых ингредиентов уходит в расход
    # с суммой, завышенной в 1000 раз.
    _to_base = {"кг": 1.0, "г": 0.001, "л": 1.0, "мл": 0.001,
                "шт": 1.0, "порц": 1.0}
    _factor = _to_base.get((stock.unit or "кг").strip().lower(), 1.0)
    cost = data.quantity * _factor * (stock.price_per_kg or 0)

    expense = Expense(
        title=f"Списание: {stock.name}",
        amount=cost,
        category="spoilage",
        note=data.reason,
        day_date=date.today().isoformat(),
        created_by=user.id,
        cost_type="variable",
        cost_allocation="direct"
    )
    db.add(expense)
    db.commit()
    return {"success": True, "new_quantity": stock.quantity, "expense_id": expense.id}