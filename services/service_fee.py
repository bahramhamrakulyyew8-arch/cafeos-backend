"""Логика сервисного сбора.

Сервисный сбор может работать в трёх режимах (хранится в таблице
``settings``, ключ ``service_fee_mode``):

- ``waiter``  — сбор начисляется ТОЛЬКО на карточку официанта,
                в кассу не попадает (default, прежнее поведение).
- ``cash``    — сбор идёт ТОЛЬКО в кассу, на сотрудника не
                начисляется. Используется заведениями, которые берут
                сервис как наценку «в свою пользу».
- ``both``    — сбор идёт И в кассу, И регистрируется на карточке
                сотрудника. Хозяин потом сам выплачивает официанту
                из кассы и заносит как расход. В отчётах сбор
                показывается ОДИН раз — как часть кассовой выручки,
                чтобы не было двойного учёта.

Включение/выключение сбора определяется наличием активных правил
в расписании (``service_fee_schedule``). Ключ ``service_fee_enabled``
устарел и больше не используется. Процент определяется правилами
расписания; ``service_fee_percent`` сохраняется как fallback для
отчётов зарплат.

При создании ``FinanceTransaction`` категории ``service_fee`` мы
помечаем её через префикс в ``comment``:

- ``[on_cash]`` — сбор реально лежит в кассе (режимы ``cash``/``both``).
                  Cash-flow отчёты включают его в доход.
- ``[off_cash]`` — сбор идёт мимо кассы напрямую официанту (режим
                  ``waiter``). Cash-flow отчёты пропускают его.

Старые транзакции без префикса считаются ``off_cash`` (так
работала система до введения режимов).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from typing import Optional

from sqlalchemy.orm import Session

from models import Settings, ServiceFeeSchedule

import logging
_log = logging.getLogger("oguzon.service_fee")

VALID_MODES = ("waiter", "cash", "both")
DEFAULT_MODE = "waiter"
DEFAULT_PERCENT = 10.0

ON_CASH_PREFIX = "[on_cash]"
OFF_CASH_PREFIX = "[off_cash]"


@dataclass(frozen=True)
class ServiceFeeConfig:
    enabled: bool
    mode: str  # one of VALID_MODES
    percent: float

    @property
    def goes_to_cash(self) -> bool:
        return self.enabled and self.mode in ("cash", "both")

    @property
    def accrues_to_waiter(self) -> bool:
        return self.enabled and self.mode in ("waiter", "both")

    def comment_prefix(self) -> str:
        return ON_CASH_PREFIX if self.goes_to_cash else OFF_CASH_PREFIX


def _read_setting(db: Session, key: str) -> Optional[str]:
    row = db.query(Settings).filter(Settings.key == key).first()
    return row.value if row else None


def load_config(db: Session) -> ServiceFeeConfig:
    # Включён ли сбор = есть ли активные правила расписания.
    has_active_rules = (
        db.query(ServiceFeeSchedule.id)
        .filter(ServiceFeeSchedule.is_active.is_(True))
        .first()
    ) is not None

    mode = (_read_setting(db, "service_fee_mode") or DEFAULT_MODE).strip().lower()
    if mode not in VALID_MODES:
        mode = DEFAULT_MODE

    # service_fee_percent больше НЕ используется как процент к заказу —
    # процент берётся из расписания. Сохраняется для отображения в отчётах
    # зарплат как "fallback global percent".
    pct_raw = _read_setting(db, "service_fee_percent")
    try:
        percent = float(pct_raw) if pct_raw is not None else DEFAULT_PERCENT
    except (TypeError, ValueError):
        percent = DEFAULT_PERCENT

    return ServiceFeeConfig(enabled=has_active_rules, mode=mode, percent=percent)


def is_on_cash_transaction(comment: Optional[str]) -> bool:
    """Возвращает True, если FT категории ``service_fee`` относится
    к режимам, в которых сбор лежит в кассе.

    Старые транзакции без префикса считаются ``off_cash``."""
    if not comment:
        return False
    return comment.lstrip().startswith(ON_CASH_PREFIX)


# ──────────────────────────────────────────────────────────────────
# B12: расписание сервисного сбора по часам/дням
# ──────────────────────────────────────────────────────────────────

# Допустимые значения applies_to у правила.
# "all" — правило применяется к любому заказу (backward-compat).
# "dine" — только к заказам в зале.
# "takeaway" — только к заказам на вынос.
VALID_APPLIES_TO = ("all", "dine", "takeaway")
DEFAULT_APPLIES_TO = "all"


def _time_in_window(now: time, start: time, end: time) -> bool:
    """True, если ``now`` попадает в окно ``[start; end)``.

    Если ``start == end`` — правило действует ВЕСЬ день (24 ч).
    Если ``start < end`` — стандартный интервал в пределах суток.
    Если ``start > end`` — интервал пересекает полночь (например,
    22:00–02:00) и матчится, если ``now >= start`` или ``now < end``.
    """
    if start == end:
        return True
    if start < end:
        return start <= now < end
    return now >= start or now < end


def _rule_matches_order_type(rule_applies_to: Optional[str], order_type: Optional[str]) -> bool:
    """Проверяет, подходит ли правило (с его ``applies_to``) для
    конкретного типа заказа ``order_type`` (``"dine"`` / ``"takeaway"``).

    Логика:
      - ``rule_applies_to`` пустое / ``"all"`` / неизвестное → правило
        применяется ко ВСЕМ заказам (обратная совместимость).
      - ``order_type`` неизвестен (None) → считаем заказ «зальным»
        (это поведение совпадает с дефолтом ``Order.order_type``).
      - Иначе — точное совпадение.
    """
    norm_applies = (rule_applies_to or "all").strip().lower()
    if norm_applies not in VALID_APPLIES_TO:
        norm_applies = "all"
    if norm_applies == "all":
        return True
    norm_order = (order_type or "dine").strip().lower()
    return norm_applies == norm_order


def resolve_percent_for(
    db: Session,
    dt: Optional[datetime] = None,
    order_type: Optional[str] = None,
) -> float:
    """Возвращает процент сервисного сбора, действующий на момент ``dt``
    для конкретного типа заказа ``order_type``.

    Закрывает B12 + F4 + F5. Логика:
      1. Берём активные правила из ``service_fee_schedule``.
      2. Фильтруем по ``day_of_week`` (None — любой день).
      3. Фильтруем по ``start_time/end_time``.
      4. Фильтруем по ``applies_to`` против ``order_type`` ("all" — всё).
      5. Сортируем по ``priority DESC, id ASC`` и берём первое.
      6. Если ничего не подошло — решаем, давать ли fallback:
         * Если у текущего типа заказа НЕТ ни одного правила,
           потенциально применимого по ``applies_to`` (то есть
           расписание явно ограничено другими типами заказов) —
           возвращаем 0%. Так пользователь, создавший правило
           «сервис только в зале», не получает глобальный сбор
           на заказы навынос.
         * Иначе — fallback на глобальный ``service_fee_percent``
           из ``load_config`` (правила для этого типа существуют,
           но сейчас не подходят по дню/времени — это нормальное
           «вне расписания» поведение).
         * Если активных правил вообще нет — тоже fallback
           (полная обратная совместимость).

    ВАЖНО: эта функция отвечает только за выбор ПРОЦЕНТА. Решение
    «начислять ли вообще сбор» и «куда он идёт (cash/waiter/both)»
    остаётся за ``load_config``.
    """
    if dt is None:
        dt = datetime.now()

    target_dow = dt.weekday()
    now = dt.time().replace(microsecond=0)

    rules = (
        db.query(ServiceFeeSchedule)
        .filter(ServiceFeeSchedule.is_active.is_(True))
        .order_by(ServiceFeeSchedule.priority.desc(), ServiceFeeSchedule.id.asc())
        .all()
    )

    _log.info(
        "[SF-resolve] active rules=%d, now=%s, dow=%d (%s), order_type=%s",
        len(rules), now, target_dow,
        ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][target_dow],
        order_type,
    )

    # Флаг: есть ли среди активных правил хоть одно, которое в принципе
    # применимо к данному типу заказа по ``applies_to`` (без учёта дня
    # недели и времени). Нужен для решения о fallback ниже.
    any_rule_covers_order_type = False

    for rule in rules:
        dow_ok = rule.day_of_week is None or rule.day_of_week == target_dow
        time_ok = _time_in_window(now, rule.start_time, rule.end_time)
        type_ok = _rule_matches_order_type(
            getattr(rule, "applies_to", None), order_type,
        )
        if type_ok:
            any_rule_covers_order_type = True
        _log.info(
            "[SF-resolve] rule id=%d '%s': dow=%s(ok=%s) time=%s–%s(ok=%s) "
            "applies=%s(ok=%s) percent=%.1f%%",
            rule.id, rule.name or "",
            rule.day_of_week, dow_ok,
            rule.start_time, rule.end_time, time_ok,
            getattr(rule, "applies_to", None), type_ok,
            rule.percent,
        )
        if not dow_ok or not time_ok or not type_ok:
            continue
        _log.info("[SF-resolve] → MATCHED rule id=%d, returning %.1f%%",
                  rule.id, rule.percent)
        return float(rule.percent or 0.0)

    # Если активных правил нет → 0%.
    # Если активные правила есть, но ни одно не покрывает текущий тип
    # заказа (по applies_to) → 0%.
    # Если активные правила есть, покрывают тип заказа, но сейчас не
    # время — тоже 0% (раньше был fallback на глобальный процент).
    _log.info(
        "[SF-resolve] no rule matched for order_type=%s → 0%%",
        order_type,
    )
    return 0.0


__all__ = [
    "VALID_MODES",
    "DEFAULT_MODE",
    "DEFAULT_PERCENT",
    "VALID_APPLIES_TO",
    "DEFAULT_APPLIES_TO",
    "ON_CASH_PREFIX",
    "OFF_CASH_PREFIX",
    "ServiceFeeConfig",
    "load_config",
    "is_on_cash_transaction",
    "resolve_percent_for",
]
