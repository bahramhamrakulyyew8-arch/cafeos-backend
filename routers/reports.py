"""
Oguzon — Отчёты по сотрудникам и расходам
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional
from datetime import date, timedelta

from database import get_db
from models import User, FinanceTransaction, Attendance
from routers.auth import get_current_user, require_manager_or_admin, require_permission, require_any_effective_permission
from services.salary_service import calculate_salary

router = APIRouter(dependencies=[Depends(get_current_user)])


# ============================================================
# 1. ОБЩИЙ ОТЧЁТ ПО РАСХОДАМ
# ============================================================
@router.get("/expenses")
def get_expenses_report(
    date_from: date = Query(..., description="Начальная дата (YYYY-MM-DD)"),
    date_to: date = Query(..., description="Конечная дата (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("report", "reports_full", "reports_expenses"))
):
    """Суммарные расходы за период с разбивкой по категориям.

    P047: фильтрация по Expense.day_date (совпадает с P&L).
    P048: расширенный список категорий FT.
    """
    from models import Expense

    # P047: используем Expense.day_date для согласованности с P&L
    expenses = db.query(Expense).filter(
        Expense.day_date >= date_from,
        Expense.day_date <= date_to
    ).all()
    expenses_total = sum(e.amount for e in expenses)

    # P048: все категории FT-расходов
    categories = [
        "salary", "advance", "bonus", "penalty", "service_payout",
        "expense", "owner_withdrawal", "supplier_payment", "debt_payment",
    ]

    end_datetime = date_to + timedelta(days=1)
    ft_total = db.query(func.sum(FinanceTransaction.amount)).filter(
        FinanceTransaction.type == "expense",
        FinanceTransaction.created_at >= date_from,
        FinanceTransaction.created_at < end_datetime
    ).scalar() or 0.0

    result = {
        "total_expense": round(float(ft_total), 2),
        "total_opex": round(expenses_total, 2),
    }

    for cat in categories:
        amount = db.query(func.sum(FinanceTransaction.amount)).filter(
            FinanceTransaction.type == "expense",
            FinanceTransaction.category == cat,
            FinanceTransaction.created_at >= date_from,
            FinanceTransaction.created_at < end_datetime
        ).scalar() or 0.0
        result[cat] = round(float(amount), 2)

    return result


# ============================================================
# 2. СВОДНЫЙ ОТЧЁТ ПО СОТРУДНИКАМ
# ============================================================
@router.get("/employees")
def get_employees_summary(
    date_from: date = Query(..., description="Начальная дата (YYYY-MM-DD)"),
    date_to: date = Query(..., description="Конечная дата (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("report", "reports_full", "reports_staff"))
):
    """
    Сводка по всем сотрудникам: заработано, авансы, выплачено, баланс.
    """
    from models import Order, OrderStatus
    employees = db.query(User).filter(User.is_active == True).order_by(User.full_name).all()
    result = []

    for emp in employees:
        try:
            salary_data = calculate_salary(db, emp.id, date_from, date_to)
        except ValueError:
            continue

        # Заказы сотрудника
        emp_orders = db.query(Order).filter(
            Order.waiter_id == emp.id,
            Order.day_date >= date_from,
            Order.day_date <= date_to,
            Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free])
        ).all()

        orders_count = len(emp_orders)
        tables_served = len(set(o.table_id for o in emp_orders if o.table_id))
        revenue = sum(o.total_amount - (o.discount_amount or 0) for o in emp_orders if o.status == OrderStatus.paid)

        # `calculate_salary` возвращает уже посчитанный total_earned
        # (фикс + бонусы по продажам/сервису). Учитываем ручные
        # премии/штрафы из FT отдельно.
        earned = (
            salary_data.get("total_earned", salary_data.get("base_salary", 0))
            + salary_data.get("bonus_manual", 0)
            - salary_data.get("penalty", 0)
        )
        advance = salary_data.get("advance", 0)
        paid = salary_data.get("paid", 0)
        balance = earned - advance - paid

        result.append({
            "employee_id": emp.id,
            "name": emp.full_name,
            "orders_count": orders_count,
            "tables_served": tables_served,
            "revenue": round(revenue, 2),
            "earned": round(earned, 2),
            "advance": round(advance, 2),
            "paid": round(paid, 2),
            "balance": round(balance, 2)
        })

    return result


# ============================================================
# 3. ДЕТАЛЬНЫЙ ОТЧЁТ ПО СОТРУДНИКУ
# ============================================================
@router.get("/employees/{emp_id}")
def get_employee_detail(
    emp_id: int,
    date_from: date = Query(..., description="Начальная дата (YYYY-MM-DD)"),
    date_to: date = Query(..., description="Конечная дата (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("report", "reports_full", "reports_staff"))
):
    """
    Детальный отчёт по сотруднику: транзакции, посещаемость, итоги зарплаты.
    """
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")

    end_datetime = date_to + timedelta(days=1)

    # Транзакции сотрудника за период
    transactions = db.query(FinanceTransaction).filter(
        FinanceTransaction.employee_id == emp_id,
        FinanceTransaction.created_at >= date_from,
        FinanceTransaction.created_at < end_datetime
    ).order_by(FinanceTransaction.created_at.desc()).all()

    tx_list = [
        {
            "id": tx.id,
            "type": tx.type,
            "category": tx.category,
            "amount": tx.amount,
            "comment": tx.comment,
            "created_at": tx.created_at.isoformat() if tx.created_at else None
        }
        for tx in transactions
    ]

    # Посещаемость
    attendance_records = db.query(Attendance).filter(
        Attendance.employee_id == emp_id,
        Attendance.date >= date_from,
        Attendance.date <= date_to
    ).order_by(Attendance.date.desc()).all()

    attendance_list = [
        {
            "date": att.date.isoformat(),
            "status": att.status
        }
        for att in attendance_records
    ]

    # Расчёт зарплаты
    try:
        salary_data = calculate_salary(db, emp_id, date_from, date_to)
    except ValueError as e:
        raise HTTPException(400, str(e))

    # Заказы сотрудника за период
    from models import Order, OrderStatus
    emp_orders = db.query(Order).filter(
        Order.waiter_id == emp_id,
        Order.day_date >= date_from,
        Order.day_date <= date_to,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free])
    ).all()

    orders_count = len(emp_orders)
    tables_served = len(set(o.table_id for o in emp_orders if o.table_id))
    total_revenue = sum(o.total_amount - (o.discount_amount or 0) for o in emp_orders if o.status == OrderStatus.paid)

    return {
        "employee": {
            "id": emp.id,
            "full_name": emp.full_name,
            "username": emp.username,
            "phone": emp.phone
        },
        "orders_count": orders_count,
        "tables_served": tables_served,
        "total_revenue": round(total_revenue, 2),
        "transactions": tx_list,
        "attendance": attendance_list,
        "salary": salary_data
    }


# ============================================================
# 4. ОТЧЁТ ПО ПОСЕЩАЕМОСТИ
# ============================================================
@router.get("/attendance")
def get_attendance_report(
    employee_id: Optional[int] = Query(None, description="ID сотрудника (если не указан — все)"),
    date_from: date = Query(..., description="Начальная дата (YYYY-MM-DD)"),
    date_to: date = Query(..., description="Конечная дата (YYYY-MM-DD)"),
    db: Session = Depends(get_db),
    user: User = Depends(require_any_effective_permission("report", "reports_full", "reports_staff"))
):
    """
    Список посещаемости с фильтрацией по сотруднику и датам.
    """
    q = db.query(Attendance).filter(
        Attendance.date >= date_from,
        Attendance.date <= date_to
    )
    if employee_id:
        q = q.filter(Attendance.employee_id == employee_id)

    records = q.order_by(Attendance.date.desc()).all()

    return [
        {
            "employee_id": att.employee_id,
            "date": att.date.isoformat(),
            "status": att.status
        }
        for att in records
    ]