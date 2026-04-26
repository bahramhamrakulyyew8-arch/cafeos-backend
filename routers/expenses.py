"""
CaféOS — Роутер расходов (исправлено: убрана категория «Продукты» и запрещено создание долгов)
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from datetime import date

from database import get_db
from models import Expense, FinanceTransaction, User
from routers.auth import (
    get_current_user, require_manager_or_admin, require_permission,
    require_effective_permission,
)

router = APIRouter()

# Категория «Продукты» удалена, так как закупки продуктов ведутся только через склад
CATEGORIES = {
    "rent": "Аренда",
    "utilities": "Коммунальные",
    "marketing": "Реклама",
    "equipment": "Оборудование",
    "repairs": "Ремонт",
    "spoilage": "Порча / списание",
    "transport": "Транспорт",
    "cleaning": "Хоз. товары",
    "owner_withdrawal": "Личные изъятия",
    "other": "Прочее",
}


class ExpenseCreate(BaseModel):
    title: str
    amount: float
    category: str = "other"
    supplier: Optional[str] = None
    is_debt: bool = False
    note: Optional[str] = None
    day_date: Optional[str] = None
    cost_type: str = "variable"
    cost_allocation: str = "indirect"
    owner_withdrawal: bool = False


class ExpenseUpdate(BaseModel):
    title: Optional[str] = None
    amount: Optional[float] = None
    category: Optional[str] = None
    supplier: Optional[str] = None
    is_debt: Optional[bool] = None
    debt_paid: Optional[bool] = None
    note: Optional[str] = None
    cost_type: Optional[str] = None
    cost_allocation: Optional[str] = None
    owner_withdrawal: Optional[bool] = None


@router.get("/categories")
def get_categories():
    """Возвращает список доступных категорий расходов (без «Продукты»)"""
    return {"categories": [{"key": k, "name": v} for k, v in CATEGORIES.items()]}


@router.get("/")
def get_expenses(
    day: Optional[str] = None,
    category: Optional[str] = None,
    owner_withdrawal: Optional[bool] = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("expenses_view"))
):
    """Получить список расходов с фильтрацией"""
    query = db.query(Expense)

    if day:
        query = query.filter(Expense.day_date == day)
    if category:
        query = query.filter(Expense.category == category)
    if owner_withdrawal is not None:
        query = query.filter(Expense.owner_withdrawal == owner_withdrawal)

    items = query.order_by(Expense.id.desc()).all()
    return {"expenses": [_to_dict(e) for e in items]}


@router.get("/summary")
def get_expenses_summary(
    day: Optional[str] = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("expenses_view"))
):
    """Сводка по расходам за день"""
    d = day or date.today().isoformat()
    items = db.query(Expense).filter(Expense.day_date == d).all()

    total = sum(e.amount for e in items)
    # Группировка по категориям
    by_category = {}
    for e in items:
        cat = e.category
        by_category[cat] = by_category.get(cat, 0.0) + e.amount

    # Отдельно выделяем личные изъятия (не включаются в операционные расходы)
    owner_withdrawals = sum(e.amount for e in items if e.owner_withdrawal)
    operational_total = total - owner_withdrawals

    debts = sum(e.amount for e in items if e.is_debt and not e.debt_paid)

    return {
        "total": round(total, 2),
        "operational_total": round(operational_total, 2),
        "owner_withdrawals": round(owner_withdrawals, 2),
        "by_category": {k: round(v, 2) for k, v in by_category.items()},
        "debts": round(debts, 2),
        "count": len(items)
    }


@router.get("/debts")
def get_expense_debts(
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("expenses_view"))
):
    """Получить список неоплаченных долгов по операционным расходам"""
    items = db.query(Expense).filter(
        Expense.is_debt == True,
        Expense.debt_paid == False
    ).order_by(Expense.id.desc()).all()
    return {"debts": [_to_dict(e) for e in items]}


@router.post("/")
def create_expense(
    data: ExpenseCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("expenses_create"))
):
    """Создать новый операционный расход. Долги поставщикам запрещены — используйте склад."""
    # Запрещаем создавать долги через расходы
    if data.is_debt:
        raise HTTPException(
            status_code=400,
            detail="Создание долгов в разделе «Расходы» запрещено. "
                   "Для оформления закупок в долг используйте раздел «Склад» → «Приход»."
        )
    # Категория «products» уже исключена из CATEGORIES, но проверим на всякий случай
    if data.category == "products":
        raise HTTPException(
            status_code=400,
            detail="Категория «Продукты» недоступна. Закупки продуктов оформляйте через склад."
        )

    e = Expense(
        title=data.title,
        amount=data.amount,
        category=data.category,
        supplier=data.supplier,
        is_debt=False,   # принудительно
        note=data.note,
        day_date=data.day_date or date.today().isoformat(),
        created_by=user.id,
        cost_type=data.cost_type,
        cost_allocation=data.cost_allocation,
        owner_withdrawal=data.owner_withdrawal
    )
    db.add(e)
    db.flush()

    # Кассовая транзакция (фактическая выплата расхода из кассы).
    # Личные изъятия владельца фиксируем отдельной категорией, чтобы не
    # смешивать их с операционными расходами в отчётах по cashflow/P&L.
    trans_category = "owner_withdrawal" if data.owner_withdrawal else "expense"
    trans = FinanceTransaction(
        type="expense",
        category=trans_category,
        amount=data.amount,
        comment=f"Расход: {data.title}",
        expense_id=e.id
    )
    db.add(trans)

    db.commit()
    db.refresh(e)
    return _to_dict(e)


@router.put("/{expense_id}")
def update_expense(
    expense_id: int,
    data: ExpenseUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("expenses_create"))
):
    """Обновить существующий расход"""
    e = db.query(Expense).filter(Expense.id == expense_id).first()
    if not e:
        raise HTTPException(404, "Расход не найден")

    update_data = data.dict(exclude_unset=True)

    # Запрещаем устанавливать is_debt=True при обновлении
    if update_data.get("is_debt") is True:
        raise HTTPException(
            status_code=400,
            detail="Нельзя пометить расход как долг. Для долгов поставщикам используйте склад."
        )
    # Запрещаем менять категорию на "products"
    if update_data.get("category") == "products":
        raise HTTPException(
            status_code=400,
            detail="Категория «Продукты» недоступна. Закупки продуктов оформляйте через склад."
        )

    for field, val in update_data.items():
        setattr(e, field, val)

    db.commit()
    db.refresh(e)
    return _to_dict(e)


@router.delete("/{expense_id}")
def delete_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("expenses_create"))
):
    """Удалить расход"""
    e = db.query(Expense).filter(Expense.id == expense_id).first()
    if not e:
        raise HTTPException(404, "Расход не найден")
    # Удаляем связанные кассовые транзакции, чтобы cashflow оставался согласованным
    db.query(FinanceTransaction).filter(FinanceTransaction.expense_id == expense_id).delete()
    db.delete(e)
    db.commit()
    return {"success": True}


def _to_dict(e: Expense) -> dict:
    return {
        "id": e.id,
        "title": e.title,
        "amount": e.amount,
        "category": e.category,
        "category_name": CATEGORIES.get(e.category, e.category),
        "supplier": e.supplier,
        "is_debt": e.is_debt,
        "debt_paid": e.debt_paid,
        "note": e.note,
        "day_date": e.day_date,
        "created_at": e.created_at.isoformat() if e.created_at else None,
        "cost_type": e.cost_type,
        "cost_allocation": e.cost_allocation,
        "owner_withdrawal": e.owner_withdrawal,
    }