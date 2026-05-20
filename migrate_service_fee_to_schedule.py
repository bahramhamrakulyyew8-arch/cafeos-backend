"""
Миграция: перенос глобального сервисного сбора в расписание.

Если service_fee_enabled = "1" и в service_fee_schedule нет ни одного
правила — создаёт одно правило «Базовое» (24/7, all) с процентом из
service_fee_percent.

Идемпотентно: если правила уже есть — ничего не делает.
"""
import sys
from datetime import time as _time

from sqlalchemy.orm import Session
from database import engine, SessionLocal
from models import Settings, ServiceFeeSchedule


def migrate():
    db: Session = SessionLocal()
    try:
        # Проверяем service_fee_enabled
        enabled_row = db.query(Settings).filter(Settings.key == "service_fee_enabled").first()
        enabled_raw = enabled_row.value if enabled_row else ""
        enabled = str(enabled_raw).strip().lower() in ("1", "true", "yes")

        if not enabled:
            print("service_fee_enabled не включён — миграция не требуется.")
            return

        # Проверяем, есть ли уже правила
        existing = db.query(ServiceFeeSchedule.id).first()
        if existing:
            print("В service_fee_schedule уже есть правила — миграция не требуется.")
            return

        # Читаем процент
        pct_row = db.query(Settings).filter(Settings.key == "service_fee_percent").first()
        try:
            percent = float(pct_row.value) if pct_row else 10.0
        except (TypeError, ValueError):
            percent = 10.0

        # Создаём базовое правило 24/7
        rule = ServiceFeeSchedule(
            name="Базовое",
            day_of_week=None,
            start_time=_time(0, 0, 0),
            end_time=_time(0, 0, 0),
            percent=percent,
            priority=0,
            is_active=True,
            applies_to="all",
        )
        db.add(rule)
        db.commit()
        print(f"Создано правило «Базовое» 24/7, {percent}%, applies_to=all.")
    except Exception as e:
        db.rollback()
        raise e
    finally:
        db.close()


if __name__ == "__main__":
    try:
        migrate()
    except Exception as e:
        print(f"Ошибка миграции: {e}", file=sys.stderr)
        sys.exit(1)
