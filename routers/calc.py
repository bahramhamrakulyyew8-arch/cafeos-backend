"""
CaféOS — Роутер Калькуляции (Рецепты блюд)
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import List, Optional

from database import get_db
from models import MenuItem, Recipe, RecipeIngredient, StockItem
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission  # <-- новый импорт
)
from models import User

router = APIRouter()


class RecipeIngredientIn(BaseModel):
    stock_item_id: int
    quantity: float
    unit: Optional[str] = None


class RecipeCreate(BaseModel):
    markup_pct: float = 30.0
    ingredients: List[RecipeIngredientIn] = []


_GRAMS = {"г", "g"}
_KG = {"кг", "kg"}
_ML = {"мл", "ml"}
_LITERS = {"л", "l"}
_PIECES = {"шт", "pc", "pcs", "порц", "порция"}


def _unit_family(unit: str | None) -> str:
    """Семейство единиц: weight/volume/piece. None — неизвестно."""
    u = (unit or "").strip().lower()
    if u in _GRAMS or u in _KG:
        return "weight"
    if u in _ML or u in _LITERS:
        return "volume"
    if u in _PIECES:
        return "piece"
    return "unknown"


def calc_ingredient_cost(quantity: float, recipe_unit: str, stock_unit: str, price_per_unit: float) -> float:
    """
    Рассчитывает стоимость ингредиента с учётом единиц рецепта и склада.
    """
    r = recipe_unit.strip().lower()
    s = stock_unit.strip().lower()

    GRAMS   = {"г", "g"}
    KG      = {"кг", "kg"}
    ML      = {"мл", "ml"}
    LITERS  = {"л", "l"}
    PIECES  = {"шт", "pc", "pcs"}

    # Штучные — единица одна, просто умножаем
    if s in PIECES:
        return quantity * price_per_unit

    # Вес: склад кг
    if s in KG:
        if r in GRAMS:
            return (quantity / 1000.0) * price_per_unit
        if r in KG:
            return quantity * price_per_unit

    # Вес: склад г
    if s in GRAMS:
        if r in GRAMS:
            return quantity * price_per_unit
        if r in KG:
            return quantity * 1000.0 * price_per_unit

    # Объём: склад л
    if s in LITERS:
        if r in ML:
            return (quantity / 1000.0) * price_per_unit
        if r in LITERS:
            return quantity * price_per_unit

    # Объём: склад мл
    if s in ML:
        if r in ML:
            return quantity * price_per_unit
        if r in LITERS:
            return quantity * 1000.0 * price_per_unit

    # Единицы не распознаны или совпадают — прямое умножение
    return quantity * price_per_unit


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
            price_per_unit=stock.price_per_kg,
        )

        total_cost += cost

        ingredients_data.append({
            "id": ing.id,
            "stock_item_id": ing.stock_item_id,
            "name": stock.name,
            "quantity": ing.quantity,
            "unit": recipe_unit,
            "price_per_kg": stock.price_per_kg,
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
def save_recipe(
    item_id: int,
    data: RecipeCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("calc"))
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
    return {"success": True}


@router.delete("/menu/{item_id}/recipe")
def delete_recipe(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("calc"))
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        raise HTTPException(404, "Рецепт не найден")
    db.delete(recipe)
    db.commit()
    return {"success": True}