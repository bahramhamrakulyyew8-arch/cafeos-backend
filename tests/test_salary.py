"""
Тесты для services/salary_service.py — расчёт зарплаты.
SQLite in-memory (подменяется через conftest.py).
"""
import pytest
from datetime import date, datetime, timedelta

from sqlalchemy.orm import sessionmaker

# conftest.py уже подменил модуль database
import database

from models import (
    User, UserRole, Attendance, FinanceTransaction,
    SalaryComponent, Order, OrderStatus, Settings,
)
from services.salary_service import calculate_salary, generate_attendance, _carryover_balance

TestSession = sessionmaker(bind=database.engine)


@pytest.fixture(autouse=True)
def db():
    """Создаём таблицы, открываем сессию, откатываем после теста."""
    database.Base.metadata.create_all(bind=database.engine)
    session = TestSession()
    yield session
    session.close()
    database.Base.metadata.drop_all(bind=database.engine)


def _make_employee(db, full_name="Тест", work_days=None, role=UserRole.waiter):
    emp = User(
        full_name=full_name,
        role=role,
        work_days=work_days if work_days is not None else [1, 2, 3, 4, 5],
        is_active=True,
        has_account=False,
        created_at=datetime(2025, 1, 1),
    )
    db.add(emp)
    db.commit()
    db.refresh(emp)
    return emp


def _add_component(db, emp_id, component_type, value):
    c = SalaryComponent(
        employee_id=emp_id,
        component_type=component_type,
        value=value,
        is_active=True,
    )
    db.add(c)
    db.commit()


def _add_attendance(db, emp_id, d, status="worked"):
    a = Attendance(employee_id=emp_id, date=d, status=status)
    db.add(a)
    db.commit()


def _add_transaction(db, emp_id, category, amount, dt=None):
    t = FinanceTransaction(
        type="expense" if category != "penalty" else "internal",
        category=category,
        employee_id=emp_id,
        amount=amount,
        created_at=dt or datetime(2025, 5, 15),
    )
    db.add(t)
    db.commit()


# ── Тесты ──────────────────────────────────────────────────────

class TestCalculateSalary:

    def test_zero_worked_days(self, db):
        """0 отработанных дней → fixed_total = 0."""
        emp = _make_employee(db)
        _add_component(db, emp.id, "fixed", 30000)
        for day in range(1, 11):
            _add_attendance(db, emp.id, date(2025, 5, day), "scheduled")

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 10))
        assert result["base_salary"] == 0.0
        assert result["balance"] == 0.0

    def test_normal_calculation(self, db):
        """Нормальный расчёт: отработал часть дней."""
        emp = _make_employee(db, work_days=[1, 2, 3, 4, 5])
        _add_component(db, emp.id, "fixed", 30000)

        worked_count = 0
        current = date(2025, 5, 1)
        while current <= date(2025, 5, 31):
            wd = current.weekday() + 1
            if wd in [1, 2, 3, 4, 5]:
                if worked_count < 10:
                    _add_attendance(db, emp.id, current, "worked")
                    worked_count += 1
                else:
                    _add_attendance(db, emp.id, current, "scheduled")
            else:
                _add_attendance(db, emp.id, current, "off")
            current += timedelta(days=1)

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 31))
        total_wd = result["total_work_days"]
        expected = round(30000 * (10 / total_wd), 2)
        assert result["base_salary"] == expected
        assert result["worked_days"] == 10

    def test_overpayment_negative_balance(self, db):
        """Аванс больше начисленного → отрицательный баланс."""
        emp = _make_employee(db)
        _add_component(db, emp.id, "fixed", 10000)
        _add_attendance(db, emp.id, date(2025, 5, 5), "worked")
        _add_transaction(db, emp.id, "advance", 50000, datetime(2025, 5, 6))

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 31))
        assert result["balance"] < 0

    def test_penalty_exceeds_salary(self, db):
        """Штраф больше ЗП → отрицательный final_salary."""
        emp = _make_employee(db)
        _add_component(db, emp.id, "fixed", 5000)
        _add_attendance(db, emp.id, date(2025, 5, 5), "worked")
        _add_transaction(db, emp.id, "penalty", 100000, datetime(2025, 5, 6))

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 31))
        assert result["final_salary"] < 0

    def test_bonus_not_doubled(self, db):
        """Бонус (премия) не удваивается."""
        emp = _make_employee(db)
        _add_component(db, emp.id, "fixed", 30000)

        current = date(2025, 5, 1)
        while current <= date(2025, 5, 31):
            wd = current.weekday() + 1
            if wd in [1, 2, 3, 4, 5]:
                _add_attendance(db, emp.id, current, "worked")
            else:
                _add_attendance(db, emp.id, current, "off")
            current += timedelta(days=1)

        _add_transaction(db, emp.id, "bonus", 5000, datetime(2025, 5, 15))

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 31))
        assert result["total_earned"] == result["base_salary"] + result["bonus_total"]
        expected_balance = result["final_salary"] - result["advance"] - result["bonus_manual"] - result["paid"]
        assert abs(result["balance"] - expected_balance) < 0.01

    def test_carryover_balance(self, db):
        """Кросс-периодный баланс: невыплаченный остаток переносится."""
        emp = _make_employee(db)
        _add_component(db, emp.id, "fixed", 30000)

        for d in [1, 2, 3, 4, 7]:
            _add_attendance(db, emp.id, date(2025, 4, d), "worked")

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 31))
        assert result["carryover"] > 0
        assert result["balance_total"] == round(result["balance"] + result["carryover"], 2)

    def test_employee_not_found(self, db):
        """Несуществующий сотрудник → ValueError."""
        with pytest.raises(ValueError, match="не найден"):
            calculate_salary(db, 99999, date(2025, 5, 1), date(2025, 5, 31))

    def test_no_components(self, db):
        """Сотрудник без компонентов зарплаты → все нули."""
        emp = _make_employee(db)
        _add_attendance(db, emp.id, date(2025, 5, 5), "worked")

        result = calculate_salary(db, emp.id, date(2025, 5, 1), date(2025, 5, 31))
        assert result["base_salary"] == 0.0
        assert result["total_earned"] == 0.0


class TestGenerateAttendance:

    def test_manual_mode_scheduled(self, db):
        """В режиме manual плановые дни → scheduled."""
        emp = _make_employee(db, work_days=[1, 2, 3, 4, 5])
        s = Settings(key="attendance_mode", value="manual")
        db.add(s)
        db.commit()

        generate_attendance(db, emp, date(2025, 5, 5), date(2025, 5, 5))
        att = db.query(Attendance).filter(
            Attendance.employee_id == emp.id,
            Attendance.date == date(2025, 5, 5),
        ).first()
        assert att is not None
        assert att.status == "scheduled"

    def test_auto_worked_mode(self, db):
        """В режиме auto_worked плановые дни → worked."""
        emp = _make_employee(db, work_days=[1, 2, 3, 4, 5])
        s = Settings(key="attendance_mode", value="auto_worked")
        db.add(s)
        db.commit()

        generate_attendance(db, emp, date(2025, 5, 5), date(2025, 5, 5))
        att = db.query(Attendance).filter(
            Attendance.employee_id == emp.id,
            Attendance.date == date(2025, 5, 5),
        ).first()
        assert att is not None
        assert att.status == "worked"

    def test_individual_attendance_mode(self, db):
        """Индивидуальный режим переопределяет глобальный."""
        emp = _make_employee(db, work_days=[1, 2, 3, 4, 5])
        emp.attendance_mode = "auto_worked"
        db.commit()
        s = Settings(key="attendance_mode", value="manual")
        db.add(s)
        db.commit()

        generate_attendance(db, emp, date(2025, 5, 5), date(2025, 5, 5))
        att = db.query(Attendance).filter(
            Attendance.employee_id == emp.id,
            Attendance.date == date(2025, 5, 5),
        ).first()
        assert att is not None
        assert att.status == "worked"

    def test_off_day_always_off(self, db):
        """Нерабочий день → всегда off."""
        emp = _make_employee(db, work_days=[1, 2, 3, 4, 5])
        s = Settings(key="attendance_mode", value="auto_worked")
        db.add(s)
        db.commit()

        generate_attendance(db, emp, date(2025, 5, 4), date(2025, 5, 4))
        att = db.query(Attendance).filter(
            Attendance.employee_id == emp.id,
            Attendance.date == date(2025, 5, 4),
        ).first()
        assert att is not None
        assert att.status == "off"

    def test_no_work_days_returns_zero(self, db):
        """Сотрудник без графика → 0 записей."""
        emp = _make_employee(db, work_days=[])
        count = generate_attendance(db, emp, date(2025, 5, 1), date(2025, 5, 31))
        assert count == 0
