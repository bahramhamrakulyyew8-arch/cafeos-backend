"""
CaféOS — FastAPI Backend Server
Запуск: uvicorn main:app --host 0.0.0.0 --port 8000 --reload
"""

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import json
import asyncio
from datetime import datetime

from database import engine, Base, SessionLocal, run_migrations
from routers import auth, orders, tables, menu, staff, report, stock, debts, halls, categories
from routers import promotions
from routers import expenses
from routers import hr
from routers import reports
from routers import calc
from routers import finance_reports
from routers import receipts

# Сначала создаём все таблицы (если их нет)
Base.metadata.create_all(bind=engine)

# Затем применяем миграции для добавления недостающих колонок
run_migrations()

# Создать администратора по умолчанию если БД пустая
def _init_db():
    db = SessionLocal()
    try:
        from routers.auth import create_default_admin
        create_default_admin(db)
    finally:
        db.close()

_init_db()

app = FastAPI(
    title="CaféOS API",
    description="Система управления кафе/рестораном",
    version="1.0.0"
)

# Проверка секретного ключа JWT — нельзя стартовать на дефолте.
# Если CAFEOS_ALLOW_DEFAULT_SECRET=1, разрешаем (для локальной разработки).
import os as _os
from routers.auth import SECRET_KEY as _SK
if (_SK == "cafeos-secret-key-change-in-production"
        and _os.getenv("CAFEOS_ALLOW_DEFAULT_SECRET") != "1"):
    raise RuntimeError(
        "SECRET_KEY не задан. Установите переменную окружения SECRET_KEY "
        "(или CAFEOS_ALLOW_DEFAULT_SECRET=1 на dev-машине)."
    )

# CORS — список origin задаётся через переменную окружения
# CAFEOS_CORS_ORIGINS (через запятую). По умолчанию запрещаем всё,
# кроме localhost для разработки. В продакшене укажите конкретные IP.
_cors = _os.getenv("CAFEOS_CORS_ORIGINS", "").strip()
if _cors == "*":
    _cors_origins = ["*"]
elif _cors:
    _cors_origins = [o.strip() for o in _cors.split(",") if o.strip()]
else:
    _cors_origins = ["http://localhost", "http://127.0.0.1"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Подключить роутеры
app.include_router(auth.router,   prefix="/api/auth",   tags=["Авторизация"])
app.include_router(orders.router, prefix="/api/orders", tags=["Заказы"])
app.include_router(tables.router, prefix="/api/tables", tags=["Столики"])
app.include_router(halls.router,  prefix="/api/halls",  tags=["Залы"])
app.include_router(menu.router,   prefix="/api/menu",   tags=["Меню"])
#app.include_router(staff.router,  prefix="/api/staff",  tags=["Персонал"])
app.include_router(report.router, prefix="/api/report", tags=["Отчёты"])
app.include_router(stock.router,  prefix="/api/stock",  tags=["Склад"])
app.include_router(debts.router,  prefix="/api/debts",  tags=["Долги"])
app.include_router(categories.router, prefix="/api/categories", tags=["Категории меню"])
app.include_router(promotions.router,  prefix="/api/promotions",  tags=["Акции и скидки"])
app.include_router(expenses.router,   prefix="/api/expenses",    tags=["Расходы"])
app.include_router(hr.router,         prefix="/api/hr",          tags=["Кадры и финансы"])

app.include_router(hr.router, prefix="/api/staff", tags=["Персонал (совместимость)"])
app.include_router(reports.router, prefix="/api/reports", tags=["Отчёты"])
app.include_router(calc.router, prefix="/api/calc", tags=["Калькуляция"])
app.include_router(finance_reports.router, prefix="/api/finance", tags=["Финансовые отчёты"])
app.include_router(receipts.router, prefix="/api/receipts", tags=["Чеки"]) 

# Раздача фотографий блюд
import os
os.makedirs("uploads/menu", exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

# ========== WebSocket (без изменений) ==========
class ConnectionManager:
    def __init__(self):
        self.connections: dict = {}

    async def connect(self, websocket: WebSocket, client_id: str, user: str, role: str):
        await websocket.accept()
        self.connections[client_id] = {
            "ws": websocket,
            "user": user,
            "role": role,
            "connected_at": datetime.now().isoformat()
        }
        print(f"✅ Подключён: {user} ({role}) [{client_id}]")
        await self.broadcast({
            "event": "client_connected",
            "user": user,
            "role": role,
            "client_id": client_id,
            "clients_online": self.get_online_list()
        }, exclude=client_id)

    def disconnect(self, client_id: str):
        info = self.connections.pop(client_id, {})
        print(f"❌ Отключён: {info.get('user', client_id)}")
        return info

    async def broadcast(self, data: dict, exclude: str = None):
        dead = []
        for cid, conn in self.connections.items():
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
    from routers.auth import SECRET_KEY
    import jwt as _jwt
    token = websocket.query_params.get("token")
    payload = None
    if token:
        try:
            payload = _jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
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
    await manager.connect(websocket, client_id, user, role)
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
async def get_online_clients():
    return {"clients": manager.get_online_list()}

@app.get("/")
async def root():
    return {"app": "CaféOS", "version": "1.0.0", "status": "running", "docs": "/docs"}