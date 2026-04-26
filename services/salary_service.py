"""
CaféOS — Сервис расчёта зарплаты и учёта рабочего времени
"""
from datetime import date, datetime, timedelta
from sqlalchemy.orm import Session
from sqlalchemy import func

from models import User, Attendance, FinanceTransaction, Order, OrderStatus, SalaryComponent, Settings


def _attendance_mode(db: Session) -> str:
    """Режим автозаполнения табеля.

    * ``auto_worked`` — историческое поведение: запланированные дни
      сразу помечаются как ``worked`` (зарплата начисляется без
      подтверждения).
    * ``manual`` — рекомендуемый режим: запланированные дни попадают
      в ``scheduled`` и не считаются отработанными, пока менеджер
      явно не подтвердит ``worked``. Это отвязывает зарплату от факта
      авторизации в системе (как просил пользователь: «сотрудник
      может зайти утром и через час уйти самовольно»).
    * ``login_based`` — день идёт в ``scheduled`` пока не было
      хотя бы одной авторизации (UserSession.created_at) и при
      этом сессия зарегистрирована более чем за ``min_login_minutes``
      до окончания смены. Иначе остаётся ``scheduled``.
    * ``activity_based`` — рекомендуется как самый строгий: день
      считается отработанным только если в этот день у сотрудника
      была реальная активность — либо хотя бы один созданный заказ
      (Order.waiter_id, Order.created_at в дне), либо длительность
      онлайн-сессии (от первого ``UserSession.created_at`` до
      последнего ``UserSession.last_seen``) превысила
      ``activity_min_minutes`` (по умолчанию 30 минут).
      Это закрывает кейс «зашёл утром в систему и ушёл», когда
      ``login_based`` ошибочно считал день рабочим.
    """
    s = db.query(Settings).filter(Settings.key == "attendance_mode").first()
    if s and isinstance(s.value, str) and s.value.strip():
        return s.value.strip()
    return "auto_worked"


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

    mode = _attendance_mode(db)
    created = 0
    current = date_from
    while current <= date_to:
        weekday = current.weekday() + 1
        is_work_day = weekday in work_days
        if not is_work_day:
            status = "off"
        elif mode == "manual":
            # Плановый день — менеджер должен явно подтвердить «worked»
            status = "scheduled"
        elif mode == "login_based":
            # Считаем день отработанным только если сотрудник логинился
            # хотя бы один раз с учётной записи. Без логина — "scheduled".
            from models import UserSession
            day_start = datetime.combine(current, datetime.min.time())
            day_end = datetime.combine(current + timedelta(days=1), datetime.min.time())
            had_session = db.query(UserSession).filter(
                UserSession.user_id == employee.id,
                UserSession.created_at >= day_start,
                UserSession.created_at < day_end,
            ).first() is not None
            status = "worked" if had_session else "scheduled"
        elif mode == "activity_based":
            # Самый строгий режим: день засчитан только если у сотрудника
            # была реальная активность — заказ или ≥ N минут онлайна.
            from models import UserSession
            day_start = datetime.combine(current, datetime.min.time())
            day_end = datetime.combine(current + timedelta(days=1), datetime.min.time())
            had_order = db.query(Order).filter(
                Order.waiter_id == employee.id,
                Order.created_at >= day_start,
                Order.created_at < day_end,
            ).first() is not None
            status = "scheduled"
            if had_order:
                status = "worked"
            else:
                min_minutes_setting = db.query(Settings).filter(
                    Settings.key == "activity_min_minutes"
                ).first()
                try:
                    min_minutes = int(min_minutes_setting.value) if min_minutes_setting else 30
                except (TypeError, ValueError):
                    min_minutes = 30
                first = db.query(func.min(UserSession.created_at)).filter(
                    UserSession.user_id == employee.id,
                    UserSession.created_at >= day_start,
                    UserSession.created_at < day_end,
                ).scalar()
                last = db.query(func.max(UserSession.last_seen)).filter(
                    UserSession.user_id == employee.id,
                    UserSession.last_seen >= day_start,
                    UserSession.last_seen < day_end,
                ).scalar()
                if first and last:
                    delta_min = (last - first).total_seconds() / 60.0
                    if delta_min >= min_minutes:
                        status = "worked"
        else:
            # legacy auto_worked
            status = "worked"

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
        elif mode in ("login_based", "activity_based"):
            # Авто-режимы пересчитывают статус уже существующих записей,
            # но только если статус не был выставлен вручную («worked»
            # с note или статусы absent/sick/vacation/off — оставляем).
            if existing.status in ("scheduled", "worked") and not existing.note:
                if existing.status != status:
                    existing.status = status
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

    # 3. Личные продажи для процентов.
    #    Для sales_percent — только фактически оплаченные заказы (paid), без
    #    долгов до их полного погашения и без бесплатных. Так бонус по
    #    продажам не начисляется за заказы, по которым денег ещё не было.
    paid_sales = db.query(func.sum(Order.total_amount - func.coalesce(Order.discount_amount, 0))).filter(
        Order.waiter_id == employee_id,
        Order.status == OrderStatus.paid,
        Order.created_at >= date_from,
        Order.created_at < date_to + timedelta(days=1)
    ).scalar() or 0.0

    # Суммарный «продажный» оборот (с долгами и free) — показываем в UI как
    # контрольную цифру, но бонусы по ней не начисляются.
    total_sales = db.query(func.sum(Order.total_amount)).filter(
        Order.waiter_id == employee_id,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free]),
        Order.created_at >= date_from,
        Order.created_at < date_to + timedelta(days=1)
    ).scalar() or 0.0

    # 4. Сервисный сбор — считаем из фактических FinanceTransaction'ов,
    #    созданных при закрытии заказа наличкой/картой или при погашении
    #    долга. Так бонус по сервису не начисляется на долги, которые ещё
    #    не погашены.
    service_collected = db.query(func.sum(FinanceTransaction.amount)).filter(
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
        FinanceTransaction.employee_id == employee_id,
        FinanceTransaction.created_at >= date_from,
        FinanceTransaction.created_at < date_to + timedelta(days=1)
    ).scalar() or 0.0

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
            # База — только реально оплаченные заказы (исключает непогашенные
            # долги и free). При полной оплате долга заказ станет paid и его
            # продажи войдут автоматически на дату его закрытия.
            amount = paid_sales * comp.value / 100.0
            sales_bonus += amount
            components_detail.append({
                "type": "sales_percent",
                "percent": comp.value,
                "base_sales": round(paid_sales, 2),
                "total_sales_ref": round(total_sales, 2),
                "amount": round(amount, 2)
            })

        elif comp.component_type == "service_percent":
            # База — фактически полученный сервисный сбор (из FinanceTransaction),
            # а не total_sales * rate. Так бонус не начисляется на непогашенные
            # долги и free-заказы.
            amount = service_collected * comp.value / 100.0
            service_bonus += amount
            components_detail.append({
                "type": "service_percent",
                "employee_share_percent": comp.value,
                "global_service_fee": service_fee_pct,
                "service_income": round(service_collected, 2),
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