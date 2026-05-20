"""
Oguzon — эндпоинт единиц измерения для UI.

GET /api/units — возвращает белый список единиц, сгруппированных
по типу (mass / volume / count) с человекочитаемыми подписями.
"""
from fastapi import APIRouter

from services.units import UNIT_TO_BASE

router = APIRouter()

# Белый список единиц для UI с подписями.
_UI_UNITS = {
    "mass": [
        ("г", "Грамм"),
        ("кг", "Килограмм"),
        ("мг", "Миллиграмм"),
    ],
    "volume": [
        ("мл", "Миллилитр"),
        ("л", "Литр"),
        ("ст.л", "Ст. ложка (15 мл)"),
        ("ч.л", "Ч. ложка (5 мл)"),
        ("стакан", "Стакан (250 мл)"),
    ],
    "count": [
        ("шт", "Штука"),
        ("порц", "Порция"),
        ("бутылка", "Бутылка"),
        ("банка", "Банка"),
        ("упаковка", "Упаковка"),
    ],
}


@router.get("/units")
def list_units():
    """Возвращает единицы измерения для UI-дропдаунов."""
    result = {}
    for group, items in _UI_UNITS.items():
        group_list = []
        for key, label in items:
            info = UNIT_TO_BASE.get(key)
            if info is None:
                continue
            _, multiplier = info
            group_list.append({
                "key": key,
                "label": label,
                "multiplier": multiplier,
            })
        result[group] = group_list
    return result
