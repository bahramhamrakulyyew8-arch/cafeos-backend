"""
Oguzon — Авторизация и управление сессиями
"""

from fastapi import APIRouter, Depends, HTTPException, status, Request, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from datetime import datetime, timedelta
from typing import Iterable, Optional
import bcrypt
import hashlib
import json
import jwt
import logging
import os
import time as _time

log = logging.getLogger("oguzon.auth")

from database import get_db
from models import User, UserSession, UserRole

router = APIRouter()
security = HTTPBearer()

# D6: ключ загружается строго из переменной окружения. Валидация
# (длина, отличие от дефолта) выполняется в main.py до импорта
# этого модуля. Поэтому здесь fallback на дефолт нельзя — иначе
# при случайной потере env переменной токены подделываются.
SECRET_KEY = os.getenv("SECRET_KEY", "")
if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY не задан. Установите переменную окружения SECRET_KEY "
        "(минимум 32 символа, не равна дефолту)."
    )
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
    must_change_password: bool = False
    assigned_hall_ids: list[int] = Field(default_factory=list)


def _validate_password_strength(password: str) -> str | None:
    """Проверка сложности пароля. Возвращает сообщение об ошибке или None."""
    if len(password) < 6:
        return "Пароль должен содержать минимум 6 символов"
    if not any(c.isupper() for c in password):
        return "Пароль должен содержать хотя бы одну заглавную букву"
    if not any(c.isdigit() for c in password):
        return "Пароль должен содержать хотя бы одну цифру"
    return None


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

FINANCE_PERMISSIONS = [
    "finance",
    "finance_view",
]

STOCK_DETAIL_PERMISSIONS = [
    "stock_view",
    "stock_edit",
    "calc_view",
    "calc_edit",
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
    *FINANCE_PERMISSIONS,
    *STOCK_DETAIL_PERMISSIONS,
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

    # --- Финансы ---
    "finance":          ["finance_view"],
    "finance_view":     [],

    # --- Склад и калькуляция ---
    "stock":            ["stock_view", "stock_edit"],
    "stock_view":       [],
    "stock_edit":       ["stock_view"],
    "calc":             ["calc_view", "calc_edit"],
    "calc_view":        [],
    "calc_edit":        ["calc_view", "stock_view"],

    # --- Бэкап (только для админа, можно не добавлять в зависимости) ---
    # "backup_create":    [],
    # "backup_restore":   [],
}


def hash_token(token: str) -> str:
    """P013: хеширование токена для хранения в БД."""
    return hashlib.sha256(token.encode()).hexdigest()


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
    _valid = set(ALL_PERMISSIONS)

    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        perm = str(item).strip()
        if not perm:
            continue

        expanded_permissions = LEGACY_PERMISSION_GROUPS.get(perm, [perm])
        for expanded in expanded_permissions:
            normalized_perm = str(expanded).strip()
            if not normalized_perm or normalized_perm in seen:
                continue
            # P025: отбрасываем невалидные permission-строки
            if normalized_perm not in _valid:
                log.warning("Unknown permission ignored: %r", normalized_perm)
                continue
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
    Рекурсивно раскрывает транзитивные зависимости.
    Не изменяет оригинальные права в БД.
    """
    base_perms = set(get_user_permissions(user))
    effective = set(base_perms)

    queue = list(base_perms)
    while queue:
        perm = queue.pop()
        for dep in DEPENDENCY_MAP.get(perm, []):
            if dep not in effective:
                effective.add(dep)
                queue.append(dep)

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
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    payload = decode_token(credentials.credentials)
    user = db.query(User).filter(User.id == payload["user_id"], User.is_active == True).first()
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не найден")

    # D7: запрет на любые действия, пока пользователь не сменил пароль
    # по умолчанию. Флаг хранится в БД (User.must_change_password) и
    # сбрасывается в /api/auth/change-password. Разрешены только
    # эндпоинты под /api/auth/ — логин, смена пароля, logout.
    if getattr(user, "must_change_password", False):
        url_path = request.url.path
        if not url_path.startswith("/api/auth/"):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Сначала смените пароль администратора по умолчанию "
                    "через /api/auth/change-password."
                ),
            )

    # Сессия в user_sessions должна существовать, быть активной и не просроченной.
    # Это позволяет принудительно отзывать сессии (logout-all, kick) даже до
    # истечения JWT.exp.
    session = db.query(UserSession).filter(
        UserSession.token_hash == hash_token(credentials.credentials)
    ).first()
    if session is None or not session.is_active:
        raise HTTPException(status_code=401, detail="Сессия не найдена или закрыта")
    if session.expires_at:
        # expires_at — timezone-aware (DB column has timezone=True);
        # сравниваем с timezone-aware now() в UTC
        from datetime import timezone
        now_utc = datetime.now(timezone.utc)
        sess_exp = session.expires_at
        if sess_exp.tzinfo is None:
            sess_exp = sess_exp.replace(tzinfo=timezone.utc)
        if sess_exp < now_utc:
            raise HTTPException(status_code=401, detail="Сессия истекла, войдите снова")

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
# D15: проверка пароля админа для критичных операций
# ============================================================
# Раньше пароль приходил в JSON-теле (`data.admin_password`) и
# проверялся приватной функцией `_check_admin` внутри `routers/report.py`.
# Это нарушало D15 (рейт-лимит был только у бэкапа; пароль шёл в
# теле и легко логировался reverse-proxy/прокси). Теперь логика
# вынесена в общий модуль, поддерживается заголовок `X-Admin-Password`
# и единая защита от перебора. JSON-fallback оставлен для обратной
# совместимости со старыми клиентами (`_check_admin` ниже).

# Rate-limit состояние — одно на процесс. После 5 неудачных
# попыток в течение 5 минут блокируем дальнейшие проверки.
_ADMIN_PW_ATTEMPTS: dict = {"count": 0, "locked_until": 0.0}
_ADMIN_PW_MAX_ATTEMPTS = 5
_ADMIN_PW_LOCKOUT_SECONDS = 300


def verify_admin_password(user: User, password: str) -> None:
    """Сверить пароль администратора с хешем `User.password` (bcrypt).

    Поднимает ``HTTPException`` (403/429), не возвращает значение.
    Также применяет рейт-лимит: при превышении лимита неуспехов —
    блокирует попытки на ``_ADMIN_PW_LOCKOUT_SECONDS`` секунд.

    Используется как из `require_admin_password` (новый путь —
    заголовок), так и из `routers.report._check_admin` (старый путь —
    тело запроса), чтобы поведение и счётчики были общими.
    """
    if user.role != UserRole.admin:
        raise HTTPException(
            status_code=403,
            detail="Только администратор может выполнять эту операцию",
        )
    now = _time.time()
    if _ADMIN_PW_ATTEMPTS["locked_until"] > now:
        remaining = int(_ADMIN_PW_ATTEMPTS["locked_until"] - now)
        raise HTTPException(
            status_code=429,
            detail=(
                f"Слишком много неудачных попыток. "
                f"Повторите через {remaining} сек."
            ),
        )
    if not password or not verify_password(password, user.password):
        _ADMIN_PW_ATTEMPTS["count"] += 1
        if _ADMIN_PW_ATTEMPTS["count"] >= _ADMIN_PW_MAX_ATTEMPTS:
            _ADMIN_PW_ATTEMPTS["locked_until"] = now + _ADMIN_PW_LOCKOUT_SECONDS
            _ADMIN_PW_ATTEMPTS["count"] = 0
        raise HTTPException(status_code=403, detail="Неверный пароль")
    _ADMIN_PW_ATTEMPTS["count"] = 0


def require_admin_password(
    x_admin_password: Optional[str] = Header(
        default=None, alias="X-Admin-Password"
    ),
    user: User = Depends(get_current_user),
) -> User:
    """FastAPI-зависимость: требует валидный заголовок ``X-Admin-Password``.

    Закрывает D15: пароль приходит **только** в HTTP-заголовке,
    проверяется bcrypt-сверкой против хеша текущего админа,
    применяется единый рейт-лимит (5 попыток в 5 минут).

    Использовать на админских эндпоинтах, дополнительно к
    ``Depends(get_current_user)``. Возвращает пользователя для
    удобства (можно не объявлять второй параметр).
    """
    if not x_admin_password:
        raise HTTPException(
            status_code=401,
            detail="Требуется заголовок X-Admin-Password",
        )
    verify_admin_password(user, x_admin_password)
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
        token_hash=hash_token(token),
        client_id=data.client_id,
        ip_address=request.client.host if request.client else None,
        expires_at=expires,
        is_active=True
    )
    session.last_seen = datetime.utcnow()
    db.add(session)
    db.commit()

    log.info("Вход: %s (%s) с %s", user.username, user.role, data.client_id)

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
        expires_at=expires.isoformat(),
        # D7: флаг для UI; клиент должен открыть форму смены пароля
        # сразу после входа, если флаг True (в БД User.must_change_password).
        must_change_password=bool(getattr(user, "must_change_password", False)),
        assigned_hall_ids=user.assigned_hall_ids or [],
    )


@router.post("/logout")
def logout(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
):
    """Выход из системы"""
    db.query(UserSession).filter(
        UserSession.token_hash == hash_token(credentials.credentials)
    ).update({"is_active": False})
    db.commit()
    return {"message": "Выход выполнен"}


@router.post("/logout-all")
def logout_all(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """P005.1: инвалидировать ВСЕ сессии текущего пользователя"""
    count = db.query(UserSession).filter(
        UserSession.user_id == user.id,
        UserSession.is_active == True
    ).update({"is_active": False})
    db.commit()
    return {"message": f"Завершено сессий: {count}"}


@router.post("/kick/{user_id}")
def kick_user(
    user_id: int,
    user: User = Depends(require_permission("staff")),
    db: Session = Depends(get_db)
):
    """P005.2: инвалидировать все сессии указанного сотрудника"""
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(404, "Сотрудник не найден")
    count = db.query(UserSession).filter(
        UserSession.user_id == user_id,
        UserSession.is_active == True
    ).update({"is_active": False})
    db.commit()
    return {"message": f"Завершено сессий пользователя {target.full_name}: {count}"}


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
        "avatar_color": user.avatar_color,
        "assigned_hall_ids": user.assigned_hall_ids or [],
    }


ONLINE_TTL_SECONDS = 90
"""TTL последнего heartbeat. Если клиент не дал heartbeat в течение 90 секунд,
   считаем терминал офлайн. Клиент бьёт каждые 30 секунд (см.
   `flutter_oguzon/lib/core/heartbeat.dart`)."""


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
        UserSession.token_hash == hash_token(credentials.credentials),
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

    err = _validate_password_strength(data.new_password)
    if err:
        raise HTTPException(status_code=400, detail=err)

    if data.new_password == data.old_password:
        raise HTTPException(status_code=400, detail="Новый пароль не должен совпадать со старым")

    user.password = hash_password(data.new_password)
    # D7: после смены пароля снимаем флаг, чтобы пользователь мог
    # пользоваться всеми эндпоинтами.
    user.must_change_password = False
    db.commit()
    return {"message": "Пароль изменён"}


# ============================================================
# ИНИЦИАЛИЗАЦИЯ — создать admin при первом запуске
# ============================================================

def _generate_admin_password() -> str:
    """Криптостойкий первичный пароль: 16 символов, base64url.

    D7: убираем хардкод 'admin123'. Если в env есть
    OGUZON_DEFAULT_ADMIN_PASSWORD (или CAFEOS_DEFAULT_ADMIN_PASSWORD) —
    используем его. Иначе генерируем новый и сохраняем в файл
    `%PROGRAMDATA%/Oguzon/initial_admin_password.txt` с правами 600,
    плюс пишем в лог один раз.
    """
    import secrets
    return secrets.token_urlsafe(12)  # ≈16 печатных символов


def _write_initial_admin_password_file(password: str) -> str | None:
    """Пишет начальный пароль в файл рядом с .env. Возвращает путь или None."""
    home = (
        os.environ.get("OGUZON_HOME")
        or os.environ.get("CAFEOS_HOME")
        or (os.environ.get("PROGRAMDATA", "/var/lib") + "/Oguzon")
    )
    try:
        os.makedirs(home, exist_ok=True)
        path = os.path.join(home, "initial_admin_password.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(password + "\n")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path
    except OSError as e:
        log.warning("Не удалось записать %s: %s", "initial_admin_password.txt", e)
        return None


def create_default_admin(db: Session):
    """P127 + D7: создаёт администратора по умолчанию только если в БД
    нет ни одного пользователя с ролью admin (а не при каждом запуске).

    Пароль: берётся из env ``OGUZON_DEFAULT_ADMIN_PASSWORD``
    (или ``CAFEOS_DEFAULT_ADMIN_PASSWORD``). Если ни одна переменная
    не задана — генерируется криптостойкий пароль и пишется в файл
    ``initial_admin_password.txt`` рядом с ``.env`` (плюс в лог).
    В обоих случаях ``must_change_password=True`` — при первом входе
    админ обязан сменить пароль.
    """
    admin_exists = db.query(User).filter(User.role == UserRole.admin).first()
    if admin_exists:
        return
    if db.query(User).count() != 0:
        return

    env_pass = (
        os.environ.get("OGUZON_DEFAULT_ADMIN_PASSWORD")
        or os.environ.get("CAFEOS_DEFAULT_ADMIN_PASSWORD")
    )
    if env_pass:
        initial_pass = env_pass
        source = "env"
    else:
        initial_pass = _generate_admin_password()
        source = "generated"

    admin = User(
        username="admin",
        full_name="Администратор",
        password=hash_password(initial_pass),
        role=UserRole.admin,
        avatar_color="#c8a84b",
        must_change_password=True,
    )
    db.add(admin)
    db.commit()

    if source == "generated":
        path = _write_initial_admin_password_file(initial_pass)
        # Логируем один раз. В проде логи можно вычистить, но это
        # единственный шанс получить пароль, если файл не сохранился.
        log.warning(
            "=================================================================\n"
            " ВНИМАНИЕ: Создан администратор по умолчанию.\n"
            " Логин:  admin\n"
            " Пароль: %s\n"
            " Файл:   %s\n"
            " После первого входа пароль ОБЯЗАТЕЛЬНО изменить.\n"
            "=================================================================",
            initial_pass,
            path or "<не записан>",
        )
    else:
        log.info(
            "Создан администратор admin (пароль взят из env). "
            "Флаг must_change_password=True."
        )
