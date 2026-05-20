"""
Миграция: активные варианты порционных товаров уникальны по menu_item_id.

Старый глобальный UNIQUE мешал пересоздать вариант после архивации.
Новая гарантия: один menu_item_id может быть только у одного активного
варианта, архивные варианты историю не блокируют.
"""
import logging

from sqlalchemy import text

log = logging.getLogger("oguzon.migrate_portion_variants_partial_unique")


def _drop_unique_constraints_for_column(conn, table_name: str, column_name: str):
    rows = conn.execute(text("""
        SELECT con.conname
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE rel.relname = :table_name
          AND con.contype = 'u'
          AND EXISTS (
              SELECT 1
              FROM unnest(con.conkey) AS key(attnum)
              JOIN pg_attribute att ON att.attrelid = rel.oid AND att.attnum = key.attnum
              WHERE att.attname = :column_name
          )
    """), {"table_name": table_name, "column_name": column_name}).fetchall()

    for row in rows:
        constraint_name = row[0]
        conn.execute(text(
            f'ALTER TABLE "{table_name}" DROP CONSTRAINT IF EXISTS "{constraint_name}"'
        ))
        log.info("[migrate] Удалён UNIQUE %s.%s (%s)", table_name, column_name, constraint_name)


def _table_exists(conn, table_name: str) -> bool:
    return conn.execute(text(
        "SELECT 1 FROM information_schema.tables WHERE table_name = :table_name"
    ), {"table_name": table_name}).fetchone() is not None


def _column_exists(conn, table_name: str, column_name: str) -> bool:
    return conn.execute(text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = :table_name AND column_name = :column_name"
    ), {"table_name": table_name, "column_name": column_name}).fetchone() is not None


def run(engine):
    with engine.connect() as conn:
        if _table_exists(conn, "portion_variants") and _column_exists(conn, "portion_variants", "menu_item_id"):
            _drop_unique_constraints_for_column(conn, "portion_variants", "menu_item_id")
            conn.execute(text("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_portion_variants_menu_item_active
                ON portion_variants (menu_item_id)
                WHERE is_active = TRUE
            """))
            conn.execute(text("""
                CREATE INDEX IF NOT EXISTS ix_portion_variants_menu_item_id
                ON portion_variants (menu_item_id)
            """))

        if _table_exists(conn, "portion_products") and _column_exists(conn, "portion_products", "menu_item_id"):
            _drop_unique_constraints_for_column(conn, "portion_products", "menu_item_id")
            conn.execute(text("DROP INDEX IF EXISTS uq_portion_products_menu_item_id"))
            conn.execute(text("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_portion_products_menu_item_active
                ON portion_products (menu_item_id)
                WHERE is_active = TRUE AND menu_item_id IS NOT NULL
            """))

        conn.commit()
    log.info("[migrate] migrate_portion_variants_partial_unique завершена")
