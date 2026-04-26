"""
CaféOS — Роутер меню
"""

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
import shutil, os, uuid

from database import get_db
from models import MenuItem, Recipe, RecipeIngredient, StockItem
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission  # <-- новый импорт
)
from models import User

router = APIRouter()


class MenuItemCreate(BaseModel):
    name_ru: str
    name_tk: Optional[str] = None
    description_ru: Optional[str] = None
    description_tk: Optional[str] = None
    category: str
    price: float
    emoji: str = "🍽️"
    sort_order: int = 0
    composition: Optional[str] = None  # ручной состав, если калькуляция не ведётся


class CompositionUpdate(BaseModel):
    composition: Optional[str] = None


def item_to_dict(item: MenuItem) -> dict:
    return {
        "id": item.id,
        "name_ru": item.name_ru,
        "name_tk": item.name_tk,
        "description_ru": item.description_ru,
        "category": item.category,
        "price": item.price,
        "emoji": item.emoji,
        "is_available": item.is_available,
        "image_url": f"/uploads/{item.image_path}" if item.image_path else None,
        "sort_order": item.sort_order,
        "composition": item.composition,
    }


@router.get("/")
def get_menu(
    category: Optional[str] = None,
    available_only: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))  # <-- добавлена проверка
):
    q = db.query(MenuItem).filter(MenuItem.is_deleted == False)
    if category:
        q = q.filter(MenuItem.category == category)
    if available_only:
        q = q.filter(MenuItem.is_available == True)
    items = q.order_by(MenuItem.sort_order, MenuItem.name_ru).all()
    return {"items": [item_to_dict(i) for i in items]}


@router.post("/")
def create_menu_item(
    data: MenuItemCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    item = MenuItem(**data.dict())
    db.add(item)
    db.commit()
    db.refresh(item)
    return item_to_dict(item)


@router.put("/{item_id}")
def update_menu_item(
    item_id: int,
    data: MenuItemCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    for k, v in data.dict().items():
        setattr(item, k, v)
    db.commit()
    return item_to_dict(item)


@router.patch("/{item_id}/toggle")
def toggle_availability(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    item.is_available = not item.is_available
    db.commit()
    return {"is_available": item.is_available}


@router.post("/{item_id}/upload-image")
async def upload_image(
    item_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp"]:
        raise HTTPException(400, "Допустимые форматы: jpg, png, webp")
    filename = f"menu/{uuid.uuid4().hex}{ext}"
    os.makedirs("uploads/menu", exist_ok=True)
    with open(f"uploads/{filename}", "wb") as f:
        shutil.copyfileobj(file.file, f)
    item.image_path = filename
    db.commit()
    return {"image_url": f"/uploads/{filename}"}


@router.delete("/{item_id}")
def delete_menu_item(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    item.is_deleted = True
    item.is_available = False
    db.commit()
    return {"success": True}


# ── Состав блюда (без граммовок) ────────────────────────────────────
#
# Источник состава: если у блюда заведена калькуляция (Recipe), берём
# названия ингредиентов из неё. Иначе показываем поле `composition`,
# которое можно ввести вручную через PUT /menu/{id}/composition.
# Эндпоинт доступен любому залогиненному пользователю — нужен в
# форме нового заказа, у которого может не быть прав на меню/калькуляцию.
@router.get("/{item_id}/composition")
def get_composition(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")

    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if recipe and recipe.ingredients:
        names = []
        for ing in recipe.ingredients:
            stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
            if stock and stock.name:
                names.append(stock.name)
        if names:
            return {
                "source": "recipe",
                "ingredients": names,
                "text": ", ".join(names),
            }

    text_value = (item.composition or "").strip()
    if text_value:
        # Дробим по строкам/запятым/`;` для красивого списка во Flutter.
        parts = []
        for chunk in text_value.replace(";", "\n").splitlines():
            for piece in chunk.split(","):
                p = piece.strip()
                if p:
                    parts.append(p)
        return {
            "source": "manual",
            "ingredients": parts,
            "text": text_value,
        }

    return {"source": "empty", "ingredients": [], "text": ""}


@router.put("/{item_id}/composition")
def set_composition(
    item_id: int,
    data: CompositionUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu")),
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    item.composition = (data.composition or "").strip() or None
    db.commit()
    return {"composition": item.composition}


# ── Рецепт / Калькуляция ─────────────────────────────────────────

class RecipeIngredientData(BaseModel):
    stock_item_id: int
    quantity: float
    unit: Optional[str] = None


class RecipeData(BaseModel):
    markup_pct: float = 30.0
    ingredients: List[RecipeIngredientData]


@router.post("/{item_id}/recipe")
def save_recipe(
    item_id: int,
    data: RecipeData,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")

    # Удалить старый рецепт если есть
    old = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if old:
        db.delete(old)
        db.flush()

    recipe = Recipe(menu_item_id=item_id, markup_pct=data.markup_pct)
    db.add(recipe)
    db.flush()

    for ing in data.ingredients:
        stock = db.query(StockItem).filter(StockItem.id == ing.stock_item_id).first()
        if not stock:
            raise HTTPException(404, f"Продукт #{ing.stock_item_id} не найден на складе")
        ri = RecipeIngredient(
            recipe_id=recipe.id,
            stock_item_id=ing.stock_item_id,
            quantity=ing.quantity,
            unit=ing.unit if ing.unit else "г"
        )
        db.add(ri)

    db.commit()
    db.refresh(recipe)

    cost = sum(
        (ri.quantity / 1000) * ri.stock_item.price_per_kg
        for ri in recipe.ingredients if ri.stock_item
    )

    return {
        "id": recipe.id,
        "menu_item_id": item_id,
        "markup_pct": recipe.markup_pct,
        "cost": round(cost, 2),
        "ingredients_count": len(recipe.ingredients),
    }


@router.get("/{item_id}/recipe")
def get_recipe(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)  # можно оставить без эффективных прав
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        return {"recipe": None}
    cost = sum(
        (ri.quantity / 1000) * ri.stock_item.price_per_kg
        for ri in recipe.ingredients if ri.stock_item
    )
    return {
        "recipe": {
            "id": recipe.id,
            "markup_pct": recipe.markup_pct,
            "cost": round(cost, 2),
            "ingredients": [
                {
                    "stock_item_id": ri.stock_item_id,
                    "name": ri.stock_item.name if ri.stock_item else "?",
                    "quantity": ri.quantity,
                    "unit": ri.unit,
                    "price_per_kg": ri.stock_item.price_per_kg if ri.stock_item else 0,
                    "cost": round((ri.quantity / 1000) * (ri.stock_item.price_per_kg if ri.stock_item else 0), 2),
                }
                for ri in recipe.ingredients
            ],
        }
    }


@router.delete("/{item_id}/recipe")
def delete_recipe(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("menu"))
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        raise HTTPException(404, "Рецепт не найден")
    db.delete(recipe)
    db.commit()
    return {"success": True}
