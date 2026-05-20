"""
HTTP endpoints для управления лицензией и устройствами.

Маршруты (все под /api/license и /api/devices):

  GET  /api/license/status          -- состояние текущей лицензии (для UI админа)
  GET  /api/license/status-public   -- публичный статус лицензии (без авторизации)
  GET  /api/license/hwid            -- текущий HWID (для активатора)
  POST /api/license/activate        -- принять токен (вызывается активатором)

  POST /api/devices/pair            -- запрос на парирование от клиента
  GET  /api/devices/list            -- список устройств (только админ)
  POST /api/devices/{id}/revoke     -- отозвать устройство
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Header, status
from pydantic import BaseModel, Field

from protection import compute_hwid, current_state, hwid_short
from protection.device_pairing import (
    DeviceRecord, can_pair, issue_device_token,
    registry, server_public_key_bytes, verify_device_token,
)
from protection.license_token import verify_token
from protection.vendor_key import VENDOR_PUBLIC_KEY_PEM
from protection import storage as license_storage
from protection.hwid import per_factor_hashes


router = APIRouter()


# =============================================================================
# Схемы
# =============================================================================

class LicenseStatusOut(BaseModel):
    license_id: str
    client: str
    plan: str
    days_remaining: Optional[int]
    expires_at: Optional[int]
    max_terminals: int
    max_desktop: int
    features: List[str]
    paired_terminals: int  # сумма pos + mobile
    paired_desktop: int
    factors_diff: List[str]


class HwidOut(BaseModel):
    hwid_full: str
    hwid_short: str


class ActivateIn(BaseModel):
    token: str = Field(..., description="Ed25519-подписанный лицензионный токен")


class PairIn(BaseModel):
    pin: str = Field(..., min_length=4, max_length=8)
    device_type: str = Field(..., pattern="^(pos|mobile|desktop)$")
    name: str = Field(..., max_length=80)


class PairOut(BaseModel):
    device_id: str
    device_token: str
    server_pubkey_pem: str


class DeviceOut(BaseModel):
    device_id: str
    device_type: str
    name: str
    hwid_short: str
    paired_at: int
    last_seen: int
    revoked: bool


# =============================================================================
# Зависимости
# =============================================================================

# Реальная проверка админ-доступа делегируется системе аутентификации проекта.
# routers.auth.require_admin валидирует JWT, проверяет сессию в БД и роль "admin".
# Если эта попытка импорта провалится -- скрипт упадёт сразу при загрузке
# с понятной ошибкой, а не молча пропустит злоумышленника.
try:
    from routers.auth import require_admin as require_admin
except ImportError as _e:
    raise RuntimeError(
        "license_router требует routers.auth.require_admin. "
        "Убедитесь что cafe_server/routers/auth.py подключён."
    ) from _e


def require_device(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "device token required")
    token = authorization.split(" ", 1)[1]
    dev = verify_device_token(token)
    if dev is None:
        raise HTTPException(401, "invalid or expired device token")
    registry().touch(dev.device_id)
    return dev


# =============================================================================
# Endpoints
# =============================================================================

@router.get("/api/health")
def healthcheck():
    """
    Лёгкий healthcheck для watchdog'а -- НЕ обращается к БД, чтобы:
      1) Watchdog мог детектить именно зависание процесса/event-loop'а,
         а не проблемы с Postgres (которые надо чинить отдельно).
      2) Запрос завершался за миллисекунды, не нагружая сервер каждую минуту.
    Возвращает 200 OK если процесс жив и event-loop отвечает.
    """
    s = current_state()
    return {
        "status": "ok",
        "license_loaded": s is not None,
        "license_id": s.license_id if s else None,
        "days_remaining": s.days_remaining if s else None,
    }


@router.get("/api/license/hwid", response_model=HwidOut)
def get_hwid():
    h = compute_hwid()
    return HwidOut(hwid_full=h, hwid_short=hwid_short(h))


@router.get("/api/license/status", response_model=LicenseStatusOut, dependencies=[Depends(require_admin)])
def get_license_status():
    s = current_state()
    if s is None:
        raise HTTPException(503, "license not loaded")
    reg = registry()
    return LicenseStatusOut(
        license_id=s.license_id,
        client=s.client,
        plan=s.plan,
        days_remaining=s.days_remaining,
        expires_at=s.payload.expires_at,
        max_terminals=s.payload.max_terminals,
        max_desktop=s.payload.max_desktop,
        features=s.payload.features,
        paired_terminals=reg.count_active("pos") + reg.count_active("mobile"),
        paired_desktop=reg.count_active("desktop"),
        factors_diff=s.factors_diff,
    )


@router.post("/api/license/activate", dependencies=[Depends(require_admin)])
def activate(body: ActivateIn):
    """Принять лицензионный токен и сохранить его. Требует рестарта сервера."""
    try:
        payload = verify_token(body.token, VENDOR_PUBLIC_KEY_PEM)
    except ValueError as e:
        raise HTTPException(400, f"invalid token: {e}")

    current_h = compute_hwid()
    if payload.hwid != current_h:
        # Ed25519 точно совпала, но HWID нет -> токен выдан для другого ПК
        raise HTTPException(400, "token bound to different HWID")

    env = license_storage.make_envelope(
        token=body.token,
        factors_hash=per_factor_hashes(),
    )
    license_storage.save_all(env, current_h)
    return {
        "status": "activated",
        "license_id": payload.license_id,
        "plan": payload.plan,
        "expires_at": payload.expires_at,
        "restart_required": True,
    }


# =============================================================================
# Pairing
# =============================================================================

# Простейшая логика подтверждения PIN-кода:
# Сервер хранит активный PIN, который админ ввёл в админке.
# Клиент шлёт тот же PIN -> pair одобрено. Один PIN живёт 5 минут.

import time as _time
from sqlalchemy.orm import Session as _Session
from database import get_db as _get_db
from models import Settings as _Settings

# P119: PIN хранится в БД (settings: _pair_pin, _pair_pin_expires),
# а не в process-памяти — корректно работает при нескольких воркерах.

# Rate-limiter хранится в БД (settings) — работает при нескольких
# воркерах и сохраняется при рестарте.
_MAX_PAIR_ATTEMPTS = 5
_PAIR_LOCKOUT_SEC  = 300


def _get_rate_limit(db: _Session) -> tuple:
    """Возвращает (count, locked_until) из settings."""
    row_count = db.query(_Settings).filter(_Settings.key == "_pair_rate_count").first()
    row_lock = db.query(_Settings).filter(_Settings.key == "_pair_rate_locked_until").first()
    count = int(row_count.value) if row_count and row_count.value else 0
    locked_until = int(row_lock.value) if row_lock and row_lock.value else 0
    return count, locked_until


def _set_rate_limit(db: _Session, count: int, locked_until: int):
    for key, val in [("_pair_rate_count", str(count)),
                     ("_pair_rate_locked_until", str(locked_until))]:
        row = db.query(_Settings).filter(_Settings.key == key).first()
        if row:
            row.value = val
        else:
            db.add(_Settings(key=key, value=val))
    db.commit()


def _get_pin(db: _Session) -> tuple:
    """Возвращает (pin, expires_at) из settings."""
    row_pin = db.query(_Settings).filter(_Settings.key == "_pair_pin").first()
    row_exp = db.query(_Settings).filter(_Settings.key == "_pair_pin_expires").first()
    pin = row_pin.value if row_pin else None
    expires = int(row_exp.value) if row_exp and row_exp.value else 0
    return pin, expires


def _set_pin(db: _Session, pin: str, expires_at: int):
    for key, val in [("_pair_pin", pin), ("_pair_pin_expires", str(expires_at))]:
        row = db.query(_Settings).filter(_Settings.key == key).first()
        if row:
            row.value = val
        else:
            db.add(_Settings(key=key, value=val))
    db.commit()


class SetPinIn(BaseModel):
    pin: str = Field(..., min_length=4, max_length=8)


@router.post("/api/devices/pair_pin", dependencies=[Depends(require_admin)])
def set_pairing_pin(body: SetPinIn, db: _Session = Depends(_get_db)):
    expires_at = int(_time.time()) + 300
    _set_pin(db, body.pin, expires_at)
    return {"status": "ok", "expires_in": 300}


@router.post("/api/devices/pair", response_model=PairOut)
def pair_device(body: PairIn, db: _Session = Depends(_get_db)):
    now = int(_time.time())
    rate_count, rate_locked = _get_rate_limit(db)
    if rate_locked > now:
        wait = rate_locked - now
        raise HTTPException(429, f"Слишком много попыток. Повторите через {wait} сек.")

    pin, expires_at = _get_pin(db)
    if pin is None or expires_at < now:
        raise HTTPException(403, "no active pairing pin (admin must enable pairing)")
    if body.pin != pin:
        rate_count += 1
        if rate_count >= _MAX_PAIR_ATTEMPTS:
            _set_rate_limit(db, 0, now + _PAIR_LOCKOUT_SEC)
            raise HTTPException(429, f"Превышено число попыток. Блокировка на {_PAIR_LOCKOUT_SEC} сек.")
        _set_rate_limit(db, rate_count, 0)
        remaining = _MAX_PAIR_ATTEMPTS - rate_count
        raise HTTPException(403, f"invalid pin (осталось попыток: {remaining})")

    _set_rate_limit(db, 0, 0)

    ok, msg = can_pair(body.device_type)
    if not ok:
        raise HTTPException(409, msg)

    rec = registry().register(
        device_type=body.device_type, name=body.name, hwid_short="<client>",
    )
    token = issue_device_token(
        device_id=rec.device_id, device_type=rec.device_type, name=rec.name,
    )
    return PairOut(
        device_id=rec.device_id,
        device_token=token,
        server_pubkey_pem=server_public_key_bytes().decode(),
    )


@router.get("/api/devices/list", response_model=List[DeviceOut],
            dependencies=[Depends(require_admin)])
def list_devices():
    out = []
    for r in registry().list_active():
        out.append(DeviceOut(**r.__dict__))
    return out


@router.post("/api/devices/{device_id}/revoke", dependencies=[Depends(require_admin)])
def revoke_device(device_id: str):
    if not registry().revoke(device_id):
        raise HTTPException(404, "device not found")
    return {"status": "revoked"}


# =============================================================================
# Public license status (no admin auth required)
# =============================================================================

class LicenseStatusPublicOut(BaseModel):
    is_licensed: bool
    plan: Optional[str] = None
    days_remaining: Optional[int] = None
    max_terminals: Optional[int] = None
    max_desktop: Optional[int] = None


@router.get("/api/license/status-public", response_model=LicenseStatusPublicOut)
def get_license_status_public():
    """Публичный статус лицензии для UI (без подробностей)."""
    s = current_state()
    if s is None:
        return LicenseStatusPublicOut(is_licensed=False)
    return LicenseStatusPublicOut(
        is_licensed=True,
        plan=s.plan,
        days_remaining=s.days_remaining,
        max_terminals=s.payload.max_terminals,
        max_desktop=s.payload.max_desktop,
    )
