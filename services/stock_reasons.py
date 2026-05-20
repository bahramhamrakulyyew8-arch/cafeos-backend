"""Допустимые причины списания (StockWriteOff.reason / PortionWriteOff.reason).

Закрывает B5 и D21 аудита: запрещаем произвольные строки в reason —
только из заранее объявленного словаря. Любая попытка передать
неизвестную причину возвращает 422.

ВАЖНО: словарь дополняемый. НЕЛЬЗЯ удалять существующие ключи без
миграции данных (старые записи могут на них ссылаться).
"""
from __future__ import annotations

from typing import Mapping, Optional
from fastapi import HTTPException, status


# Канонические ключи причин. Значение — человекочитаемая подпись (ru).
# При добавлении нового ключа НЕ удаляй старые.
STOCK_WRITEOFF_REASONS: Mapping[str, str] = {
    # ── порча/потери ──────────────────────────────────────────────
    "spoilage":      "Порча",
    "expired":       "Срок годности",
    "loss":          "Потеря",
    "theft":         "Хищение",
    "damage":        "Повреждение",
    # ── рабочие списания ─────────────────────────────────────────
    "internal_use":  "Внутреннее использование",
    "tasting":       "Дегустация",
    "training":      "Обучение персонала",
    "correction":    "Коррекция остатка",
    # ── автосписания ─────────────────────────────────────────────
    "sale":          "Списание по продаже",
    "order_cancel":  "Возврат при отмене заказа",
    # ── прочее ───────────────────────────────────────────────────
    "other":         "Прочее",
}


def is_valid_reason(reason: Optional[str]) -> bool:
    """True, если reason входит в перечень канонических причин."""
    if not reason:
        return False
    return reason in STOCK_WRITEOFF_REASONS


def validate_reason(reason: Optional[str], *, allow_none: bool = False) -> str:
    """Возвращает reason если он валиден, иначе HTTPException 422.

    Если ``allow_none=True`` — пустая/отсутствующая причина допустима
    (используется в фильтрах GET).
    """
    if reason is None or reason == "":
        if allow_none:
            return ""
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="reason обязателен",
        )
    if reason not in STOCK_WRITEOFF_REASONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Неизвестная причина '{reason}'. "
                f"Допустимые: {', '.join(sorted(STOCK_WRITEOFF_REASONS))}"
            ),
        )
    return reason


def reason_label(reason: Optional[str]) -> str:
    """Возвращает человекочитаемую подпись для UI."""
    if not reason:
        return ""
    return STOCK_WRITEOFF_REASONS.get(reason, reason)


__all__ = [
    "STOCK_WRITEOFF_REASONS",
    "is_valid_reason",
    "validate_reason",
    "reason_label",
]
