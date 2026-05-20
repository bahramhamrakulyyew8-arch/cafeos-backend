"""Oguzon — сервис бэкапов и очистки БД.

Реализует выборочный бэкап/восстановление БД по группам.

Формат файла: plain SQL, обёрнут в одну транзакцию, с
``SET session_replication_role = replica`` (отключает FK на время
загрузки) и явными ``SELECT setval(...)`` для последовательностей.
Это делает восстановление идемпотентным: можно безопасно применить
бэкап поверх уже очищенной БД (TRUNCATE … RESTART IDENTITY) и не
получить FK-ошибок и коллизий по PK после следующих INSERT.

Если ``pg_dump``/``psql`` недоступны (например, кейс «сервер на машине
без бинарей PostgreSQL») — используется самописный fallback на
SQLAlchemy, который генерирует тот же формат.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable, Sequence

from sqlalchemy import bindparam, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session


# ── Группы данных ────────────────────────────────────────────────
#
# Порядок таблиц внутри группы важен только для fallback-восстановления
# через SQLAlchemy без отключения FK: parents перед children. При работе
# через session_replication_role=replica порядок не важен.

@dataclass(frozen=True)
class BackupGroup:
    key: str
    label: str
    description: str
    tables: tuple[str, ...]
    # Группы, которые по умолчанию **не** включаются в "Очистить БД",
    # чтобы не потерять пользователей/меню/настройки случайно.
    safe_to_clear: bool = True


BACKUP_GROUPS: tuple[BackupGroup, ...] = (
    BackupGroup(
        key="orders",
        label="Заказы и чеки",
        description="Заказы, позиции заказов, фискальные чеки",
        tables=("orders", "order_items", "receipts"),
    ),
    BackupGroup(
        key="finance",
        label="Финансы и касса",
        description="Финансовые операции, расходы, кассовые смены, балансы",
        tables=(
            "finance_transactions",
            "expenses",
            "cash_shifts",
            "cash_balances",
        ),
    ),
    BackupGroup(
        key="stock",
        label="Склад и поставки",
        description="Склад, приходы, списания, накладные, COGS",
        tables=(
            "stock_items",
            "stock_receipts",
            "stock_write_offs",
            "supplier_invoices",
            "supplier_payments",
            "cogs_entries",
        ),
    ),
    BackupGroup(
        key="portions",
        label="Порционные товары",
        description="Порционные товары, приходы и списания порций",
        tables=(
            "portion_products",
            "portion_receipts",
            "portion_write_offs",
        ),
    ),
    BackupGroup(
        key="hr",
        label="Кадры",
        description="Должности, табель учёта рабочего времени, зарплатные компоненты",
        tables=("positions", "attendance", "salary_components"),
    ),
    BackupGroup(
        key="debts",
        label="Долги и поставщики",
        description="Клиенты, долги, оплаты долгов, поставщики",
        tables=("clients", "debts", "debt_payments", "suppliers"),
    ),
    BackupGroup(
        key="menu",
        label="Меню",
        description="Категории, блюда, рецептуры, акции",
        tables=(
            "menu_categories",
            "menu_items",
            "recipes",
            "recipe_ingredients",
            "promotions",
        ),
        safe_to_clear=False,
    ),
    BackupGroup(
        key="settings",
        label="Настройки заведения",
        description="Залы, столики, общие настройки, принтеры, расписание сбора",
        tables=("halls", "tables", "settings", "service_fee_schedule", "printer_devices"),
        safe_to_clear=False,
    ),
    BackupGroup(
        key="users",
        label="Пользователи",
        description="Сотрудники и сессии (пароли в bcrypt)",
        tables=("users", "user_sessions"),
        safe_to_clear=False,
    ),
)


GROUPS_BY_KEY: dict[str, BackupGroup] = {g.key: g for g in BACKUP_GROUPS}


def all_group_keys() -> list[str]:
    return [g.key for g in BACKUP_GROUPS]


def default_clear_groups() -> list[str]:
    return [g.key for g in BACKUP_GROUPS if g.safe_to_clear]


def resolve_groups(groups: Sequence[str] | None) -> list[BackupGroup]:
    """Возвращает список валидных групп. ``None`` или пустой список → все."""
    if not groups:
        return list(BACKUP_GROUPS)
    out: list[BackupGroup] = []
    for k in groups:
        g = GROUPS_BY_KEY.get(k)
        if g is None:
            raise ValueError(f"Неизвестная группа бэкапа: {k}")
        out.append(g)
    return out


def tables_for_groups(groups: Sequence[BackupGroup]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for g in groups:
        for t in g.tables:
            if t in seen:
                continue
            seen.add(t)
            ordered.append(t)
    return ordered


# ── Метаданные ───────────────────────────────────────────────────


@dataclass
class BackupMeta:
    selected_groups: list[str]
    selected_tables: list[str]
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat() + "Z")
    version: int = 2

    def header_comment(self) -> str:
        return (
            "-- Oguzon backup\n"
            f"-- version: {self.version}\n"
            f"-- created_at: {self.created_at}\n"
            f"-- groups: {','.join(self.selected_groups)}\n"
            f"-- tables: {','.join(self.selected_tables)}\n"
        )


# ── Создание бэкапа ──────────────────────────────────────────────


def build_backup_filename(prefix: str = "oguzon_backup") -> str:
    return f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sql"


def _existing_tables(engine: Engine, candidate: Iterable[str]) -> list[str]:
    """Возвращает только существующие в БД таблицы из ``candidate``."""
    insp = inspect(engine)
    present = set(insp.get_table_names())
    return [t for t in candidate if t in present]


def create_backup_file(
    db: Session,
    filepath: str,
    groups: Sequence[str] | None,
    *,
    db_host: str,
    db_port: str | int,
    db_name: str,
    db_user: str,
    db_pass: str,
) -> BackupMeta:
    """Создаёт файл бэкапа выбранных групп в формате plain SQL."""
    selected = resolve_groups(groups)
    raw_tables = tables_for_groups(selected)
    bind = db.get_bind()
    tables = _existing_tables(bind, raw_tables)

    if not tables:
        raise ValueError("Не выбрано ни одной существующей таблицы для бэкапа")

    meta = BackupMeta(
        selected_groups=[g.key for g in selected],
        selected_tables=tables,
    )

    pg_dump = shutil.which("pg_dump") if bind.dialect.name == "postgresql" else None
    if pg_dump:
        _create_with_pg_dump(
            db=db,
            filepath=filepath,
            tables=tables,
            meta=meta,
            db_host=db_host,
            db_port=str(db_port),
            db_name=db_name,
            db_user=db_user,
            db_pass=db_pass,
        )
    else:
        _create_with_sqlalchemy(db=db, filepath=filepath, tables=tables, meta=meta)

    return meta


def _create_with_pg_dump(
    *,
    db: Session,
    filepath: str,
    tables: Sequence[str],
    meta: BackupMeta,
    db_host: str,
    db_port: str,
    db_name: str,
    db_user: str,
    db_pass: str,
) -> None:
    env = os.environ.copy()
    if db_pass:
        env["PGPASSWORD"] = db_pass

    args = [
        "pg_dump",
        "-h", db_host,
        "-p", db_port,
        "-U", db_user,
        "-d", db_name,
        "--data-only",
        "--column-inserts",
        # НЕ используем --disable-triggers — он вставляет
        # ALTER TABLE … DISABLE TRIGGER ALL, который трогает system
        # triggers (RI_ConstraintTrigger_*) и требует SUPERUSER.
        # Вместо этого полагаемся на топологический порядок
        # INSERT'ов от pg_dump (parent раньше child) + попытку
        # set_config('session_replication_role','replica',true) в DO-блоке.
        "--no-owner",
        "--no-privileges",
        "--no-comments",
    ]
    for t in tables:
        args.extend(["-t", t])

    # encoding='utf-8' критично на Windows — иначе locale-кодировка
    # (cp1251) не сможет декодировать UTF-8 вывод pg_dump c кириллицей.
    result = subprocess.run(
        args, env=env, capture_output=True, text=True, timeout=300,
        encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        err = (result.stderr or "").strip()[:500]
        raise RuntimeError(f"Ошибка pg_dump: {err}")

    truncate_stmt = _build_truncate_stmt(tables)
    dump_body = _sanitize_pg_dump_output(result.stdout)

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(meta.header_comment())
        f.write("\nBEGIN;\n")
        # ``SET session_replication_role`` требует SUPERUSER, поэтому
        # оборачиваем в DO-блок, который игнорирует ошибку
        # для обычных юзеров. Данные pg_dump --inserts выводятся в
        # топологическом порядке (parent раньше child), поэтому
        # восстановление работает и без отключения FK.
        f.write(
            "DO $$ BEGIN "
            "BEGIN PERFORM set_config('session_replication_role', "
            "'replica', true); "
            "EXCEPTION WHEN insufficient_privilege THEN NULL; END; END $$;\n"
        )
        f.write("SET search_path TO public, pg_catalog;\n\n")
        f.write(truncate_stmt)
        f.write("\n\n")
        # pg_dump --data-only генерирует свои собственные
        # `SELECT setval(...)` для всех последовательностей —
        # дополнительно их добавлять не нужно.
        f.write(dump_body)
        f.write("COMMIT;\n")


def _sanitize_pg_dump_output(text_block: str) -> str:
    """Убирает psql-only мета-команды (`\\restrict`, `\\unrestrict`),
    чтобы дамп можно было применить и через SQLAlchemy, и через psql."""
    out_lines: list[str] = []
    for line in text_block.splitlines():
        ls = line.lstrip()
        if ls.startswith("\\restrict") or ls.startswith("\\unrestrict"):
            continue
        out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if not text_block.endswith("\n") else "")


def _create_with_sqlalchemy(
    *,
    db: Session,
    filepath: str,
    tables: Sequence[str],
    meta: BackupMeta,
) -> None:
    bind = db.get_bind()
    insp = inspect(bind)

    truncate_stmt = _build_truncate_stmt(tables)
    setval_block = _build_setval_block(db, tables)

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(meta.header_comment())
        f.write("\nBEGIN;\n")
        is_pg = bind.dialect.name == "postgresql"
        if is_pg:
            f.write(
                "DO $$ BEGIN "
                "BEGIN PERFORM set_config('session_replication_role', "
                "'replica', true); "
                "EXCEPTION WHEN insufficient_privilege THEN NULL; END; END $$;\n"
            )
            f.write("SET search_path TO public, pg_catalog;\n")
        f.write("\n")
        f.write(truncate_stmt)
        f.write("\n\n")

        for tbl in tables:
            cols_meta = insp.get_columns(tbl)
            col_names = [c["name"] for c in cols_meta]
            quoted_cols = ", ".join(_quote_ident(c) for c in col_names)
            rows = db.execute(text(
                f"SELECT {quoted_cols} FROM {_quote_ident(tbl)}"
            )).all()
            f.write(f"-- Table: {tbl} ({len(rows)} rows)\n")
            for row in rows:
                vals = ", ".join(_format_sql_value(v) for v in row)
                f.write(
                    f"INSERT INTO {_quote_ident(tbl)} ({quoted_cols}) "
                    f"VALUES ({vals});\n"
                )
            f.write("\n")

        f.write(setval_block)
        f.write("COMMIT;\n")


def _build_truncate_stmt(tables: Sequence[str]) -> str:
    joined = ", ".join(_quote_ident(t) for t in tables)
    return f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE;"


def _build_setval_block(db: Session, tables: Sequence[str]) -> str:
    """Для каждой таблицы выясняем sequence на PK и формируем setval()."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return ""
    out: list[str] = ["-- restore identity sequences"]
    for tbl in tables:
        info = db.execute(
            text(
                """
                SELECT a.attname AS column_name,
                       pg_get_serial_sequence(:t, a.attname) AS seq
                FROM   pg_index i
                JOIN   pg_attribute a
                       ON a.attrelid = i.indrelid
                       AND a.attnum = ANY(i.indkey)
                WHERE  i.indrelid = CAST(:t AS regclass)
                  AND  i.indisprimary
                """
            ),
            {"t": tbl},
        ).first()
        if not info or not info.seq:
            continue
        col, seq = info.column_name, info.seq
        out.append(
            f"SELECT setval('{seq}', "
            f"COALESCE((SELECT MAX({_quote_ident(col)}) FROM {_quote_ident(tbl)}), 1), "
            f"(SELECT COUNT(*) > 0 FROM {_quote_ident(tbl)}));"
        )
    return "\n".join(out) + "\n"


def _quote_ident(name: str) -> str:
    if not name.replace("_", "").isalnum():
        raise ValueError(f"Недопустимое имя идентификатора: {name}")
    return f'"{name}"'


def _tables_referenced_by(db: Session, table_name: str) -> set[str]:
    """Возвращает имена таблиц, на которые ссылается ``table_name``
    через FOREIGN KEY (т.е. «родителей» этой таблицы).

    Используется чтобы при очистке БД не TRUNCATE'ить родительские
    таблицы CASCADE'ом — иначе CASCADE снесёт и саму ``table_name``.
    """
    res = db.execute(text(
        "SELECT DISTINCT confrelid::regclass::text AS parent "
        "FROM pg_constraint "
        "WHERE contype = 'f' AND conrelid = CAST(:child AS regclass)"
    ), {"child": table_name}).fetchall()
    return {row[0].split(".")[-1].strip('"') for row in res}


def _tables_referencing(db: Session, table_name: str) -> set[str]:
    """Возвращает имена таблиц, которые ссылаются на ``table_name``
    через FOREIGN KEY (т.е. «детей» этой таблицы).

    Используется чтобы перед DELETE FROM users корректно очистить
    таблицы с FK на users (orders.waiter_id, expenses.user_id и т.п.).
    """
    res = db.execute(text(
        "SELECT DISTINCT conrelid::regclass::text AS child "
        "FROM pg_constraint "
        "WHERE contype = 'f' AND confrelid = CAST(:parent AS regclass)"
    ), {"parent": table_name}).fetchall()
    return {row[0].split(".")[-1].strip('"') for row in res}


def _user_fk_columns_to(db: Session, parent_table: str) -> list[str]:
    """Возвращает имена колонок таблицы users, ссылающихся на
    ``parent_table`` через FK (например ``position_id``)."""
    res = db.execute(text(
        "SELECT a.attname FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid "
        "AND a.attnum = ANY(c.conkey) "
        "WHERE c.contype = 'f' "
        "AND c.conrelid = CAST('users' AS regclass) "
        "AND c.confrelid = CAST(:parent AS regclass)"
    ), {"parent": parent_table}).fetchall()
    return [row[0] for row in res]


def _pk_sequence_name(db: Session, table_name: str) -> str | None:
    """Возвращает имя последовательности первичного ключа таблицы
    (``pg_get_serial_sequence``) или None, если PK не serial."""
    res = db.execute(text(
        "SELECT pg_get_serial_sequence(:t, 'id')"
    ), {"t": table_name}).scalar()
    return res


def _format_sql_value(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, datetime):
        return "'" + v.isoformat(sep=" ") + "'"
    if hasattr(v, "isoformat"):
        return "'" + v.isoformat() + "'"
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "decode('" + bytes(v).hex() + "', 'hex')"
    s = str(v)
    return "'" + s.replace("'", "''") + "'"


# ── Восстановление из бэкапа ─────────────────────────────────────


def restore_backup_file(
    db: Session,
    filepath: str,
    *,
    db_host: str,
    db_port: str | int,
    db_name: str,
    db_user: str,
    db_pass: str,
) -> str:
    """Восстанавливает БД из файла бэкапа.

    Порядок выбора движка:
    1. ``psql`` (если есть в PATH) — атомарная транзакция с
       ``ON_ERROR_STOP=1``. Самый надёжный путь.
    2. Прямое соединение psycopg2 (если БД — PostgreSQL и установлен
       пакет ``psycopg2``). Скрипт исполняется как ОДИН батч,
       сервер сам разбивает по ``;`` без нашего парсера. Транзакция
       управляется ``BEGIN;..COMMIT;`` внутри файла.
    3. Fallback через SQLAlchemy (для SQLite или если psycopg2
       недоступен) — ручной разбор и построчное исполнение.
    """
    if not os.path.exists(filepath):
        raise FileNotFoundError(filepath)

    bind = db.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    # Освобождаем все блокировки и соединения, которые держит текущая
    # FastAPI-сессия — иначе TRUNCATE/DELETE в восстанавливаемом
    # файле зависнет, ожидая «idle in transaction» от auth-запроса.
    try:
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    try:
        db.close()
    except Exception:
        pass
    try:
        bind.dispose()
    except Exception:
        pass

    if is_pg:
        psql = shutil.which("psql")
        if psql:
            return _restore_with_psql(
                filepath=filepath,
                db_host=db_host,
                db_port=str(db_port),
                db_name=db_name,
                db_user=db_user,
                db_pass=db_pass,
            )
        try:
            return _restore_with_psycopg2(
                filepath=filepath,
                db_host=db_host,
                db_port=str(db_port),
                db_name=db_name,
                db_user=db_user,
                db_pass=db_pass,
            )
        except ImportError:
            # psycopg2 не установлен — пойдём в общий fallback.
            pass
    return _restore_with_sqlalchemy(db, filepath)


def _restore_with_psycopg2(
    *,
    filepath: str,
    db_host: str,
    db_port: str,
    db_name: str,
    db_user: str,
    db_pass: str,
) -> str:
    """Восстанавливает PG-бэкап через сырое соединение psycopg2.

    psycopg2.cursor.execute() поддерживает мульти-стейтментный SQL —
    разделение делает сам PostgreSQL, поэтому никакой ручной парсинг
    кавычек/комментариев нам не нужен. Файл обёрнут в одну транзакцию
    (``BEGIN;..COMMIT;``), мы просто шлём его целиком.
    """
    import psycopg2  # type: ignore

    with open(filepath, "r", encoding="utf-8") as f:
        sql = f.read()

    conn = psycopg2.connect(
        host=db_host, port=db_port, dbname=db_name,
        user=db_user, password=db_pass,
    )
    conn.autocommit = True  # внутри файла свой BEGIN/COMMIT
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        # Чистим session-level состояние, выставленное pg_dump'ом
        # (search_path=''), чтобы последующие запросы из других
        # подключений работали как обычно. session_replication_role
        # устанавливается через set_config('...', 'replica', true) —
        # параметр true означает «только в текущей транзакции», после
        # COMMIT он автоматически возвращается к origin, поэтому
        # отдельно сбрасывать не нужно.
        with conn.cursor() as cur:
            cur.execute("RESET search_path;")
        return "OK"
    finally:
        conn.close()


def _restore_with_psql(
    *,
    filepath: str,
    db_host: str,
    db_port: str,
    db_name: str,
    db_user: str,
    db_pass: str,
) -> str:
    env = os.environ.copy()
    if db_pass:
        env["PGPASSWORD"] = db_pass
    args = [
        "psql",
        "-h", db_host,
        "-p", db_port,
        "-U", db_user,
        "-d", db_name,
        "-v", "ON_ERROR_STOP=1",
        # Без --single-transaction — файл бэкапа уже обёрнут
        # в BEGIN/COMMIT, psql выдаёт WARNING about "transaction
        # already in progress", и это ломает ON_ERROR_STOP в некоторых
        # версиях.
        "--no-psqlrc",
        "-q",  # quiet
        "-f", filepath,
    ]
    result = subprocess.run(
        args, env=env, capture_output=True, text=True, timeout=600,
        encoding="utf-8", errors="replace",
    )
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"psql вернул код {result.returncode}: {err[:500]}")
    return (result.stdout or "").strip() or "OK"


def _restore_with_sqlalchemy(db: Session, filepath: str) -> str:
    with open(filepath, "r", encoding="utf-8") as f:
        sql = f.read()
    statements = _split_sql_statements(sql)
    bind = db.get_bind()
    is_postgres = bind.dialect.name == "postgresql"
    with bind.begin() as conn:
        if not is_postgres and bind.dialect.name == "sqlite":
            conn.execute(text("PRAGMA foreign_keys = OFF"))
        for stmt in statements:
            s = stmt.strip()
            if not s or s.startswith("--"):
                continue
            up_compact = " ".join(s.split()).upper()
            # Игнорируем явные BEGIN/COMMIT — мы внутри bind.begin().
            if up_compact in {"BEGIN", "COMMIT", "ROLLBACK"}:
                continue
            # PG-специфичные команды пропускаем на других диалектах.
            if not is_postgres:
                if up_compact.startswith("SET SESSION_REPLICATION_ROLE"):
                    continue
                if up_compact.startswith("SELECT SETVAL"):
                    continue
                if up_compact.startswith("TRUNCATE"):
                    # SQLite не поддерживает TRUNCATE — заменяем DELETE.
                    tables_part = s[len("TRUNCATE"):].strip()
                    if tables_part.upper().startswith("TABLE"):
                        tables_part = tables_part[5:].strip()
                    # Удаляем хвостовые опции PG (RESTART IDENTITY CASCADE).
                    for opt in (" RESTART IDENTITY CASCADE",
                                " RESTART IDENTITY",
                                " CASCADE"):
                        idx = tables_part.upper().find(opt)
                        if idx >= 0:
                            tables_part = tables_part[:idx]
                    for tbl in [t.strip() for t in tables_part.split(",")]:
                        if tbl:
                            conn.execute(text(f"DELETE FROM {tbl}"))
                    continue
            conn.execute(text(s))
        if not is_postgres and bind.dialect.name == "sqlite":
            conn.execute(text("PRAGMA foreign_keys = ON"))
    return "OK"


def _split_sql_statements(sql: str) -> list[str]:
    # Сначала убираем построчные `--` комментарии (за пределами строк).
    sql = _strip_line_comments(sql)

    out: list[str] = []
    buf: list[str] = []
    in_squote = False
    in_dollar: str | None = None  # текущий $$-тег или None
    i = 0
    while i < len(sql):
        ch = sql[i]

        # Обработка dollar-quoting ($$...$$, $tag$...$tag$)
        if not in_squote and ch == "$":
            j = i + 1
            while j < len(sql) and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            if j < len(sql) and sql[j] == "$":
                tag = sql[i:j + 1]  # e.g. "$$" or "$tag$"
                if in_dollar is None:
                    in_dollar = tag
                    buf.append(tag)
                    i = j + 1
                    continue
                elif in_dollar == tag:
                    in_dollar = None
                    buf.append(tag)
                    i = j + 1
                    continue

        if in_dollar is not None:
            buf.append(ch)
            i += 1
            continue

        if ch == "'" and (i == 0 or sql[i - 1] != "\\"):
            if in_squote and i + 1 < len(sql) and sql[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_squote = not in_squote
            buf.append(ch)
        elif ch == ";" and not in_squote:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _strip_line_comments(sql: str) -> str:
    """Удаляет однострочные `--` комментарии вне строковых литералов."""
    result: list[str] = []
    in_squote = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < len(sql) else ""
        if not in_squote and ch == "-" and nxt == "-":
            # Скипаем до конца строки.
            j = sql.find("\n", i)
            if j == -1:
                break
            i = j  # сохраняем `\n`, чтобы строки не слиплись
            continue
        if ch == "'":
            if in_squote and nxt == "'":
                result.append("''")
                i += 2
                continue
            in_squote = not in_squote
        result.append(ch)
        i += 1
    return "".join(result)


# ── Очистка БД ───────────────────────────────────────────────────


def clear_database(
    db: Session,
    groups: Sequence[str] | None,
    *,
    preserve_user_id: int | None = None,
    force: bool = False,
) -> tuple[list[str], list[str]]:
    """Очищает таблицы выбранных групп.

    Если в выборе оказалась таблица ``users`` — её НЕ TRUNCATE'ом
    очищаем, а ``DELETE FROM users WHERE id NOT IN (preserve_ids)``,
    чтобы не вынести залогиненного администратора и не оставить
    систему без доступа. Аналогично для ``user_sessions``.

    ``preserve_user_id`` — id вызывающего юзера. Дополнительно
    сохраняется **хотя бы один пользователь с ролью ``admin``** (если
    такие есть в БД), чтобы даже менеджер, у которого есть право
    ``settings``, не мог случайно удалить всех админов и заблокировать
    систему.

    ``force`` — если ``True``, разрешает очистку групп с
    ``safe_to_clear=False`` (меню, настройки, пользователи).
    По умолчанию такие группы отбрасываются из запроса.

    Возвращает (cleared_tables, errors_per_table).
    """
    if not groups:
        groups = default_clear_groups()
    selected = resolve_groups(groups)
    if not force:
        unsafe = [g.key for g in selected if not g.safe_to_clear]
        if unsafe:
            selected = [g for g in selected if g.safe_to_clear]
            if not selected:
                raise ValueError(
                    f"Все выбранные группы ({', '.join(unsafe)}) помечены "
                    f"как небезопасные для очистки. Передайте force=true "
                    f"для подтверждения."
                )
    raw_tables = tables_for_groups(selected)
    bind = db.get_bind()
    tables = _existing_tables(bind, raw_tables)
    if not tables:
        return ([], [])

    # Всегда сохраняем минимум одного админа (и текущего юзера).
    preserve_ids: set[int] = set()
    if preserve_user_id is not None:
        preserve_ids.add(int(preserve_user_id))
    try:
        admin_rows = db.execute(text(
            "SELECT id FROM \"users\" WHERE role = 'admin' "
            "ORDER BY id ASC"
        )).fetchall()
        if admin_rows:
            preserve_ids.add(int(admin_rows[0][0]))
    except Exception:  # pragma: no cover
        pass

    # Разделяем «обычные» таблицы и таблицы пользователей —
    # последние очищаем особым образом (сохраняя админа).
    user_tables = {"users", "user_sessions"}
    plain_tables = [t for t in tables if t not in user_tables]
    user_tables_present = [t for t in tables if t in user_tables]

    cleared: list[str] = []
    errors: list[str] = []
    dialect = bind.dialect.name

    try:
        if dialect == "postgresql":
            # CASCADE на TRUNCATE всегда протаскивает удаление к
            # зависимым таблицам (игнорируя ``ON DELETE SET NULL``).
            # Поэтому если хотим сохранить администратора, нельзя
            # TRUNCATE'ить таблицы, на которые он ссылается через FK
            # (например ``positions``). Алгоритм:
            #   1) сначала TRUNCATE plain-таблиц, которые ссылаются НА
            #      users (orders.waiter_id и т.п.) — иначе DELETE
            #      FROM users упадёт по RESTRICT;
            #   2) затем DELETE из users (кроме preserve_ids) и
            #      user_sessions;
            #   3) DELETE FROM parent-таблиц, на которые users
            #      ссылается (positions и т.п.) — без CASCADE,
            #      иначе унесёт админа;
            #   4) TRUNCATE оставшихся plain-таблиц.
            preserving = bool(preserve_ids)
            users_in_clear = "users" in user_tables_present
            user_parents = (
                _tables_referenced_by(db, "users")
                if preserving else set()
            )
            user_children = (
                _tables_referencing(db, "users")
                if preserving else set()
            )
            parent_tables = [t for t in plain_tables if t in user_parents]
            child_tables = [t for t in plain_tables if t in user_children]
            other_tables = [
                t for t in plain_tables
                if t not in user_parents and t not in user_children
            ]

            # 1. TRUNCATE child-таблиц (orders, expenses, …) ДО
            #    удаления юзеров — чтобы FK не блокировал.
            if child_tables:
                joined = ", ".join(_quote_ident(t) for t in child_tables)
                db.execute(text(
                    f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE"
                ))
                cleared.extend(child_tables)

            # 2. Удаляем сторонних юзеров и сессии.
            if preserving and users_in_clear:
                preserve_list = list(preserve_ids)
                db.execute(text(
                    'DELETE FROM "user_sessions" '
                    'WHERE user_id NOT IN :uids'
                ).bindparams(bindparam("uids", expanding=True)),
                    {"uids": preserve_list})
                if "user_sessions" in user_tables_present:
                    cleared.append("user_sessions")
                # Обнуляем FK админа на parent-таблицы — иначе DELETE
                # FROM parent упадёт.
                if parent_tables:
                    for t in parent_tables:
                        for col in _user_fk_columns_to(db, t):
                            db.execute(text(
                                f'UPDATE "users" SET "{col}" = NULL'
                            ))
                db.execute(text(
                    'DELETE FROM "users" WHERE id NOT IN :uids'
                ).bindparams(bindparam("uids", expanding=True)),
                    {"uids": preserve_list})
                cleared.append("users")

            # 3. Чистим parent-таблицы DELETE-ом (без CASCADE).
            for t in parent_tables:
                db.execute(text(f"DELETE FROM {_quote_ident(t)}"))
                seq = _pk_sequence_name(db, t)
                if seq:
                    db.execute(text(f"ALTER SEQUENCE {seq} RESTART WITH 1"))
                cleared.append(t)

            # 4. Остальные plain-таблицы — TRUNCATE батчем.
            if other_tables:
                joined = ", ".join(_quote_ident(t) for t in other_tables)
                db.execute(text(
                    f"TRUNCATE TABLE {joined} RESTART IDENTITY CASCADE"
                ))
                cleared.extend(other_tables)

            # 5. Если users/user_sessions просили очистить и при этом
            #    НЕ сохраняем юзера — TRUNCATE их.
            if not preserving:
                for t in user_tables_present:
                    db.execute(text(
                        f"TRUNCATE TABLE {_quote_ident(t)} "
                        "RESTART IDENTITY CASCADE"
                    ))
                    cleared.append(t)
            elif not users_in_clear:
                # users в выборку не попали (preserving не нужен) —
                # пропускаем
                pass
        else:
            if dialect == "sqlite":
                db.execute(text("PRAGMA foreign_keys = OFF"))
            for t in plain_tables:
                try:
                    db.execute(text(f"DELETE FROM {_quote_ident(t)}"))
                    cleared.append(t)
                except Exception as e:  # pragma: no cover
                    errors.append(f"{t}: {e}")
            for t in user_tables_present:
                try:
                    if preserve_user_id is not None:
                        col = "id" if t == "users" else "user_id"
                        db.execute(text(
                            f"DELETE FROM {_quote_ident(t)} "
                            f"WHERE {col} != :uid"
                        ), {"uid": preserve_user_id})
                    else:
                        db.execute(text(f"DELETE FROM {_quote_ident(t)}"))
                    cleared.append(t)
                except Exception as e:  # pragma: no cover
                    errors.append(f"{t}: {e}")
            if dialect == "sqlite":
                db.execute(text("PRAGMA foreign_keys = ON"))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return cleared, errors
