"""Oguzon — Роутер категорий меню"""
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from database import get_db
from models import MenuCategoryItem
from routers.auth import get_current_user, require_manager_or_admin, require_permission, require_effective_permission
from models import User

router = APIRouter(dependencies=[Depends(get_current_user)])


class CategoryCreate(BaseModel):
    key: str
    name: str
    emoji: str = "🍽️"
    sort_order: int = 0


class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    emoji: Optional[str] = None
    sort_order: Optional[int] = None


@router.get("/")
def get_categories(db: Session = Depends(get_db)):
    cats = db.query(MenuCategoryItem).filter(
        MenuCategoryItem.is_active == True
    ).order_by(MenuCategoryItem.sort_order, MenuCategoryItem.id).all()
    return {"categories": [
        {
            "id": c.id, "key": c.key, "name": c.name,
            "emoji": c.emoji, "sort_order": c.sort_order
        }
        for c in cats
    ]}


@router.post("/")
async def create_category(data: CategoryCreate, request: Request,
                          db: Session = Depends(get_db),
                          user: User = Depends(require_effective_permission("menu"))):
    existing = db.query(MenuCategoryItem).filter(MenuCategoryItem.key == data.key).first()
    if existing:
        raise HTTPException(400, f"Категория с ключом '{data.key}' уже существует")
    cat = MenuCategoryItem(key=data.key, name=data.name, emoji=data.emoji, sort_order=data.sort_order)
    db.add(cat)
    db.commit()
    db.refresh(cat)
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return {"id": cat.id, "key": cat.key, "name": cat.name, "emoji": cat.emoji}


@router.put("/{cat_id}")
async def update_category(cat_id: int, data: CategoryUpdate, request: Request,
                          db: Session = Depends(get_db),
                          user: User = Depends(require_effective_permission("menu"))):
    cat = db.query(MenuCategoryItem).filter(MenuCategoryItem.id == cat_id).first()
    if not cat:
        raise HTTPException(404, "Категория не найдена")
    if data.name is not None:
        cat.name = data.name
    if data.emoji is not None:
        cat.emoji = data.emoji
    if data.sort_order is not None:
        cat.sort_order = data.sort_order
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return {"id": cat.id, "key": cat.key, "name": cat.name, "emoji": cat.emoji}


@router.delete("/{cat_id}")
async def delete_category(cat_id: int, request: Request,
                          db: Session = Depends(get_db),
                          user: User = Depends(require_effective_permission("menu"))):
    cat = db.query(MenuCategoryItem).filter(MenuCategoryItem.id == cat_id).first()
    if not cat:
        raise HTTPException(404, "Категория не найдена")
    cat.is_active = False
    db.commit()
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "menu_updated"})
    return {"success": True}


@router.post("/seed-defaults")
async def seed_defaults(request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require_effective_permission("menu"))):
    """Создать стандартные категории если их нет"""
    defaults = [
        ("food", "Блюда", "🍽️", 1),
        ("drinks", "Напитки", "🥤", 2),
        ("dessert", "Десерты", "🍰", 3),
        ("hookah", "Кальян", "💨", 4),
    ]
    created = 0
    for key, name, emoji, order in defaults:
        if not db.query(MenuCategoryItem).filter(MenuCategoryItem.key == key).first():
            db.add(MenuCategoryItem(key=key, name=name, emoji=emoji, sort_order=order))
            created += 1
    db.commit()
    if created > 0:
        ws = getattr(request.app.state, 'ws_manager', None)
        if ws:
            await ws.broadcast({"event": "menu_updated"})
    return {"created": created}
