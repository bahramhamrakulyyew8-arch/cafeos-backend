"""
Защита от перевода системных часов назад.

Логика:
  - При успешном старте сохраняем `last_seen_ts = max(now, prev_last_seen)` в envelope лицензии.
  - При следующем старте: если now() < last_seen - TOLERANCE_SECONDS -> ClockRollback.
  - Дополнительно проверяем mtime файлов БД (postgres) и собственного журнала.
  - В фоне раз в 5 минут обновляем last_seen_ts (если сервер работает долго).

TOLERANCE_SECONDS = 7 дней. Этого хватит на легитимные сценарии (смена зимнего/летнего времени,
исправление BIOS-времени после разряженной батарейки), но взлом через перевод на год назад не пройдёт.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import List, Optional

TOLERANCE_SECONDS = 7 * 86400


def collect_external_timestamps() -> List[int]:
    """Собирает временные маркеры из независимых источников Windows."""
    out: List[int] = []
    candidates = [
        os.environ.get("PROGRAMDATA", r"C:\ProgramData") + r"\Oguzon",
        os.environ.get("WINDIR", r"C:\Windows") + r"\System32\config\SYSTEM",
        os.environ.get("WINDIR", r"C:\Windows") + r"\setupact.log",
        os.environ.get("WINDIR", r"C:\Windows") + r"\WindowsUpdate.log",
    ]
    for p in candidates:
        try:
            st = Path(p).stat()
            out.append(int(st.st_mtime))
        except Exception:
            continue
    return out


def detect_rollback(stored_last_seen: int, *, tolerance: int = TOLERANCE_SECONDS) -> Optional[str]:
    """
    Возвращает строку-причину, если обнаружен перевод даты, иначе None.
    """
    now = int(time.time())

    # 1. Прямое сравнение
    if now + tolerance < stored_last_seen:
        return f"system clock rolled back: now={now} stored_last_seen={stored_last_seen}"

    # 2. Сравнение с маркерами файловой системы
    ext = collect_external_timestamps()
    if ext:
        max_ext = max(ext)
        # Если самые свежие следы файловой активности значительно новее, чем "сейчас"
        # -> кто-то перевёл дату назад прямо сейчас.
        if now + tolerance < max_ext:
            return f"system clock < file mtime: now={now} max_fs_mtime={max_ext}"

    return None


def update_last_seen(env: dict) -> dict:
    """
    Обновляет last_seen_ts в envelope, защищаясь от случайного отката
    (если кто-то перевёл часы назад между запусками — мы не уменьшаем значение).
    """
    now = int(time.time())
    prev = int(env.get("last_seen_ts", 0))
    env["last_seen_ts"] = max(now, prev)
    return env
