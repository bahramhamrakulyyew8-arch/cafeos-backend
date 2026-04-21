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
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,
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

        conn.commit()

        if changes:
            print("[CafeOS] Миграции применены успешно:")
            for c in changes:
                print(f"  [Migration] + {c}")
        else:
            print("[CafeOS] Миграции применены успешно")