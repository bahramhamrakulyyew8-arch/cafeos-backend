"""
Oguzon — Роутер Калькуляции (Рецепты блюд)
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import List, Optional

from database import get_db
from models import MenuItem, Recipe, RecipeIngredient, StockItem, PortionProduct, PortionVariant
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission  # <-- новый импорт
)
from models import User
from services.units import UNIT_TO_BASE, convert_qty

import logging
log = logging.getLogger("oguzon.calc")

router = APIRouter(dependencies=[Depends(get_current_user)])


class RecipeIngredientIn(BaseModel):
    stock_item_id: int
    quantity: float = Field(..., gt=0)
    unit: Optional[str] = None


class RecipeCreate(BaseModel):
    markup_pct: float = 30.0
    ingredients: List[RecipeIngredientIn] = []


def _unit_family(unit: str | None) -> str:
    """Семейство единиц: weight/volume/piece. None — неизвестно."""
    u = (unit or "").strip().lower()
    info = UNIT_TO_BASE.get(u)
    if not info:
        return "unknown"
    category = info[0]
    if category == "mass":
        return "weight"
    if category == "volume":
        return "volume"
    if category == "count":
        return "piece"
    return "unknown"


def calc_ingredient_cost(quantity: float, recipe_unit: str, stock_unit: str, price_per_unit: float) -> float:
    """Рассчитывает стоимость ингредиента с учётом единиц рецепта и склада.

    Использует общий модуль конвертации (services.units), чтобы
    поддерживать все единицы (мг, гр., кило, литр, порц. и т.д.)
    и гарантировать совпадение с COGS-расчётом в orders.py.
    """
    converted = convert_qty(quantity, recipe_unit, stock_unit)
    if converted is None:
        return quantity * price_per_unit
    return converted * price_per_unit


@router.get("/menu/{item_id}/recipe")
def get_recipe(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("calc_view"))  # <-- добавлена проверка
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        return {"recipe": None}

    ingredients_data = []
    total_cost = 0.0

    for ing in recipe.ingredients:
        stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
        if not stock:
            continue

        stock_unit  = stock.unit or "г"
        recipe_unit = ing.unit or stock_unit

        cost = calc_ingredient_cost(
            quantity=ing.quantity,
            recipe_unit=recipe_unit,
            stock_unit=stock_unit,
            price_per_unit=stock.price_per_unit,
        )

        total_cost += cost

        ingredients_data.append({
            "id": ing.id,
            "stock_item_id": ing.stock_item_id,
            "name": stock.name,
            "quantity": ing.quantity,
            "unit": recipe_unit,
            "price_per_unit": stock.price_per_unit,
            "cost": round(cost, 2)
        })

    return {
        "recipe": {
            "id": recipe.id,
            "markup_pct": recipe.markup_pct,
            "ingredients": ingredients_data,
            "cost": round(total_cost, 2)
        }
    }


@router.post("/menu/{item_id}/recipe")
async def save_recipe(
    item_id: int,
    data: RecipeCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("calc"))
):
    menu_item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not menu_item:
        raise HTTPException(404, "Блюдо не найдено")

    # Валидация совместимости единиц (см. UX-фикс #5):
    # если у ингредиента рецепта единица "г", а на складе "шт" — списание
    # пойдёт в пустоту. Раньше сохранение проходило молча, теперь — 400.
    # Если клиент не прислал unit для ингредиента — заимствуем из склада,
    # это как раз корректное поведение (без молчаливого «г»-дефолта в orders.py).
    bad_units: list[str] = []
    for ing_data in data.ingredients:
        stock = db.query(StockItem).filter(StockItem.id == ing_data.stock_item_id).first()
        if not stock:
            raise HTTPException(400, f"Ингредиент со склада id={ing_data.stock_item_id} не найден")
        if not (ing_data.unit and ing_data.unit.strip()):
            ing_data.unit = stock.unit
            continue
        rfam = _unit_family(ing_data.unit)
        sfam = _unit_family(stock.unit)
        # unknown с любой стороны не блокируем — редкие пользовательские единицы
        if rfam != "unknown" and sfam != "unknown" and rfam != sfam:
            bad_units.append(
                f"«{stock.name}»: рецепт «{ing_data.unit}», на складе «{stock.unit}»"
            )
    if bad_units:
        raise HTTPException(
            400,
            "Несовместимые единицы у ингредиентов: " + "; ".join(bad_units)
            + ". Приведите единицы рецепта к единицам склада или измените единицу склада."
        )

    # Взаимная блокировка: нельзя создать рецепт, если блюдо уже привязано к варианту порции
    existing_variant = db.query(PortionVariant).filter(
        PortionVariant.menu_item_id == item_id,
        PortionVariant.is_active == True,
    ).first()
    if existing_variant:
        raise HTTPException(
            409,
            f"Это блюдо уже продаётся как вариант порционного товара "
            f"«{existing_variant.product.name}». Сначала удалите вариант "
            f"(Порции → этот товар → раздел «Варианты»), потом можно "
            f"создать калькуляцию."
        )

    existing = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if existing:
        db.query(RecipeIngredient).filter(RecipeIngredient.recipe_id == existing.id).delete()
        db.delete(existing)
        db.flush()

    new_recipe = Recipe(menu_item_id=item_id, markup_pct=data.markup_pct)
    db.add(new_recipe)
    db.flush()

    for ing_data in data.ingredients:
        new_ing = RecipeIngredient(
            recipe_id=new_recipe.id,
            stock_item_id=ing_data.stock_item_id,
            quantity=ing_data.quantity,
            unit=ing_data.unit
        )
        db.add(new_ing)
    db.commit()
    log.info("[recipe] save recipe for menu_item=%d (%d ingredients, user=%s)",
             item_id, len(data.ingredients), user.username)
    result = {"success": True}
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed"})
    except Exception:
        pass
    return result


class BulkRecipeRequest(BaseModel):
    item_ids: List[int]


@router.post("/recipes-bulk")
def get_recipes_bulk(
    data: BulkRecipeRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("calc_view"))
):
    """P057: пакетный запрос рецептов для calc_screen (1 запрос вместо N)."""
    result = {}
    recipes = db.query(Recipe).filter(Recipe.menu_item_id.in_(data.item_ids)).all()
    recipe_map = {r.menu_item_id: r for r in recipes}

    for item_id in data.item_ids:
        recipe = recipe_map.get(item_id)
        if not recipe:
            result[str(item_id)] = None
            continue

        ingredients_data = []
        total_cost = 0.0
        for ing in recipe.ingredients:
            stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
            if not stock:
                continue
            stock_unit = stock.unit or "г"
            recipe_unit = ing.unit or stock_unit
            cost = calc_ingredient_cost(
                quantity=ing.quantity,
                recipe_unit=recipe_unit,
                stock_unit=stock_unit,
                price_per_unit=stock.price_per_unit,
            )
            total_cost += cost
            ingredients_data.append({
                "id": ing.id,
                "stock_item_id": ing.stock_item_id,
                "name": stock.name,
                "quantity": ing.quantity,
                "unit": recipe_unit,
                "price_per_unit": stock.price_per_unit,
                "cost": round(cost, 2),
            })
        result[str(item_id)] = {
            "id": recipe.id,
            "markup_pct": recipe.markup_pct,
            "ingredients": ingredients_data,
            "cost": round(total_cost, 2),
        }
    return {"recipes": result}


@router.delete("/menu/{item_id}/recipe")
async def delete_recipe(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("calc"))
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        raise HTTPException(404, "Рецепт не найден")
    db.delete(recipe)
    db.commit()
    log.info("[recipe] delete recipe for menu_item=%d (user=%s)", item_id, user.username)
    try:
        ws = request.app.state.ws_manager
        await ws.broadcast({"event": "stock_changed"})
    except Exception:
        pass
    return {"success": True}