"""
Oguzon — Роутер столиков
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional

from database import get_db
from models import Table, TableStatus, Order, OrderStatus
from routers.auth import (
    get_current_user,
    require_manager_or_admin,
    require_effective_permission,
    require_permission
)
from models import User

router = APIRouter(dependencies=[Depends(get_current_user)])


class TableCreate(BaseModel):
    number: int
    name: Optional[str] = None
    capacity: int = 4
    hall_id: Optional[int] = None


class TableUpdate(BaseModel):
    """Изменение параметров отдельного стола.

    Используется в настройках «Залы и столики» для редактирования
    вместимости и номера стола в кабинке (где у каждой кабинки
    может быть своё число столов и стульев). Все поля опциональны —
    меняются только переданные.
    """

    number: Optional[int] = None
    name: Optional[str] = None
    capacity: Optional[int] = None


class TableReserve(BaseModel):
    reserved_for: str
    reserved_phone: Optional[str] = None
    # ISO-8601 datetime string — планируемое время прихода.
    reserved_at: Optional[str] = None


@router.get("/")
def get_tables(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("tables"))  # <-- заменено
):
    tables = db.query(Table).filter(Table.is_active == True).order_by(Table.number).all()
    result = []
    for t in tables:
        active_order = db.query(Order).filter(
            Order.table_id == t.id,
            Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
        ).first()
        # Self-heal: если в БД статус столика рассинхронизирован с
        # реальностью (например, пользователь закрыл программу с
        # открытой кассой и активным заказом, а столик в БД остался
        # `empty`/`reserved`), то для UI мы возвращаем правильный
        # статус и попутно чиним запись в БД, чтобы остальные
        # эндпоинты тоже видели её корректной.
        effective_status = t.status
        if active_order is not None and t.status != TableStatus.occupied:
            effective_status = TableStatus.occupied
            t.status = TableStatus.occupied
        elif active_order is None and t.status == TableStatus.occupied:
            effective_status = TableStatus.empty
            t.status = TableStatus.empty
        result.append({
            "id": t.id,
            "number": t.number,
            "name": t.name,
            "capacity": t.capacity,
            "status": effective_status.value,
            "hall_id": t.hall_id,
            "hall_name": t.hall.name if t.hall else "Зал",
            "zone_type": (
                getattr(t.hall, "zone_type", None) or "hall"
                if t.hall else "hall"
            ),
            "reserved_for": t.reserved_for,
            "reserved_phone": getattr(t, "reserved_phone", None),
            "reserved_at": t.reserved_at,
            "active_order_id": active_order.id if active_order else None,
            "active_order_total": active_order.total_amount if active_order else None,
            "active_order_number": active_order.order_number if active_order else None,
        })
    # Сохранить self-heal правки. commit пустой если ничего не менялось.
    try:
        db.commit()
    except Exception:
        db.rollback()
    return {"tables": result}


@router.post("/")
def create_table(
    data: TableCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    # Уникальность номера стола — в пределах зала (а не глобально),
    # чтобы в разных залах могли существовать «Стол №1».
    q = db.query(Table).filter(
        Table.number == data.number,
        Table.is_active == True,
    )
    if data.hall_id is not None:
        q = q.filter(Table.hall_id == data.hall_id)
    else:
        q = q.filter(Table.hall_id.is_(None))
    if q.first():
        raise HTTPException(400, f"Стол #{data.number} в этом зале уже существует")
    table = Table(
        number=data.number,
        name=data.name,
        capacity=data.capacity,
        hall_id=data.hall_id,
    )
    db.add(table)
    db.commit()
    db.refresh(table)
    return {"id": table.id, "number": table.number, "hall_id": table.hall_id}


@router.patch("/{table_id}")
def update_table(
    table_id: int,
    data: TableUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    """Изменить параметры стола (номер / имя / вместимость).

    Используется при настройке кабинок: в одной кабинке может быть
    1 стол на 6 человек, в другой — 2 стола по 4. Раньше изменить
    вместимость можно было только пересозданием стола (delete + add).
    """
    table = db.query(Table).filter(Table.id == table_id).first()
    if not table:
        raise HTTPException(404, "Стол не найден")
    if data.number is not None:
        if data.number <= 0:
            raise HTTPException(400, "Номер стола должен быть > 0")
        # Проверяем уникальность номера в пределах того же зала.
        clash = db.query(Table).filter(
            Table.id != table_id,
            Table.hall_id == table.hall_id,
            Table.number == data.number,
            Table.is_active == True,
        ).first()
        if clash:
            raise HTTPException(
                400,
                f"Стол #{data.number} в этом зале уже существует",
            )
        table.number = data.number
    if data.name is not None:
        table.name = data.name or None
    if data.capacity is not None:
        if data.capacity <= 0:
            raise HTTPException(400, "Вместимость должна быть > 0")
        table.capacity = data.capacity
    db.commit()
    db.refresh(table)
    return {
        "id": table.id,
        "number": table.number,
        "name": table.name,
        "capacity": table.capacity,
        "hall_id": table.hall_id,
    }


@router.patch("/{table_id}/reserve")
async def reserve_table(
    table_id: int,
    data: TableReserve,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)   # можно оставить get_current_user, т.к. резервировать может любой официант
):
    table = db.query(Table).filter(Table.id == table_id).first()
    if not table:
        raise HTTPException(404, "Стол не найден")
    table.status = TableStatus.reserved
    table.reserved_for = data.reserved_for
    if hasattr(table, "reserved_phone"):
        table.reserved_phone = (data.reserved_phone or None)
    if data.reserved_at:
        from datetime import datetime
        try:
            table.reserved_at = datetime.fromisoformat(
                data.reserved_at.replace("Z", "+00:00")
            )
        except ValueError:
            table.reserved_at = None
    else:
        table.reserved_at = None
    db.commit()
    ws = request.app.state.ws_manager
    await ws.broadcast({
        "event": "table_status_changed",
        "table_id": table_id,
        "status": "reserved",
        "reserved_for": data.reserved_for,
    })
    return {"success": True}


@router.patch("/{table_id}/free")
async def free_table(
    table_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    table = db.query(Table).filter(Table.id == table_id).first()
    if not table:
        raise HTTPException(404, "Стол не найден")

    # P034: проверка активных заказов перед освобождением стола
    active = db.query(Order).filter(
        Order.table_id == table_id,
        Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
    ).count()
    if active > 0:
        raise HTTPException(
            400,
            "На столе есть активные заказы — сначала закройте или отмените их"
        )

    table.status = TableStatus.empty
    table.reserved_for = None
    if hasattr(table, "reserved_phone"):
        table.reserved_phone = None
    table.reserved_at = None
    db.commit()
    ws = request.app.state.ws_manager
    await ws.broadcast({
        "event": "table_status_changed",
        "table_id": table_id,
        "status": "empty"
    })
    return {"success": True}


@router.delete("/{table_id}")
def delete_table(
    table_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    table = db.query(Table).filter(Table.id == table_id).first()
    if not table:
        raise HTTPException(404, "Стол не найден")
    active_count = db.query(Order).filter(
        Order.table_id == table_id,
        Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
    ).count()
    if active_count > 0:
        raise HTTPException(400, "Нельзя удалить стол с активными заказами")
    table.is_active = False
    db.commit()
    return {"success": True}