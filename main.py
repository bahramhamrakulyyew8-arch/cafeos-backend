"""
Oguzon — FastAPI Backend Server
Запуск: uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

# =============================================================================
# ПРОВЕРКА ЛИЦЕНЗИИ — должна стоять ДО любых других импортов приложения,
# чтобы при отсутствии/несовпадении лицензии сервер выходил до подключения к БД
# и не выводил никакой полезной для реверса информации.
#
# OGUZON_DEV=1 в env разрешает 24-часовой dev-режим (без активации). В сборке
# Nuitka это окружение игнорируется автоматически, если в guard.py отключить
# allow_dev=True (см. документацию).
# =============================================================================
import os as _os, sys as _sys

# Подгружаем секреты из %PROGRAMDATA%\Oguzon\.env до любых импортов,
# которые читают os.getenv (database.py, routers/auth.py и т.д.).
def _load_env_file():
    env_path = _os.path.join(
        _os.environ.get("OGUZON_HOME") or
        _os.environ.get("CAFEOS_HOME") or
        (_os.environ.get("PROGRAMDATA", "C:\\ProgramData") + "\\Oguzon"),
        ".env",
    )
    if not _os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                _os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass
_load_env_file()

# Проверка секретного ключа JWT — нельзя стартовать на дефолте, точка.
# Перенесена сюда, чтобы сервер не подключался к БД с плохим ключом.
_SK = _os.getenv("SECRET_KEY", "cafeos-secret-key-change-in-production")
_DEFAULT_SECRET = "cafeos-secret-key-change-in-production"
if not _SK or _SK == _DEFAULT_SECRET or len(_SK) < 32:
    raise RuntimeError(
        "SECRET_KEY не задан или слишком короткий. Должен быть >=32 символов и "
        "не равен дефолту. Сгенерируйте через установщик или вручную: "
        'python -c "import secrets;print(secrets.token_urlsafe(64))" '
        "и установите как переменную окружения SECRET_KEY."
    )
del _SK, _DEFAULT_SECRET

from protection import enforce_license_or_die
_LICENSE_STATE = enforce_license_or_die(allow_dev=(_os.getenv("OGUZON_DEV") == "1"))
# =============================================================================

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import json
import asyncio
import logging
from datetime import datetime

# P116: structured logging — единый формат для всех логгеров.
_LOG_FORMAT = _os.getenv(
    "OGUZON_LOG_FORMAT",
    _os.getenv("CAFEOS_LOG_FORMAT", "%(asctime)s [%(levelname)s] %(name)s: %(message)s"),
)
_LOG_LEVEL = getattr(logging, _os.getenv(
    "OGUZON_LOG_LEVEL", _os.getenv("CAFEOS_LOG_LEVEL", "INFO")
).upper(), logging.INFO)
logging.basicConfig(format=_LOG_FORMAT, level=_LOG_LEVEL, force=True)
# Приглушаем слишком шумные библиотеки
for _quiet in ("uvicorn.access", "sqlalchemy.engine"):
    logging.getLogger(_quiet).setLevel(logging.WARNING)

log = logging.getLogger("oguzon")

from database import engine, Base, SessionLocal, run_migrations
from routers import auth, orders, tables, menu, report, stock, debts, halls, categories
from routers import promotions
from routers import expenses
from routers import hr
from routers import reports
from routers import calc
from routers import finance_reports
from routers import receipts
from routers import portions
from routers import license_router  # endpoints /api/license/* и /api/devices/*
from routers import service_fee_schedule
from routers import printers

# Сначала создаём все таблицы (если их нет)
Base.metadata.create_all(bind=engine)

# Затем применяем миграции для добавления недостающих колонок
run_migrations()

# Миграция порционных вариантов (задача 1)
try:
    from migrate_portion_variants import run as _migrate_pv
    _migrate_pv(engine)
except Exception as _e:
    log.warning("migrate_portion_variants: %s", _e)

try:
    from migrate_portion_variants_partial_unique import run as _migrate_pup
    _migrate_pup(engine)
except Exception as _e:
    log.warning("migrate_portion_variants_partial_unique: %s", _e)

# Миграция сервисного сбора из глобального в расписание (задача 7)
try:
    from migrate_service_fee_to_schedule import migrate as _migrate_sf
    _migrate_sf()
except Exception as _e:
    log.warning("migrate_service_fee_to_schedule: %s", _e)

# Создать администратора по умолчанию если БД пустая
def _init_db():
    db = SessionLocal()
    try:
        from routers.auth import create_default_admin
        create_default_admin(db)
    except Exception as e:
        # AUDIT-FIX: раньше любой UndefinedColumn / FK error из старой БД
        # ронял сервер на старте. Теперь — логируем и идём дальше: миграции
        # уже отработали, а если они чего-то не успели — пусть это всплывёт
        # на конкретном API-эндпоинте, чтобы было видно при отладке.
        log.error("[startup] _init_db failed (НЕ фатально): %s", e, exc_info=True)
    finally:
        db.close()


def _sync_table_statuses():
    """Привести `table.status` в соответствие с активными заказами.

    Сценарий бага: пользователь закрыл программу, не закрыв кассу. После
    перезапуска заказ остался активным, а столик в БД мог иметь
    `status=empty` (например, если на сервере выполнялась миграция или
    кто-то вручную правил БД, либо если заказ создавался без обновления
    статуса из-за гонки/ошибки). Дашборд раскрашивает столы строго по
    `t.status`, поэтому занятый стол показывался зелёным. Синкаем
    состояние при каждом старте сервера: если у стола есть активный
    заказ — `occupied`; если нет, и стол числился `occupied` — снимаем
    в `empty`. Брони (`reserved`) не трогаем.
    """
    from models import Table, TableStatus, Order, OrderStatus
    db = SessionLocal()
    try:
        active_table_ids = {
            tid for (tid,) in db.query(Order.table_id).filter(
                Order.status.in_([
                    OrderStatus.new, OrderStatus.cooking, OrderStatus.ready
                ]),
                Order.table_id.isnot(None),
            ).all()
        }
        changed = 0
        for t in db.query(Table).filter(Table.is_active == True).all():
            if t.id in active_table_ids:
                if t.status != TableStatus.occupied:
                    t.status = TableStatus.occupied
                    changed += 1
            else:
                if t.status == TableStatus.occupied:
                    t.status = TableStatus.empty
                    changed += 1
        if changed:
            db.commit()
            log.info("[startup] table status sync: исправлено %d столов", changed)
    except Exception as e:
        db.rollback()
        log.warning("[startup] table status sync пропущен: %s", e)
    finally:
        db.close()


_init_db()
_sync_table_statuses()

app = FastAPI(
    title="Oguzon API",
    description="Система управления кафе/рестораном",
    version="1.0.0"
)

# Кастомный обработчик 422 (Pydantic-валидация) — переводим
# самые частые сообщения на русский, чтобы пользователь видел
# понятный текст в SnackBar, а не «String should have at most 255 characters».
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi import Request

_ERR_MAP = {
    "missing":              "Не заполнено обязательное поле",
    "string_too_long":      "Слишком длинное значение",
    "string_too_short":     "Слишком короткое значение",
    "greater_than":         "Значение должно быть больше",
    "greater_than_equal":   "Значение не может быть отрицательным",
    "less_than":            "Значение слишком большое",
    "less_than_equal":      "Значение слишком большое",
    "value_error":          "Некорректное значение",
    "type_error":           "Неверный тип данных",
    "int_parsing":          "Ожидается целое число",
    "float_parsing":        "Ожидается число",
    "bool_parsing":         "Ожидается true/false",
    "decimal_parsing":      "Ожидается число",
    "string_pattern_mismatch": "Неверный формат значения",
    "json_invalid":         "Некорректный JSON в запросе",
}

def _translate_validation_error(err: dict) -> str:
    t = err.get("type", "")
    base = _ERR_MAP.get(t, err.get("msg", "Ошибка валидации"))
    loc = err.get("loc") or []
    field = next((str(x) for x in reversed(loc) if isinstance(x, str)), "")
    if field and field != "body":
        return f"{base}: поле «{field}»"
    return base

@app.exception_handler(RequestValidationError)
async def _validation_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors() or []
    if not errors:
        return JSONResponse(status_code=422, content={"detail": "Ошибка валидации"})
    msgs = [_translate_validation_error(e) for e in errors]
    # одна понятная строка вместо массива (apiErrorText на клиентах
    # умеет и то и другое, но строкой удобнее в SnackBar).
    return JSONResponse(status_code=422, content={"detail": "; ".join(msgs)})


# CORS — список origin задаётся через переменную окружения
# OGUZON_CORS_ORIGINS (через запятую). По умолчанию запрещаем всё,
# кроме localhost для разработки. В продакшене укажите конкретные IP.
_cors = (_os.getenv("OGUZON_CORS_ORIGINS") or _os.getenv("CAFEOS_CORS_ORIGINS", "")).strip()
if _cors == "*":
    # Wildcard несовместим с allow_credentials=True (браузеры блокируют).
    # При явном "*" — разрешаем все origin, но credentials выключаем.
    _cors_origins = ["*"]
    _cors_credentials = False
elif _cors:
    _cors_origins = [o.strip() for o in _cors.split(",") if o.strip()]
    _cors_credentials = True
else:
    _cors_origins = [
        "http://localhost",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:8080",
        "http://127.0.0.1",
        "http://127.0.0.1:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:8080",
    ]
    _cors_credentials = True
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=_cors_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Подключить роутеры
app.include_router(auth.router,   prefix="/api/auth",   tags=["Авторизация"])
app.include_router(orders.router, prefix="/api/orders", tags=["Заказы"])
app.include_router(tables.router, prefix="/api/tables", tags=["Столики"])
app.include_router(halls.router,  prefix="/api/halls",  tags=["Залы"])
app.include_router(menu.router,   prefix="/api/menu",   tags=["Меню"])
app.include_router(report.router, prefix="/api/report", tags=["Отчёты"])
app.include_router(stock.router,  prefix="/api/stock",  tags=["Склад"])
app.include_router(debts.router,  prefix="/api/debts",  tags=["Долги"])
app.include_router(categories.router, prefix="/api/categories", tags=["Категории меню"])
app.include_router(promotions.router,  prefix="/api/promotions",  tags=["Акции и скидки"])
app.include_router(expenses.router,   prefix="/api/expenses",    tags=["Расходы"])
app.include_router(hr.router,         prefix="/api/hr",          tags=["Кадры и финансы"])
app.include_router(reports.router, prefix="/api/reports", tags=["Отчёты"])
app.include_router(calc.router, prefix="/api/calc", tags=["Калькуляция"])
app.include_router(finance_reports.router, prefix="/api/finance", tags=["Финансовые отчёты"])
app.include_router(receipts.router, prefix="/api/receipts", tags=["Чеки"])
app.include_router(portions.router, prefix="/api/portions", tags=["Порционные товары"])
app.include_router(license_router.router, tags=["Лицензия и устройства"])
app.include_router(printers.router, prefix="/api/printers", tags=["Принтеры"]) 
app.include_router(service_fee_schedule.router, prefix="/api/service-fee/schedule", tags=["Сервисный сбор — расписание"])

from routers import units as units_router
app.include_router(units_router.router, prefix="/api", tags=["Единицы измерения"])

# Раздача фотографий блюд
import os
os.makedirs("uploads/menu", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

# ========== WebSocket (без изменений) ==========
class ConnectionManager:
    def __init__(self):
        self.connections: dict = {}
        # P118: маппинг client_id → user_id для защиты от подмены
        self._client_owner: dict[str, int] = {}

    async def connect(self, websocket: WebSocket, client_id: str, user: str, role: str, *, user_id=None):
        await websocket.accept()
        self.connections[client_id] = {
            "ws": websocket,
            "user": user,
            "role": role,
            "user_id": user_id,
            "connected_at": datetime.now().isoformat()
        }
        if user_id is not None:
            self._client_owner[client_id] = int(user_id)
        log.info("Подключён: %s (%s) [%s]", user, role, client_id)
        await self.broadcast({
            "event": "client_connected",
            "user": user,
            "role": role,
            "client_id": client_id,
            "clients_online": self.get_online_list()
        }, exclude=client_id)

    def disconnect(self, client_id: str):
        info = self.connections.pop(client_id, {})
        log.info("Отключён: %s", info.get('user', client_id))
        return info

    async def broadcast(self, data: dict, exclude: str = None):
        dead = []
        for cid, conn in list(self.connections.items()):
            if cid == exclude:
                continue
            try:
                await conn["ws"].send_text(json.dumps(data, ensure_ascii=False))
            except Exception:
                dead.append(cid)
        for cid in dead:
            self.connections.pop(cid, None)

    async def send_to(self, client_id: str, data: dict):
        conn = self.connections.get(client_id)
        if conn:
            try:
                await conn["ws"].send_text(json.dumps(data, ensure_ascii=False))
            except Exception:
                self.connections.pop(client_id, None)

    def get_online_list(self):
        return [
            {"client_id": cid, "user": c["user"], "role": c["role"]}
            for cid, c in self.connections.items()
        ]

manager = ConnectionManager()
app.state.ws_manager = manager

@app.websocket("/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str):
    # Аутентификация через JWT в query-параметре `token=...` или
    # первом подпротоколе. Без валидного токена соединение закрываем
    # — иначе WS даёт неавторизованный канал на чтение и подмену
    # event'ов всем подключённым клиентам.
    import jwt as _jwt
    _secret = _os.getenv("SECRET_KEY", "")
    token = websocket.query_params.get("token")
    payload = None
    if token:
        try:
            payload = _jwt.decode(token, _secret, algorithms=["HS256"])
        except Exception:
            payload = None
    if payload is None:
        # До accept() websocket.close() не отправляет код клиенту,
        # поэтому сначала accept, потом close с явной причиной.
        await websocket.accept()
        await websocket.close(code=4401, reason="Invalid or missing token")
        return
    user = str(payload.get("user_id") or payload.get("username") or "user")
    role = str(payload.get("role") or "waiter")
    user_id = payload.get("user_id")

    # P010: проверяем что пользователь активен
    if user_id is not None:
        _db = SessionLocal()
        try:
            from models import User as _User
            _u = _db.query(_User).filter(_User.id == user_id).first()
            if _u is None or not _u.is_active:
                await websocket.accept()
                await websocket.close(code=4403, reason="User deactivated")
                return
        finally:
            _db.close()

    # Привязка client_id к user_id: запрещаем подключение с чужим
    # client_id. Формат ожидаемый: "{type}_{user_id}_{uuid}" или
    # произвольный, но обязательно содержащий user_id в словаре
    # connections (не path). Фактически мы просто сохраняем user_id
    # в connection-info и при замене зомби проверяем, что старое
    # соединение принадлежит тому же пользователю.

    # P118: проверяем владельца client_id из маппинга И из активных соединений
    if user_id is not None:
        known_owner = manager._client_owner.get(client_id)
        if known_owner is not None and int(known_owner) != int(user_id):
            await websocket.accept()
            await websocket.close(
                code=4403,
                reason="client_id already belongs to another user"
            )
            return

    if client_id in manager.connections:
        old = manager.connections[client_id]
        old_uid = old.get("user_id")
        if old_uid is not None and user_id is not None and str(old_uid) != str(user_id):
            await websocket.accept()
            await websocket.close(
                code=4403,
                reason="client_id already belongs to another user"
            )
            return
        manager.connections.pop(client_id)
        try:
            await old["ws"].close(code=4409, reason="replaced by new connection")
        except Exception:
            pass

    await manager.connect(websocket, client_id, user, role, user_id=user_id)
    try:
        while True:
            data = await websocket.receive_text()
            msg = json.loads(data)
            event_type = msg.get("event")
            if event_type == "ping":
                await websocket.send_text(json.dumps({"event": "pong"}))
            elif event_type == "order_status_changed":
                await manager.broadcast({
                    "event": "order_status_changed",
                    "order_id": msg.get("order_id"),
                    "status": msg.get("status"),
                    "changed_by": user
                })
            elif event_type == "order_created":
                await manager.broadcast({
                    "event": "order_created",
                    "order_id": msg.get("order_id"),
                    "table": msg.get("table"),
                    "created_by": user
                })
            elif event_type == "table_status_changed":
                await manager.broadcast({
                    "event": "table_status_changed",
                    "table_id": msg.get("table_id"),
                    "status": msg.get("status"),
                    "changed_by": user
                })
    except WebSocketDisconnect:
        info = manager.disconnect(client_id)
        await manager.broadcast({
            "event": "client_disconnected",
            "client_id": client_id,
            "user": info.get("user", client_id),
            "clients_online": manager.get_online_list()
        })

@app.get("/api/online-clients")
async def get_online_clients(user=Depends(auth.get_current_user)):
    return {"clients": manager.get_online_list()}

@app.get("/")
async def root():
    return {"app": "Oguzon", "version": "1.0.0", "status": "running", "docs": "/docs"}


@app.get("/healthz")
async def healthz():
    """Liveness/health probe.

    Намеренно не лезет в БД и не требует токена. Возвращает 200,
    пока процесс жив и FastAPI принимает соединения. Используется
    reverse-proxy / docker healthcheck / k8s liveness-проверками.
    Под отдельную «глубокую» проверку БД заводить ``/readyz``
    при необходимости.
    """
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    _port = int(_os.getenv("OGUZON_PORT", _os.getenv("CAFEOS_PORT", "8000")))
    _host = _os.getenv("OGUZON_HOST", _os.getenv("CAFEOS_HOST", "0.0.0.0"))
    uvicorn.run(app, host=_host, port=_port, log_level="info")
