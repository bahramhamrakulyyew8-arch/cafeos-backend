"""
CaféOS — Подключение к базе данных PostgreSQL + автомиграция
"""
from sqlalchemy import create_engine, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
import os

# ============================================================
# Настройки подключения к PostgreSQL
# ============================================================
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_NAME = os.getenv("DB_NAME", "cafeos")
DB_USER = os.getenv("DB_USER", "cafeos_user")
DB_PASS = os.getenv("DB_PASS", "cafeos_pass")

DATABASE_URL = f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

engine = create_engine(
    DATABASE_URL,
    # На 20–30 одновременных терминалов 20 соединений в пуле было мало —
    # частые блокировки в час пик. Поднимаем до 40 + 40 в overflow и
    # включаем pool_recycle/use_lifo для поведения LIFO (горячие соединения
    # переиспользуются чаще).
    pool_size=40,
    max_overflow=40,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_use_lifo=True,
    echo=False,
    connect_args={"client_encoding": "utf8"}
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    """Dependency для FastAPI — получить сессию БД"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _column_exists(conn, table: str, column: str) -> bool:
    result = conn.execute(text(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = :table AND column_name = :column"
    ), {"table": table, "column": column})
    return result.fetchone() is not None


def _table_exists(conn, table: str) -> bool:
    result = conn.execute(text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = :table"
    ), {"table": table})
    return result.fetchone() is not None


def run_migrations():
    """
    Автоматическая миграция БД при старте сервера.
    Добавляет недостающие таблицы и колонки без потери данных.
    """
    with engine.connect() as conn:
        # Сбрасываем возможную ошибочную транзакцию
        try:
            conn.execute(text("ROLLBACK"))
        except:
            pass

        changes = []

        # --- ENUM userrole: добавляем значение 'other' для роли «Прочие» ---
        try:
            res = conn.execute(text(
                "SELECT 1 FROM pg_type t "
                "JOIN pg_enum e ON e.enumtypid = t.oid "
                "WHERE t.typname = 'userrole' AND e.enumlabel = 'other'"
            )).fetchone()
            if not res:
                # ALTER TYPE ... ADD VALUE требует автокоммита (нельзя
                # внутри транзакции). Открываем отдельное соединение.
                with engine.connect() as ac:
                    ac = ac.execution_options(isolation_level="AUTOCOMMIT")
                    ac.execute(text("ALTER TYPE userrole ADD VALUE IF NOT EXISTS 'other'"))
                changes.append("Enum userrole: добавлено значение 'other'")
        except Exception:
            # на пустой БД enum ещё не создан — Base.metadata.create_all
            # создаст его сразу со всеми значениями
            pass

        # --- Таблица positions (должности) ---
        if not _table_exists(conn, "positions"):
            conn.execute(text("""
                CREATE TABLE positions (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100) UNIQUE NOT NULL
                )
            """))
            changes.append("Таблица positions создана")

        # --- Удаление зарплатных колонок из positions (если есть) ---
        if _table_exists(conn, "positions"):
            if _column_exists(conn, "positions", "default_salary_type"):
                conn.execute(text("ALTER TABLE positions DROP COLUMN default_salary_type"))
                changes.append("Колонка positions.default_salary_type удалена")
            if _column_exists(conn, "positions", "default_salary_value"):
                conn.execute(text("ALTER TABLE positions DROP COLUMN default_salary_value"))
                changes.append("Колонка positions.default_salary_value удалена")

        # --- Удаление таблицы schedules (если существует) ---
        if _table_exists(conn, "schedules"):
            if _table_exists(conn, "users") and _column_exists(conn, "users", "schedule_id"):
                try:
                    conn.execute(text(
                        "ALTER TABLE users DROP CONSTRAINT IF EXISTS fk_users_schedule"
                    ))
                except Exception:
                    pass
            conn.execute(text("DROP TABLE schedules CASCADE"))
            changes.append("Таблица schedules удалена")

        # --- Таблица attendance (учёт рабочих дней) ---
        if not _table_exists(conn, "attendance"):
            conn.execute(text("""
                CREATE TABLE attendance (
                    id SERIAL PRIMARY KEY,
                    employee_id INTEGER REFERENCES users(id) NOT NULL,
                    date DATE NOT NULL,
                    status VARCHAR(20) DEFAULT 'worked',
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица attendance создана")

        # --- Таблица finance_transactions (финансовые операции) ---
        if not _table_exists(conn, "finance_transactions"):
            conn.execute(text("""
                CREATE TABLE finance_transactions (
                    id SERIAL PRIMARY KEY,
                    type VARCHAR(20) NOT NULL,
                    category VARCHAR(50) NOT NULL,
                    employee_id INTEGER REFERENCES users(id),
                    amount FLOAT NOT NULL DEFAULT 0.0,
                    comment TEXT,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица finance_transactions создана")

        # --- Таблица salary_components (компоненты зарплаты) ---
        if not _table_exists(conn, "salary_components"):
            conn.execute(text("""
                CREATE TABLE salary_components (
                    id SERIAL PRIMARY KEY,
                    employee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    component_type VARCHAR(20) NOT NULL,
                    value FLOAT DEFAULT 0.0,
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица salary_components создана")

        # --- Обновление таблицы users ---
        if _table_exists(conn, "users"):
            # Удаляем старую колонку schedule_id (если есть)
            if _column_exists(conn, "users", "schedule_id"):
                conn.execute(text("ALTER TABLE users DROP COLUMN schedule_id CASCADE"))
                changes.append("Колонка users.schedule_id удалена")

            # Удаляем старые зарплатные колонки (если есть)
            for col in ["salary_type", "salary_value"]:
                if _column_exists(conn, "users", col):
                    conn.execute(text(f"ALTER TABLE users DROP COLUMN {col}"))
                    changes.append(f"Колонка users.{col} удалена")

            # Добавляем колонки для индивидуального графика
            if not _column_exists(conn, "users", "work_days"):
                conn.execute(text("ALTER TABLE users ADD COLUMN work_days JSON"))
                changes.append("Колонка users.work_days добавлена")
            if not _column_exists(conn, "users", "shift_start"):
                conn.execute(text("ALTER TABLE users ADD COLUMN shift_start TIME"))
                changes.append("Колонка users.shift_start добавлена")
            if not _column_exists(conn, "users", "shift_end"):
                conn.execute(text("ALTER TABLE users ADD COLUMN shift_end TIME"))
                changes.append("Колонка users.shift_end добавлена")

            # Колонка position_id
            if not _column_exists(conn, "users", "position_id"):
                conn.execute(text("ALTER TABLE users ADD COLUMN position_id INTEGER"))
                changes.append("Колонка users.position_id добавлена")

            # Колонка payout_type
            if not _column_exists(conn, "users", "payout_type"):
                conn.execute(text("ALTER TABLE users ADD COLUMN payout_type VARCHAR(50)"))
                changes.append("Колонка users.payout_type добавлена")

        # --- Колонка users.has_account ---
        if _table_exists(conn, "users") and not _column_exists(conn, "users", "has_account"):
            conn.execute(text("ALTER TABLE users ADD COLUMN has_account BOOLEAN DEFAULT TRUE"))
            conn.execute(text("UPDATE users SET has_account = TRUE WHERE has_account IS NULL"))
            changes.append("Колонка users.has_account добавлена")

        # --- Снятие NOT NULL с username и password ---
        if _table_exists(conn, "users"):
            try:
                conn.execute(text("ALTER TABLE users ALTER COLUMN username DROP NOT NULL"))
            except Exception:
                pass
            try:
                conn.execute(text("ALTER TABLE users ALTER COLUMN password DROP NOT NULL"))
            except Exception:
                pass

        # --- Внешний ключ для position_id ---
        if _table_exists(conn, "users") and _column_exists(conn, "users", "position_id"):
            try:
                conn.execute(text(
                    "ALTER TABLE users ADD CONSTRAINT fk_users_position "
                    "FOREIGN KEY (position_id) REFERENCES positions(id) ON DELETE SET NULL"
                ))
            except Exception:
                pass

        # --- Расширение attendance: колонка note ---
        if _table_exists(conn, "attendance") and not _column_exists(conn, "attendance", "note"):
            conn.execute(text("ALTER TABLE attendance ADD COLUMN note VARCHAR(200)"))
            changes.append("Колонка attendance.note добавлена")

        # --- Колонка menu_items.composition (ручной состав) ---
        if _table_exists(conn, "menu_items") and not _column_exists(conn, "menu_items", "composition"):
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN composition TEXT"))
            changes.append("Колонка menu_items.composition добавлена")

        # --- Колонка user_sessions.last_seen (heartbeat для онлайн-терминалов) ---
        if _table_exists(conn, "user_sessions") and not _column_exists(conn, "user_sessions", "last_seen"):
            conn.execute(text(
                "ALTER TABLE user_sessions ADD COLUMN last_seen TIMESTAMP WITH TIME ZONE"
            ))
            # инициализируем существующие строки created_at, чтобы старые
            # сессии «погасли» через TTL вместо мгновенного online=false.
            conn.execute(text(
                "UPDATE user_sessions SET last_seen = COALESCE(created_at, NOW()) "
                "WHERE last_seen IS NULL"
            ))
            changes.append("Колонка user_sessions.last_seen добавлена")

        # ========== СТАНДАРТНЫЕ МИГРАЦИИ (halls, tables, orders и т.д.) ==========
        # --- Таблица halls ---
        if not _table_exists(conn, "halls"):
            conn.execute(text("""
                CREATE TABLE halls (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100) NOT NULL,
                    description VARCHAR(255),
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            conn.execute(text(
                "INSERT INTO halls (name, description) VALUES ('Основной зал', 'Главный зал кафе')"
            ))
            changes.append("Таблица halls создана")

        # --- Колонка tables.hall_id ---
        if _table_exists(conn, "tables") and not _column_exists(conn, "tables", "hall_id"):
            row = conn.execute(text("SELECT id FROM halls ORDER BY id LIMIT 1")).fetchone()
            default_hall_id = row[0] if row else 1
            conn.execute(text(
                f"ALTER TABLE tables ADD COLUMN hall_id INTEGER DEFAULT {default_hall_id}"
            ))
            try:
                conn.execute(text(
                    "ALTER TABLE tables ADD CONSTRAINT fk_tables_hall "
                    "FOREIGN KEY (hall_id) REFERENCES halls(id) ON DELETE SET NULL"
                ))
            except Exception:
                pass
            changes.append(f"Колонка tables.hall_id добавлена (default={default_hall_id})")

        # --- Колонка tables.reserved_at ---
        if _table_exists(conn, "tables") and not _column_exists(conn, "tables", "reserved_at"):
            conn.execute(text("ALTER TABLE tables ADD COLUMN reserved_at TIMESTAMP"))
            changes.append("Колонка tables.reserved_at добавлена")

        # --- Колонка tables.reserved_phone (телефон гостя при брони) ---
        if _table_exists(conn, "tables") and not _column_exists(conn, "tables", "reserved_phone"):
            conn.execute(text("ALTER TABLE tables ADD COLUMN reserved_phone VARCHAR(40)"))
            changes.append("Колонка tables.reserved_phone добавлена")

        # --- Колонка halls.zone_type (hall/terrace/cabin) ---
        if _table_exists(conn, "halls") and not _column_exists(conn, "halls", "zone_type"):
            conn.execute(text(
                "ALTER TABLE halls ADD COLUMN zone_type VARCHAR(20) DEFAULT 'hall'"
            ))
            # Угадаем тип для существующих залов по имени, чтобы UI
            # правильно сгруппировал «старые» данные на дашборде.
            conn.execute(text(
                "UPDATE halls SET zone_type = 'cabin' "
                "WHERE zone_type IS NULL AND lower(name) LIKE '%кабин%'"
            ))
            conn.execute(text(
                "UPDATE halls SET zone_type = 'terrace' "
                "WHERE zone_type IS NULL AND "
                "(lower(name) LIKE '%терас%' OR lower(name) LIKE '%терр%')"
            ))
            conn.execute(text(
                "UPDATE halls SET zone_type = 'hall' WHERE zone_type IS NULL"
            ))
            changes.append("Колонка halls.zone_type добавлена")

        # --- Колонка orders.day_date ---
        if _table_exists(conn, "orders") and not _column_exists(conn, "orders", "day_date"):
            conn.execute(text("ALTER TABLE orders ADD COLUMN day_date DATE DEFAULT CURRENT_DATE"))
            changes.append("Колонка orders.day_date добавлена")

        # --- Колонка orders.terminal_id ---
        if _table_exists(conn, "orders") and not _column_exists(conn, "orders", "terminal_id"):
            conn.execute(text("ALTER TABLE orders ADD COLUMN terminal_id VARCHAR(50)"))
            changes.append("Колонка orders.terminal_id добавлена")

        # --- Колонка orders.discount_amount ---
        if _table_exists(conn, "orders") and not _column_exists(conn, "orders", "discount_amount"):
            conn.execute(text("ALTER TABLE orders ADD COLUMN discount_amount FLOAT DEFAULT 0"))
            changes.append("Колонка orders.discount_amount добавлена")

        # --- Колонка orders.applied_promotion_ids ---
        if _table_exists(conn, "orders") and not _column_exists(conn, "orders", "applied_promotion_ids"):
            conn.execute(text("ALTER TABLE orders ADD COLUMN applied_promotion_ids JSON DEFAULT '[]'::json"))
            changes.append("Колонка orders.applied_promotion_ids добавлена")

        # --- Таблица stock_items ---
        if not _table_exists(conn, "stock_items"):
            conn.execute(text("""
                CREATE TABLE stock_items (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(200) NOT NULL,
                    unit VARCHAR(20) DEFAULT 'г',
                    quantity FLOAT DEFAULT 0,
                    min_quantity FLOAT DEFAULT 0,
                    price_per_kg FLOAT DEFAULT 0,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица stock_items создана")

        # --- Таблица stock_receipts ---
        if not _table_exists(conn, "stock_receipts"):
            conn.execute(text("""
                CREATE TABLE stock_receipts (
                    id SERIAL PRIMARY KEY,
                    stock_item_id INTEGER REFERENCES stock_items(id),
                    quantity FLOAT NOT NULL,
                    price_per_unit FLOAT,
                    supplier VARCHAR(200),
                    note VARCHAR(500),
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица stock_receipts создана")

        # --- Колонка stock_receipts.created_by ---
        if _table_exists(conn, "stock_receipts") and not _column_exists(conn, "stock_receipts", "created_by"):
            conn.execute(text("ALTER TABLE stock_receipts ADD COLUMN created_by INTEGER"))
            changes.append("Колонка stock_receipts.created_by добавлена")

        # --- Таблица debts ---
        if not _table_exists(conn, "debts"):
            conn.execute(text("""
                CREATE TABLE debts (
                    id SERIAL PRIMARY KEY,
                    order_id INTEGER,
                    client_name VARCHAR(200) NOT NULL,
                    client_phone VARCHAR(50),
                    amount FLOAT NOT NULL,
                    paid_amount FLOAT DEFAULT 0,
                    status VARCHAR(20) DEFAULT 'open',
                    created_at TIMESTAMP DEFAULT NOW(),
                    paid_at TIMESTAMP
                )
            """))
            changes.append("Таблица debts создана")

        # --- Таблица settings ---
        if not _table_exists(conn, "settings"):
            conn.execute(text("""
                CREATE TABLE settings (
                    id SERIAL PRIMARY KEY,
                    key VARCHAR(100) UNIQUE NOT NULL,
                    value TEXT,
                    updated_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица settings создана")

        # --- Таблица menu_categories ---
        if not _table_exists(conn, "menu_categories"):
            conn.execute(text("""
                CREATE TABLE menu_categories (
                    id SERIAL PRIMARY KEY,
                    key VARCHAR(50) UNIQUE NOT NULL,
                    name VARCHAR(100) NOT NULL,
                    emoji VARCHAR(10) DEFAULT '🍽️',
                    sort_order INTEGER DEFAULT 0,
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            conn.execute(text("""
                INSERT INTO menu_categories (key, name, emoji, sort_order) VALUES
                ('food', 'Блюда', '🍽️', 1),
                ('drinks', 'Напитки', '🥤', 2),
                ('dessert', 'Десерты', '🍰', 3),
                ('hookah', 'Кальян', '💨', 4)
                ON CONFLICT (key) DO NOTHING
            """))
            changes.append("Таблица menu_categories создана с базовыми категориями")

        # --- Колонка menu_items.is_deleted ---
        if _table_exists(conn, "menu_items") and not _column_exists(conn, "menu_items", "is_deleted"):
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN is_deleted BOOLEAN DEFAULT FALSE"))
            changes.append("Колонка menu_items.is_deleted добавлена")

        # --- Таблица promotions ---
        if not _table_exists(conn, "promotions"):
            conn.execute(text("""
                CREATE TABLE promotions (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(150) NOT NULL,
                    promo_type VARCHAR(30) DEFAULT 'discount',
                    percent FLOAT DEFAULT 0,
                    days VARCHAR(50),
                    date_from VARCHAR(10),
                    date_to VARCHAR(10),
                    apply_to VARCHAR(20) DEFAULT 'all',
                    category_key VARCHAR(50),
                    menu_item_id INTEGER,
                    min_amount FLOAT DEFAULT 0,
                    birthday BOOLEAN DEFAULT FALSE,
                    buy_qty INTEGER DEFAULT 0,
                    gift_item_id INTEGER,
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица promotions создана")
            if _table_exists(conn, "discounts"):
                try:
                    conn.execute(text("""
                        INSERT INTO promotions (name, promo_type, percent, days, apply_to, category_key, menu_item_id, is_active)
                        SELECT name, 'discount', percent, days, apply_to, category_key, menu_item_id, is_active
                        FROM discounts WHERE is_active = TRUE
                    """))
                    changes.append("Данные из discounts перенесены в promotions")
                except:
                    pass

        # --- Колонка promotions.order_for ---
        if _table_exists(conn, "promotions") and not _column_exists(conn, "promotions", "order_for"):
            conn.execute(text("ALTER TABLE promotions ADD COLUMN order_for VARCHAR(10) DEFAULT 'both'"))
            changes.append("Колонка promotions.order_for добавлена")

        # --- Колонка users.permissions ---
        if _table_exists(conn, "users") and not _column_exists(conn, "users", "permissions"):
            conn.execute(text("ALTER TABLE users ADD COLUMN permissions TEXT"))
            changes.append("Колонка users.permissions добавлена")

        # --- Колонка users.salary (старая) ---
        if _table_exists(conn, "users") and not _column_exists(conn, "users", "salary"):
            conn.execute(text("ALTER TABLE users ADD COLUMN salary FLOAT DEFAULT 0"))
            changes.append("Колонка users.salary добавлена")

        # --- Конвертация menu_items.category из enum в varchar ---
        if _table_exists(conn, "menu_items"):
            try:
                r = conn.execute(text("""
                    SELECT data_type FROM information_schema.columns
                    WHERE table_name = 'menu_items' AND column_name = 'category'
                """))
                row = r.fetchone()
                if row and row[0] == 'USER-DEFINED':
                    conn.execute(text(
                        "ALTER TABLE menu_items ALTER COLUMN category TYPE VARCHAR(50) USING category::text"
                    ))
                    changes.append("Колонка menu_items.category конвертирована из enum в varchar")
            except Exception as e:
                print(f"[Migration] Предупреждение (category): {e}")

        # --- Колонка stock_receipts.is_debt ---
        if _table_exists(conn, "stock_receipts") and not _column_exists(conn, "stock_receipts", "is_debt"):
            conn.execute(text("ALTER TABLE stock_receipts ADD COLUMN is_debt BOOLEAN DEFAULT FALSE"))
            changes.append("Колонка stock_receipts.is_debt добавлена")

        # ========== НОВЫЕ МИГРАЦИИ ДЛЯ РАСШИРЕННОГО УЧЁТА ==========
        # --- Таблица supplier_invoices (счета поставщиков) ---
        if not _table_exists(conn, "supplier_invoices"):
            conn.execute(text("""
                CREATE TABLE supplier_invoices (
                    id SERIAL PRIMARY KEY,
                    supplier VARCHAR(200),
                    invoice_number VARCHAR(100),
                    amount FLOAT NOT NULL DEFAULT 0.0,
                    paid_amount FLOAT DEFAULT 0.0,
                    is_paid BOOLEAN DEFAULT FALSE,
                    note TEXT,
                    created_by INTEGER REFERENCES users(id),
                    created_at TIMESTAMP DEFAULT NOW(),
                    paid_at TIMESTAMP
                )
            """))
            changes.append("Таблица supplier_invoices создана")

        # --- Колонка stock_receipts.invoice_id (связь со счётом) ---
        if _table_exists(conn, "stock_receipts") and not _column_exists(conn, "stock_receipts", "invoice_id"):
            conn.execute(text("ALTER TABLE stock_receipts ADD COLUMN invoice_id INTEGER"))
            try:
                conn.execute(text(
                    "ALTER TABLE stock_receipts ADD CONSTRAINT fk_stock_receipts_invoice "
                    "FOREIGN KEY (invoice_id) REFERENCES supplier_invoices(id) ON DELETE SET NULL"
                ))
            except Exception:
                pass
            changes.append("Колонка stock_receipts.invoice_id добавлена")

        # --- Колонки таблицы expenses (расширенная классификация) ---
        if _table_exists(conn, "expenses"):
            if not _column_exists(conn, "expenses", "cost_type"):
                conn.execute(text("ALTER TABLE expenses ADD COLUMN cost_type VARCHAR(20) DEFAULT 'variable'"))
                changes.append("Колонка expenses.cost_type добавлена")
            if not _column_exists(conn, "expenses", "cost_allocation"):
                conn.execute(text("ALTER TABLE expenses ADD COLUMN cost_allocation VARCHAR(20) DEFAULT 'indirect'"))
                changes.append("Колонка expenses.cost_allocation добавлена")
            if not _column_exists(conn, "expenses", "owner_withdrawal"):
                conn.execute(text("ALTER TABLE expenses ADD COLUMN owner_withdrawal BOOLEAN DEFAULT FALSE"))
                changes.append("Колонка expenses.owner_withdrawal добавлена")

        # --- Колонка finance_transactions.expense_id (связь оплаты с расходом) ---
        if _table_exists(conn, "finance_transactions") and not _column_exists(conn, "finance_transactions", "expense_id"):
            conn.execute(text("ALTER TABLE finance_transactions ADD COLUMN expense_id INTEGER"))
            try:
                conn.execute(text(
                    "ALTER TABLE finance_transactions ADD CONSTRAINT fk_finance_transactions_expense "
                    "FOREIGN KEY (expense_id) REFERENCES expenses(id) ON DELETE SET NULL"
                ))
            except Exception:
                pass
            changes.append("Колонка finance_transactions.expense_id добавлена")

        # ========== МИГРАЦИИ ДЛЯ ОТМЕНЫ ПОЗИЦИЙ ==========
        # --- Колонки в order_items для отмены ---
        if _table_exists(conn, "order_items"):
            if not _column_exists(conn, "order_items", "is_cancelled"):
                conn.execute(text("ALTER TABLE order_items ADD COLUMN is_cancelled BOOLEAN DEFAULT FALSE"))
                changes.append("Колонка order_items.is_cancelled добавлена")
            if not _column_exists(conn, "order_items", "cancelled_at"):
                conn.execute(text("ALTER TABLE order_items ADD COLUMN cancelled_at TIMESTAMP"))
                changes.append("Колонка order_items.cancelled_at добавлена")
            if not _column_exists(conn, "order_items", "cancelled_by"):
                conn.execute(text("ALTER TABLE order_items ADD COLUMN cancelled_by INTEGER REFERENCES users(id)"))
                changes.append("Колонка order_items.cancelled_by добавлена")

        # --- Таблица stock_write_offs (списания/оприходования) ---
        if not _table_exists(conn, "stock_write_offs"):
            conn.execute(text("""
                CREATE TABLE stock_write_offs (
                    id SERIAL PRIMARY KEY,
                    stock_item_id INTEGER NOT NULL REFERENCES stock_items(id),
                    quantity FLOAT NOT NULL,
                    reason VARCHAR(50) NOT NULL,
                    note TEXT,
                    created_by INTEGER REFERENCES users(id),
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица stock_write_offs создана")

        # --- Таблица cogs_entries (себестоимость) ---
        if not _table_exists(conn, "cogs_entries"):
            conn.execute(text("""
                CREATE TABLE cogs_entries (
                    id SERIAL PRIMARY KEY,
                    order_item_id INTEGER NOT NULL REFERENCES order_items(id),
                    cost FLOAT NOT NULL DEFAULT 0.0,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица cogs_entries создана")

        # --- Таблица cash_balances (остатки кассы) ---
        if not _table_exists(conn, "cash_balances"):
            conn.execute(text("""
                CREATE TABLE cash_balances (
                    id SERIAL PRIMARY KEY,
                    date VARCHAR(10) UNIQUE NOT NULL,
                    opening_balance FLOAT DEFAULT 0.0,
                    closing_balance FLOAT DEFAULT 0.0,
                    updated_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица cash_balances создана")

        # ========== НОВЫЕ КОЛОНКИ ДЛЯ ДЕТАЛИЗАЦИИ ТРАНЗАКЦИЙ ==========
        if _table_exists(conn, "finance_transactions"):
            # supplier_invoice_id
            if not _column_exists(conn, "finance_transactions", "supplier_invoice_id"):
                conn.execute(text("ALTER TABLE finance_transactions ADD COLUMN supplier_invoice_id INTEGER"))
                try:
                    conn.execute(text(
                        "ALTER TABLE finance_transactions ADD CONSTRAINT fk_ft_supplier_invoice "
                        "FOREIGN KEY (supplier_invoice_id) REFERENCES supplier_invoices(id) ON DELETE SET NULL"
                    ))
                except Exception:
                    pass
                changes.append("Колонка finance_transactions.supplier_invoice_id добавлена")

            # debt_id
            if not _column_exists(conn, "finance_transactions", "debt_id"):
                conn.execute(text("ALTER TABLE finance_transactions ADD COLUMN debt_id INTEGER"))
                try:
                    conn.execute(text(
                        "ALTER TABLE finance_transactions ADD CONSTRAINT fk_ft_debt "
                        "FOREIGN KEY (debt_id) REFERENCES debts(id) ON DELETE SET NULL"
                    ))
                except Exception:
                    pass
                changes.append("Колонка finance_transactions.debt_id добавлена")

            # order_id
            if not _column_exists(conn, "finance_transactions", "order_id"):
                conn.execute(text("ALTER TABLE finance_transactions ADD COLUMN order_id INTEGER"))
                try:
                    conn.execute(text(
                        "ALTER TABLE finance_transactions ADD CONSTRAINT fk_ft_order "
                        "FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE SET NULL"
                    ))
                except Exception:
                    pass
                changes.append("Колонка finance_transactions.order_id добавлена")

        # --- Таблица receipts (чеки) ---
        if not _table_exists(conn, "receipts"):
            conn.execute(text("""
                CREATE TABLE receipts (
                    id SERIAL PRIMARY KEY,
                    order_id INTEGER REFERENCES orders(id),
                    waiter_id INTEGER REFERENCES users(id),
                    receipt_number VARCHAR(50),
                    items_json JSON,
                    subtotal FLOAT DEFAULT 0,
                    discount FLOAT DEFAULT 0,
                    service_fee FLOAT DEFAULT 0,
                    total FLOAT DEFAULT 0,
                    payment_method VARCHAR(20),
                    client_name VARCHAR(100),
                    day_date VARCHAR(10),
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            changes.append("Таблица receipts создана")

        # --- Таблица cash_shifts (кассовые смены) ---
        if not _table_exists(conn, "cash_shifts"):
            conn.execute(text("""
                CREATE TABLE cash_shifts (
                    id SERIAL PRIMARY KEY,
                    opened_by INTEGER REFERENCES users(id),
                    closed_by INTEGER REFERENCES users(id),
                    opened_at TIMESTAMP DEFAULT NOW(),
                    closed_at TIMESTAMP,
                    day_date VARCHAR(10) NOT NULL,
                    is_open BOOLEAN DEFAULT TRUE,
                    opening_cash FLOAT DEFAULT 0,
                    closing_cash FLOAT DEFAULT 0,
                    note TEXT
                )
            """))
            changes.append("Таблица cash_shifts создана")

        # ========== v2 долгов: контрагенты + журналы частичных платежей ==========
        # Таблица clients
        if not _table_exists(conn, "clients"):
            conn.execute(text("""
                CREATE TABLE clients (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(200) NOT NULL,
                    phone VARCHAR(30),
                    note TEXT,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_clients_name ON clients(name)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_clients_phone ON clients(phone)"))
            changes.append("Таблица clients создана")

        # Таблица suppliers
        if not _table_exists(conn, "suppliers"):
            conn.execute(text("""
                CREATE TABLE suppliers (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(200) NOT NULL,
                    phone VARCHAR(30),
                    inn VARCHAR(30),
                    note TEXT,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_suppliers_name ON suppliers(name)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_suppliers_phone ON suppliers(phone)"))
            changes.append("Таблица suppliers создана")

        # Колонка debts.client_id
        if _table_exists(conn, "debts") and not _column_exists(conn, "debts", "client_id"):
            conn.execute(text("ALTER TABLE debts ADD COLUMN client_id INTEGER"))
            try:
                conn.execute(text(
                    "ALTER TABLE debts ADD CONSTRAINT fk_debts_client "
                    "FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE SET NULL"
                ))
            except Exception:
                pass
            try:
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_debts_client_id ON debts(client_id)"))
            except Exception:
                pass
            changes.append("Колонка debts.client_id добавлена")

        # Колонка supplier_invoices.supplier_id
        if _table_exists(conn, "supplier_invoices") and not _column_exists(conn, "supplier_invoices", "supplier_id"):
            conn.execute(text("ALTER TABLE supplier_invoices ADD COLUMN supplier_id INTEGER"))
            try:
                conn.execute(text(
                    "ALTER TABLE supplier_invoices ADD CONSTRAINT fk_sinv_supplier "
                    "FOREIGN KEY (supplier_id) REFERENCES suppliers(id) ON DELETE SET NULL"
                ))
            except Exception:
                pass
            try:
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sinv_supplier_id ON supplier_invoices(supplier_id)"))
            except Exception:
                pass
            changes.append("Колонка supplier_invoices.supplier_id добавлена")

        # Колонка expenses.paid_amount
        if _table_exists(conn, "expenses") and not _column_exists(conn, "expenses", "paid_amount"):
            conn.execute(text("ALTER TABLE expenses ADD COLUMN paid_amount FLOAT DEFAULT 0.0"))
            # Для уже закрытых долгов считаем оплаченными полностью
            conn.execute(text(
                "UPDATE expenses SET paid_amount = amount "
                "WHERE is_debt = TRUE AND debt_paid = TRUE AND (paid_amount IS NULL OR paid_amount = 0)"
            ))
            changes.append("Колонка expenses.paid_amount добавлена")

        # Таблица debt_payments
        if not _table_exists(conn, "debt_payments"):
            conn.execute(text("""
                CREATE TABLE debt_payments (
                    id SERIAL PRIMARY KEY,
                    debt_id INTEGER NOT NULL REFERENCES debts(id) ON DELETE CASCADE,
                    amount FLOAT NOT NULL DEFAULT 0.0,
                    method VARCHAR(20) DEFAULT 'cash',
                    paid_by_user_id INTEGER REFERENCES users(id),
                    note TEXT,
                    finance_transaction_id INTEGER REFERENCES finance_transactions(id),
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_debt_payments_debt_id ON debt_payments(debt_id)"))
            changes.append("Таблица debt_payments создана")

        # Таблица supplier_payments
        if not _table_exists(conn, "supplier_payments"):
            conn.execute(text("""
                CREATE TABLE supplier_payments (
                    id SERIAL PRIMARY KEY,
                    supplier_invoice_id INTEGER NOT NULL REFERENCES supplier_invoices(id) ON DELETE CASCADE,
                    amount FLOAT NOT NULL DEFAULT 0.0,
                    method VARCHAR(20) DEFAULT 'cash',
                    paid_by_user_id INTEGER REFERENCES users(id),
                    note TEXT,
                    finance_transaction_id INTEGER REFERENCES finance_transactions(id),
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sup_payments_invoice_id ON supplier_payments(supplier_invoice_id)"))
            changes.append("Таблица supplier_payments создана")

        # ---------- Автомиграция данных v2 долгов (идемпотентно через Settings) ----------
        # Если флаг ещё не стоит — склеиваем существующие долги в клиентов/поставщиков
        # и создаём по одной «legacy»-записи платежа на уже оплаченную часть долга.
        try:
            already_done = conn.execute(text(
                "SELECT value FROM settings WHERE key = 'debts_v2_migrated'"
            )).fetchone()
        except Exception:
            already_done = None

        if not already_done and _table_exists(conn, "clients") and _table_exists(conn, "suppliers"):
            # 1) Клиенты из Debt
            try:
                conn.execute(text("""
                    INSERT INTO clients (name, phone, created_at)
                    SELECT DISTINCT ON (LOWER(TRIM(client_name)), COALESCE(TRIM(client_phone), ''))
                           TRIM(client_name),
                           NULLIF(TRIM(client_phone), ''),
                           MIN(created_at)
                    FROM debts
                    WHERE client_name IS NOT NULL AND TRIM(client_name) <> ''
                    GROUP BY LOWER(TRIM(client_name)), COALESCE(TRIM(client_phone), ''),
                             TRIM(client_name), NULLIF(TRIM(client_phone), '')
                    ON CONFLICT DO NOTHING
                """))
            except Exception as e:
                print(f"[Migration v2] seed clients: {e}")

            # 2) Проставляем debts.client_id
            try:
                conn.execute(text("""
                    UPDATE debts d SET client_id = c.id
                    FROM clients c
                    WHERE d.client_id IS NULL
                      AND LOWER(TRIM(d.client_name)) = LOWER(TRIM(c.name))
                      AND COALESCE(TRIM(d.client_phone), '') = COALESCE(TRIM(c.phone), '')
                """))
            except Exception as e:
                print(f"[Migration v2] link debts→clients: {e}")

            # 3) Поставщики из SupplierInvoice
            try:
                conn.execute(text("""
                    INSERT INTO suppliers (name, created_at)
                    SELECT DISTINCT ON (LOWER(TRIM(supplier)))
                           TRIM(supplier),
                           MIN(created_at)
                    FROM supplier_invoices
                    WHERE supplier IS NOT NULL AND TRIM(supplier) <> ''
                    GROUP BY LOWER(TRIM(supplier)), TRIM(supplier)
                    ON CONFLICT DO NOTHING
                """))
            except Exception as e:
                print(f"[Migration v2] seed suppliers: {e}")

            # 4) Проставляем supplier_invoices.supplier_id
            try:
                conn.execute(text("""
                    UPDATE supplier_invoices si SET supplier_id = s.id
                    FROM suppliers s
                    WHERE si.supplier_id IS NULL
                      AND si.supplier IS NOT NULL
                      AND LOWER(TRIM(si.supplier)) = LOWER(TRIM(s.name))
                """))
            except Exception as e:
                print(f"[Migration v2] link invoices→suppliers: {e}")

            # 5) Legacy-записи для уже частично оплаченных долгов/накладных
            try:
                conn.execute(text("""
                    INSERT INTO debt_payments (debt_id, amount, method, note, created_at)
                    SELECT d.id, d.paid_amount, 'cash',
                           'Историческое погашение (миграция v2)',
                           COALESCE(d.paid_at, d.created_at)
                    FROM debts d
                    WHERE d.paid_amount > 0
                      AND NOT EXISTS (SELECT 1 FROM debt_payments dp WHERE dp.debt_id = d.id)
                """))
            except Exception as e:
                print(f"[Migration v2] seed legacy debt_payments: {e}")

            try:
                conn.execute(text("""
                    INSERT INTO supplier_payments (supplier_invoice_id, amount, method, note, created_at)
                    SELECT si.id, si.paid_amount, 'cash',
                           'Историческая оплата (миграция v2)',
                           COALESCE(si.paid_at, si.created_at)
                    FROM supplier_invoices si
                    WHERE si.paid_amount > 0
                      AND NOT EXISTS (SELECT 1 FROM supplier_payments sp WHERE sp.supplier_invoice_id = si.id)
                """))
            except Exception as e:
                print(f"[Migration v2] seed legacy supplier_payments: {e}")

            # 6) Выставляем флаг
            try:
                conn.execute(text("""
                    INSERT INTO settings (key, value)
                    VALUES ('debts_v2_migrated', '1')
                    ON CONFLICT (key) DO UPDATE SET value = '1'
                """))
                changes.append("Миграция долгов v2 выполнена (клиенты, поставщики, журналы платежей)")
            except Exception as e:
                print(f"[Migration v2] set flag: {e}")

        # --- v3: индексы и уникальный ключ для orders ---
        # Защищает от дубликатов order_number в один день при гонке
        # двух одновременных POST /orders/ и ускоряет дашборд/отчёты.
        try:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_orders_day_date ON orders(day_date)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_orders_day_status ON orders(day_date, status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_orders_created_at ON orders(created_at)"))
            # Уникальный ключ создаём только если нет дублей в текущих данных.
            dup = conn.execute(text(
                "SELECT 1 FROM orders WHERE day_date IS NOT NULL "
                "GROUP BY day_date, order_number HAVING COUNT(*) > 1 LIMIT 1"
            )).fetchone()
            if not dup:
                conn.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_day_number "
                    "ON orders(day_date, order_number)"
                ))
                changes.append("Индексы и уникальный ключ uq_orders_day_number созданы")
            else:
                changes.append("[v3] Найдены дубликаты (day_date, order_number) — uq_orders_day_number пропущен")
        except Exception as e:
            print(f"[Migration v3] order indexes: {e}")

        # --- v4: убрать глобальный UNIQUE на tables.number ---
        # В старых схемах было ``number = Column(Integer, unique=True)``,
        # из-за чего нельзя было создать два зала, в каждом из которых
        # столы начинаются с №1. Сейчас номер столика уникален в пределах
        # зала, поэтому глобальный uq-ключ убираем и заменяем на
        # ``UNIQUE (hall_id, number)``.
        try:
            old = conn.execute(text(
                "SELECT 1 FROM information_schema.table_constraints "
                "WHERE table_name='tables' AND constraint_name='tables_number_key'"
            )).fetchone()
            if old:
                conn.execute(text(
                    "ALTER TABLE tables DROP CONSTRAINT tables_number_key"
                ))
                changes.append("[v4] tables_number_key (глобальный) удалён")
            # Уникальность номера в пределах зала. Создаём только если
            # нет конфликтов в существующих данных, чтобы миграция была
            # идемпотентной и безопасной.
            dup_t = conn.execute(text(
                "SELECT 1 FROM tables WHERE hall_id IS NOT NULL "
                "GROUP BY hall_id, number HAVING COUNT(*) > 1 LIMIT 1"
            )).fetchone()
            if not dup_t:
                conn.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_tables_hall_number "
                    "ON tables(hall_id, number)"
                ))
                if old:
                    changes.append(
                        "[v4] uq_tables_hall_number (hall_id, number) создан"
                    )
            else:
                changes.append(
                    "[v4] Дубликаты (hall_id, number) — uq_tables_hall_number пропущен"
                )
        except Exception as e:
            print(f"[Migration v4] tables unique: {e}")

        conn.commit()

        if changes:
            print("[CafeOS] Миграции применены успешно:")
            for c in changes:
                print(f"  [Migration] + {c}")
        else:
            print("[CafeOS] Миграции применены успешно")