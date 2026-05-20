"""
Oguzon — Роутер меню
"""

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import Optional, List
import shutil, os, uuid

from database import get_db
from models import MenuItem, Recipe, RecipeIngredient, StockItem, PortionProduct, PortionVariant
from routers.auth import (
    get_current_user,
    require_manager_or_admin, require_permission,
    require_effective_permission  # <-- новый импорт
)
from models import User
from services.units import convert_qty

import logging
log = logging.getLogger("oguzon.menu")

router = APIRouter(dependencies=[Depends(get_current_user)])


class MenuItemCreate(BaseModel):
    name_ru: str = Field(..., min_length=1, max_length=255)
    name_tk: Optional[str] = Field(default=None, max_length=255)
    description_ru: Optional[str] = Field(default=None, max_length=2000)
    description_tk: Optional[str] = Field(default=None, max_length=2000)
    category: str = Field(..., min_length=1, max_length=64)
    price: float = Field(..., ge=0)
    emoji: str = Field(default="🍽️", max_length=16)
    sort_order: int = 0
    composition: Optional[str] = Field(default=None, max_length=2000)


class MenuItemUpdate(BaseModel):
    name_ru: Optional[str] = Field(default=None, min_length=1, max_length=255)
    name_tk: Optional[str] = Field(default=None, max_length=255)
    description_ru: Optional[str] = Field(default=None, max_length=2000)
    description_tk: Optional[str] = Field(default=None, max_length=2000)
    category: Optional[str] = Field(default=None, min_length=1, max_length=64)
    price: Optional[float] = Field(default=None, ge=0)
    emoji: Optional[str] = Field(default=None, max_length=16)
    sort_order: Optional[int] = None
    composition: Optional[str] = Field(default=None, max_length=2000)


class CompositionUpdate(BaseModel):
    composition: Optional[str] = None


def item_to_dict(item: MenuItem) -> dict:
    return {
        "id": item.id,
        "name_ru": item.name_ru,
        "name_tk": item.name_tk,
        "description_ru": item.description_ru,
        "description_tk": item.description_tk,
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


@router.get("/free-for-portion")
def free_for_portion(
    exclude_variant_id: Optional[int] = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu")),
):
    busy_recipe_ids = {
        row[0]
        for row in db.query(Recipe.menu_item_id).all()
        if row[0] is not None
    }
    variant_q = db.query(PortionVariant.menu_item_id).filter(
        PortionVariant.is_active == True,
    )
    if exclude_variant_id is not None:
        variant_q = variant_q.filter(PortionVariant.id != exclude_variant_id)
    busy_variant_ids = {row[0] for row in variant_q.all() if row[0] is not None}
    busy = busy_recipe_ids | busy_variant_ids

    q = db.query(MenuItem).filter(MenuItem.is_deleted == False)
    if busy:
        q = q.filter(~MenuItem.id.in_(busy))
    items = q.order_by(MenuItem.name_ru).all()

    return [
        {"id": m.id, "name_ru": m.name_ru, "category": m.category}
        for m in items
    ]


@router.post("/")
async def create_menu_item(
    data: MenuItemCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
):
    item = MenuItem(**data.dict())
    db.add(item)
    db.commit()
    db.refresh(item)
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return item_to_dict(item)


@router.put("/{item_id}")
async def update_menu_item(
    item_id: int,
    data: MenuItemUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    for k, v in data.dict(exclude_unset=True).items():
        setattr(item, k, v)
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return item_to_dict(item)


@router.patch("/{item_id}/toggle")
async def toggle_availability(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    item.is_available = not item.is_available
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return {"is_available": item.is_available}


_MAX_IMAGE_SIZE = 5 * 1024 * 1024  # P114: 5 MB


@router.post("/{item_id}/upload-image")
async def upload_image(
    item_id: int,
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in [".jpg", ".jpeg", ".png", ".webp"]:
        raise HTTPException(400, "Допустимые форматы: jpg, png, webp")

    # P114: ограничение размера файла
    data = await file.read()
    if len(data) > _MAX_IMAGE_SIZE:
        raise HTTPException(400, f"Файл слишком большой (макс. {_MAX_IMAGE_SIZE // (1024*1024)} МБ)")

    # P115: удалить старое изображение
    old_path = item.image_path
    if old_path:
        old_full = os.path.join("uploads", old_path)
        if os.path.exists(old_full):
            try:
                os.remove(old_full)
            except OSError:
                pass

    filename = f"menu/{uuid.uuid4().hex}{ext}"
    os.makedirs("uploads/menu", exist_ok=True)
    with open(f"uploads/{filename}", "wb") as f:
        f.write(data)
    item.image_path = filename
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return {"image_url": f"/uploads/{filename}"}


@router.delete("/{item_id}")
async def delete_menu_item(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")

    active_recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if active_recipe:
        raise HTTPException(
            409,
            "У этого блюда есть калькуляция (рецепт). "
            "Сначала удалите калькуляцию (Калькуляция → выбрать блюдо → удалить), "
            "потом можно удалить блюдо."
        )

    active_variant = db.query(PortionVariant).filter(
        PortionVariant.menu_item_id == item_id,
        PortionVariant.is_active == True,
    ).first()
    if active_variant:
        raise HTTPException(
            409,
            f"Это блюдо привязано к варианту порционного товара "
            f"«{active_variant.product.name}». Сначала удалите вариант "
            f"(Порции → этот товар → раздел «Варианты»), "
            f"потом можно удалить блюдо."
        )

    item.is_deleted = True
    item.is_available = False
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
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
async def set_composition(
    item_id: int,
    data: CompositionUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu")),
):
    item = db.query(MenuItem).filter(MenuItem.id == item_id).first()
    if not item:
        raise HTTPException(404, "Блюдо не найдено")
    item.composition = (data.composition or "").strip() or None
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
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
async def save_recipe(
    item_id: int,
    data: RecipeData,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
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
            unit=ing.unit if ing.unit else stock.unit
        )
        db.add(ri)

    db.commit()
    db.refresh(recipe)

    cost = 0.0
    for ri in recipe.ingredients:
        if not ri.stock_item:
            continue
        stock_unit = ri.stock_item.unit or "г"
        recipe_unit = ri.unit or stock_unit
        converted = convert_qty(ri.quantity, recipe_unit, stock_unit)
        ing_cost = (converted if converted is not None else ri.quantity) * ri.stock_item.price_per_unit
        cost += ing_cost

    result = {
        "id": recipe.id,
        "menu_item_id": item_id,
        "markup_pct": recipe.markup_pct,
        "cost": round(cost, 2),
        "ingredients_count": len(recipe.ingredients),
    }
    # Предупреждение о конфликте с порционным товаром
    portion = db.query(PortionProduct).filter(
        PortionProduct.menu_item_id == item_id,
        PortionProduct.is_active == True,
    ).first()
    if portion:
        log.warning(
            "[recipe] menu_item_id=%d имеет порционный товар «%s» (id=%d). "
            "При оплате рецепт будет игнорироваться, списание пойдёт через порцию.",
            item_id, portion.name, portion.id,
        )
        result["warning"] = (
            f"К этому блюду привязан порционный товар «{portion.name}». "
            "При оплате заказа рецепт будет игнорироваться — списание пойдёт через порцию."
        )
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return result


@router.get("/{item_id}/recipe")
def get_recipe(
    item_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user)  # можно оставить без эффективных прав
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        return {"recipe": None}

    ingredients_data = []
    total_cost = 0.0
    for ri in recipe.ingredients:
        if not ri.stock_item:
            ingredients_data.append({
                "stock_item_id": ri.stock_item_id,
                "name": "?",
                "quantity": ri.quantity,
                "unit": ri.unit,
                "price_per_unit": 0,
                "cost": 0,
            })
            continue
        stock_unit = ri.stock_item.unit or "г"
        recipe_unit = ri.unit or stock_unit
        converted = convert_qty(ri.quantity, recipe_unit, stock_unit)
        ing_cost = (converted if converted is not None else ri.quantity) * ri.stock_item.price_per_unit
        total_cost += ing_cost
        ingredients_data.append({
            "stock_item_id": ri.stock_item_id,
            "name": ri.stock_item.name,
            "quantity": ri.quantity,
            "unit": recipe_unit,
            "price_per_unit": ri.stock_item.price_per_unit,
            "cost": round(ing_cost, 2),
        })

    return {
        "recipe": {
            "id": recipe.id,
            "markup_pct": recipe.markup_pct,
            "cost": round(total_cost, 2),
            "ingredients": ingredients_data,
        }
    }


@router.delete("/{item_id}/recipe")
async def delete_recipe(
    item_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("menu"))
):
    recipe = db.query(Recipe).filter(Recipe.menu_item_id == item_id).first()
    if not recipe:
        raise HTTPException(404, "Рецепт не найден")
    db.delete(recipe)
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return {"success": True}
