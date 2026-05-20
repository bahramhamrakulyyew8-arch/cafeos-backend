"""
Миграция: создание таблицы portion_variants и колонки variant_id в portion_write_offs.

Перенос существующих данных: для каждого PortionProduct с menu_item_id != NULL
создаётся один PortionVariant. Старые PortionWriteOff получают variant_id.

Идемпотентная — безопасно запускать повторно.
"""
import logging
from sqlalchemy import text

log = logging.getLogger("oguzon.migrate_portion_variants")


def run(engine):
    with engine.connect() as conn:
        # ── 1. Создать таблицу portion_variants, если не существует ──
        exists = conn.execute(text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_name = 'portion_variants'"
        )).fetchone()

        if not exists:
            conn.execute(text("""
                CREATE TABLE portion_variants (
                    id SERIAL PRIMARY KEY,
                    product_id INTEGER NOT NULL REFERENCES portion_products(id) ON DELETE CASCADE,
                    menu_item_id INTEGER NOT NULL UNIQUE REFERENCES menu_items(id),
                    portion_size FLOAT NOT NULL DEFAULT 1.0,
                    portion_unit VARCHAR(20) NOT NULL DEFAULT 'шт',
                    sell_price FLOAT NOT NULL DEFAULT 0.0,
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMPTZ DEFAULT NOW()
                )
            """))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_portion_variants_product_id "
                "ON portion_variants (product_id)"
            ))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_portion_variants_id "
                "ON portion_variants (id)"
            ))
            conn.commit()
            log.info("[migrate] Таблица portion_variants создана")

        # ── 2. Добавить колонку variant_id в portion_write_offs ──
        col_exists = conn.execute(text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'portion_write_offs' AND column_name = 'variant_id'"
        )).fetchone()

        if not col_exists:
            conn.execute(text(
                "ALTER TABLE portion_write_offs "
                "ADD COLUMN variant_id INTEGER REFERENCES portion_variants(id)"
            ))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_portion_write_offs_variant_id "
                "ON portion_write_offs (variant_id)"
            ))
            conn.commit()
            log.info("[migrate] Колонка variant_id добавлена в portion_write_offs")

        # ── 3. Перенести существующие PortionProduct с menu_item_id в варианты ──
        products_with_menu = conn.execute(text(
            "SELECT id, menu_item_id, portion_size, portion_unit, sell_price "
            "FROM portion_products "
            "WHERE menu_item_id IS NOT NULL"
        )).fetchall()

        for row in products_with_menu:
            product_id, menu_item_id, portion_size, portion_unit, sell_price = row
            # Проверяем, не создан ли уже вариант для этого menu_item_id
            already = conn.execute(text(
                "SELECT 1 FROM portion_variants WHERE menu_item_id = :mid"
            ), {"mid": menu_item_id}).fetchone()
            if not already:
                conn.execute(text(
                    "INSERT INTO portion_variants "
                    "(product_id, menu_item_id, portion_size, portion_unit, sell_price, is_active) "
                    "VALUES (:pid, :mid, :ps, :pu, :sp, TRUE)"
                ), {
                    "pid": product_id,
                    "mid": menu_item_id,
                    "ps": portion_size or 1.0,
                    "pu": portion_unit or "шт",
                    "sp": sell_price or 0.0,
                })
        conn.commit()
        if products_with_menu:
            log.info("[migrate] Создано %d вариантов из существующих порционных товаров",
                     len(products_with_menu))

        # ── 4. Проставить variant_id в старых PortionWriteOff ──
        updated = conn.execute(text("""
            UPDATE portion_write_offs wo
            SET variant_id = pv.id
            FROM portion_variants pv
            WHERE wo.variant_id IS NULL
              AND wo.portion_product_id = pv.product_id
              AND wo.order_item_id IS NOT NULL
              AND EXISTS (
                  SELECT 1 FROM order_items oi
                  WHERE oi.id = wo.order_item_id
                    AND oi.menu_item_id = pv.menu_item_id
              )
        """))
        conn.commit()
        if updated.rowcount:
            log.info("[migrate] Обновлено %d записей PortionWriteOff с variant_id",
                     updated.rowcount)

    log.info("[migrate] migrate_portion_variants завершена")
