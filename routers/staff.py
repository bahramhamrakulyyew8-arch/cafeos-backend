"""CaféOS — Роутер персонала v2 (с правами доступа и зарплатой)"""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from database import get_db
from models import User, UserRole, Order, OrderStatus
from routers.auth import get_current_user, require_admin, hash_password
from datetime import date

router = APIRouter()


class StaffCreate(BaseModel):
    username: str
    full_name: str
    password: str
    role: UserRole = UserRole.waiter
    phone: Optional[str] = None
    avatar_color: str = "#c8a84b"
    permissions: Optional[str] = None
    salary: float = 0


class StaffUpdate(BaseModel):
    full_name: Optional[str] = None
    role: Optional[UserRole] = None
    phone: Optional[str] = None
    avatar_color: Optional[str] = None
    permissions: Optional[str] = None
    salary: Optional[float] = None
    is_active: Optional[bool] = None


class ResetPassword(BaseModel):
    new_password: str


def user_to_dict(user: User, db: Session = None) -> dict:
    result = {
        "id": user.id, "username": user.username, "full_name": user.full_name,
        "role": user.role.value, "phone": user.phone,
        "avatar_color": user.avatar_color, "is_active": user.is_active,
        "permissions": user.permissions or "",
        "salary": user.salary or 0,
        "created_at": user.created_at.isoformat() if user.created_at else None
    }
    if db:
        today = date.today().isoformat()
        today_orders = db.query(Order).filter(
            Order.waiter_id == user.id,
            Order.day_date == today,
            Order.status.in_([OrderStatus.paid, OrderStatus.debt])
        ).all()
        result["today_orders"] = len(today_orders)
        result["today_revenue"] = sum(o.total_amount for o in today_orders)
    return result


@router.get("/")
def get_staff(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    users = db.query(User).order_by(User.role, User.full_name).all()
    return {"staff": [user_to_dict(u, db) for u in users]}


@router.post("/")
def create_staff(data: StaffCreate, db: Session = Depends(get_db),
                 user: User = Depends(require_admin)):
    if db.query(User).filter(User.username == data.username).first():
        raise HTTPException(400, f"Пользователь '{data.username}' уже существует")
    new_user = User(
        username=data.username, full_name=data.full_name,
        password=hash_password(data.password), role=data.role,
        phone=data.phone, avatar_color=data.avatar_color,
        permissions=data.permissions, salary=data.salary
    )
    db.add(new_user); db.commit(); db.refresh(new_user)
    return user_to_dict(new_user)


@router.put("/{user_id}")
def update_staff(user_id: int, data: StaffUpdate, db: Session = Depends(get_db),
                 current: User = Depends(require_admin)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u: raise HTTPException(404, "Сотрудник не найден")
    for field in ["full_name", "role", "phone", "avatar_color", "permissions", "salary", "is_active"]:
        val = getattr(data, field, None)
        if val is not None:
            setattr(u, field, val)
    db.commit()
    return user_to_dict(u)


@router.post("/{user_id}/reset-password")
def reset_password(user_id: int, data: ResetPassword, db: Session = Depends(get_db),
                   current: User = Depends(require_admin)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u: raise HTTPException(404)
    u.password = hash_password(data.new_password); db.commit()
    return {"success": True}


@router.delete("/{user_id}")
def delete_staff(user_id: int, db: Session = Depends(get_db),
                 current: User = Depends(require_admin)):
    u = db.query(User).filter(User.id == user_id).first()
    if not u: raise HTTPException(404)
    if u.id == current.id: raise HTTPException(400, "Нельзя удалить самого себя")
    u.is_active = False; db.commit()
    return {"success": True}
