"""Общий модуль конвертации единиц измерения.

Используется в:
  • routers/orders.py    — списание ингредиентов при оплате заказа (COGS)
  • routers/calc.py      — отображение себестоимости рецепта
  • routers/portions.py  — расчёт количества доступных порций и маржи

Закрывает B13/D12 аудита: расширен список единиц (столовые/чайные ложки,
стакан, бутылка, банка, упаковка) и добавлены helper-функции
``to_base`` / ``same_group`` / ``normalize_unit``.

ВАЖНО (запрет аудита): не удалять и не менять формат ``UNIT_TO_BASE`` —
только расширять. Существующие импорты ``convert_qty`` и ключи словаря
остаются совместимы.
"""
from __future__ import annotations

from typing import Optional, Tuple


# Множители для приведения единицы измерения к «грамм»/«мл»/«шт».
# Если две единицы попадают в одну категорию, можно конвертировать
# через общий множитель.
UNIT_TO_BASE = {
    # ── масса → грамм ─────────────────────────────────────────────
    "г": ("mass", 1.0),
    "g": ("mass", 1.0),
    "гр": ("mass", 1.0),
    "гр.": ("mass", 1.0),
    "грамм": ("mass", 1.0),
    "граммов": ("mass", 1.0),
    "кг": ("mass", 1000.0),
    "kg": ("mass", 1000.0),
    "kg.": ("mass", 1000.0),
    "кг.": ("mass", 1000.0),
    "кило": ("mass", 1000.0),
    "килограмм": ("mass", 1000.0),
    "мг": ("mass", 0.001),
    "mg": ("mass", 0.001),
    "т": ("mass", 1_000_000.0),
    "тонна": ("mass", 1_000_000.0),
    # щепотка ~ 0.5 г (массовая мера)
    "щепотка": ("mass", 0.5),
    "щеп": ("mass", 0.5),
    "щеп.": ("mass", 0.5),

    # ── объём → миллилитр ─────────────────────────────────────────
    "мл": ("volume", 1.0),
    "ml": ("volume", 1.0),
    "мл.": ("volume", 1.0),
    "cl": ("volume", 10.0),
    "сл": ("volume", 10.0),
    "дл": ("volume", 100.0),
    "dl": ("volume", 100.0),
    "л": ("volume", 1000.0),
    "l": ("volume", 1000.0),
    "л.": ("volume", 1000.0),
    "литр": ("volume", 1000.0),
    "литров": ("volume", 1000.0),
    # столовая ложка ~ 15 мл
    "ст.л": ("volume", 15.0),
    "ст.л.": ("volume", 15.0),
    "стл": ("volume", 15.0),
    "столовая ложка": ("volume", 15.0),
    "столовых ложек": ("volume", 15.0),
    # чайная ложка ~ 5 мл
    "ч.л": ("volume", 5.0),
    "ч.л.": ("volume", 5.0),
    "чл": ("volume", 5.0),
    "чайная ложка": ("volume", 5.0),
    "чайных ложек": ("volume", 5.0),
    # десертная ложка ~ 10 мл
    "д.л": ("volume", 10.0),
    "д.л.": ("volume", 10.0),
    "дес.л": ("volume", 10.0),
    "десертная ложка": ("volume", 10.0),
    # стакан ~ 250 мл
    "стакан": ("volume", 250.0),
    "стакана": ("volume", 250.0),
    "стаканов": ("volume", 250.0),
    "ст": ("volume", 250.0),
    # рюмка ~ 50 мл
    "рюмка": ("volume", 50.0),
    # пинта ~ 500 мл (наш бар-стандарт)
    "пинта": ("volume", 500.0),

    # ── штучные / порционные ──────────────────────────────────────
    "шт": ("count", 1.0),
    "шт.": ("count", 1.0),
    "штук": ("count", 1.0),
    "штука": ("count", 1.0),
    "штуки": ("count", 1.0),
    "pcs": ("count", 1.0),
    "pc": ("count", 1.0),
    "ед": ("count", 1.0),
    "ед.": ("count", 1.0),
    "порц": ("count", 1.0),
    "порц.": ("count", 1.0),
    "порция": ("count", 1.0),
    "порций": ("count", 1.0),
    "доза": ("count", 1.0),
    "доз": ("count", 1.0),
    "бутылка": ("count", 1.0),
    "бут": ("count", 1.0),
    "бут.": ("count", 1.0),
    "бутылок": ("count", 1.0),
    "банка": ("count", 1.0),
    "банок": ("count", 1.0),
    "упаковка": ("count", 1.0),
    "упак": ("count", 1.0),
    "упак.": ("count", 1.0),
    "пач": ("count", 1.0),
    "пач.": ("count", 1.0),
    "пачка": ("count", 1.0),
    "пачек": ("count", 1.0),
    "набор": ("count", 1.0),
}


# ──────────────────────────────────────────────────────────────────
# Хелперы
# ──────────────────────────────────────────────────────────────────

def normalize_unit(unit: Optional[str]) -> str:
    """Нормализует имя единицы: trim, lowercase, ё→е, схлопывает
    двойные пробелы и лишние пробелы вокруг точек.

    Примеры:
        " Ст. Л. "      → "ст.л"
        "Ч. Л."         → "ч.л"
        "грамм"         → "грамм"
        None / ""       → ""
    """
    if not unit:
        return ""
    s = str(unit).strip().lower().replace("ё", "е")
    # схлопываем пробелы вокруг точек: "ст. л." → "ст.л."
    s = s.replace(" .", ".").replace(". ", ".")
    # схлопываем повторные пробелы
    while "  " in s:
        s = s.replace("  ", " ")
    # уберём финальную точку, если запись без точки тоже есть в словаре
    if s.endswith(".") and s[:-1] in UNIT_TO_BASE:
        s = s[:-1]
    return s


def to_base(amount: float, unit: str) -> Tuple[float, str]:
    """Переводит количество в базовую единицу группы.

    Возвращает (amount_base, group), где group ∈ {"mass","volume","count"}.

    Бросает ``KeyError``, если единица неизвестна.

    Пример:
        to_base(1, "ст.л") -> (15.0, "volume")
        to_base(2, "кг")   -> (2000.0, "mass")
    """
    key = normalize_unit(unit)
    if key not in UNIT_TO_BASE:
        raise KeyError(f"unknown unit: {unit!r}")
    group, mult = UNIT_TO_BASE[key]
    return float(amount) * float(mult), group


def same_group(u1: Optional[str], u2: Optional[str]) -> bool:
    """True, если обе единицы из одной группы (mass / volume / count).

    Если одна из единиц неизвестна — возвращает False.
    """
    k1 = normalize_unit(u1)
    k2 = normalize_unit(u2)
    if k1 not in UNIT_TO_BASE or k2 not in UNIT_TO_BASE:
        return False
    return UNIT_TO_BASE[k1][0] == UNIT_TO_BASE[k2][0]


def convert_qty(qty: float, from_unit: str, to_unit: str):
    """Конвертирует количество ``qty`` из одной единицы в другую.

    Возвращает ``None``, если единицы несовместимы (например, нельзя
    перевести «шт» в «кг» без знания массы 1 шт).

    СОХРАНЯЕТСЯ для обратной совместимости с существующими импортами
    (routers/orders.py, routers/calc.py).
    """
    fu = normalize_unit(from_unit)
    tu = normalize_unit(to_unit)
    if fu and tu and fu == tu:
        return float(qty)
    fr = UNIT_TO_BASE.get(fu)
    to = UNIT_TO_BASE.get(tu)
    if not fr or not to:
        return None
    if fr[0] != to[0]:
        return None
    base = float(qty) * fr[1]
    return base / to[1]


__all__ = [
    "UNIT_TO_BASE",
    "normalize_unit",
    "to_base",
    "same_group",
    "convert_qty",
]
