"""
Oguzon — Роутер залов
Управление залами и автосоздание столиков halls.py
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
from database import get_db
from models import Hall, Table, TableStatus, Order, OrderStatus
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission  # <-- новый импорт
)
from models import User

router = APIRouter(dependencies=[Depends(get_current_user)])


ZONE_TYPES = ("hall", "terrace", "cabin")


class HallCreate(BaseModel):
    name: str
    description: Optional[str] = None
    zone_type: Optional[str] = "hall"  # hall / terrace / cabin
    tables_count: int = 0        # Сколько столиков создать сразу
    tables_capacity: int = 4     # Вместимость каждого столика
    sort_order: int = 0


class HallUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    zone_type: Optional[str] = None
    sort_order: Optional[int] = None


class CabinsBulkCreate(BaseModel):
    """Массовое создание кабинок одной формой.

    Создаёт ``count`` залов с ``zone_type='cabin'``: имена
    формируются как ``{name_prefix} {i}`` (по умолчанию «Кабинка N»),
    в каждом по ``tables_per_cabin`` столиков с заданной вместимостью.
    """

    name_prefix: str = "Кабинка"
    count: int = 1
    tables_per_cabin: int = 1
    tables_capacity: int = 4


def hall_to_dict(hall: Hall, db: Session) -> dict:
    tables = db.query(Table).filter(
        Table.hall_id == hall.id,
        Table.is_active == True
    ).all()
    return {
        "id": hall.id,
        "name": hall.name,
        "description": hall.description,
        "zone_type": getattr(hall, "zone_type", None) or "hall",
        "tables_count": len(tables),
        "sort_order": hall.sort_order,
        "is_active": hall.is_active,
        "tables": [
            {
                "id": t.id,
                "number": t.number,
                "capacity": t.capacity,
                "status": t.status.value,
            }
            for t in tables
        ],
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
    zone_type = (data.zone_type or "hall").lower()
    if zone_type not in ZONE_TYPES:
        zone_type = "hall"
    hall = Hall(
        name=data.name,
        description=data.description,
        zone_type=zone_type,
        tables_count=data.tables_count,
        sort_order=data.sort_order,
    )
    db.add(hall)
    db.flush()

    # Нумерация столов — собственная в каждом зале (начинается с 1).
    # Для нового зала берём со своего максимума (при создании с 0
    # столов — это будет 0, и первый номер станет 1).
    from sqlalchemy import func
    last = db.query(func.max(Table.number)).filter(
        Table.hall_id == hall.id,
        Table.is_active == True,
    ).scalar() or 0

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


@router.post("/cabins/bulk")
def create_cabins_bulk(
    data: CabinsBulkCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    """Создать сразу N кабинок (каждая — отдельный зал zone_type=cabin)."""
    if data.count <= 0:
        raise HTTPException(400, "count должен быть > 0")
    from sqlalchemy import func
    prefix = (data.name_prefix or "Кабинка").strip() or "Кабинка"
    # Найдём максимальный суффикс уже существующих кабинок с тем же префиксом,
    # чтобы новые не конфликтовали по имени.
    existing = db.query(Hall.name).filter(
        Hall.is_active == True,
        Hall.name.ilike(f"{prefix}%"),
    ).all()
    used_nums = set()
    for (n,) in existing:
        tail = (n or "")[len(prefix):].strip()
        if tail.isdigit():
            used_nums.add(int(tail))
    # Каждая кабинка — свой зал, нумерация столов в нём с 1.
    created_halls: list[dict] = []
    next_num = 1
    for _ in range(data.count):
        while next_num in used_nums:
            next_num += 1
        used_nums.add(next_num)
        hall = Hall(
            name=f"{prefix} {next_num}",
            zone_type="cabin",
            tables_count=data.tables_per_cabin,
        )
        db.add(hall)
        db.flush()
        for i in range(max(1, data.tables_per_cabin)):
            db.add(Table(
                number=i + 1,
                capacity=data.tables_capacity,
                hall_id=hall.id,
                status=TableStatus.empty,
            ))
        created_halls.append({"id": hall.id, "name": hall.name})
        next_num += 1
    db.commit()
    return {
        "cabins_created": len(created_halls),
        "halls": created_halls,
    }


@router.post("/{hall_id}/add-tables")
def add_tables_to_hall(
    hall_id: int,
    count: int,
    capacity: int = 4,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings"))
):
    """Добавить столики в существующий зал. Нумерация — в рамках зала."""
    hall = db.query(Hall).filter(Hall.id == hall_id).first()
    if not hall:
        raise HTTPException(404, "Зал не найден")

    from sqlalchemy import func
    last = db.query(func.max(Table.number)).filter(
        Table.hall_id == hall_id,
        Table.is_active == True,
    ).scalar() or 0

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
    if data.zone_type is not None:
        zt = data.zone_type.lower()
        if zt in ZONE_TYPES:
            hall.zone_type = zt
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
    table_ids = [t.id for t in db.query(Table).filter(Table.hall_id == hall_id).all()]
    if table_ids:
        active_count = db.query(Order).filter(
            Order.table_id.in_(table_ids),
            Order.status.in_([OrderStatus.new, OrderStatus.cooking, OrderStatus.ready])
        ).count()
        if active_count > 0:
            raise HTTPException(400, "Нельзя удалить зал с активными заказами")
    # Деактивируем зал и все его столики
    hall.is_active = False
    db.query(Table).filter(Table.hall_id == hall_id).update({"is_active": False})
    db.commit()
    return {"success": True}