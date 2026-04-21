"""
CaféOS — Роутер столиков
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

router = APIRouter()


class TableCreate(BaseModel):
    number: int
    name: Optional[str] = None
    capacity: int = 4


class TableReserve(BaseModel):
    reserved_for: str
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
        result.append({
            "id": t.id,
            "number": t.number,
            "name": t.name,
            "capacity": t.capacity,
            "status": t.status.value,
            "hall_id": t.hall_id,
            "hall_name": t.hall.name if t.hall else "Зал",
            "zone_type": t.hall.description if t.hall else None,
            "reserved_for": t.reserved_for,
            "reserved_at": t.reserved_at,
            "active_order_id": active_order.id if active_order else None,
            "active_order_total": active_order.total_amount if active_order else None,
            "active_order_number": active_order.order_number if active_order else None,
        })
    return {"tables": result}


@router.post("/")
def create_table(
    data: TableCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    if db.query(Table).filter(Table.number == data.number).first():
        raise HTTPException(400, f"Стол #{data.number} уже существует")
    table = Table(number=data.number, name=data.name, capacity=data.capacity)
    db.add(table)
    db.commit()
    db.refresh(table)
    return {"id": table.id, "number": table.number}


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
    db.commit()
    ws = request.app.state.ws_manager
    await ws.broadcast({
        "event": "table_status_changed",
        "table_id": table_id,
        "status": "reserved",
        "reserved_for": data.reserved_for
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
    table.status = TableStatus.empty
    table.reserved_for = None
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
    table.is_active = False
    db.commit()
    return {"success": True}