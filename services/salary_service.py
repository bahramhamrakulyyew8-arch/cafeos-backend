"""
CaféOS — Сервис расчёта зарплаты и учёта рабочего времени
"""
from datetime import date, timedelta
from sqlalchemy.orm import Session
from sqlalchemy import func

from models import User, Attendance, FinanceTransaction, Order, OrderStatus, SalaryComponent, Settings


def generate_attendance(
    db: Session,
    employee: User,
    date_from: date,
    date_to: date
) -> int:
    """
    Автоматически создаёт записи Attendance для сотрудника на основе его индивидуального графика.
    Возвращает количество созданных записей.
    """
    work_days = employee.work_days or []
    if not work_days:
        return 0

    created = 0
    current = date_from
    while current <= date_to:
        weekday = current.weekday() + 1
        status = "worked" if weekday in work_days else "off"

        existing = db.query(Attendance).filter(
            Attendance.employee_id == employee.id,
            Attendance.date == current
        ).first()

        if not existing:
            att = Attendance(
                employee_id=employee.id,
                date=current,
                status=status
            )
            db.add(att)
            created += 1

        current += timedelta(days=1)

    if created > 0:
        db.commit()
    return created


def calculate_salary(db: Session, employee_id: int, date_from: date, date_to: date) -> dict:
    """
    Рассчитывает зарплату сотрудника за период.
    Возвращает словарь с итогами и детализацией по компонентам.
    """
    employee = db.query(User).filter(User.id == employee_id).first()
    if not employee:
        raise ValueError("Сотрудник не найден")

    # 1. Явки и рабочие дни
    generate_attendance(db, employee, date_from, date_to)

    attendances = db.query(Attendance).filter(
        Attendance.employee_id == employee_id,
        Attendance.date >= date_from,
        Attendance.date <= date_to
    ).all()

    worked_days = sum(1 for a in attendances if a.status == "worked")
    total_work_days = _count_work_days_in_period(employee, date_from, date_to)

    # 2. Компоненты зарплаты
    components = db.query(SalaryComponent).filter(
        SalaryComponent.employee_id == employee_id,
        SalaryComponent.is_active == True
    ).all()

    # 3. Личные продажи (оплаченные заказы)
    total_sales = db.query(func.sum(Order.total_amount)).filter(
        Order.waiter_id == employee_id,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free]),
        Order.created_at >= date_from,
        Order.created_at < date_to + timedelta(days=1)
    ).scalar() or 0.0

    # 4. Глобальный сервисный сбор из настроек
    service_fee_setting = db.query(Settings).filter(Settings.key == "service_fee_percent").first()
    service_fee_pct = float(service_fee_setting.value) if service_fee_setting else 10.0

    # 5. Расчёт по компонентам
    fixed_total = 0.0
    sales_bonus = 0.0
    service_bonus = 0.0
    components_detail = []

    for comp in components:
        if comp.component_type == "fixed":
            # Пропорционально отработанным дням
            if total_work_days > 0:
                amount = comp.value * (worked_days / total_work_days)
            else:
                amount = 0.0
            fixed_total += amount
            components_detail.append({
                "type": "fixed",
                "value": comp.value,
                "worked_days": worked_days,
                "total_work_days": total_work_days,
                "amount": round(amount, 2)
            })

        elif comp.component_type == "sales_percent":
            amount = total_sales * comp.value / 100.0
            sales_bonus += amount
            components_detail.append({
                "type": "sales_percent",
                "percent": comp.value,
                "base_sales": round(total_sales, 2),
                "amount": round(amount, 2)
            })

        elif comp.component_type == "service_percent":
            # Сервисный сбор со всех заказов сотрудника
            service_income = total_sales * service_fee_pct / 100.0
            # Доля сотрудника от этого сбора
            amount = service_income * comp.value / 100.0
            service_bonus += amount
            components_detail.append({
                "type": "service_percent",
                "employee_share_percent": comp.value,
                "global_service_fee": service_fee_pct,
                "service_income": round(service_income, 2),
                "amount": round(amount, 2)
            })

    base_salary = fixed_total
    total_bonus = sales_bonus + service_bonus
    total_earned = base_salary + total_bonus

    # 6. Транзакции (авансы, премии, штрафы, выплаты)
    transactions = db.query(FinanceTransaction).filter(
        FinanceTransaction.employee_id == employee_id,
        FinanceTransaction.created_at >= date_from,
        FinanceTransaction.created_at < date_to + timedelta(days=1)
    ).all()

    advance = sum(t.amount for t in transactions if t.category == "advance")
    bonus = sum(t.amount for t in transactions if t.category == "bonus")
    penalty = sum(t.amount for t in transactions if t.category == "penalty")
    paid_salary = sum(t.amount for t in transactions if t.category == "salary")

    # 7. Итоговая сумма к выплате
    final_salary = total_earned - advance + bonus - penalty
    balance = final_salary - paid_salary

    return {
        "period": {
            "from": date_from.isoformat(),
            "to": date_to.isoformat()
        },
        "worked_days": worked_days,
        "total_work_days": total_work_days,
        "total_sales": round(total_sales, 2),
        "service_fee_percent": service_fee_pct,

        "base_salary": round(base_salary, 2),
        "bonus_total": round(total_bonus, 2),
        "total_earned": round(total_earned, 2),

        "advance": round(advance, 2),
        "bonus_manual": round(bonus, 2),
        "penalty": round(penalty, 2),
        "paid": round(paid_salary, 2),

        "final_salary": round(final_salary, 2),
        "balance": round(balance, 2),

        "components": components_detail
    }


def _count_work_days_in_period(employee: User, date_from: date, date_to: date) -> int:
    """Подсчёт количества рабочих дней согласно индивидуальному графику сотрудника."""
    work_days = employee.work_days or []
    if not work_days:
        return (date_to - date_from).days + 1

    total = 0
    current = date_from
    while current <= date_to:
        weekday = current.weekday() + 1
        if weekday in work_days:
            total += 1
        current += timedelta(days=1)
    return total