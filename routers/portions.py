"""
Oguzon — Роутер порционных товаров (готовые продукты)

Порционные товары — это готовые продукты (кола, пиво, пельмени),
учёт которых ведётся не через калькуляцию (Recipe → StockItem),
а напрямую: приход → остаток → автосписание при продаже.

Задача 1: один физический запас → N вариантов продажи (PortionVariant).
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Query
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func as sqlfunc
from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime, date

from database import get_db
from models import (
    PortionProduct, PortionReceipt, PortionWriteOff, PortionVariant,
    User, MenuItem, Recipe, OrderItem,
)
from routers.auth import get_current_user, require_permission, require_effective_permission
from services.units import to_base, same_group, normalize_unit, UNIT_TO_BASE

import logging

log = logging.getLogger("oguzon.portions")


def _validate_portion_units(stock_unit: str, portion_unit: str) -> Optional[str]:
    """Проверяет валидность и совместимость единиц порции.

    Возвращает текст ошибки или ``None`` если всё ОК.
    """
    su = normalize_unit(stock_unit)
    pu = normalize_unit(portion_unit)
    if not su:
        return "Не задана единица хранения (stock_unit)."
    if not pu:
        return "Не задана единица порции (portion_unit)."
    su_known = su in UNIT_TO_BASE
    pu_known = pu in UNIT_TO_BASE
    if su_known and pu_known and not same_group(su, pu):
        su_group = UNIT_TO_BASE[su][0]
        pu_group = UNIT_TO_BASE[pu][0]
        return (
            f"Единица хранения «{stock_unit}» ({su_group}) и единица порции "
            f"«{portion_unit}» ({pu_group}) из разных групп. "
            "Приведите единицы к одной группе (масса/объём/штуки)."
        )
    return None

router = APIRouter(dependencies=[Depends(get_current_user)])


# ─── Расчёт порций / маржи с учётом единиц измерения (B2, D9) ─────

def _portion_metrics(p: "PortionProduct") -> dict:
    """Возвращает словарь {portions_available, margin_per_portion, warning}.

    Все три ключа всегда присутствуют. ``warning`` ∈ {None,
    "unit_group_mismatch", "invalid_portion_size"}.
    """
    portion_size = float(p.portion_size or 0)
    stock_qty = float(p.stock_quantity or 0)
    sell_price = float(p.sell_price or 0)
    cost_price = float(p.cost_price or 0)

    stock_unit = (p.stock_unit or "").strip()
    portion_unit_raw = (p.portion_unit or "").strip()
    if not portion_unit_raw:
        return {
            "portions_available": None,
            "margin_per_portion": None,
            "warning": "portion_unit_missing",
        }
    portion_unit = portion_unit_raw

    if portion_size <= 0:
        return {
            "portions_available": 0.0,
            "margin_per_portion": 0.0,
            "warning": "invalid_portion_size",
        }

    try:
        stock_qty_base, stock_group = to_base(stock_qty, stock_unit)
        portion_size_base, portion_group = to_base(portion_size, portion_unit)
    except KeyError:
        if normalize_unit(stock_unit) == normalize_unit(portion_unit):
            portions = round(stock_qty / portion_size, 2)
            margin = round(sell_price - cost_price * portion_size, 2)
            return {
                "portions_available": portions,
                "margin_per_portion": margin,
                "warning": None,
            }
        return {
            "portions_available": None,
            "margin_per_portion": None,
            "warning": "unit_group_mismatch",
        }

    if stock_group != portion_group:
        return {
            "portions_available": None,
            "margin_per_portion": None,
            "warning": "unit_group_mismatch",
        }

    portions = round(stock_qty_base / portion_size_base, 2) if portion_size_base > 0 else 0.0
    factor_stock, _g = to_base(1.0, stock_unit)
    cost_per_base = cost_price / factor_stock
    portion_cost = cost_per_base * portion_size_base
    margin = round(sell_price - portion_cost, 2)

    return {
        "portions_available": portions,
        "margin_per_portion": margin,
        "warning": None,
    }


def _variant_metrics(v: "PortionVariant", product: "PortionProduct") -> dict:
    """Расчёт метрик для варианта продажи: portions_available, margin, warning."""
    portion_size = float(v.portion_size or 0)
    stock_qty = float(product.stock_quantity or 0)
    sell_price = float(v.sell_price or 0)
    cost_price = float(product.cost_price or 0)

    stock_unit = (product.stock_unit or "").strip()
    portion_unit_raw = (v.portion_unit or "").strip()
    if not portion_unit_raw:
        return {"portions_available": None, "margin": None, "warning": "portion_unit_missing"}
    portion_unit = portion_unit_raw

    if portion_size <= 0:
        return {"portions_available": 0.0, "margin": 0.0, "warning": "invalid_portion_size"}

    try:
        stock_qty_base, stock_group = to_base(stock_qty, stock_unit)
        portion_size_base, portion_group = to_base(portion_size, portion_unit)
    except KeyError:
        if normalize_unit(stock_unit) == normalize_unit(portion_unit):
            portions = round(stock_qty / portion_size, 2)
            factor_stock = 1.0
            cost_per_base = cost_price
            portion_cost = cost_per_base * portion_size
            margin = round(sell_price - portion_cost, 2)
            return {"portions_available": portions, "margin": margin, "warning": None}
        return {"portions_available": None, "margin": None, "warning": "unit_group_mismatch"}

    if stock_group != portion_group:
        return {"portions_available": None, "margin": None, "warning": "unit_group_mismatch"}

    portions = round(stock_qty_base / portion_size_base, 2) if portion_size_base > 0 else 0.0
    factor_stock, _g = to_base(1.0, stock_unit)
    cost_per_base = cost_price / factor_stock
    portion_cost = cost_per_base * portion_size_base
    margin = round(sell_price - portion_cost, 2)

    return {"portions_available": portions, "margin": margin, "warning": None}


# ─── Pydantic-схемы ──────────────────────────────────────────

class PortionProductCreate(BaseModel):
    """Схема создания запаса. Поля порции ниже deprecated и нужны только старым клиентам."""

    name: str = Field(..., min_length=1, max_length=200)
    category: str = Field(default="other", max_length=50)
    stock_unit: str = Field(default="шт", max_length=20)
    stock_quantity: float = Field(default=0.0, ge=0)
    cost_price: float = Field(default=0.0, ge=0)
    min_quantity: float = Field(default=0.0, ge=0)
    # Deprecated — для обратной совместимости со старыми клиентами
    portion_size: Optional[float] = Field(default=1.0, gt=0, description="Deprecated: используйте варианты продажи")
    portion_unit: Optional[str] = Field(default="шт", max_length=20, description="Deprecated: используйте варианты продажи")
    sell_price: Optional[float] = Field(default=0.0, ge=0, description="Deprecated: используйте варианты продажи")
    menu_item_id: Optional[int] = None


class PortionProductUpdate(BaseModel):
    """Схема обновления запаса. Поля порции deprecated и игнорируются у товаров с вариантами."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    category: Optional[str] = Field(default=None, max_length=50)
    stock_unit: Optional[str] = Field(default=None, max_length=20)
    cost_price: Optional[float] = Field(default=None, ge=0)
    min_quantity: Optional[float] = Field(default=None, ge=0)
    is_active: Optional[bool] = None
    # Deprecated — для обратной совместимости
    portion_size: Optional[float] = Field(default=None, gt=0, description="Deprecated: используйте варианты продажи")
    portion_unit: Optional[str] = Field(default=None, max_length=20, description="Deprecated: используйте варианты продажи")
    sell_price: Optional[float] = Field(default=None, ge=0, description="Deprecated: используйте варианты продажи")
    menu_item_id: Optional[int] = None


class PortionVariantIn(BaseModel):
    menu_item_id: int
    portion_size: float = Field(..., gt=0)
    portion_unit: str = Field(..., max_length=20)
    sell_price: float = Field(..., ge=0)
    is_active: bool = True


class PortionReceiptCreate(BaseModel):
    product_id: int
    quantity: float = Field(..., gt=0)
    cost_price: Optional[float] = Field(default=None, ge=0)
    supplier: Optional[str] = Field(default=None, max_length=200)
    note: Optional[str] = Field(default=None, max_length=1000)


class PortionAdjustCreate(BaseModel):
    """Ручная коррекция остатка после инвентаризации."""
    new_quantity: float = Field(..., ge=0)
    reason: str = Field(..., min_length=1, max_length=500)


# ─── Хелперы сериализации ────────────────────────────────────

def _serialize_variant(v: PortionVariant, product: PortionProduct) -> dict:
    metrics = _variant_metrics(v, product)
    result = {
        "id": v.id,
        "product_id": v.product_id,
        "menu_item_id": v.menu_item_id,
        "menu_item_name": v.menu_item.name_ru if v.menu_item else None,
        "portion_size": v.portion_size,
        "portion_unit": v.portion_unit,
        "sell_price": v.sell_price,
        "is_active": v.is_active,
        "portions_available": metrics["portions_available"],
        "margin": metrics["margin"],
    }
    if metrics["warning"]:
        result["warning"] = metrics["warning"]
    return result


def _serialize_product(p: PortionProduct, db: Session = None) -> dict:
    metrics = _portion_metrics(p)

    # Сериализация вариантов
    variants_data = []
    if hasattr(p, 'variants') and p.variants:
        for v in p.variants:
            variants_data.append(_serialize_variant(v, p))

    has_variants = bool(variants_data)
    if has_variants:
        portions_available_value = None
        margin_per_portion_value = None
        parent_warning = None
    else:
        portions_available_value = metrics["portions_available"]
        margin_per_portion_value = metrics["margin_per_portion"]
        parent_warning = metrics["warning"]

    result = {
        "id": p.id,
        "name": p.name,
        "category": p.category,
        "stock_unit": p.stock_unit,
        "stock_quantity": p.stock_quantity,
        # deprecated — оставляем для обратной совместимости
        "portion_size": p.portion_size,
        "portion_unit": p.portion_unit,
        "cost_price": p.cost_price,
        "sell_price": p.sell_price,
        "menu_item_id": p.menu_item_id,
        "menu_item_name": p.menu_item.name_ru if p.menu_item else None,
        "min_quantity": p.min_quantity,
        "is_active": p.is_active,
        "is_low": p.stock_quantity <= p.min_quantity,
        "portions_available": portions_available_value,
        "margin_per_portion": margin_per_portion_value,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "variants": variants_data,
    }
    if parent_warning:
        result["warning"] = parent_warning
    if db and p.menu_item_id:
        has_recipe = db.query(Recipe).filter(
            Recipe.menu_item_id == p.menu_item_id
        ).first() is not None
        result["has_recipe"] = has_recipe
    return result


# ─── Эндпоинты CRUD продуктов ────────────────────────────────

@router.get("/")
def get_portions(
    include_archived: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view")),
):
    q = db.query(PortionProduct).options(
        joinedload(PortionProduct.variants).joinedload(PortionVariant.menu_item)
    )
    if not include_archived:
        q = q.filter(PortionProduct.is_active == True)
    products = q.order_by(PortionProduct.name).all()
    return {"items": [_serialize_product(p, db) for p in products]}


@router.get("/report/summary")
def get_portions_report(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view")),
):
    """Сводка по порционным товарам: остатки, наценка, доступные порции."""
    products = (
        db.query(PortionProduct)
        .filter(PortionProduct.is_active == True)
        .options(joinedload(PortionProduct.variants).joinedload(PortionVariant.menu_item))
        .all()
    )
    items = []
    total_stock_value = 0.0
    total_sell_value = 0.0

    def _product_row(p: PortionProduct) -> dict:
        metrics = _portion_metrics(p)

        # Сериализация вариантов
        variants_data = []
        if hasattr(p, 'variants') and p.variants:
            for v in p.variants:
                variants_data.append(_serialize_variant(v, p))

        has_variants = bool(variants_data)
        portions = None if has_variants else metrics["portions_available"]
        margin = None if has_variants else metrics["margin_per_portion"]
        parent_warning = None if has_variants else metrics["warning"]
        stock_value = round(p.stock_quantity * (p.cost_price or 0), 2)
        sell_value = round((portions or 0) * (p.sell_price or 0), 2) if portions is not None else 0.0

        row = {
            "id": p.id,
            "name": p.name,
            "category": p.category,
            "stock_quantity": p.stock_quantity,
            "stock_unit": p.stock_unit,
            "portions_available": portions,
            "portion_unit": p.portion_unit,
            "cost_price": p.cost_price,
            "sell_price": p.sell_price,
            "margin_per_portion": margin,
            "stock_value": stock_value,
            "sell_value": sell_value,
            "is_low": p.stock_quantity <= p.min_quantity,
            "is_active": p.is_active,
            "variants": variants_data,
        }
        if parent_warning:
            row["warning"] = parent_warning
        return row

    for p in products:
        row = _product_row(p)
        total_stock_value += row["stock_value"]
        total_sell_value += row["sell_value"]
        items.append(row)

    inactive_with_stock = (
        db.query(PortionProduct)
        .filter(
            PortionProduct.is_active == False,
            PortionProduct.stock_quantity > 0,
        )
        .options(joinedload(PortionProduct.variants).joinedload(PortionVariant.menu_item))
        .all()
    )
    inactive_items = [_product_row(p) for p in inactive_with_stock]
    inactive_stock_value = round(sum(r["stock_value"] for r in inactive_items), 2)

    return {
        "items": items,
        "total_stock_value": round(total_stock_value, 2),
        "total_sell_value": round(total_sell_value, 2),
        "total_potential_margin": round(total_sell_value - total_stock_value, 2),
        "inactive_with_stock": inactive_items,
        "inactive_stock_value": inactive_stock_value,
    }


@router.get("/sales-by-variant")
def sales_by_variant(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view")),
):
    """Отчёт продаж по вариантам: кол-во, выручка, COGS."""
    q = (
        db.query(PortionWriteOff)
        .filter(PortionWriteOff.reason == "sale")
        .options(
            joinedload(PortionWriteOff.variant).joinedload(PortionVariant.menu_item),
            joinedload(PortionWriteOff.portion_product),
            joinedload(PortionWriteOff.order_item),
        )
    )
    if date_from:
        q = q.filter(PortionWriteOff.created_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        q = q.filter(PortionWriteOff.created_at <= datetime.combine(date_to, datetime.max.time()))

    write_offs = q.all()

    # Группировка по variant_id (или product_id если variant_id отсутствует)
    by_variant = {}
    for wo in write_offs:
        key = wo.variant_id or f"product_{wo.portion_product_id}"
        if key not in by_variant:
            variant_name = ""
            product_name = wo.portion_product.name if wo.portion_product else "?"
            if wo.variant and wo.variant.menu_item:
                variant_name = wo.variant.menu_item.name_ru
            elif wo.order_item and wo.order_item.menu_item:
                variant_name = wo.order_item.menu_item.name_ru
            by_variant[key] = {
                "variant_id": wo.variant_id,
                "product_id": wo.portion_product_id,
                "product_name": product_name,
                "variant_name": variant_name,
                "quantity_sold": 0.0,
                "revenue": 0.0,
                "cogs": 0.0,
            }
        entry = by_variant[key]
        entry["quantity_sold"] += wo.quantity
        entry["cogs"] += wo.cost
        # Выручка из order_item
        if wo.order_item:
            item_revenue = (wo.order_item.price or 0) * (wo.quantity / max(wo.order_item.quantity, 1))
            entry["revenue"] += round(item_revenue, 2)

    rows = list(by_variant.values())
    for r in rows:
        r["quantity_sold"] = round(r["quantity_sold"], 4)
        r["cogs"] = round(r["cogs"], 2)
        r["revenue"] = round(r["revenue"], 2)
        r["profit"] = round(r["revenue"] - r["cogs"], 2)

    return {"items": rows}


@router.get("/{product_id}")
def get_portion(
    product_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock_view")),
):
    p = (
        db.query(PortionProduct)
        .options(joinedload(PortionProduct.variants).joinedload(PortionVariant.menu_item))
        .filter(PortionProduct.id == product_id)
        .first()
    )
    if not p:
        raise HTTPException(404, "Порционный товар не найден")
    return _serialize_product(p, db)


@router.post("/")
async def create_portion(
    data: PortionProductCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    # Валидация единиц
    unit_err = _validate_portion_units(data.stock_unit, data.portion_unit)
    if unit_err:
        raise HTTPException(400, unit_err)

    # Нормализация единиц при сохранении
    data.stock_unit = normalize_unit(data.stock_unit) or data.stock_unit
    data.portion_unit = normalize_unit(data.portion_unit) or data.portion_unit

    # Обратная совместимость: если старый клиент шлёт menu_item_id
    if data.menu_item_id is not None:
        mi = db.query(MenuItem).filter(MenuItem.id == data.menu_item_id).first()
        if not mi:
            raise HTTPException(404, "Позиция меню не найдена")
        existing = db.query(PortionProduct).filter(
            PortionProduct.menu_item_id == data.menu_item_id,
            PortionProduct.is_active == True,
        ).first()
        if existing:
            raise HTTPException(
                409,
                f"Позиция меню уже привязана к порционному товару «{existing.name}» (id={existing.id})"
            )
        # Проверка на конфликт с рецептом (задача 2)
        recipe = db.query(Recipe).filter(Recipe.menu_item_id == data.menu_item_id).first()
        if recipe:
            log.warning(
                "[portion] menu_item_id=%d имеет рецепт (recipe.id=%d). "
                "При оплате рецепт будет игнорироваться, списание пойдёт через порцию.",
                data.menu_item_id, recipe.id,
            )

    product = PortionProduct(**data.dict())
    db.add(product)
    db.commit()
    db.refresh(product)

    # Если клиент передал menu_item_id, автоматически создаём вариант
    if data.menu_item_id is not None:
        existing_variant = db.query(PortionVariant).filter(
            PortionVariant.menu_item_id == data.menu_item_id,
            PortionVariant.is_active == True,
        ).first()
        if not existing_variant:
            variant = PortionVariant(
                product_id=product.id,
                menu_item_id=data.menu_item_id,
                portion_size=data.portion_size,
                portion_unit=data.portion_unit,
                sell_price=data.sell_price,
                is_active=True,
            )
            db.add(variant)
            db.commit()

    log.info("[portion] create product '%s' (id=%d, user=%s)", product.name, product.id, user.username)

    result = {"id": product.id, "name": product.name}
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": product.id})
    except Exception:
        pass
    return result


@router.put("/{product_id}")
async def update_portion(
    product_id: int,
    data: PortionProductUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    product = db.query(PortionProduct).filter(PortionProduct.id == product_id).first()
    if not product:
        raise HTTPException(404, "Порционный товар не найден")

    update_data = data.dict(exclude_unset=True)

    has_variants = db.query(PortionVariant).filter(
        PortionVariant.product_id == product_id,
    ).first() is not None
    if has_variants:
        for f in ("portion_size", "portion_unit", "sell_price"):
            if f in update_data:
                log.warning(
                    "[portion] клиент %s прислал %s при наличии вариантов — игнорирую",
                    user.username,
                    f,
                )
                update_data.pop(f, None)

    # Игнорируем menu_item_id от старых клиентов (используем варианты)
    if "menu_item_id" in update_data:
        log.warning("[portion] Клиент прислал menu_item_id при обновлении, игнорируем (используйте варианты)")
        update_data.pop("menu_item_id", None)

    # Валидация единиц
    effective_su = update_data.get("stock_unit", product.stock_unit)
    effective_pu = update_data.get("portion_unit", product.portion_unit)
    unit_err = _validate_portion_units(effective_su, effective_pu)
    if unit_err:
        raise HTTPException(400, unit_err)

    # Нормализация единиц при сохранении
    if "stock_unit" in update_data:
        update_data["stock_unit"] = normalize_unit(update_data["stock_unit"]) or update_data["stock_unit"]
    if "portion_unit" in update_data:
        update_data["portion_unit"] = normalize_unit(update_data["portion_unit"]) or update_data["portion_unit"]

    for field, value in update_data.items():
        setattr(product, field, value)

    db.commit()
    db.refresh(product)

    log.info("[portion] update product '%s' (id=%d, user=%s)", product.name, product.id, user.username)

    result = _serialize_product(product, db)
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": product.id})
    except Exception:
        pass
    return result


@router.delete("/{product_id}")
async def delete_portion(
    product_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    product = db.query(PortionProduct).filter(PortionProduct.id == product_id).first()
    if not product:
        raise HTTPException(404, "Порционный товар не найден")

    has_sales = db.query(PortionWriteOff).filter(
        PortionWriteOff.portion_product_id == product_id
    ).first() is not None
    has_receipts = db.query(PortionReceipt).filter(
        PortionReceipt.product_id == product_id
    ).first() is not None

    if has_sales or has_receipts:
        product.is_active = False
        db.query(PortionVariant).filter(
            PortionVariant.product_id == product_id
        ).update({PortionVariant.is_active: False})
        db.commit()
        log.info("[portion] archive product id=%d (has history, user=%s)", product_id, user.username)
        try:
            ws = request.app.state.ws_manager
            await ws.broadcast({"event": "stock_changed", "portion_product_id": product_id})
        except Exception:
            pass
        return {
            "ok": True,
            "archived": True,
            "message": "Товар не удалён, а архивирован (есть история продаж/приходов). "
                       "Это нужно, чтобы отчёты за прошлые периоды оставались корректными.",
        }

    pid = product.id
    db.delete(product)
    db.commit()

    log.info("[portion] delete product id=%d (user=%s)", pid, user.username)

    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": pid})
    except Exception:
        pass
    return {"ok": True, "archived": False}


# ─── CRUD вариантов ───────────────────────────────────────────

@router.post("/{product_id}/variants")
async def create_variant(
    product_id: int,
    data: PortionVariantIn,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    product = db.query(PortionProduct).filter(PortionProduct.id == product_id).first()
    if not product:
        raise HTTPException(404, "Порционный товар не найден")

    # Проверка menu_item_id
    mi = db.query(MenuItem).filter(MenuItem.id == data.menu_item_id).first()
    if not mi:
        raise HTTPException(404, "Позиция меню не найдена")

    # Уникальность: один menu_item = один вариант
    existing = db.query(PortionVariant).filter(
        PortionVariant.menu_item_id == data.menu_item_id,
        PortionVariant.is_active == True,
    ).first()
    if existing:
        raise HTTPException(
            409,
            f"Позиция меню уже привязана к варианту товара «{existing.product.name}» (вариант id={existing.id})"
        )

    # Проверка конфликта с рецептом (задача 2)
    existing_recipe = db.query(Recipe).filter(Recipe.menu_item_id == data.menu_item_id).first()
    if existing_recipe:
        raise HTTPException(
            409,
            f"У блюда «{mi.name_ru}» уже есть калькуляция (рецепт). "
            f"Сначала удалите рецепт (Калькуляция → выбрать блюдо → удалить), "
            f"потом можно создать вариант порции."
        )

    # Валидация совместимости единиц
    unit_err = _validate_portion_units(product.stock_unit, data.portion_unit)
    if unit_err:
        raise HTTPException(400, unit_err)

    data.portion_unit = normalize_unit(data.portion_unit) or data.portion_unit

    variant = PortionVariant(
        product_id=product_id,
        menu_item_id=data.menu_item_id,
        portion_size=data.portion_size,
        portion_unit=data.portion_unit,
        sell_price=data.sell_price,
        is_active=data.is_active,
    )
    db.add(variant)
    db.commit()
    db.refresh(variant)

    log.info("[portion] create variant id=%d for product '%s' (menu_item=%d, user=%s)",
             variant.id, product.name, data.menu_item_id, user.username)

    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": product_id})
    except Exception:
        pass
    return _serialize_variant(variant, product)


@router.put("/variants/{variant_id}")
async def update_variant(
    variant_id: int,
    data: PortionVariantIn,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    variant = (
        db.query(PortionVariant)
        .options(joinedload(PortionVariant.product))
        .filter(PortionVariant.id == variant_id)
        .first()
    )
    if not variant:
        raise HTTPException(404, "Вариант не найден")

    # Если menu_item_id меняется — проверить уникальность и конфликт с рецептом
    if data.menu_item_id != variant.menu_item_id:
        mi = db.query(MenuItem).filter(MenuItem.id == data.menu_item_id).first()
        if not mi:
            raise HTTPException(404, "Позиция меню не найдена")

        existing = db.query(PortionVariant).filter(
            PortionVariant.menu_item_id == data.menu_item_id,
            PortionVariant.id != variant_id,
            PortionVariant.is_active == True,
        ).first()
        if existing:
            raise HTTPException(
                409,
                f"Позиция меню уже привязана к другому варианту (id={existing.id})"
            )

        existing_recipe = db.query(Recipe).filter(Recipe.menu_item_id == data.menu_item_id).first()
        if existing_recipe:
            raise HTTPException(
                409,
                f"У блюда «{mi.name_ru}» уже есть калькуляция (рецепт). "
                f"Сначала удалите рецепт, потом можно привязать вариант порции."
            )
        variant.menu_item_id = data.menu_item_id

    # Валидация единиц
    unit_err = _validate_portion_units(variant.product.stock_unit, data.portion_unit)
    if unit_err:
        raise HTTPException(400, unit_err)

    variant.portion_size = data.portion_size
    variant.portion_unit = normalize_unit(data.portion_unit) or data.portion_unit
    variant.sell_price = data.sell_price
    variant.is_active = data.is_active

    db.commit()
    db.refresh(variant)

    log.info("[portion] update variant id=%d (user=%s)", variant.id, user.username)

    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": variant.product_id})
    except Exception:
        pass
    return _serialize_variant(variant, variant.product)


@router.delete("/variants/{variant_id}")
async def delete_variant(
    variant_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    variant = db.query(PortionVariant).filter(PortionVariant.id == variant_id).first()
    if not variant:
        raise HTTPException(404, "Вариант не найден")

    product_id = variant.product_id

    has_sales = db.query(PortionWriteOff).filter(
        PortionWriteOff.variant_id == variant_id
    ).first() is not None

    if has_sales:
        variant.is_active = False
        db.commit()
        log.info("[portion] archive variant id=%d (has sales, user=%s)", variant_id, user.username)
        try:
            ws = request.app.state.ws_manager
            await ws.broadcast({"event": "stock_changed", "portion_product_id": product_id})
        except Exception:
            pass
        return {
            "ok": True,
            "archived": True,
            "message": "Вариант не удалён, а архивирован (есть история продаж).",
        }

    db.delete(variant)
    db.commit()

    log.info("[portion] delete variant id=%d (user=%s)", variant_id, user.username)

    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": product_id})
    except Exception:
        pass
    return {"ok": True, "archived": False}


# ─── Приход ───────────────────────────────────────────────────

@router.post("/receipt")
async def add_portion_receipt(
    data: PortionReceiptCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    """Приход порционного товара с пересчётом средневзвешенной себестоимости."""
    product = (
        db.query(PortionProduct)
        .filter(PortionProduct.id == data.product_id)
        .with_for_update()
        .first()
    )
    if not product:
        raise HTTPException(404, "Порционный товар не найден")

    # Средневзвешенная себестоимость (WAC)
    if data.cost_price is not None and data.cost_price > 0:
        old_qty = max(product.stock_quantity, 0)
        old_cost = product.cost_price or 0
        new_total_qty = old_qty + data.quantity
        if new_total_qty > 0:
            product.cost_price = round(
                (old_qty * old_cost + data.quantity * data.cost_price)
                / new_total_qty, 4
            )

    product.stock_quantity += data.quantity

    receipt = PortionReceipt(
        product_id=data.product_id,
        quantity=data.quantity,
        cost_price=data.cost_price,
        supplier=data.supplier,
        note=data.note,
        created_by=user.id,
    )
    db.add(receipt)
    db.commit()
    db.refresh(product)

    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": product.id})
    except Exception:
        pass

    return {
        "id": receipt.id,
        "new_quantity": product.stock_quantity,
        "new_cost_price": product.cost_price,
    }


# ─── Корректировка остатка (инвентаризация) ───────────────────

@router.post("/{product_id}/adjust")
async def adjust_portion_quantity(
    product_id: int,
    data: PortionAdjustCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("stock")),
):
    """Ручная коррекция остатка порционного товара."""
    product = (
        db.query(PortionProduct)
        .filter(PortionProduct.id == product_id)
        .with_for_update()
        .first()
    )
    if not product:
        raise HTTPException(404, "Порционный товар не найден")

    old_qty = product.stock_quantity
    diff = data.new_quantity - old_qty
    product.stock_quantity = data.new_quantity

    wo = PortionWriteOff(
        portion_product_id=product.id,
        quantity=-diff,
        cost=round(abs(diff) * (product.cost_price or 0), 2),
        reason="inventory_adjustment",
        note=data.reason,
        created_by=user.id,
    )
    db.add(wo)
    db.commit()
    db.refresh(product)

    log.info(
        "[portion] adjust %s: %s → %s (diff=%s, reason=%r, user=%s)",
        product.name, old_qty, data.new_quantity, diff, data.reason, user.username,
    )

    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed", "portion_product_id": product.id})
    except Exception:
        pass

    return {
        "ok": True,
        "old_quantity": old_qty,
        "new_quantity": product.stock_quantity,
        "diff": diff,
    }
