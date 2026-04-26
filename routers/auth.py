"""
CaféOS — Авторизация и управление сессиями
"""

from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from datetime import datetime, timedelta
from typing import Iterable
import bcrypt
import json
import jwt
import os

from database import get_db
from models import User, UserSession, UserRole

router = APIRouter()
security = HTTPBearer()

SECRET_KEY = os.getenv("SECRET_KEY", "cafeos-secret-key-change-in-production")
TOKEN_EXPIRE_HOURS = 12


# ============================================================
# СХЕМЫ (Pydantic)
# ============================================================

class LoginRequest(BaseModel):
    username: str
    password: str
    client_id: str = "desktop"   # ID терминала для мультикомп. работы


class LoginResponse(BaseModel):
    token: str
    user_id: int
    username: str
    full_name: str
    role: str
    position_id: int | None = None
    position_name: str | None = None
    permissions: list[str] = Field(default_factory=list)
    expires_at: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


# ============================================================
# УТИЛИТЫ
# ============================================================

ORDER_PERMISSION_SET = [
    "orders_view",
    "orders_view_all",
    "orders_create",
    "orders_close",
    "orders_edit",
]

CASHBOX_PERMISSIONS = [
    "cashbox_open",
    "cashbox_close",
]

WAITER_PERMISSIONS = [
    "waiter_report_view",
]

REPORT_PERMISSIONS = [
    "reports_day",
    "reports_staff",
    "reports_tables",
    "reports_expenses",
    "reports_full",
]

EXPENSE_PERMISSIONS = [
    "expenses_view",
    "expenses_create",
    "expenses_edit",
]

BACKUP_PERMISSIONS = [
    "backup_create",
    "backup_restore",
]

ALL_PERMISSIONS = [
    "dashboard",
    "tables",
    "menu",
    "staff",
    "report",
    "debts",
    "stock",
    "calc",
    "expenses",
    "settings",
    "promotions",
    "analytics",
    *ORDER_PERMISSION_SET,
    *CASHBOX_PERMISSIONS,
    *WAITER_PERMISSIONS,
    *REPORT_PERMISSIONS,
    *EXPENSE_PERMISSIONS,
    *BACKUP_PERMISSIONS,
]

LEGACY_PERMISSION_GROUPS = {
    "orders": ["orders_view", "orders_create", "orders_close"],
    "pos": ["orders_create"],
}

# ============================================================
# КАРТА ЗАВИСИМОСТЕЙ ПРАВ ДОСТУПА
# ============================================================

DEPENDENCY_MAP = {
    # --- Заказы ---
    "orders_view":      ["tables", "menu", "promotions"],
    "orders_create":    ["tables", "menu", "promotions", "stock_view", "calc_view", "orders_close"],
    "orders_edit":      ["tables", "menu", "promotions"],
    "orders_close":     ["promotions"],

    # --- Дашборд ---
    "dashboard":        ["tables", "orders_view"],

    # --- Отчёты ---
    "reports_day":      ["orders_view", "finance_view"],
    "reports_staff":    ["staff", "finance_view"],
    "reports_tables":   ["tables", "orders_view"],
    "reports_expenses": ["expenses_view"],
    "reports_full":     ["orders_view", "finance_view", "staff", "tables", "expenses_view"],

    # --- Расходы ---
    "expenses_view":    [],
    "expenses_create":  ["expenses_view"],
    "expenses_edit":    ["expenses_view"],
    # Legacy coarse "expenses" — раскрываем до полного набора прав на расходы
    "expenses":         ["expenses_view", "expenses_create", "expenses_edit"],

    # Legacy coarse "report" — раскрываем до полного набора прав на отчёты
    "report":           ["reports_day", "reports_staff", "reports_tables",
                         "reports_expenses", "reports_full", "finance_view",
                         "orders_view"],

    # --- Склад и калькуляция ---
    "stock_view":       [],
    "stock_edit":       ["stock_view"],
    "calc_view":        [],
    "calc_edit":        ["calc_view", "stock_view"],

    # --- Бэкап (только для админа, можно не добавлять в зависимости) ---
    # "backup_create":    [],
    # "backup_restore":   [],
}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def create_token(user_id: int, role: str) -> tuple[str, datetime]:
    import uuid
    expires = datetime.utcnow() + timedelta(hours=TOKEN_EXPIRE_HOURS)
    payload = {
        "user_id": user_id,
        "role": role,
        "exp": expires,
        # jti делает каждый токен уникальным даже при двух логинах в одну
        # секунду — иначе идентичный JWT падает на UNIQUE(user_sessions.token).
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(payload, SECRET_KEY, algorithm="HS256")
    return token, expires


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Токен истёк, войдите снова")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Недействительный токен")


def _coerce_permission_items(raw_permissions) -> list:
    if not raw_permissions:
        return []

    if isinstance(raw_permissions, str):
        raw_permissions = raw_permissions.strip()
        if not raw_permissions:
            return []

        if raw_permissions[0] == "[":
            try:
                parsed = json.loads(raw_permissions)
                if isinstance(parsed, list):
                    return parsed
                if isinstance(parsed, str):
                    return [parsed]
            except json.JSONDecodeError:
                pass

        return raw_permissions.split(",")

    if isinstance(raw_permissions, Iterable):
        return list(raw_permissions)

    return [raw_permissions]


def normalize_permissions(raw_permissions) -> list[str]:
    items = _coerce_permission_items(raw_permissions)

    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        perm = str(item).strip()
        if not perm:
            continue

        expanded_permissions = LEGACY_PERMISSION_GROUPS.get(perm, [perm])
        for expanded in expanded_permissions:
            normalized_perm = str(expanded).strip()
            if normalized_perm and normalized_perm not in seen:
                normalized.append(normalized_perm)
                seen.add(normalized_perm)

    return normalized


def permissions_to_storage(raw_permissions) -> list | None:
    normalized = normalize_permissions(raw_permissions)
    return normalized if normalized else None


def get_user_permissions(user: User) -> list[str]:
    if user.role == UserRole.admin:
        return ALL_PERMISSIONS.copy()
    return normalize_permissions(user.permissions)


def user_has_permission(user: User, *required_permissions: str) -> bool:
    if user.role == UserRole.admin:
        return True

    user_permissions = set(get_user_permissions(user))
    return any(permission in user_permissions for permission in required_permissions)


def get_effective_permissions(user: User) -> set[str]:
    """
    Возвращает набор эффективных прав пользователя с учётом зависимостей.
    Не изменяет оригинальные права в БД.
    """
    base_perms = set(get_user_permissions(user))
    effective = set(base_perms)

    # Рекурсивно добавляем зависимые права
    for perm in base_perms:
        if perm in DEPENDENCY_MAP:
            effective.update(DEPENDENCY_MAP[perm])

    return effective


def user_has_effective_permission(user: User, *required_permissions: str) -> bool:
    """Проверяет наличие хотя бы одного из требуемых прав в эффективном наборе."""
    if user.role == UserRole.admin:
        return True
    eff_perms = get_effective_permissions(user)
    return any(p in eff_perms for p in required_permissions)


def require_permission(permission: str):
    def dependency(user: User = Depends(get_current_user)) -> User:
        if user_has_permission(user, permission):
            return user
        raise HTTPException(status_code=403, detail="Недостаточно прав доступа")
    return dependency


def require_any_permission(*required_permissions: str):
    def dependency(user: User = Depends(get_current_user)) -> User:
        if user_has_permission(user, *required_permissions):
            return user
        raise HTTPException(status_code=403, detail="Недостаточно прав доступа")
    return dependency


def require_effective_permission(permission: str):
    """
    Зависимость FastAPI: проверяет эффективное право.
    Замена для require_permission там, где нужна поддержка зависимостей.
    """
    def dependency(user: User = Depends(get_current_user)) -> User:
        if user_has_effective_permission(user, permission):
            return user
        raise HTTPException(status_code=403, detail="Недостаточно прав доступа")
    return dependency


def require_any_effective_permission(*required_permissions: str):
    """Аналог require_any_permission с учётом зависимостей."""
    def dependency(user: User = Depends(get_current_user)) -> User:
        if user_has_effective_permission(user, *required_permissions):
            return user
        raise HTTPException(status_code=403, detail="Недостаточно прав доступа")
    return dependency


# ============================================================
# ЗАВИСИМОСТЬ — получить текущего пользователя
# ============================================================

def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    payload = decode_token(credentials.credentials)
    user = db.query(User).filter(User.id == payload["user_id"], User.is_active == True).first()
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не найден")

    setattr(user, "permissions_list", get_user_permissions(user))
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != UserRole.admin:
        raise HTTPException(status_code=403, detail="Требуются права администратора")
    return user


def require_manager_or_admin(user: User = Depends(get_current_user)) -> User:
    if user.role not in [UserRole.admin, UserRole.manager]:
        raise HTTPException(status_code=403, detail="Требуются права менеджера или администратора")
    return user


# ============================================================
# ЭНДПОИНТЫ
# ============================================================

@router.post("/login", response_model=LoginResponse)
def login(data: LoginRequest, request: Request, db: Session = Depends(get_db)):
    """Вход в систему"""
    user = db.query(User).filter(
        User.username == data.username,
        User.is_active == True
    ).first()

    if not user or not verify_password(data.password, user.password):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")

    token, expires = create_token(user.id, user.role.value)

    # Сохраняем сессию (для мультикомп. отслеживания)
    session = UserSession(
        user_id=user.id,
        token=token,
        client_id=data.client_id,
        ip_address=request.client.host if request.client else None,
        expires_at=expires,
        is_active=True
    )
    session.last_seen = datetime.utcnow()
    db.add(session)
    db.commit()

    print(f"🔑 Вход: {user.username} ({user.role}) с {data.client_id}")

    return LoginResponse(
        token=token,
        user_id=user.id,
        username=user.username,
        full_name=user.full_name,
        role=user.role.value,
        position_id=user.position_id,
        position_name=user.position.name if user.position else None,
        # Возвращаем набор, который админ явно выбрал (без авто-расширения
        # по DEPENDENCY_MAP), чтобы сайдбар фронта показывал ровно то, что
        # было назначено. Бэкенд сам подхватывает зависимости через
        # require_effective_permission(...) при проверках на эндпоинтах.
        permissions=sorted(list(get_user_permissions(user))),
        expires_at=expires.isoformat()
    )


@router.post("/logout")
def logout(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
):
    """Выход из системы"""
    db.query(UserSession).filter(
        UserSession.token == credentials.credentials
    ).update({"is_active": False})
    db.commit()
    return {"message": "Выход выполнен"}


@router.get("/me")
def get_me(user: User = Depends(get_current_user)):
    """Информация о текущем пользователе"""
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "role": user.role.value,
        "position_id": user.position_id,
        "position_name": user.position.name if user.position else None,
        "permissions": sorted(list(get_user_permissions(user))),
        "phone": user.phone,
        "avatar_color": user.avatar_color
    }


ONLINE_TTL_SECONDS = 90
"""TTL последнего heartbeat. Если клиент не дал heartbeat в течение 90 секунд,
   считаем терминал офлайн. Клиент бьёт каждые 30 секунд (см.
   `flutter_cafeos/lib/core/heartbeat.dart`)."""


@router.post("/heartbeat")
def heartbeat(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
):
    """Обновляет `last_seen` текущей сессии. Вызывается клиентом каждые
    30 секунд для отображения «реальных» онлайн-терминалов на Дашборде.
    Не требует прав — токен сам по себе подтверждает аутентификацию."""
    now = datetime.utcnow()
    db.query(UserSession).filter(
        UserSession.token == credentials.credentials,
        UserSession.is_active == True
    ).update({"last_seen": now})
    db.commit()
    return {"ok": True, "ts": now.isoformat()}


@router.get("/active-sessions")
def active_sessions(
    user: User = Depends(require_permission("staff")),
    db: Session = Depends(get_db)
):
    """Активные сессии (кто сейчас в системе) — для менеджера/администратора.

    Online = is_active && не истёк JWT && last_seen в пределах
    [now - ONLINE_TTL_SECONDS]. Сессии без heartbeat считаются офлайн —
    это закрывает баг «9 онлайн, по факту 1».
    """
    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=ONLINE_TTL_SECONDS)
    sessions = db.query(UserSession).filter(
        UserSession.is_active == True,
        UserSession.expires_at > now,
        UserSession.last_seen.isnot(None),
        UserSession.last_seen >= cutoff,
    ).all()

    result = []
    for s in sessions:
        u = db.query(User).filter(User.id == s.user_id).first()
        if u:
            result.append({
                "session_id": s.id,
                "user": u.full_name,
                "role": u.role.value,
                "client_id": s.client_id,
                "ip": s.ip_address,
                "since": s.created_at.isoformat() if s.created_at else None,
                "last_seen": s.last_seen.isoformat() if s.last_seen else None,
            })

    return {"sessions": result}


@router.post("/change-password")
def change_password(
    data: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not verify_password(data.old_password, user.password):
        raise HTTPException(status_code=400, detail="Неверный текущий пароль")

    user.password = hash_password(data.new_password)
    db.commit()
    return {"message": "Пароль изменён"}


# ============================================================
# ИНИЦИАЛИЗАЦИЯ — создать admin при первом запуске
# ============================================================

def create_default_admin(db: Session):
    """Создаёт администратора по умолчанию если нет ни одного пользователя"""
    if db.query(User).count() == 0:
        admin = User(
            username="admin",
            full_name="Администратор",
            password=hash_password("admin123"),
            role=UserRole.admin,
            avatar_color="#c8a84b"
        )
        db.add(admin)
        db.commit()
        print("✅ Создан администратор по умолчанию: admin / admin123")