"""
Oguzon — CRUD для расписания сервисного сбора (B12).

Закрывает B12: позволяет настраивать гибкий процент сервисного сбора
по дням недели и временным окнам (например, после 18:00 — 10%).

Логика применения расписания находится в ``services/service_fee.resolve_percent_for``.
Здесь только CRUD для управления правилами.

Маршруты:
  GET    /api/service-fee/schedule        — список всех правил
  POST   /api/service-fee/schedule        — создать правило
  PUT    /api/service-fee/schedule/{id}   — обновить правило
  DELETE /api/service-fee/schedule/{id}   — удалить правило
  GET    /api/service-fee/schedule/active — активные правила (для UI-превью)
"""

from __future__ import annotations

from datetime import time
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from database import get_db
from models import ServiceFeeSchedule
from routers.auth import get_current_user, require_manager_or_admin
from services.service_fee import VALID_APPLIES_TO, DEFAULT_APPLIES_TO

import logging
log = logging.getLogger("oguzon.service_fee_schedule")

router = APIRouter(dependencies=[Depends(get_current_user)])

WEEKDAY_NAMES = {0: "Пн", 1: "Вт", 2: "Ср", 3: "Чт", 4: "Пт", 5: "Сб", 6: "Вс"}

# F4: подписи applies_to для UI.
APPLIES_TO_LABELS = {
    "all": "Все заказы",
    "dine": "В зале",
    "takeaway": "На вынос",
}


# ── Pydantic-схемы ──────────────────────────────────────────

class ScheduleRuleIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=100)
    day_of_week: Optional[int] = Field(
        default=None,
        ge=0, le=6,
        description="0=Пн … 6=Вс. null = любой день недели."
    )
    start_time: str = Field(
        ...,
        description="Время начала в формате HH:MM или HH:MM:SS",
        examples=["18:00", "08:30"]
    )
    end_time: str = Field(
        ...,
        description="Время конца (исключающее). Если < start — интервал пересекает полночь.",
        examples=["23:00", "14:00"]
    )
    percent: float = Field(..., ge=0, le=100)
    priority: int = Field(default=0, ge=0)
    is_active: bool = True
    # F4: к каким заказам применять правило.
    applies_to: str = Field(
        default=DEFAULT_APPLIES_TO,
        description='К каким заказам применять: "all" | "dine" | "takeaway"',
    )

    @field_validator("start_time", "end_time")
    @classmethod
    def _parse_time(cls, v: str) -> str:
        """Валидирует и нормализует строку времени → HH:MM:SS."""
        v = v.strip()
        parts = v.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"Время должно быть в формате HH:MM или HH:MM:SS, получено: {v!r}")
        try:
            h, m = int(parts[0]), int(parts[1])
            s = int(parts[2]) if len(parts) == 3 else 0
            t = time(h, m, s)
            return t.strftime("%H:%M:%S")
        except (ValueError, TypeError):
            raise ValueError(f"Некорректное время: {v!r}")

    @field_validator("applies_to")
    @classmethod
    def _normalize_applies_to(cls, v: str) -> str:
        """Приводит к допустимому значению; неизвестное → 'all'."""
        nv = (v or DEFAULT_APPLIES_TO).strip().lower()
        if nv not in VALID_APPLIES_TO:
            return DEFAULT_APPLIES_TO
        return nv


class ScheduleRuleOut(BaseModel):
    id: int
    name: Optional[str]
    day_of_week: Optional[int]
    day_of_week_label: Optional[str]  # "Пн", "Пт", None=Каждый день
    start_time: str
    end_time: str
    percent: float
    priority: int
    is_active: bool
    applies_to: str
    applies_to_label: str

    class Config:
        from_attributes = True


def _serialize(rule: ServiceFeeSchedule) -> dict:
    applies_to = (getattr(rule, "applies_to", None) or DEFAULT_APPLIES_TO).strip().lower()
    if applies_to not in VALID_APPLIES_TO:
        applies_to = DEFAULT_APPLIES_TO
    return {
        "id": rule.id,
        "name": rule.name,
        "day_of_week": rule.day_of_week,
        "day_of_week_label": WEEKDAY_NAMES.get(rule.day_of_week) if rule.day_of_week is not None else None,
        "start_time": str(rule.start_time),
        "end_time": str(rule.end_time),
        "percent": float(rule.percent),
        "priority": rule.priority,
        "is_active": rule.is_active,
        "applies_to": applies_to,
        "applies_to_label": APPLIES_TO_LABELS.get(applies_to, APPLIES_TO_LABELS[DEFAULT_APPLIES_TO]),
    }


# ── Эндпоинты ───────────────────────────────────────────────

@router.get("", response_model=List[dict])
def list_rules(db: Session = Depends(get_db)):
    """Все правила расписания, отсортированные по приоритету (убывание) и id."""
    rules = (
        db.query(ServiceFeeSchedule)
        .order_by(ServiceFeeSchedule.priority.desc(), ServiceFeeSchedule.id.asc())
        .all()
    )
    return [_serialize(r) for r in rules]


@router.get("/active", response_model=List[dict])
def list_active_rules(db: Session = Depends(get_db)):
    """Только активные правила — для UI-превью текущего процента."""
    rules = (
        db.query(ServiceFeeSchedule)
        .filter(ServiceFeeSchedule.is_active == True)
        .order_by(ServiceFeeSchedule.priority.desc(), ServiceFeeSchedule.id.asc())
        .all()
    )
    return [_serialize(r) for r in rules]


@router.get("/resolve")
def resolve_current_percent(
    order_type: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Возвращает актуальный процент сервисного сбора с учётом расписания.

    Клиенты (Desktop/POS) вызывают этот эндпоинт вместо локального
    расчёта по ``service_fee_percent``, чтобы расписание работало.
    """
    from services.service_fee import load_config, resolve_percent_for

    cfg = load_config(db)
    percent = resolve_percent_for(db, order_type=order_type) if cfg.enabled else 0.0
    return {
        "enabled": cfg.enabled,
        "percent": round(percent, 2),
        "mode": cfg.mode,
    }


@router.post("", response_model=dict)
def create_rule(
    data: ScheduleRuleIn,
    db: Session = Depends(get_db),
    user=Depends(require_manager_or_admin),
):
    """Создать новое правило расписания сервисного сбора."""
    rule = ServiceFeeSchedule(
        name=data.name,
        day_of_week=data.day_of_week,
        start_time=_str_to_time(data.start_time),
        end_time=_str_to_time(data.end_time),
        percent=data.percent,
        priority=data.priority,
        is_active=data.is_active,
        applies_to=data.applies_to,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    log.info(
        "SF расписание создано: id=%d, %s %s–%s %.1f%% [%s]",
        rule.id,
        WEEKDAY_NAMES.get(rule.day_of_week, "Каждый день"),
        data.start_time, data.end_time, data.percent, data.applies_to,
    )
    return _serialize(rule)


@router.put("/{rule_id}", response_model=dict)
def update_rule(
    rule_id: int,
    data: ScheduleRuleIn,
    db: Session = Depends(get_db),
    user=Depends(require_manager_or_admin),
):
    """Обновить правило расписания."""
    rule = db.query(ServiceFeeSchedule).filter(ServiceFeeSchedule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    rule.name = data.name
    rule.day_of_week = data.day_of_week
    rule.start_time = _str_to_time(data.start_time)
    rule.end_time = _str_to_time(data.end_time)
    rule.percent = data.percent
    rule.priority = data.priority
    rule.is_active = data.is_active
    rule.applies_to = data.applies_to
    db.commit()
    db.refresh(rule)
    log.info("SF расписание обновлено: id=%d [%s]", rule.id, data.applies_to)
    return _serialize(rule)


@router.delete("/{rule_id}")
def delete_rule(
    rule_id: int,
    db: Session = Depends(get_db),
    user=Depends(require_manager_or_admin),
):
    """Удалить правило расписания."""
    rule = db.query(ServiceFeeSchedule).filter(ServiceFeeSchedule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Правило не найдено")
    db.delete(rule)
    db.commit()
    log.info("SF расписание удалено: id=%d", rule_id)
    return {"ok": True}


@router.get("/has-any")
def has_any_active_rule(db: Session = Depends(get_db)):
    """True, если есть хотя бы одно активное правило."""
    exists = db.query(ServiceFeeSchedule.id).filter(
        ServiceFeeSchedule.is_active.is_(True)
    ).first() is not None
    return {"has_active_rule": exists}


# ── Хелпер ──────────────────────────────────────────────────

def _str_to_time(s: str) -> time:
    """Преобразует строку HH:MM:SS → time (уже провалидированную pydantic)."""
    parts = s.split(":")
    return time(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0)
