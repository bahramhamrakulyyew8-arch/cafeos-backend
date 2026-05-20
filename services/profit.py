"""Единый расчёт валовой и чистой прибыли.

Закрывает аудит B15: формула net_profit больше не дублируется
в routers/report.py и routers/finance_reports.py.

Ключевая правка относительно прежней формулы (закрывает B1):
    долговая выручка (`debt_revenue`) НЕ входит в gross_profit и
    net_profit. Долги — справочный показатель, который выводится
    отдельным полем (`debt_outstanding`).

Используется в:
    • routers/report.py            — дашборд и дневной отчёт
    • routers/finance_reports.py   — P&L

Pure-функции, без обращения к БД.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProfitInputs:
    """Сырьё для расчёта прибыли за период.

    Все суммы — в базовой валюте (TMT) и уже агрегированы за период.

    revenue_paid       — выручка от ОПЛАЧЕННЫХ заказов (cash/card/transfer).
                         НЕ включает долги.
    service_fee_cash   — сервисный сбор, реально попавший в кассу/банк
                         (FT.category='service_fee' с префиксом [on_cash]).
    cogs               — себестоимость списанных при продажах ингредиентов
                         и порционных товаров.
    opex               — сумма всех расходов категории `expense`
                         (включая зарплаты, аренду, расходы и т.д.).
    debt_revenue       — справочно: сумма по заказам со status=debt
                         (НЕ включается в gross/net profit).
    """

    revenue_paid: float
    service_fee_cash: float
    cogs: float
    opex: float
    debt_revenue: float = 0.0


def gross_profit(i: ProfitInputs) -> float:
    """Валовая прибыль = выручка + SF cash − COGS.

    Долги в эту формулу НЕ входят.
    """
    return round(
        float(i.revenue_paid)
        + float(i.service_fee_cash)
        - float(i.cogs),
        2,
    )


def net_profit(i: ProfitInputs) -> float:
    """Чистая прибыль = валовая − все расходы (включая зарплату)."""
    return round(gross_profit(i) - float(i.opex), 2)


def debt_outstanding(i: ProfitInputs) -> float:
    """Справочный показатель: сколько висит в долгах за период."""
    return round(float(i.debt_revenue), 2)


__all__ = [
    "ProfitInputs",
    "gross_profit",
    "net_profit",
    "debt_outstanding",
]
