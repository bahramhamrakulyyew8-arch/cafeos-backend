"""
Oguzon — Сервис расчёта зарплаты и учёта рабочего времени
"""
import os
from datetime import date, datetime, timedelta
from sqlalchemy.orm import Session
from sqlalchemy import func

from models import User, Attendance, FinanceTransaction, Order, OrderStatus, SalaryComponent, Settings, ServiceFeeSchedule


# Время в PostgreSQL хранится в UTC (TIMESTAMP WITHOUT TIME ZONE), зарплата
# же считается по операционным дням локальной таймзоны кафе.
# Без TZ-обёртки вечерние FT (после 19:00 UTC = после 00:00
# Asia/Ashgabat) «уезжают» на следующий день, и зарплата перестаёт
# сходиться с PnL/Cashflow по тому же периоду. См. родственную
# `routers/finance_reports._local_date`.
APP_TZ = os.environ.get("APP_TZ", "Asia/Ashgabat")


def _local_date_col(col):
    """``date(timezone(APP_TZ, col))`` для PostgreSQL, ``date(col)`` для SQLite."""
    try:
        from database import engine as _engine
        dialect_name = _engine.dialect.name
    except Exception:
        dialect_name = "postgresql"
    if dialect_name == "postgresql":
        return func.date(func.timezone(APP_TZ, col))
    return func.date(col)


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
    # Безопасный дефолт: менеджер вручную подтверждает рабочие дни.
    # Иначе «auto_worked» задним числом засчитывал бы невышедшие смены
    # как отработанные — и зарплата автоматически бы начислялась.
    return "manual"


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

    mode = employee.attendance_mode or _attendance_mode(db)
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
            # День засчитан, только если сотрудник был онлайн не менее
            # min_login_minutes (по умолчанию 30). Простой логин без
            # реальной работы (зашёл и сразу ушёл) НЕ засчитывается.
            from models import UserSession
            day_start = datetime.combine(current, datetime.min.time())
            day_end = datetime.combine(current + timedelta(days=1), datetime.min.time())
            min_login_setting = db.query(Settings).filter(
                Settings.key == "min_login_minutes"
            ).first()
            try:
                min_login = int(min_login_setting.value) if min_login_setting else 30
            except (TypeError, ValueError):
                min_login = 30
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
            status = "scheduled"
            if first and last:
                delta_min = (last - first).total_seconds() / 60.0
                if delta_min >= min_login:
                    status = "worked"
        elif mode == "activity_based":
            # Самый строгий режим: день засчитан только если у сотрудника
            # была реальная активность — заказ ИЛИ суммарное время
            # «живых» сессий >= activity_min_minutes.
            # Время сессии = last_seen - created_at (для каждой сессии
            # отдельно), что исключает обман «зашёл и забыл закрыть» —
            # heartbeat бьёт каждые 30 сек, поэтому last_seen для
            # покинутой сессии быстро «замёрзнет» (через ~90 сек).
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
                sessions = db.query(
                    UserSession.created_at, UserSession.last_seen
                ).filter(
                    UserSession.user_id == employee.id,
                    UserSession.created_at >= day_start,
                    UserSession.created_at < day_end,
                    UserSession.last_seen.isnot(None),
                ).all()
                total_min = 0.0
                for s in sessions:
                    if s.last_seen and s.created_at:
                        d = (s.last_seen - s.created_at).total_seconds() / 60.0
                        if d > 0:
                            total_min += d
                if total_min >= min_minutes:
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


def _carryover_balance(db: Session, employee_id: int, before_date: date) -> float:
    """Остаток долга работодателя с предыдущих периодов.

    Считает: (заработано - штрафы) - (авансы + премии + выплаченная ЗП)
    за всё время от создания сотрудника до before_date (не включая).
    Если результат > 0, работодатель должен сотруднику; < 0 — переплата.
    """
    employee = db.query(User).filter(User.id == employee_id).first()
    if not employee or not employee.created_at:
        return 0.0
    start = employee.created_at.date()
    end = before_date - timedelta(days=1)
    if end < start:
        return 0.0

    # Рабочие дни и явки
    generate_attendance(db, employee, start, end)
    attendances = db.query(Attendance).filter(
        Attendance.employee_id == employee_id,
        Attendance.date >= start,
        Attendance.date <= end,
    ).all()
    worked = sum(1 for a in attendances if a.status == "worked")
    total_wd = _count_work_days_in_period(employee, start, end)

    components = db.query(SalaryComponent).filter(
        SalaryComponent.employee_id == employee_id,
        SalaryComponent.is_active == True,
    ).all()

    earned = 0.0
    for comp in components:
        if comp.component_type == "fixed" and total_wd > 0:
            earned += comp.value * (worked / total_wd)

    # Транзакции за предыдущие периоды. Фильтруем по локальной
    # дате (`_local_date_col`) — тоже самое, что в PnL/Cashflow,
    # иначе вечерние транзакции могут «уезжать» в следующий период.
    txs = db.query(FinanceTransaction).filter(
        FinanceTransaction.employee_id == employee_id,
        _local_date_col(FinanceTransaction.created_at) >= start,
        _local_date_col(FinanceTransaction.created_at) <= end,
    ).all()
    advance = sum(t.amount for t in txs if t.category == "advance")
    bonus = sum(t.amount for t in txs if t.category == "bonus")
    penalty = sum(t.amount for t in txs if t.category == "penalty")
    paid = sum(t.amount for t in txs if t.category == "salary")

    return (earned - penalty) - advance - bonus - paid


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
    #
    # B14: фильтруем по `Order.day_date` (операционный день), а не по
    # `Order.created_at`. Заказ, открытый 30-го в 23:55 и закрытый 1-го
    # в 00:30 принадлежит к операционному дню `day_date=30` и должен
    # учитываться в зарплате за май, а не за июнь. `day_date` уже
    # проставляется при создании заказа и проиндексирован
    # (`ix_orders_day_status`). Для безопасности — на случай старых
    # записей без `day_date` — фолбэк на `closed_at` (для paid)
    # и `created_at` (для общего оборота).
    paid_sales = db.query(
        func.sum(Order.total_amount - func.coalesce(Order.discount_amount, 0))
    ).filter(
        Order.waiter_id == employee_id,
        Order.status == OrderStatus.paid,
        func.coalesce(
            Order.day_date,
            func.date(Order.closed_at),
            func.date(Order.created_at),
        ) >= date_from,
        func.coalesce(
            Order.day_date,
            func.date(Order.closed_at),
            func.date(Order.created_at),
        ) <= date_to,
    ).scalar() or 0.0

    # Суммарный «продажный» оборот (с долгами и free) — показываем в UI как
    # контрольную цифру, но бонусы по ней не начисляются. Здесь так же
    # фильтруем по `day_date`, чтобы оборот соотносился с зарплатой
    # за тот же операционный период.
    total_sales = db.query(func.sum(Order.total_amount)).filter(
        Order.waiter_id == employee_id,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free]),
        func.coalesce(
            Order.day_date,
            func.date(Order.closed_at),
            func.date(Order.created_at),
        ) >= date_from,
        func.coalesce(
            Order.day_date,
            func.date(Order.closed_at),
            func.date(Order.created_at),
        ) <= date_to,
    ).scalar() or 0.0

    # 4. Сервисный сбор. Режимов три (см. services/service_fee.py):
    #    • `waiter` (`[off_cash]`): сбор отдан напрямую официанту — это
    #      реальная зарплатная задолженность перед ним.
    #    • `cash`   (`[on_cash]`, employee_id=None): сбор — доход кафе,
    #      к зарплате официанта отношения не имеет.
    #    • `both`   (`[on_cash]`, employee_id=waiter): сбор физически в
    #      кассе, а на карточку официанта заносится только справочно —
    #      хозяин вручную выплачивает официанту и сам создаёт расход.
    #      Поэтому в «остаток к выплате» этот сбор не добавляем, но
    #      показываем как «заработано сервиса» для информации.
    service_fee_rows = db.query(FinanceTransaction).filter(
        FinanceTransaction.type == "income",
        FinanceTransaction.category == "service_fee",
        FinanceTransaction.employee_id == employee_id,
        _local_date_col(FinanceTransaction.created_at) >= date_from,
        _local_date_col(FinanceTransaction.created_at) <= date_to,
    ).all()
    from services.service_fee import is_on_cash_transaction as _is_on_cash_sf
    service_collected_earned = sum(t.amount for t in service_fee_rows)
    # Сколько сбор реально формирует долг заведения перед официантом
    # (только `[off_cash]`, т.е. режим `waiter`).
    service_collected = sum(
        t.amount for t in service_fee_rows if not _is_on_cash_sf(t.comment)
    )
    # Сколько сбора осело в кассе (режим `both`) — отображается как
    # «заработано по сервису» и каждый раз уменьшается на сумму уже
    # выплаченного сбора (category=service_payout), чтобы не
    # накапливалось бесконечно. См. routers/hr.py::pay_service_fee.
    service_on_cash_earned = service_collected_earned - service_collected
    service_paid_out = db.query(
        func.coalesce(func.sum(FinanceTransaction.amount), 0.0)
    ).filter(
        FinanceTransaction.type == "expense",
        FinanceTransaction.category == "service_payout",
        FinanceTransaction.employee_id == employee_id,
        _local_date_col(FinanceTransaction.created_at) >= date_from,
        _local_date_col(FinanceTransaction.created_at) <= date_to,
    ).scalar() or 0.0
    service_paid_out = float(service_paid_out)
    service_collected_on_cash = max(0.0, service_on_cash_earned - service_paid_out)
    # Для отображения на карточке: сколько осталось незакрытого
    # «информационного» сбора (с учётом уже выплаченных сумм).
    service_collected_info = service_collected + service_collected_on_cash

    # Показываем максимальный процент из активных правил расписания.
    # Если правил нет — fallback на legacy service_fee_percent.
    from sqlalchemy import func as _sqla_func
    max_rule = db.query(_sqla_func.max(ServiceFeeSchedule.percent)).filter(
        ServiceFeeSchedule.is_active.is_(True)
    ).scalar()
    if max_rule is not None:
        service_fee_pct = float(max_rule)
    else:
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
            # База — только тот сбор, который должен попасть в зарплату
            # официанта (`[off_cash]`, режим `waiter`). В режимах `cash`
            # и `both` сбор осел в кассе, а хозяин выплачивает официанту
            # вручную отдельным расходом — поэтому в начислении не учитывается.
            amount = service_collected * comp.value / 100.0
            service_bonus += amount
            # Информационная сумма для режима `both`: сколько сбора
            # фактически заработал официант, даже если в кассе.
            service_info_amount = service_collected_info * comp.value / 100.0
            components_detail.append({
                "type": "service_percent",
                "employee_share_percent": comp.value,
                "global_service_fee": service_fee_pct,
                "service_income": round(service_collected, 2),
                "service_income_info": round(service_collected_info, 2),
                "service_income_on_cash": round(service_collected_on_cash, 2),
                "amount": round(amount, 2),
                "amount_info": round(service_info_amount, 2),
            })

    base_salary = fixed_total
    total_bonus = sales_bonus + service_bonus
    total_earned = base_salary + total_bonus

    # 6. Транзакции (авансы, премии, штрафы, выплаты). Фильтруем по локальной
    # дате — чтобы суммы совпадали с PnL/Cashflow по тому же периоду.
    transactions = db.query(FinanceTransaction).filter(
        FinanceTransaction.employee_id == employee_id,
        _local_date_col(FinanceTransaction.created_at) >= date_from,
        _local_date_col(FinanceTransaction.created_at) <= date_to,
    ).all()

    advance = sum(t.amount for t in transactions if t.category == "advance")
    bonus = sum(t.amount for t in transactions if t.category == "bonus")
    penalty = sum(t.amount for t in transactions if t.category == "penalty")
    paid_salary = sum(t.amount for t in transactions if t.category == "salary")

    # 7. Итоговая сумма к выплате.
    #
    # Схема учёта:
    #   • `total_earned`  — что сотрудник заработал за период
    #                        (ставка + авто-бонусы по продажам/сервису).
    #   • `penalty`       — удержание (уменьшает начисленное).
    #   • `advance`, `bonus`, `paid_salary` — деньги, которые уже УШЛИ
    #     из кассы сотруднику (все трое создают FT type=expense).
    #     Поэтому все трое уменьшают остаток, который мы ещё должны.
    #
    # Раньше `bonus` ошибочно прибавлялся к `final_salary`, из-за
    # чего он удваивался: один раз уходил деньгами из кассы и второй
    # раз висел «долгом заведения перед сотрудником».
    final_salary = total_earned - penalty
    balance = final_salary - advance - bonus - paid_salary

    # 8. Кросс-периодный баланс: долг/переплата из прошлых периодов.
    carryover = round(_carryover_balance(db, employee_id, date_from), 2)
    balance_total = round(balance + carryover, 2)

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
        # Справочно: сколько сбора заработано за период всего и сколько
        # осело в кассе (режим `both`), с учётом уже выплаченных сумм.
        # В режиме `both` `service_collected_on_cash` — это то, что
        # хозяин ещё НЕ выплатил официанту (через кнопку «Выплатить
        # сервисный сбор»).  После выплаты значение уменьшается.
        "service_collected": round(service_collected_info, 2),
        "service_collected_on_cash": round(service_collected_on_cash, 2),
        "service_paid_out": round(service_paid_out, 2),
        "service_on_cash_earned": round(service_on_cash_earned, 2),

        "advance": round(advance, 2),
        "bonus_manual": round(bonus, 2),
        "penalty": round(penalty, 2),
        "paid": round(paid_salary, 2),

        "final_salary": round(final_salary, 2),
        "balance": round(balance, 2),
        "carryover": carryover,
        "balance_total": balance_total,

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
