"""
Одноразовая миграция: day_date  String(10) → Date.

Таблицы: cash_shifts, expenses.

Запуск:
    python migrate_day_date.py

Скрипт безопасен для повторного запуска: если столбец уже DATE — ничего
не делает.
"""
import sys
from sqlalchemy import text, inspect
from database import engine


def _migrate_table(table: str, nullable: bool = False):
    """Мигрирует столбец day_date в указанной таблице из String → Date."""
    insp = inspect(engine)
    try:
        cols = {c["name"]: c for c in insp.get_columns(table)}
    except Exception:
        print(f"Таблица {table} не найдена — пропуск.")
        return

    col = cols.get("day_date")
    if col is None:
        print(f"{table}.day_date не найден — пропуск.")
        return

    col_type = str(col["type"]).upper()
    if "DATE" in col_type and "CHAR" not in col_type and "TEXT" not in col_type:
        print(f"{table}.day_date уже имеет тип {col_type} — миграция не требуется.")
        return

    print(f"{table}.day_date текущий тип: {col_type}. Мигрирую на DATE…")
    null_clause = "" if nullable else " NOT NULL"
    with engine.begin() as conn:
        dialect = engine.dialect.name
        if dialect == "postgresql":
            conn.execute(text(
                f"ALTER TABLE {table} "
                f"ALTER COLUMN day_date TYPE DATE USING day_date::DATE"
            ))
        elif dialect == "sqlite":
            print(f"SQLite: ALTER COLUMN не поддерживается для {table}. "
                  "Столбец останется TEXT, но ORM будет работать как Date.")
            return
        else:
            conn.execute(text(
                f"ALTER TABLE {table} "
                f"MODIFY COLUMN day_date DATE{null_clause}"
            ))
    print(f"{table}.day_date → DATE выполнена успешно.")


def migrate():
    _migrate_table("cash_shifts", nullable=False)
    _migrate_table("expenses", nullable=True)


if __name__ == "__main__":
    try:
        migrate()
    except Exception as e:
        print(f"Ошибка миграции: {e}", file=sys.stderr)
        sys.exit(1)
