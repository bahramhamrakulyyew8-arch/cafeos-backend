"""
Главный оркестратор защиты.

Использование в main.py сервера:

    from protection import enforce_license_or_die
    enforce_license_or_die()  # вызывается ДО создания FastAPI app

При неудаче — программа аварийно завершается с понятным сообщением.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import antidebug, hwid, integrity, monotonic, storage
from .errors import (
    ClockRollbackError,
    HWIDMismatchError,
    LicenseCorruptedError,
    LicenseError,
    LicenseExpiredError,
    LicenseNotFoundError,
    LicenseSignatureError,
    TamperError,
)
from .license_token import LicensePayload, verify_token
from .vendor_key import VENDOR_PUBLIC_KEY_PEM

log = logging.getLogger("oguzon.protection")


@dataclass
class LicenseState:
    payload: LicensePayload
    hwid: str
    days_remaining: Optional[int]
    plan: str
    client: str
    license_id: str
    factors_diff: list


_state: Optional[LicenseState] = None


def current_state() -> Optional[LicenseState]:
    return _state


# =============================================================================
# Основная проверка
# =============================================================================

def _check_environment() -> None:
    """Анти-дебаг + integrity. Кидает TamperError при провале."""
    if antidebug.is_being_debugged():
        raise TamperError("debugger detected")

    err = integrity.verify()
    if err:
        raise TamperError(err)


def _load_license(current_hwid: str) -> tuple[LicensePayload, dict]:
    env = storage.load_best(current_hwid)
    if env is None:
        # Может быть просто ещё не активирована -> отдельная ошибка
        if storage.load_all(current_hwid):
            raise LicenseCorruptedError("license envelope unreadable")
        raise LicenseNotFoundError("no license file found")

    token = env.get("token", "")
    # Dev-сессия сохраняет token="dev" — это не настоящий JWT,
    # при следующем запуске verify_token даст ошибку. Считаем
    # такой файл «лицензия не найдена» чтобы DEV mode мог снова
    # создать dev-payload.
    if token == "dev":
        raise LicenseNotFoundError("previous dev-session license (not a real token)")

    try:
        payload = verify_token(token, VENDOR_PUBLIC_KEY_PEM)
    except ValueError as e:
        raise LicenseSignatureError(str(e))

    return payload, env


def _check_hwid_binding(payload: LicensePayload, current_hwid: str) -> list:
    if payload.hwid == current_hwid:
        return []
    # Fuzzy: разрешено расхождение по 1 не-критичному фактору
    if not payload.factors:
        raise HWIDMismatchError("HWID mismatch (no fuzzy data)")
    ok, diffs = hwid.fuzzy_match(payload.factors)
    if not ok:
        raise HWIDMismatchError(f"HWID mismatch (factors differ: {diffs})")
    return diffs


def _check_clock(env: dict) -> None:
    last_seen = int(env.get("last_seen_ts", 0))
    err = monotonic.detect_rollback(last_seen)
    if err:
        raise ClockRollbackError(err)


def _check_expiry(payload: LicensePayload) -> None:
    if payload.is_expired():
        raise LicenseExpiredError(
            f"license expired at {payload.expires_at} (plan={payload.plan})"
        )


def _heartbeat_thread(current_hwid: str) -> None:
    """Фоновый поток: раз в 5 минут обновляет last_seen_ts + проверяет дебагер."""
    while True:
        try:
            time.sleep(300)
            env = storage.load_best(current_hwid)
            if env is None:
                continue
            monotonic.update_last_seen(env)
            storage.save_all(env, current_hwid)
            if antidebug.is_being_debugged():
                _terminate("debugger attached at runtime")
        except Exception as e:
            log.debug("heartbeat error: %s", e)


def _terminate(reason: str, exit_code: int = 1) -> None:
    log.error("PROTECTION: %s — terminating", reason)
    # Тихо выходим с задержкой -- атакующему сложнее понять, что именно сработало
    time.sleep(2)
    sys.stderr.write(f"\nFATAL: {reason}\n")
    os._exit(exit_code)


def enforce_license_or_die(*, allow_dev: bool = False) -> LicenseState:
    """
    Главная точка входа. Возвращает состояние лицензии или убивает процесс.

    allow_dev=True -- для разработки: при отсутствии лицензии создаст временный 24-часовой
    devmode-state. Включается только если переменная OGUZON_DEV=1 установлена.
    """
    global _state

    # 1. Анти-дебаг + integrity
    try:
        _check_environment()
    except TamperError as e:
        _terminate(str(e))

    # 2. Считать HWID текущей машины
    current_hwid = hwid.compute_hwid()

    # 3. Загрузить лицензию из хранилища
    try:
        payload, env = _load_license(current_hwid)
    except LicenseNotFoundError:
        if allow_dev and os.getenv("OGUZON_DEV") == "1":
            return _create_dev_state(current_hwid)
        _terminate("license not found — run license_activator.exe first")
        raise  # unreachable, keeps type checker happy
    except LicenseError as e:
        _terminate(str(e))
        raise

    # 4. Проверка привязки HWID
    try:
        diffs = _check_hwid_binding(payload, current_hwid)
    except HWIDMismatchError as e:
        _terminate(str(e))
        raise

    # 5. Проверка перевода часов
    try:
        _check_clock(env)
    except LicenseError as e:
        _terminate(str(e))
        raise

    # 6. Проверка срока действия
    try:
        _check_expiry(payload)
    except LicenseExpiredError as e:
        _terminate(str(e))
        raise

    # 7. Обновить last_seen_ts и записать обратно
    monotonic.update_last_seen(env)
    storage.save_all(env, current_hwid)

    _state = LicenseState(
        payload=payload,
        hwid=current_hwid,
        days_remaining=payload.days_remaining(),
        plan=payload.plan,
        client=payload.client,
        license_id=payload.license_id,
        factors_diff=diffs,
    )
    log.info(
        "License OK: client=%s plan=%s days_remaining=%s",
        payload.client, payload.plan, _state.days_remaining,
    )

    # 8. Запустить heartbeat-поток (обновление last_seen + проверка дебагера)
    t = threading.Thread(target=_heartbeat_thread, args=(current_hwid,), daemon=True)
    t.start()

    return _state


def _create_dev_state(current_hwid: str) -> LicenseState:
    """Создаёт временный 24-часовой dev-режим (только при OGUZON_DEV=1)."""
    global _state
    from .license_token import LicensePayload as LP

    now = int(time.time())
    payload = LP(
        license_id="dev-session",
        client="DEV",
        hwid=current_hwid,
        factors={},
        issued_at=now,
        expires_at=now + 86400,
        plan="trial_10d",
        max_terminals=999,
        max_desktop=999,
        features=["pos", "mobile", "desktop", "reports"],
        nonce="dev",
    )
    # Сохраняем dev-envelope чтобы heartbeat мог обновлять last_seen_ts
    env = storage.make_envelope(token="dev", factors_hash={})
    storage.save_all(env, current_hwid)

    _state = LicenseState(
        payload=payload,
        hwid=current_hwid,
        days_remaining=1,
        plan=payload.plan,
        client=payload.client,
        license_id=payload.license_id,
        factors_diff=[],
    )
    log.warning(
        "DEV MODE: temporary 24h license (no real token). client=%s plan=%s",
        payload.client, payload.plan,
    )
    return _state
