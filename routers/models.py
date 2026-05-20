"""
Oguzon — Модели базы данных (таблицы PostgreSQL)
"""
from sqlalchemy import (
    Column, Integer, String, Float, Boolean, DateTime,
    ForeignKey, Text, Enum as SAEnum, JSON, Date, Time,
    Index, UniqueConstraint
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from database import Base
import enum

# ============================================================
# ENUMS
# ============================================================

class UserRole(str, enum.Enum):
    admin   = "admin"
    manager = "manager"
    waiter  = "waiter"
    # «Прочие» — нестандартные сотрудники (повар, бариста, курьер,
    # уборщик и т.д.). Прав по умолчанию не получает: набор
    # ``permissions`` и ``position`` админ задаёт вручную.
    other   = "other"

class OrderStatus(str, enum.Enum):
    new      = "new"       # Новый
    cooking  = "cooking"   # Готовится
    ready    = "ready"     # Готово
    paid     = "paid"      # Оплачен
    debt     = "debt"      # В долг
    free     = "free"      # Бесплатно
    cancelled = "cancelled"

class OrderType(str, enum.Enum):
    dine     = "dine"      # В зале
    takeaway = "takeaway"  # На вынос

class PaymentMethod(str, enum.Enum):
    cash     = "cash"
    card     = "card"
    transfer = "transfer"
    debt     = "debt"
    split    = "split"
    free     = "free"

class TableStatus(str, enum.Enum):
    empty    = "empty"
    occupied = "occupied"
    reserved = "reserved"

class MenuCategory(str, enum.Enum):
    food    = "food"
    drinks  = "drinks"
    dessert = "dessert"
    hookah  = "hookah"

# ============================================================
# КАТЕГОРИИ МЕНЮ (динамические)
# ============================================================

class MenuCategoryItem(Base):
    __tablename__ = "menu_categories"
    id         = Column(Integer, primary_key=True, index=True)
    key        = Column(String(50), unique=True, nullable=False)
    name       = Column(String(100), nullable=False)
    emoji      = Column(String(10), default="🍽️")
    sort_order = Column(Integer, default=0)
    is_active  = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

# ============================================================
# ДОЛЖНОСТИ (только название)
# ============================================================

class Position(Base):
    __tablename__ = "positions"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False)

    employees = relationship("User", back_populates="position")

# ============================================================
# ПОЛЬЗОВАТЕЛИ (Администратор, Менеджер, Официант)
# ============================================================

class User(Base):
    __tablename__ = "users"
    id         = Column(Integer, primary_key=True, index=True)
    username   = Column(String(50), unique=True, nullable=True, index=True)
    full_name  = Column(String(100), nullable=False)
    password   = Column(String(200), nullable=True)
    role       = Column(SAEnum(UserRole), nullable=False, default=UserRole.waiter)
    phone      = Column(String(30), nullable=True)
    avatar_color = Column(String(10), default="#c8a84b")
    permissions = Column(JSON, nullable=True, default=lambda: [])
    salary     = Column(Float, default=0)      # устаревшее поле, оставлено для совместимости
    is_active  = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    position_id = Column(Integer, ForeignKey("positions.id"), nullable=True)

    work_days = Column(JSON, nullable=True)
    shift_start = Column(Time, nullable=True)
    shift_end = Column(Time, nullable=True)

    has_account = Column(Boolean, default=True, nullable=False)
    payout_type = Column(String(50), nullable=True)

    # Привязка к залам: JSON-массив ID залов (например [1, 3]).
    # Если NULL или пустой — сотрудник видит все залы.
    assigned_hall_ids = Column(JSON, nullable=True)

    # Связи
    orders     = relationship("Order", back_populates="waiter", foreign_keys="Order.waiter_id")
    sessions   = relationship("UserSession", back_populates="user")
    position   = relationship("Position", back_populates="employees")
    attendances = relationship("Attendance", back_populates="employee")
    finance_transactions = relationship("FinanceTransaction", back_populates="employee")
    salary_components = relationship("SalaryComponent", back_populates="employee", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<User {self.username} ({self.role})>"

class UserSession(Base):
    __tablename__ = "user_sessions"
    id         = Column(Integer, primary_key=True, index=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False)
    token_hash = Column(String(500), unique=True, nullable=False)
    client_id  = Column(String(100), nullable=True)
    ip_address = Column(String(50), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    is_active  = Column(Boolean, default=True)
    # Heartbeat-метка: клиент бьёт `POST /auth/heartbeat` каждые 30 секунд,
    # `/auth/active-sessions` фильтрует онлайн по `last_seen > now - TTL`,
    # а не по факту наличия неистёкшего JWT (24 часа). Это закрывает
    # баг «9 онлайн, по факту 1».
    last_seen  = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", back_populates="sessions")

# ============================================================
# КОМПОНЕНТЫ ЗАРПЛАТЫ (новое)
# ============================================================

class SalaryComponent(Base):
    __tablename__ = "salary_components"
    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    component_type = Column(String(20), nullable=False)  # 'fixed', 'sales_percent', 'service_percent'
    value = Column(Float, default=0.0)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("User", back_populates="salary_components")

# ============================================================
# УЧЁТ РАБОЧИХ ДНЕЙ
# ============================================================

class Attendance(Base):
    __tablename__ = "attendance"
    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    date = Column(Date, nullable=False)
    status = Column(String(20), default="worked")
    note = Column(String(200), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    employee = relationship("User", back_populates="attendances")

# ============================================================
# ФИНАНСОВЫЕ ТРАНЗАКЦИИ (расширено)
# ============================================================

# P052: Допустимые категории финансовых транзакций
class FinanceCategory(str, enum.Enum):
    order_income     = "order_income"
    salary           = "salary"
    advance          = "advance"
    bonus            = "bonus"
    penalty          = "penalty"
    service_fee      = "service_fee"
    service_payout   = "service_payout"
    expense          = "expense"
    owner_withdrawal = "owner_withdrawal"
    supplier_payment = "supplier_payment"
    debt_repayment   = "debt_repayment"
    debt_payment     = "debt_payment"
    spoilage         = "spoilage"
    other            = "other"


class FinanceTransaction(Base):
    __tablename__ = "finance_transactions"
    id = Column(Integer, primary_key=True, index=True)
    type = Column(String(20), nullable=False)
    category = Column(String(50), nullable=False)

    employee_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    amount = Column(Float, nullable=False, default=0.0)
    comment = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Связи для детализации
    expense_id = Column(Integer, ForeignKey("expenses.id"), nullable=True)
    supplier_invoice_id = Column(Integer, ForeignKey("supplier_invoices.id"), nullable=True)
    debt_id = Column(Integer, ForeignKey("debts.id"), nullable=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)

    # Отношения
    expense = relationship("Expense", back_populates="finance_transactions")
    supplier_invoice = relationship("SupplierInvoice", back_populates="finance_transactions")
    debt = relationship("Debt", back_populates="finance_transactions")
    order = relationship("Order", back_populates="finance_transactions")
    employee = relationship("User", back_populates="finance_transactions")

# ============================================================
# ЗАЛЫ
# ============================================================

class Hall(Base):
    __tablename__ = "halls"
    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String(100), nullable=False)
    description = Column(String(200), nullable=True)
    tables_count = Column(Integer, default=0)
    is_active  = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)
    # Тип зоны: ``hall`` (зал), ``terrace`` (терраса), ``cabin`` (кабинка).
    # На дашборде/экране столов кабинки сворачиваются в одну группу
    # «Кабинки» со сводной шапкой, остальные типы показываются отдельно.
    zone_type  = Column(String(20), nullable=True, default="hall")

    tables = relationship("Table", back_populates="hall")

# ============================================================
# СТОЛИКИ
# ============================================================

class Table(Base):
    __tablename__ = "tables"
    id         = Column(Integer, primary_key=True, index=True)
    number     = Column(Integer, nullable=False)
    name       = Column(String(50), nullable=True)
    capacity   = Column(Integer, default=4)
    status     = Column(SAEnum(TableStatus), default=TableStatus.empty)
    hall_id    = Column(Integer, ForeignKey("halls.id"), nullable=True)
    # ----- Бронь -----
    # ``reserved_for``    — имя гостя.
    # ``reserved_phone``  — телефон гостя (опционально).
    # ``reserved_at``     — планируемое время прихода.
    reserved_for   = Column(String(100), nullable=True)
    reserved_phone = Column(String(40), nullable=True)
    reserved_at    = Column(DateTime(timezone=True), nullable=True)
    is_active  = Column(Boolean, default=True)

    hall   = relationship("Hall", back_populates="tables")
    orders = relationship("Order", back_populates="table")

    __table_args__ = (
        # Номер стола уникален в пределах зала (не глобально).
        # Глобальная уникальность ранее ломала создание новых залов,
        # начинающих нумерацию с 1.
        UniqueConstraint("hall_id", "number", name="uq_tables_hall_number"),
    )

# ============================================================
# МЕНЮ
# ============================================================

class MenuItem(Base):
    __tablename__ = "menu_items"
    id          = Column(Integer, primary_key=True, index=True)
    name_ru     = Column(String(100), nullable=False)
    name_tk     = Column(String(100), nullable=True)
    description_ru = Column(Text, nullable=True)
    description_tk = Column(Text, nullable=True)
    category    = Column(String(50), nullable=False, default="food")
    price       = Column(Float, nullable=False)
    image_path  = Column(String(300), nullable=True)
    emoji       = Column(String(10), default="🍽️")
    is_available = Column(Boolean, default=True)
    is_deleted  = Column(Boolean, default=False)
    sort_order  = Column(Integer, default=0)
    # Состав блюда (без указания граммовок) — заполняется вручную, если
    # калькуляция (Recipe) не ведётся. Если есть Recipe, его ингредиенты
    # имеют приоритет (см. routers/menu.py:get_composition).
    composition = Column(Text, nullable=True)
    created_at  = Column(DateTime(timezone=True), server_default=func.now())

    recipe      = relationship("Recipe", back_populates="menu_item", uselist=False)
    order_items = relationship("OrderItem", back_populates="menu_item")

# ============================================================
# ЗАКАЗЫ
# ============================================================

class Order(Base):
    __tablename__ = "orders"
    id            = Column(Integer, primary_key=True, index=True)
    order_number  = Column(Integer, nullable=False, index=True)
    table_id      = Column(Integer, ForeignKey("tables.id"), nullable=True)
    waiter_id     = Column(Integer, ForeignKey("users.id"), nullable=True)
    order_type    = Column(SAEnum(OrderType), default=OrderType.dine)
    status        = Column(SAEnum(OrderStatus), default=OrderStatus.new)
    payment_method = Column(SAEnum(PaymentMethod), nullable=True)
    client_name   = Column(String(100), nullable=True)
    client_phone  = Column(String(30), nullable=True)
    comment       = Column(Text, nullable=True) 
    total_amount  = Column(Float, default=0.0)
    discount_amount = Column(Float, default=0.0)
    service_fee     = Column(Float, default=0.0)
    applied_promotion_ids = Column(JSON, nullable=True, default=lambda: [])
    created_at    = Column(DateTime(timezone=True), server_default=func.now())
    updated_at    = Column(DateTime(timezone=True), onupdate=func.now())
    closed_at     = Column(DateTime(timezone=True), nullable=True)
    day_date      = Column(Date, nullable=True, index=True)
    terminal_id   = Column(String(100), nullable=True)
    cancel_reason = Column(String(500), nullable=True)

    __table_args__ = (
        # Уникальность номера заказа в пределах дня — защита от race
        # condition в get_next_order_number (две сессии могут прочитать
        # одно и то же max+1; БД отвергнёт дубликат, ретрай создаст +1).
        UniqueConstraint("day_date", "order_number", name="uq_orders_day_number"),
        # Ускоряет фильтр дашборда/отчётов по статусу за день.
        Index("ix_orders_day_status", "day_date", "status"),
        # Ускоряет сортировку в /orders (created_at DESC).
        Index("ix_orders_created_at", "created_at"),
    )

    table   = relationship("Table", back_populates="orders")
    waiter  = relationship("User", back_populates="orders", foreign_keys=[waiter_id])
    items   = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")
    finance_transactions = relationship("FinanceTransaction", back_populates="order")

class OrderItem(Base):
    __tablename__ = "order_items"
    id           = Column(Integer, primary_key=True, index=True)
    order_id     = Column(Integer, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False)
    menu_item_id = Column(Integer, ForeignKey("menu_items.id"), nullable=False)
    quantity     = Column(Float, default=1)
    price        = Column(Float, nullable=False)
    comment      = Column(String(200), nullable=True)
    # Поля для отмены позиции
    is_cancelled = Column(Boolean, default=False)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(Integer, ForeignKey("users.id"), nullable=True)

    order     = relationship("Order", back_populates="items")
    menu_item = relationship("MenuItem", back_populates="order_items")
    cancelled_user = relationship("User", foreign_keys=[cancelled_by])

# ============================================================
# ДОЛГИ (Клиенты)
# ============================================================

class Client(Base):
    """Контрагент-клиент (должник). Один клиент — много долгов.

    Добавлен в v2 долгов. Старые долги могут иметь client_id=None —
    в таком случае используется client_name/phone из самого Debt.
    """
    __tablename__ = "clients"
    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String(200), nullable=False, index=True)
    phone      = Column(String(30), nullable=True, index=True)
    note       = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    debts = relationship("Debt", back_populates="client")


class Debt(Base):
    __tablename__ = "debts"
    id           = Column(Integer, primary_key=True, index=True)
    order_id     = Column(Integer, ForeignKey("orders.id"), nullable=True)
    client_id    = Column(Integer, ForeignKey("clients.id"), nullable=True, index=True)
    client_name  = Column(String(100), nullable=False)
    client_phone = Column(String(30), nullable=True)
    amount       = Column(Float, nullable=False)
    paid_amount  = Column(Float, default=0.0)
    is_paid      = Column(Boolean, default=False)
    note         = Column(Text, nullable=True)
    # Источник долга:
    #   * "order"  — создан автоматически при закрытии заказа payment=debt;
    #   * "manual" — введён вручную в интерфейсе «Долги» (нам должны).
    # При "manual" поле order_id всегда NULL и не создаётся
    # FinanceTransaction до момента погашения (балансовая статья).
    kind         = Column(String(20), nullable=False, default="order")
    created_at   = Column(DateTime(timezone=True), server_default=func.now())
    paid_at      = Column(DateTime(timezone=True), nullable=True)

    order = relationship("Order")
    client = relationship("Client", back_populates="debts")
    finance_transactions = relationship("FinanceTransaction", back_populates="debt")
    payments = relationship("DebtPayment", back_populates="debt",
                            cascade="all, delete-orphan",
                            order_by="DebtPayment.created_at")


class DebtPayment(Base):
    """Журнал частичных погашений долга клиента.

    Каждая строка = одна хозяйственная операция приёма денег от
    клиента в счёт конкретного долга. Суммы из этой таблицы
    агрегируются в Debt.paid_amount; FinanceTransaction создаётся
    параллельно (по одной на каждый платёж + отдельно сервисный сбор).
    """
    __tablename__ = "debt_payments"
    id           = Column(Integer, primary_key=True, index=True)
    debt_id      = Column(Integer, ForeignKey("debts.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    amount       = Column(Float, nullable=False, default=0.0)
    method       = Column(String(20), default="cash")
    paid_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    note         = Column(Text, nullable=True)
    finance_transaction_id = Column(Integer, ForeignKey("finance_transactions.id"),
                                    nullable=True)
    created_at   = Column(DateTime(timezone=True), server_default=func.now())

    debt = relationship("Debt", back_populates="payments")
    paid_by_user = relationship("User", foreign_keys=[paid_by_user_id])
    finance_transaction = relationship("FinanceTransaction", foreign_keys=[finance_transaction_id])

# ============================================================
# СКЛАД
# ============================================================

class StockItem(Base):
    __tablename__ = "stock_items"
    id           = Column(Integer, primary_key=True, index=True)
    name         = Column(String(100), nullable=False)
    unit         = Column(String(20), default="г")
    quantity     = Column(Float, default=0.0)
    min_quantity = Column(Float, default=0.0)
    price_per_unit = Column(Float, default=0.0)
    updated_at   = Column(DateTime(timezone=True), onupdate=func.now())

    recipe_ingredients = relationship("RecipeIngredient", back_populates="stock_item")
    receipts           = relationship("StockReceipt", back_populates="stock_item")
    write_offs         = relationship("StockWriteOff", back_populates="stock_item")

class StockReceipt(Base):
    __tablename__ = "stock_receipts"
    id           = Column(Integer, primary_key=True, index=True)
    stock_item_id = Column(Integer, ForeignKey("stock_items.id"), nullable=False)
    quantity     = Column(Float, nullable=False)
    price_per_unit = Column(Float, nullable=True)
    supplier     = Column(String(200), nullable=True)
    note         = Column(Text, nullable=True)
    created_by   = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at   = Column(DateTime(timezone=True), server_default=func.now())
    is_debt      = Column(Boolean, default=False)

    # 🔥 Связь со счётом поставщика
    invoice_id   = Column(Integer, ForeignKey("supplier_invoices.id"), nullable=True)
    invoice      = relationship("SupplierInvoice", back_populates="receipts")

    stock_item = relationship("StockItem", back_populates="receipts")

class StockWriteOff(Base):
    """Движения со склада, не связанные с продажами через рецепт.

    `reason`:
      • 'spoilage'      — порча/недостача (OPEX, расход),
      • 'consumption'   — ручной расход в производство (COGS, себестоимость),
      • 'inventory'     — корректировка по инвентаризации,
      • 'order_cancel'  — техническое: возврат/порча по отмене позиции,
      • 'other'         — прочее.
    `cost` — денежная оценка операции на момент проводки. Нужна для
    P&L (OPEX vs COGS) — рассчитывается из `stock.price_per_unit` с учётом
    единиц на момент списания и сохраняется здесь, чтобы последующие
    переоценки склада не искажали историю.
    """
    __tablename__ = "stock_write_offs"
    id = Column(Integer, primary_key=True, index=True)
    stock_item_id = Column(Integer, ForeignKey("stock_items.id"), nullable=False)
    quantity = Column(Float, nullable=False)  # положительное - списание, отрицательное - оприходование
    reason = Column(String(50), nullable=False)  # см. docstring
    cost = Column(Float, nullable=False, default=0.0)
    note = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    stock_item = relationship("StockItem", back_populates="write_offs")
    creator = relationship("User")

# ============================================================
# РЕЦЕПТЫ
# ============================================================

class Recipe(Base):
    __tablename__ = "recipes"
    id           = Column(Integer, primary_key=True, index=True)
    menu_item_id = Column(Integer, ForeignKey("menu_items.id"), unique=True, nullable=False)
    markup_pct   = Column(Float, default=30.0)
    note         = Column(Text, nullable=True)

    menu_item   = relationship("MenuItem", back_populates="recipe")
    ingredients = relationship("RecipeIngredient", back_populates="recipe", cascade="all, delete-orphan")

class RecipeIngredient(Base):
    __tablename__ = "recipe_ingredients"
    id            = Column(Integer, primary_key=True, index=True)
    recipe_id     = Column(Integer, ForeignKey("recipes.id", ondelete="CASCADE"), nullable=False)
    stock_item_id = Column(Integer, ForeignKey("stock_items.id"), nullable=False)
    quantity      = Column(Float, nullable=False)
    unit          = Column(String(20), default="г")

    recipe     = relationship("Recipe", back_populates="ingredients")
    stock_item = relationship("StockItem", back_populates="recipe_ingredients")

# ============================================================
# НАСТРОЙКИ
# ============================================================

class Settings(Base):
    __tablename__ = "settings"
    id         = Column(Integer, primary_key=True, index=True)
    key        = Column(String(100), unique=True, nullable=False)
    value      = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

# ============================================================
# АКЦИИ И СКИДКИ
# ============================================================

class Promotion(Base):
    __tablename__ = "promotions"
    id            = Column(Integer, primary_key=True, index=True)
    name          = Column(String(150), nullable=False)
    promo_type    = Column(String(30), nullable=False, default="discount")
    percent       = Column(Float, default=0)
    amount        = Column(Float, default=0)
    days          = Column(String(50), nullable=True)
    date_from     = Column(String(10), nullable=True)
    date_to       = Column(String(10), nullable=True)
    apply_to      = Column(String(20), default="all")
    category_key  = Column(String(50), nullable=True)
    menu_item_id  = Column(Integer, ForeignKey("menu_items.id"), nullable=True)
    min_amount    = Column(Float, default=0)
    birthday      = Column(Boolean, default=False)
    order_for     = Column(String(10), default="both")
    buy_qty       = Column(Integer, default=0)
    gift_item_id  = Column(Integer, ForeignKey("menu_items.id"), nullable=True)
    is_active     = Column(Boolean, default=True)
    created_at    = Column(DateTime(timezone=True), server_default=func.now())

# ============================================================
# РАСХОДЫ
# ============================================================

class Expense(Base):
    __tablename__ = "expenses"
    id         = Column(Integer, primary_key=True, index=True)
    title      = Column(String(200), nullable=False)
    amount     = Column(Float, nullable=False, default=0)
    paid_amount = Column(Float, default=0.0)  # v2 долгов: поддержка частичных
    category   = Column(String(50), default="other")
    supplier   = Column(String(200), nullable=True)
    is_debt    = Column(Boolean, default=False)
    debt_paid  = Column(Boolean, default=False)
    note       = Column(Text, nullable=True)
    day_date   = Column(Date, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    cost_type = Column(String(20), default="variable")
    cost_allocation = Column(String(20), default="indirect")
    owner_withdrawal = Column(Boolean, default=False)

    # 🔥 Обратная связь с финансовыми транзакциями
    finance_transactions = relationship("FinanceTransaction", back_populates="expense")

# ============================================================
# СЧЕТА ПОСТАВЩИКОВ (закупки товаров)
# ============================================================

class Supplier(Base):
    """Контрагент-поставщик. Один поставщик — много накладных/счетов.

    Добавлен в v2 долгов. Старые накладные могут иметь supplier_id=None —
    в таком случае используется строковое поле SupplierInvoice.supplier.
    """
    __tablename__ = "suppliers"
    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String(200), nullable=False, index=True)
    phone      = Column(String(30), nullable=True, index=True)
    inn        = Column(String(30), nullable=True)
    note       = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    invoices = relationship("SupplierInvoice", back_populates="supplier_ref")


class SupplierInvoice(Base):
    __tablename__ = "supplier_invoices"
    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id"), nullable=True, index=True)
    supplier = Column(String(200), nullable=True)  # исторический снапшот имени
    invoice_number = Column(String(100), nullable=True)
    amount = Column(Float, nullable=False, default=0.0)
    paid_amount = Column(Float, default=0.0)
    is_paid = Column(Boolean, default=False)
    note = Column(Text, nullable=True)
    # Источник:
    #   * "stock"  — стандартный счёт с приходом продуктов (StockReceipt);
    #   * "manual" — ручной долг заведения (мы должны), без StockReceipt.
    # FinanceTransaction до погашения не создаётся — это балансовая статья.
    kind = Column(String(20), nullable=False, default="stock")
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    paid_at = Column(DateTime(timezone=True), nullable=True)

    # Связь с приходами
    receipts = relationship("StockReceipt", back_populates="invoice")
    creator = relationship("User")
    supplier_ref = relationship("Supplier", back_populates="invoices")
    finance_transactions = relationship("FinanceTransaction", back_populates="supplier_invoice")
    payments = relationship("SupplierPayment", back_populates="invoice",
                            cascade="all, delete-orphan",
                            order_by="SupplierPayment.created_at")


class SupplierPayment(Base):
    """Журнал частичных оплат накладных поставщика.

    Каждая строка = одна хозяйственная операция выдачи денег поставщику
    в счёт конкретного SupplierInvoice. Суммы агрегируются в
    SupplierInvoice.paid_amount; FinanceTransaction создаётся параллельно.
    """
    __tablename__ = "supplier_payments"
    id           = Column(Integer, primary_key=True, index=True)
    supplier_invoice_id = Column(Integer, ForeignKey("supplier_invoices.id", ondelete="CASCADE"),
                                 nullable=False, index=True)
    amount       = Column(Float, nullable=False, default=0.0)
    method       = Column(String(20), default="cash")
    paid_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    note         = Column(Text, nullable=True)
    finance_transaction_id = Column(Integer, ForeignKey("finance_transactions.id"),
                                    nullable=True)
    created_at   = Column(DateTime(timezone=True), server_default=func.now())

    invoice = relationship("SupplierInvoice", back_populates="payments")
    paid_by_user = relationship("User", foreign_keys=[paid_by_user_id])
    finance_transaction = relationship("FinanceTransaction", foreign_keys=[finance_transaction_id])

class COGSEntry(Base):
    """Себестоимость проданных блюд (Cost of Goods Sold)"""
    __tablename__ = "cogs_entries"
    id = Column(Integer, primary_key=True, index=True)
    order_item_id = Column(Integer, ForeignKey("order_items.id"), nullable=False)
    cost = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    order_item = relationship("OrderItem")

class CashBalance(Base):
    """Остатки кассы на начало каждого дня"""
    __tablename__ = "cash_balances"
    id = Column(Integer, primary_key=True, index=True)
    date = Column(String(10), unique=True, nullable=False)  # YYYY-MM-DD
    opening_balance = Column(Float, default=0.0)
    closing_balance = Column(Float, default=0.0)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

# ============================================================
# ЧЕКИ
# ============================================================

class Receipt(Base):
    __tablename__ = "receipts"

    id          = Column(Integer, primary_key=True, index=True)
    order_id    = Column(Integer, ForeignKey("orders.id"), nullable=False, unique=True)
    waiter_id   = Column(Integer, ForeignKey("users.id"), nullable=True)
    receipt_number = Column(String(50), nullable=True, unique=True)
    items_json  = Column(JSON, nullable=True)     # Снимок позиций на момент оплаты
    subtotal    = Column(Float, default=0)
    discount    = Column(Float, default=0)
    service_fee = Column(Float, default=0)
    total       = Column(Float, default=0)
    payment_method = Column(String(20), nullable=True)
    client_name = Column(String(100), nullable=True)
    day_date    = Column(Date, nullable=True)
    created_at  = Column(DateTime(timezone=True), server_default=func.now())

    order  = relationship("Order", backref="receipt_ref")
    waiter = relationship("User", foreign_keys=[waiter_id])


# ============================================================
# КАССОВАЯ СМЕНА
# ============================================================

# ============================================================
# ПОРЦИОННЫЕ ТОВАРЫ (готовые продукты)
# ============================================================

class PortionProduct(Base):
    """Готовый продукт / порционный товар.

    В отличие от ``StockItem`` (сырьё), ``PortionProduct`` — это
    готовый к продаже продукт: кола, пиво, пельмени и т.д.
    Списание идёт не через калькуляцию (Recipe), а напрямую
    при продаже порции.
    """
    __tablename__ = "portion_products"
    id              = Column(Integer, primary_key=True, index=True)
    name            = Column(String(200), nullable=False)
    category        = Column(String(50), default="other")

    # Единица хранения и порции
    stock_unit      = Column(String(20), default="шт")
    stock_quantity  = Column(Float, default=0.0)
    portion_size    = Column(Float, default=1.0)
    portion_unit    = Column(String(20), default="шт")

    # Цены
    cost_price      = Column(Float, default=0.0)
    sell_price      = Column(Float, default=0.0)

    # Привязка к меню (опционально)
    menu_item_id    = Column(Integer, ForeignKey("menu_items.id"), nullable=True)

    min_quantity    = Column(Float, default=0.0)
    is_active       = Column(Boolean, default=True)
    created_at      = Column(DateTime(timezone=True), server_default=func.now())

    menu_item       = relationship("MenuItem")
    receipts        = relationship("PortionReceipt", back_populates="product",
                                   cascade="all, delete-orphan")


class PortionReceipt(Base):
    """Приход порционного товара."""
    __tablename__ = "portion_receipts"
    id              = Column(Integer, primary_key=True, index=True)
    product_id      = Column(Integer, ForeignKey("portion_products.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    quantity        = Column(Float, nullable=False)
    cost_price      = Column(Float, nullable=True)
    supplier        = Column(String(200), nullable=True)
    note            = Column(Text, nullable=True)
    created_by      = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at      = Column(DateTime(timezone=True), server_default=func.now())

    product         = relationship("PortionProduct", back_populates="receipts")
    creator         = relationship("User")


class CashShift(Base):
    __tablename__ = "cash_shifts"

    id          = Column(Integer, primary_key=True, index=True)
    opened_by   = Column(Integer, ForeignKey("users.id"), nullable=False)
    closed_by   = Column(Integer, ForeignKey("users.id"), nullable=True)
    opened_at   = Column(DateTime(timezone=True), server_default=func.now())
    closed_at   = Column(DateTime(timezone=True), nullable=True)
    # day_date — день, к которому относится смена. Хранится как Date,
    # чтобы сравнения с Order.day_date (Date) шли по одному типу и не
    # промахивались при автокаст-сравнении строки и даты в PG.
    day_date    = Column(Date, nullable=False, index=True)
    is_open     = Column(Boolean, default=True)
    opening_cash = Column(Float, default=0)    # Наличные при открытии
    closing_cash = Column(Float, default=0)    # Наличные при закрытии (расчётное значение)
    note        = Column(Text, nullable=True)

    opener = relationship("User", foreign_keys=[opened_by])
    closer = relationship("User", foreign_keys=[closed_by])
