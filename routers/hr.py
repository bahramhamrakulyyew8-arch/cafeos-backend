"""
CaféOS — Кадры и финансы (Должности, Сотрудники, Учёт, Зарплата)
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Optional, List
from datetime import date, datetime, time
from models import Settings, Order, OrderStatus
from datetime import timedelta

from database import get_db
from models import (
    Position, User, Attendance, FinanceTransaction, UserRole, SalaryComponent
)
from routers.auth import (
    get_current_user, require_manager_or_admin, require_permission, hash_password,
    permissions_to_storage, normalize_permissions
)
from models import User as UserModel
from services.salary_service import calculate_salary, generate_attendance

router = APIRouter()

# ============================================================
# Эндпоинт для POS (список сотрудников)
# ============================================================
@router.get("/")
def get_staff_list_for_pos(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Список сотрудников для выбора официанта в POS"""
    employees = db.query(User).filter(User.is_active == True).order_by(User.full_name).all()
    staff_list = [
        {
            "id": emp.id,
            "full_name": emp.full_name,
            "role": emp.role.value,
            "position_name": emp.position.name if emp.position else None,
        }
        for emp in employees
    ]
    return {"staff": staff_list}


# ============================================================
# Pydantic Схемы
# ============================================================

class PositionBase(BaseModel):
    name: str

class PositionCreate(PositionBase):
    pass

class PositionOut(PositionBase):
    id: int
    model_config = ConfigDict(from_attributes=True)

# --- Компоненты Зарплаты ---
class SalaryComponentIn(BaseModel):
    component_type: str  # "fixed", "sales_percent", "service_percent"
    value: float = 0.0
    is_active: bool = True

class SalaryComponentOut(SalaryComponentIn):
    id: int
    model_config = ConfigDict(from_attributes=True)

# --- Сотрудники ---
class EmployeeCreate(BaseModel):
    full_name: str
    username: Optional[str] = None
    password: Optional[str] = None
    role: str = "waiter"
    phone: Optional[str] = None
    position_id: Optional[int] = None
    work_days: Optional[List[int]] = None
    shift_start: Optional[str] = None
    shift_end: Optional[str] = None
    has_account: bool = True
    permissions: Optional[str | List[str]] = None
    payout_type: Optional[str] = None
    salary_components: List[SalaryComponentIn] = []
    model_config = ConfigDict(extra="ignore")

class EmployeeUpdate(BaseModel):
    full_name: Optional[str] = None
    username: Optional[str] = None
    phone: Optional[str] = None
    position_id: Optional[int] = None
    work_days: Optional[List[int]] = None
    shift_start: Optional[str] = None
    shift_end: Optional[str] = None
    role: Optional[str] = None
    payout_type: Optional[str] = None
    password: Optional[str] = None
    is_active: Optional[bool] = None
    has_account: Optional[bool] = None
    permissions: Optional[str | List[str]] = None
    salary_components: Optional[List[SalaryComponentIn]] = None
    model_config = ConfigDict(extra="ignore")

class EmployeeOut(BaseModel):
    id: int
    username: Optional[str]
    full_name: str
    role: str
    phone: Optional[str]
    is_active: bool
    position_id: Optional[int]
    position_name: Optional[str] = None
    work_days: Optional[List[int]]
    shift_start: Optional[str] = None
    shift_end: Optional[str] = None
    has_account: bool
    permissions: Optional[List[str]]
    created_at: Optional[datetime]
    payout_type: Optional[str] = None
    salary_components: List[SalaryComponentOut] = []
    model_config = ConfigDict(from_attributes=True)

# --- Прочие схемы ---
class AttendanceCreate(BaseModel):
    employee_id: int
    date: date
    status: str = "worked"
    note: Optional[str] = None

class AttendanceOut(BaseModel):
    id: int
    employee_id: int
    date: date
    status: str
    note: Optional[str]
    created_at: Optional[datetime]
    model_config = ConfigDict(from_attributes=True)

class AttendanceUpdate(BaseModel):
    status: Optional[str] = None
    note: Optional[str] = None

_ALLOWED_FT_TYPES = {"income", "expense"}
_ALLOWED_FT_CATEGORIES = {
    # Расходы
    "expense", "product", "advance", "salary", "bonus", "penalty",
    "supplier_payment", "debt_payment", "owner_withdrawal",
    # Доходы
    "order_income", "debt_repayment", "service_fee", "manual_income",
}

class FinanceTransactionCreate(BaseModel):
    type: str
    category: str
    employee_id: Optional[int] = None
    amount: float = Field(gt=0)
    comment: Optional[str] = None

    @field_validator("type")
    @classmethod
    def _v_type(cls, v: str) -> str:
        if v not in _ALLOWED_FT_TYPES:
            raise ValueError(f"type должен быть одним из {_ALLOWED_FT_TYPES}")
        return v

    @field_validator("category")
    @classmethod
    def _v_cat(cls, v: str) -> str:
        if v not in _ALLOWED_FT_CATEGORIES:
            raise ValueError(f"category должен быть одним из {_ALLOWED_FT_CATEGORIES}")
        return v

class FinanceTransactionOut(BaseModel):
    id: int
    type: str
    category: str
    employee_id: Optional[int]
    amount: float
    comment: Optional[str]
    created_at: datetime
    model_config = ConfigDict(from_attributes=True)

class AdvanceRequest(BaseModel):
    amount: float
    comment: Optional[str] = "Аванс"

class PaySalaryRequest(BaseModel):
    amount: float
    comment: Optional[str] = "Заработная плата"
    period_from: Optional[date] = None
    period_to: Optional[date] = None
    allow_partial: bool = True

class BonusPenaltyRequest(BaseModel):
    amount: float
    comment: Optional[str] = None


# ============================================================
# Вспомогательные функции
# ============================================================

def _emp_to_dict(emp: User) -> dict:
    return {
        "id": emp.id,
        "username": emp.username,
        "full_name": emp.full_name,
        "role": emp.role.value,
        "phone": emp.phone,
        "is_active": emp.is_active,
        "position_id": emp.position_id,
        "position_name": emp.position.name if emp.position else None,
        "work_days": emp.work_days,
        "shift_start": emp.shift_start.strftime("%H:%M") if emp.shift_start else None,
        "shift_end": emp.shift_end.strftime("%H:%M") if emp.shift_end else None,
        "has_account": emp.has_account,
        "permissions": normalize_permissions(emp.permissions),
        "created_at": emp.created_at,
        "payout_type": getattr(emp, "payout_type", None),
        "salary_components": [
            {
                "id": c.id,
                "component_type": c.component_type,
                "value": c.value,
                "is_active": c.is_active,
            }
            for c in emp.salary_components
        ]
    }

def _parse_time(time_str: Optional[str]) -> Optional[time]:
    if not time_str:
        return None
    try:
        return datetime.strptime(time_str, "%H:%M").time()
    except ValueError:
        raise HTTPException(400, f"Неверный формат времени: {time_str}. Ожидается ЧЧ:ММ")

def _sync_salary_components(db: Session, employee: User, components_data: List):
    db.query(SalaryComponent).filter(SalaryComponent.employee_id == employee.id).delete()
    db.flush()
    if components_data:
        for comp in components_data:
            if isinstance(comp, dict):
                ct = comp.get("component_type")
                val = comp.get("value")
                act = comp.get("is_active", True)
            else:
                ct = comp.component_type
                val = comp.value
                act = comp.is_active
            if ct and val is not None:
                new_comp = SalaryComponent(
                    employee_id=employee.id,
                    component_type=ct,
                    value=float(val),
                    is_active=act
                )
                db.add(new_comp)


# ============================================================
# POSITIONS (Должности)
# ============================================================

@router.post("/positions", response_model=PositionOut)
def create_position(
    data: PositionCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    if db.query(Position).filter(Position.name == data.name).first():
        raise HTTPException(400, "Должность с таким названием уже существует")
    pos = Position(**data.model_dump())
    db.add(pos)
    db.commit()
    db.refresh(pos)
    return pos

@router.get("/positions", response_model=List[PositionOut])
def list_positions(
    db: Session = Depends(get_db),
    user: UserModel = Depends(get_current_user)
):
    return db.query(Position).order_by(Position.name).all()

@router.put("/positions/{pos_id}", response_model=PositionOut)
def update_position(
    pos_id: int,
    data: PositionBase,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    pos = db.query(Position).filter(Position.id == pos_id).first()
    if not pos:
        raise HTTPException(404, "Должность не найдена")
    pos.name = data.name
    db.commit()
    db.refresh(pos)
    return pos

@router.delete("/positions/{pos_id}")
def delete_position(
    pos_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    pos = db.query(Position).filter(Position.id == pos_id).first()
    if not pos:
        raise HTTPException(404, "Должность не найдена")
    db.delete(pos)
    db.commit()
    return {"success": True}


# ============================================================
# EMPLOYEES (Сотрудники)
# ============================================================

@router.post("/employees", response_model=EmployeeOut)
def create_employee(
    data: EmployeeCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    try:
        if data.has_account:
            if not data.username or not data.password:
                raise HTTPException(400, "Логин и пароль обязательны при создании учётной записи")
            if db.query(User).filter(User.username == data.username).first():
                raise HTTPException(400, "Логин уже занят")
            hashed_pwd = hash_password(data.password)
        else:
            hashed_pwd = None

        role_value = UserRole.waiter
        if isinstance(data.role, str):
            try:
                role_value = UserRole(data.role.lower())
            except ValueError:
                role_value = UserRole.waiter

        emp = User(
            username=data.username if data.has_account else None,
            full_name=data.full_name,
            password=hashed_pwd,
            role=role_value,
            phone=data.phone,
            position_id=data.position_id,
            work_days=data.work_days,
            shift_start=_parse_time(data.shift_start),
            shift_end=_parse_time(data.shift_end),
            has_account=data.has_account,
            permissions=permissions_to_storage(data.permissions) if data.has_account else None,
            payout_type=data.payout_type,
            is_active=True
        )
        db.add(emp)
        db.flush()

        if data.salary_components:
            _sync_salary_components(db, emp, data.salary_components)

        db.commit()
        db.refresh(emp)
        return _emp_to_dict(emp)

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        import traceback; traceback.print_exc()
        raise HTTPException(500, f"Ошибка сервера при создании: {str(e)}")


@router.get("/employees/summary")
def get_employees_summary(
    date_from: date = Query(...),
    date_to: date = Query(...),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    employees = db.query(User).filter(User.is_active == True).order_by(User.full_name).all()
    result = []
    for emp in employees:
        try:
            salary_data = calculate_salary(db, emp.id, date_from, date_to)
        except ValueError:
            continue
        position_name = emp.position.name if emp.position else None
        base_salary = salary_data.get("base_salary", 0.0)
        bonus = salary_data.get("bonus_total", 0.0)
        bonus_manual = salary_data.get("bonus_manual", 0.0)
        penalty = salary_data.get("penalty", 0.0)
        paid = salary_data.get("paid", 0.0)
        balance = salary_data.get("balance", 0.0)
        # Заработано = фикс + проценты с продаж/сервиса + ручные бонусы − штрафы.
        # Без этого `bonus_manual` не отображался у бухгалтерии.
        earned = base_salary + bonus + bonus_manual - penalty
        result.append({
            "id": emp.id,
            "full_name": emp.full_name,
            "position_name": position_name,
            "is_active": emp.is_active,
            "balance": round(balance, 2),
            "earned": round(earned, 2),
            "paid": round(paid, 2)
        })
    return result


@router.get("/employees", response_model=List[EmployeeOut])
def list_employees(
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    employees = db.query(User).order_by(User.full_name).all()
    return [_emp_to_dict(emp) for emp in employees]


@router.get("/employees/{emp_id}", response_model=EmployeeOut)
def get_employee(
    emp_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    return _emp_to_dict(emp)


@router.get("/employees/{emp_id}/dashboard")
def get_employee_dashboard(
    emp_id: int,
    date_from: date = Query(...),
    date_to: date = Query(...),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    generate_attendance(db, emp, date_from, date_to)

    schedule_desc = None
    if emp.work_days:
        days = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        schedule_desc = ", ".join(days[d-1] for d in emp.work_days if 1 <= d <= 7)
        if emp.shift_start and emp.shift_end:
            schedule_desc += f" ({emp.shift_start.strftime('%H:%M')}-{emp.shift_end.strftime('%H:%M')})"

    employee_info = {
        "id": emp.id,
        "full_name": emp.full_name,
        "position": emp.position.name if emp.position else None,
        "schedule": schedule_desc,
        "work_days": emp.work_days,
        "shift_start": emp.shift_start.strftime("%H:%M") if emp.shift_start else None,
        "shift_end": emp.shift_end.strftime("%H:%M") if emp.shift_end else None,
        "is_active": emp.is_active,
        "has_account": emp.has_account,
        "payout_type": getattr(emp, "payout_type", None),
        "salary_components": [
            {"component_type": c.component_type, "value": c.value, "is_active": c.is_active}
            for c in emp.salary_components
        ]
    }

    try:
        salary_data = calculate_salary(db, emp_id, date_from, date_to)
    except ValueError as e:
        raise HTTPException(400, str(e))

    earned = (
        salary_data["base_salary"]
        + salary_data["bonus_total"]
        + salary_data.get("bonus_manual", 0)
        - salary_data["penalty"]
    )
    finance = {
        "earned": round(earned, 2),
        "advance": round(salary_data["advance"], 2),
        "bonus": round(salary_data["bonus_total"] + salary_data.get("bonus_manual", 0), 2),
        "penalty": round(salary_data["penalty"], 2),
        "paid": round(salary_data["paid"], 2),
        "balance": round(salary_data["balance"], 2)
    }

    return {"employee": employee_info, "finance": finance}


@router.put("/employees/{emp_id}", response_model=EmployeeOut)
def update_employee(
    emp_id: int,
    data: EmployeeUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")

    update_data = data.model_dump(exclude_unset=True)
    components_data = update_data.pop("salary_components", None)

    if "username" in update_data and update_data["username"]:
        conflict = db.query(User).filter(
            User.username == update_data["username"],
            User.id != emp_id
        ).first()
        if conflict:
            raise HTTPException(400, "Логин уже занят другим сотрудником")

    if "password" in update_data and update_data["password"]:
        update_data["password"] = hash_password(update_data["password"])

    if "shift_start" in update_data and update_data["shift_start"]:
        update_data["shift_start"] = _parse_time(update_data["shift_start"])
    if "shift_end" in update_data and update_data["shift_end"]:
        update_data["shift_end"] = _parse_time(update_data["shift_end"])

    if "role" in update_data and update_data["role"]:
        try:
            update_data["role"] = UserRole(update_data["role"].lower())
        except ValueError:
            pass

    if "permissions" in update_data:
        update_data["permissions"] = permissions_to_storage(update_data["permissions"])

    for field, value in update_data.items():
        setattr(emp, field, value)

    if components_data is not None:
        _sync_salary_components(db, emp, components_data)

    db.commit()
    db.refresh(emp)
    return _emp_to_dict(emp)


@router.delete("/employees/{emp_id}")
def deactivate_employee(
    emp_id: int,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    emp.is_active = False
    db.commit()
    return {"success": True}


# ============================================================
# ATTENDANCE & FINANCE
# ============================================================

@router.post("/attendance", response_model=AttendanceOut)
def mark_attendance(
    data: AttendanceCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    existing = db.query(Attendance).filter(
        Attendance.employee_id == data.employee_id,
        Attendance.date == data.date
    ).first()
    if existing:
        existing.status = data.status
        existing.note = data.note
        db.commit()
        db.refresh(existing)
        return existing

    att = Attendance(**data.model_dump())
    db.add(att)
    db.commit()
    db.refresh(att)
    return att


@router.get("/attendance", response_model=List[AttendanceOut])
def list_attendance(
    employee_id: Optional[int] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    q = db.query(Attendance)
    if employee_id:
        q = q.filter(Attendance.employee_id == employee_id)
    if date_from:
        q = q.filter(Attendance.date >= date_from)
    if date_to:
        q = q.filter(Attendance.date <= date_to)
    return q.order_by(Attendance.date.desc()).all()


@router.get("/employees/{emp_id}/attendance")
def get_employee_attendance(
    emp_id: int,
    date_from: date = Query(...),
    date_to: date = Query(...),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    generate_attendance(db, emp, date_from, date_to)

    records = db.query(Attendance).filter(
        Attendance.employee_id == emp_id,
        Attendance.date >= date_from,
        Attendance.date <= date_to
    ).order_by(Attendance.date).all()

    return [
        {"id": att.id, "date": att.date.isoformat(), "status": att.status, "note": att.note}
        for att in records
    ]


@router.put("/attendance/{att_id}", response_model=AttendanceOut)
def update_attendance(
    att_id: int,
    data: AttendanceUpdate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    att = db.query(Attendance).filter(Attendance.id == att_id).first()
    if not att:
        raise HTTPException(404, "Запись не найдена")
    if data.status is not None:
        att.status = data.status
    if data.note is not None:
        att.note = data.note

    db.commit()
    db.refresh(att)
    return att


@router.post("/finance", response_model=FinanceTransactionOut)
def create_finance_transaction(
    data: FinanceTransactionCreate,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("finance"))
):
    """Создаёт ручную FinanceTransaction. Доступ — только право
    `finance` (а не `staff`). category и type строго валидируются.
    Поля created_at/order_id/debt_id/etc. задать через этот эндпоинт
    нельзя — только через бизнес-операции (оплата заказа, погашение
    долга и т.п.).
    """
    payload = data.model_dump()
    # type/category уже провалидированы Pydantic — допустимое подмножество.
    trans = FinanceTransaction(**payload)
    db.add(trans)
    db.commit()
    db.refresh(trans)
    return trans


@router.get("/finance", response_model=List[FinanceTransactionOut])
def list_finance_transactions(
    employee_id: Optional[int] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    category: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=5000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("finance"))
):
    """Список финтранзакций. Доступ — право `finance`. По умолчанию
    отдаёт не больше 500 записей; используйте limit/offset для
    постраничной выборки."""
    q = db.query(FinanceTransaction)
    if employee_id:
        q = q.filter(FinanceTransaction.employee_id == employee_id)
    if date_from:
        q = q.filter(FinanceTransaction.created_at >= datetime.combine(date_from, time.min))
    if date_to:
        q = q.filter(FinanceTransaction.created_at <= datetime.combine(date_to, time.max))
    if category:
        q = q.filter(FinanceTransaction.category == category)
    return q.order_by(FinanceTransaction.created_at.desc()).offset(offset).limit(limit).all()


@router.get("/employees/{emp_id}/salary")
def get_employee_salary(
    emp_id: int,
    date_from: date = Query(...),
    date_to: date = Query(...),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    generate_attendance(db, emp, date_from, date_to)

    try:
        result = calculate_salary(db, emp_id, date_from, date_to)
        return result
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/employees/{emp_id}/advance")
def give_advance(
    emp_id: int,
    data: AdvanceRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    tx = FinanceTransaction(
        type="expense",
        category="advance",
        employee_id=emp_id,
        amount=data.amount,
        comment=data.comment or "Аванс"
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return {"success": True, "transaction_id": tx.id}


@router.post("/employees/{emp_id}/pay")
def pay_salary(
    emp_id: int,
    data: PaySalaryRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")

    if data.amount <= 0:
        raise HTTPException(400, "Сумма выплаты должна быть положительной")

    # Рассчитываем баланс сотрудника за указанный период (или за текущий месяц)
    today = date.today()
    period_from = data.period_from or today.replace(day=1)
    period_to = data.period_to or today

    try:
        calc = calculate_salary(db, emp_id, period_from, period_to)
        balance = calc.get("balance", 0.0)
        advance = calc.get("advance", 0.0)
        earned = calc.get("total_earned", 0.0)
    except Exception as e:
        calc = None
        balance = 0.0
        advance = 0.0
        earned = 0.0

    warnings = []
    note = ""

    # Если сумма выплаты больше баланса — это либо перевыплата, либо
    # частичная выплата после авансов, которая уменьшает долг сотрудника.
    if calc is not None and data.amount > balance + 0.01:
        overage = round(data.amount - balance, 2)
        if balance < 0:
            warnings.append(
                f"Сотрудник имел задолженность {abs(balance):.0f} m (аванс превышал заработанное). "
                f"Выплата {data.amount:.0f} m уменьшает долг; остаток долга: {max(0, abs(balance) - data.amount):.0f} m"
            )
        else:
            warnings.append(
                f"Выплата превышает расчётный баланс на {overage:.0f} m. "
                f"Записано как аванс в счёт будущих периодов."
            )
        if not data.allow_partial and data.amount > balance + 0.01:
            raise HTTPException(
                400,
                f"Выплата {data.amount:.0f} m превышает баланс {balance:.0f} m. "
                "Используйте allow_partial=true для частичной/авансовой выплаты."
            )
        note = "; ".join(warnings)

    # Сумма, которая идёт в зарплату (в пределах заработанного)
    salary_part = min(data.amount, max(0.0, balance))
    advance_part = round(data.amount - salary_part, 2)

    created = []
    if salary_part > 0.01:
        tx_salary = FinanceTransaction(
            type="expense",
            category="salary",
            employee_id=emp_id,
            amount=salary_part,
            comment=(data.comment or "Заработная плата") + (
                f" (за {period_from.isoformat()} — {period_to.isoformat()})"
            )
        )
        db.add(tx_salary)
        created.append(tx_salary)

    if advance_part > 0.01:
        tx_adv = FinanceTransaction(
            type="expense",
            category="advance",
            employee_id=emp_id,
            amount=advance_part,
            comment="Частичная выплата / аванс в счёт следующего периода"
        )
        db.add(tx_adv)
        created.append(tx_adv)

    db.commit()
    for t in created:
        db.refresh(t)

    return {
        "success": True,
        "transaction_ids": [t.id for t in created],
        "salary_paid": round(salary_part, 2),
        "advance_recorded": advance_part,
        "balance_before": round(balance, 2),
        "balance_after": round(balance - data.amount, 2),
        "advance_total": round(advance, 2),
        "earned": round(earned, 2),
        "warnings": warnings,
        "note": note,
    }


@router.post("/employees/{emp_id}/bonus")
def give_bonus(
    emp_id: int,
    data: BonusPenaltyRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    tx = FinanceTransaction(
        type="expense",
        category="bonus",
        employee_id=emp_id,
        amount=data.amount,
        comment=data.comment or "Премия"
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return {"success": True, "transaction_id": tx.id}


@router.post("/employees/{emp_id}/penalty")
def give_penalty(
    emp_id: int,
    data: BonusPenaltyRequest,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")
    tx = FinanceTransaction(
        type="expense",
        category="penalty",
        employee_id=emp_id,
        amount=data.amount,
        comment=data.comment or "Штраф"
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return {"success": True, "transaction_id": tx.id}
    
@router.get("/employees/{emp_id}/daily_report")
def get_employee_daily_report(
    emp_id: int,
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    day: Optional[date] = Query(None, description="Алиас одного дня (date_from=date_to=day)"),
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("staff"))
):
    """Ежедневный отчёт по официанту: столы, выручка, начисленные проценты.

    Можно вызывать как ?day=YYYY-MM-DD (один день) или ?date_from=&date_to= (диапазон).
    """
    emp = db.query(User).filter(User.id == emp_id).first()
    if not emp:
        raise HTTPException(404, "Сотрудник не найден")

    # Резолвим параметры: day → date_from=date_to=day, иначе требуем оба
    if day is not None:
        date_from = date_from or day
        date_to = date_to or day
    if date_from is None or date_to is None:
        raise HTTPException(
            422,
            "Укажите ?day=YYYY-MM-DD или ?date_from=&date_to="
        )

    # Получаем все оплаченные заказы сотрудника за период
    orders = db.query(Order).filter(
        Order.waiter_id == emp_id,
        Order.status.in_([OrderStatus.paid, OrderStatus.debt, OrderStatus.free]),
        Order.created_at >= date_from,
        Order.created_at < date_to + timedelta(days=1)
    ).order_by(Order.created_at).all()

    # Группируем по дате
    daily_data = {}
    for order in orders:
        day = order.created_at.date().isoformat()
        if day not in daily_data:
            daily_data[day] = {
                "date": day,
                "table_ids": set(),
                "total_sales": 0.0,
                "orders": []
            }
        if order.table_id:
            daily_data[day]["table_ids"].add(order.table_id)
        daily_data[day]["total_sales"] += order.total_amount
        daily_data[day]["orders"].append({
            "order_number": order.order_number,
            "table": order.table.number if order.table else None,
            "total": order.total_amount
        })

    # Получаем глобальный сервисный сбор
    service_fee_setting = db.query(Settings).filter(Settings.key == "service_fee_percent").first()
    service_fee_pct = float(service_fee_setting.value) if service_fee_setting else 10.0

    # Компоненты сотрудника для расчёта процентов
    components = db.query(SalaryComponent).filter(
        SalaryComponent.employee_id == emp_id,
        SalaryComponent.is_active == True
    ).all()
    sales_pct = sum(c.value for c in components if c.component_type == "sales_percent")
    service_share_pct = sum(c.value for c in components if c.component_type == "service_percent")

    result = []
    for day, data in sorted(daily_data.items()):
        day_sales = data["total_sales"]
        earned_sales = day_sales * sales_pct / 100.0 if sales_pct else 0.0
        service_income = day_sales * service_fee_pct / 100.0
        earned_service = service_income * service_share_pct / 100.0 if service_share_pct else 0.0
        result.append({
            "date": day,
            "tables_count": len(data["table_ids"]),
            "total_sales": round(day_sales, 2),
            "earned_sales_percent": round(earned_sales, 2),
            "earned_service_percent": round(earned_service, 2),
            "orders": data["orders"]
        })

    return {
        "employee_id": emp_id,
        "employee_name": emp.full_name,
        "period": {"from": date_from.isoformat(), "to": date_to.isoformat()},
        "daily": result
    }
    
@router.get("/settings/{key}")
def get_setting(key: str, db: Session = Depends(get_db)):
    setting = db.query(Settings).filter(Settings.key == key).first()
    if not setting:
        raise HTTPException(404, f"Настройка '{key}' не найдена")
    return {"key": key, "value": setting.value}


class _SettingIn(BaseModel):
    value: str


@router.put("/settings/{key}")
def set_setting(
    key: str,
    data: _SettingIn,
    db: Session = Depends(get_db),
    user: UserModel = Depends(require_permission("settings"))
):
    setting = db.query(Settings).filter(Settings.key == key).first()
    if not setting:
        setting = Settings(key=key, value=data.value)
        db.add(setting)
    else:
        setting.value = data.value
    db.commit()
    return {"success": True, "key": key, "value": data.value}


@router.get("/settings")
def list_settings(db: Session = Depends(get_db),
                  user: UserModel = Depends(get_current_user)):
    items = db.query(Settings).all()
    return {"settings": [{"key": s.key, "value": s.value} for s in items]}