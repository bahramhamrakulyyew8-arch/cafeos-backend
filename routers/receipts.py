"""CaféOS — Роутер чеков"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import Optional
from database import get_db
from models import Receipt, Order, User
from routers.auth import get_current_user, require_permission

router = APIRouter()


def receipt_to_dict(r: Receipt) -> dict:
    return {
        "id": r.id,
        "order_id": r.order_id,
        "receipt_number": r.receipt_number,
        "waiter_id": r.waiter_id,
        "waiter_name": r.waiter.full_name if r.waiter else None,
        "items": r.items_json or [],
        "subtotal": r.subtotal,
        "discount": r.discount,
        "service_fee": r.service_fee,
        "total": r.total,
        "payment_method": r.payment_method,
        "client_name": r.client_name,
        "day_date": r.day_date,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@router.get("/")
def get_receipts(
    day: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    waiter_id: Optional[int] = None,
    limit: int = 500,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """Список чеков с фильтрами"""
    q = db.query(Receipt)
    if day:
        q = q.filter(Receipt.day_date == day)
    if date_from:
        q = q.filter(Receipt.day_date >= date_from)
    if date_to:
        q = q.filter(Receipt.day_date <= date_to)
    if waiter_id:
        q = q.filter(Receipt.waiter_id == waiter_id)
    receipts = q.order_by(Receipt.id.desc()).limit(limit).all()
    
    total_sum = sum(r.total for r in receipts)
    total_discount = sum(r.discount or 0 for r in receipts)
    
    return {
        "receipts": [receipt_to_dict(r) for r in receipts],
        "count": len(receipts),
        "total_sum": round(total_sum, 2),
        "total_discount": round(total_discount, 2),
    }


@router.get("/{receipt_id}")
def get_receipt(
    receipt_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """Получить чек по ID"""
    r = db.query(Receipt).filter(Receipt.id == receipt_id).first()
    if not r:
        raise HTTPException(404, "Чек не найден")
    return receipt_to_dict(r)


@router.get("/by-order/{order_id}")
def get_receipt_by_order(
    order_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """Получить чек по номеру заказа"""
    r = db.query(Receipt).filter(Receipt.order_id == order_id).first()
    if not r:
        raise HTTPException(404, "Чек для этого заказа не найден")
    return receipt_to_dict(r)


def create_receipt_for_order(db: Session, order: Order, payment_method: str,
                             discount: float = 0, service_fee: float = 0) -> Receipt:
    """Создать чек при оплате заказа (вызывается из orders.py)"""
    from datetime import date

    items_snapshot = []
    for item in order.items:
        if item.is_cancelled:
            continue
        items_snapshot.append({
            "name": item.menu_item.name_ru if item.menu_item else "?",
            "quantity": item.quantity,
            "price": item.price,
            "subtotal": item.quantity * item.price,
        })

    subtotal = sum(i["subtotal"] for i in items_snapshot)
    total = subtotal - discount + service_fee

    # Номер чека: дата + номер заказа
    today = date.today()
    receipt_number = f"{today.strftime('%Y%m%d')}-{order.order_number}"

    receipt = Receipt(
        order_id=order.id,
        waiter_id=order.waiter_id,
        receipt_number=receipt_number,
        items_json=items_snapshot,
        subtotal=round(subtotal, 2),
        discount=round(discount, 2),
        service_fee=round(service_fee, 2),
        total=round(total, 2),
        payment_method=payment_method,
        client_name=order.client_name,
        day_date=today.isoformat(),
    )
    db.add(receipt)
    return receipt
