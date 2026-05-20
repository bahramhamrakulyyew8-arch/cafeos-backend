"""
Oguzon — Роутер акций и скидок
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional
from datetime import date

from database import get_db
from models import Promotion, MenuItem
from routers.auth import (
    get_current_user,
    require_manager_or_admin,
    require_effective_permission,
    require_permission
)
from models import User

router = APIRouter(dependencies=[Depends(get_current_user)])

DAYS_RU = {0: "Пн", 1: "Вт", 2: "Ср", 3: "Чт", 4: "Пт", 5: "Сб", 6: "Вс"}
TYPE_NAMES = {"discount": "Скидка", "amount_discount": "Скидка от суммы", "buy_n_get": "Купи N — подарок"}


class PromoCreate(BaseModel):
    name: str
    promo_type: str = "discount"
    percent: float = Field(default=0, ge=0, le=100)
    amount: float = Field(default=0, ge=0)
    days: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    apply_to: str = "all"
    category_key: Optional[str] = None
    menu_item_id: Optional[int] = None
    min_amount: float = Field(default=0, ge=0)
    birthday: bool = False
    order_for: str = "both"
    buy_qty: int = 0
    gift_item_id: Optional[int] = None


class PromoUpdate(PromoCreate):
    name: Optional[str] = None
    is_active: Optional[bool] = None


def promo_to_dict(p: Promotion, db: Session) -> dict:
    item_name = None
    if p.menu_item_id:
        item = db.query(MenuItem).filter(MenuItem.id == p.menu_item_id).first()
        if item:
            item_name = item.name_ru

    gift_name = None
    if p.gift_item_id:
        gift = db.query(MenuItem).filter(MenuItem.id == p.gift_item_id).first()
        if gift:
            gift_name = gift.name_ru

    days_list = [int(x) for x in p.days.split(",") if x.strip()] if p.days else []

    return {
        "id": p.id,
        "name": p.name,
        "promo_type": p.promo_type,
        "type_name": TYPE_NAMES.get(p.promo_type, p.promo_type),
        "percent": p.percent,
        "amount": p.amount or 0,
        "days": p.days,
        "days_names": [DAYS_RU.get(x, "?") for x in days_list],
        "date_from": p.date_from,
        "date_to": p.date_to,
        "apply_to": p.apply_to,
        "category_key": p.category_key,
        "menu_item_id": p.menu_item_id,
        "menu_item_name": item_name,
        "min_amount": p.min_amount,
        "birthday": p.birthday,
        "order_for": p.order_for or "both",
        "buy_qty": p.buy_qty,
        "gift_item_id": p.gift_item_id,
        "gift_name": gift_name,
        "is_active": p.is_active,
    }


@router.get("/")
def get_promotions(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("promotions"))  # <-- добавлена проверка
):
    promos = db.query(Promotion).filter(Promotion.is_active == True).order_by(Promotion.id).all()
    return {"promotions": [promo_to_dict(p, db) for p in promos]}


@router.get("/active-today")
def get_active_today(
    is_birthday: bool = False,
    order_total: float = 0,
    order_type: str = "dine",
    db: Session = Depends(get_db)
):
    """Акции активные сегодня с учётом условий"""
    today = date.today()
    today_wd = str(today.weekday())
    today_str = today.isoformat()

    promos = db.query(Promotion).filter(Promotion.is_active == True).all()
    result = []

    for p in promos:
        # Проверка дня недели
        if p.days:
            if today_wd not in [x.strip() for x in p.days.split(",")]:
                continue

        # Проверка даты
        if p.date_from and today_str < p.date_from:
            continue
        if p.date_to and today_str > p.date_to:
            continue

        # Проверка дня рождения
        if p.birthday and not is_birthday:
            continue

        # Проверка мин. суммы
        if p.min_amount > 0 and order_total < p.min_amount:
            continue

        # Проверка типа заказа (в зале / на вынос)
        pfor = p.order_for or "both"
        if pfor != "both" and pfor != order_type:
            continue

        result.append(promo_to_dict(p, db))

    return {"promotions": result}


@router.post("/")
async def create_promo(
    request: Request,
    data: PromoCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("promotions"))
):
    p = Promotion(**data.dict())
    db.add(p)
    db.commit()
    db.refresh(p)
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "promotions_changed"})
    return promo_to_dict(p, db)


@router.put("/{promo_id}")
async def update_promo(
    request: Request,
    promo_id: int,
    data: PromoUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("promotions"))
):
    p = db.query(Promotion).filter(Promotion.id == promo_id).first()
    if not p:
        raise HTTPException(404, "Акция не найдена")
    for field, val in data.dict(exclude_unset=True).items():
        setattr(p, field, val)
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "promotions_changed"})
    return promo_to_dict(p, db)


@router.delete("/{promo_id}")
async def delete_promo(
    request: Request,
    promo_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("promotions"))
):
    p = db.query(Promotion).filter(Promotion.id == promo_id).first()
    if not p:
        raise HTTPException(404, "Акция не найдена")
    p.is_active = False
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "promotions_changed"})
    return {"success": True}


# ============================================================
# РАСЧЁТ СКИДОК И АКЦИЙ (единая точка для всех клиентов)
# ============================================================

class CalcItem(BaseModel):
    menu_item_id: int
    # Дробные количества допустимы: например, 2.5 порции (вес/литры).
    # До F5 здесь был ``int`` — при отправке OrderItem с дробным
    # quantity (2.5 кг и т.п.) валидация падала с
    # "Input should be a valid integer", из-за чего сервер не считал
    # скидки на заказ. Скидки в самом расчёте — арифметические,
    # дробные значения не ломают логику.
    quantity: float
    price: float
    category: Optional[str] = None


class CalcRequest(BaseModel):
    items: list[CalcItem]
    is_birthday: bool = False
    order_type: str = "dine"
    promotion_ids: Optional[list[int]] = None  # если None - применяем все подходящие


def _item_best_discount(item: CalcItem, promos: list) -> tuple[float, Optional[int]]:
    """Лучшая скидка для позиции. Возвращает (discount_sum, promo_id)."""
    best_disc = 0.0
    best_id = None
    line_total = item.quantity * item.price
    for p in promos:
        pt = p.promo_type
        if pt not in ("discount", "amount_discount"):
            continue
        apply = p.apply_to or "all"
        match = (
            apply == "all"
            or (apply == "category" and p.category_key == item.category)
            or (apply == "item" and p.menu_item_id == item.menu_item_id)
        )
        if not match:
            continue
        if pt == "amount_discount":
            disc = min(p.amount or 0, line_total)
        else:
            pct = p.percent or 0
            disc = line_total * pct / 100.0
        if disc > best_disc:
            best_disc = disc
            best_id = p.id
    return best_disc, best_id


def _do_calculate(data: CalcRequest, db: Session) -> dict:
    """Внутренняя функция расчёта скидок (вызывается и из endpoint, и из create_order)."""
    today = date.today()
    today_wd = str(today.weekday())
    today_str = today.isoformat()

    q = db.query(Promotion).filter(Promotion.is_active == True)
    if data.promotion_ids is not None:
        if len(data.promotion_ids) == 0:
            all_promos = []
        else:
            all_promos = q.filter(Promotion.id.in_(data.promotion_ids)).all()
    else:
        all_promos = q.all()

    subtotal = sum(i.quantity * i.price for i in data.items)

    applicable = []
    for p in all_promos:
        if p.days and today_wd not in [x.strip() for x in p.days.split(",")]:
            continue
        if p.date_from and today_str < p.date_from:
            continue
        if p.date_to and today_str > p.date_to:
            continue
        if p.birthday and not data.is_birthday:
            continue
        pfor = p.order_for or "both"
        if pfor != "both" and pfor != data.order_type:
            continue
        if (p.min_amount or 0) > 0 and subtotal < p.min_amount:
            continue
        applicable.append(p)

    total_discount = 0.0
    applied_ids = set()
    item_discounts = []
    for it in data.items:
        disc, pid = _item_best_discount(it, applicable)
        total_discount += disc
        if pid:
            applied_ids.add(pid)
        line_total = it.quantity * it.price
        pct = (disc / line_total * 100.0) if line_total else 0
        item_discounts.append({
            "menu_item_id": it.menu_item_id,
            "discount_pct": round(pct, 2),
            "discount_amount": round(disc, 2),
            "promo_id": pid,
        })

    gifts = []
    for p in applicable:
        if p.promo_type != "buy_n_get" or not p.gift_item_id:
            continue
        buy_n = max(p.buy_qty or 1, 1)
        target = p.menu_item_id
        cat = p.category_key
        triggered = False
        for it in data.items:
            if target and it.menu_item_id == target and it.quantity >= buy_n:
                triggered = True; break
            if cat and (it.category == cat) and it.quantity >= buy_n:
                triggered = True; break
            if not target and not cat and it.quantity >= buy_n:
                triggered = True; break
        if triggered:
            gift_item = db.query(MenuItem).filter(MenuItem.id == p.gift_item_id).first()
            gifts.append({
                "promo_id": p.id, "promo_name": p.name,
                "gift_item_id": p.gift_item_id,
                "gift_name": gift_item.name_ru if gift_item else "?",
                "buy_qty": buy_n,
            })
            applied_ids.add(p.id)

    return {
        "subtotal": round(subtotal, 2),
        "total_discount": round(total_discount, 2),
        "after_discount": round(subtotal - total_discount, 2),
        "item_discounts": item_discounts,
        "gifts": gifts,
        "applied_promotion_ids": sorted(applied_ids),
    }


@router.post("/calculate")
def calculate_order(
    data: CalcRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)
):
    """Рассчитать скидки и подарки для заказа."""
    return _do_calculate(data, db)
