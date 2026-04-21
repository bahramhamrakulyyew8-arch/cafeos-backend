"""
CaféOS — Роутер залов
Управление залами и автосоздание столиков halls.py
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
from database import get_db
from models import Hall, Table, TableStatus
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission  # <-- новый импорт
)
from models import User

router = APIRouter()


class HallCreate(BaseModel):
    name: str
    description: Optional[str] = None
    tables_count: int = 0        # Сколько столиков создать сразу
    tables_capacity: int = 4     # Вместимость каждого столика
    sort_order: int = 0


class HallUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    sort_order: Optional[int] = None


def hall_to_dict(hall: Hall, db: Session) -> dict:
    tables = db.query(Table).filter(
        Table.hall_id == hall.id,
        Table.is_active == True
    ).all()
    return {
        "id": hall.id,
        "name": hall.name,
        "description": hall.description,
        "tables_count": len(tables),
        "sort_order": hall.sort_order,
        "is_active": hall.is_active,
        "tables": [
            {
                "id": t.id,
                "number": t.number,
                "capacity": t.capacity,
                "status": t.status.value
            }
            for t in tables
        ]
    }


@router.get("/")
def get_halls(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("tables"))  # <-- заменено
):
    halls = db.query(Hall).filter(Hall.is_active == True).order_by(Hall.sort_order, Hall.id).all()
    return {"halls": [hall_to_dict(h, db) for h in halls]}


@router.post("/")
def create_hall(
    data: HallCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    """
    Создать зал и автоматически добавить столики.
    Номера столиков назначаются автоматически (продолжение от последнего).
    """
    hall = Hall(
        name=data.name,
        description=data.description,
        tables_count=data.tables_count,
        sort_order=data.sort_order
    )
    db.add(hall)
    db.flush()

    # Найти последний номер столика в системе
    from sqlalchemy import func
    last = db.query(func.max(Table.number)).scalar() or 0

    # Создать столики
    created_tables = []
    for i in range(data.tables_count):
        table = Table(
            number=last + i + 1,
            capacity=data.tables_capacity,
            hall_id=hall.id,
            status=TableStatus.empty
        )
        db.add(table)
        created_tables.append(last + i + 1)

    db.commit()
    db.refresh(hall)

    return {
        "id": hall.id,
        "name": hall.name,
        "tables_created": len(created_tables),
        "table_numbers": created_tables
    }


@router.post("/{hall_id}/add-tables")
def add_tables_to_hall(
    hall_id: int,
    count: int,
    capacity: int = 4,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    """Добавить столики в существующий зал"""
    hall = db.query(Hall).filter(Hall.id == hall_id).first()
    if not hall:
        raise HTTPException(404, "Зал не найден")

    from sqlalchemy import func
    last = db.query(func.max(Table.number)).scalar() or 0

    created = []
    for i in range(count):
        table = Table(
            number=last + i + 1,
            capacity=capacity,
            hall_id=hall_id,
            status=TableStatus.empty
        )
        db.add(table)
        created.append(last + i + 1)

    db.commit()
    return {"tables_created": len(created), "table_numbers": created}


@router.put("/{hall_id}")
def update_hall(
    hall_id: int,
    data: HallUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    hall = db.query(Hall).filter(Hall.id == hall_id).first()
    if not hall:
        raise HTTPException(404, "Зал не найден")
    if data.name is not None:
        hall.name = data.name
    if data.description is not None:
        hall.description = data.description
    if data.sort_order is not None:
        hall.sort_order = data.sort_order
    db.commit()
    return hall_to_dict(hall, db)


@router.delete("/{hall_id}")
def delete_hall(
    hall_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    hall = db.query(Hall).filter(Hall.id == hall_id).first()
    if not hall:
        raise HTTPException(404, "Зал не найден")
    # Деактивируем зал и все его столики
    hall.is_active = False
    db.query(Table).filter(Table.hall_id == hall_id).update({"is_active": False})
    db.commit()
    return {"success": True}