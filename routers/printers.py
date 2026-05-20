"""
Oguzon — Роутер управления принтерами.

CRUD для физических принтеров (кухня/касса). Каждый принтер
привязан к WS-клиенту (``assigned_client_id``), который будет
выполнять печать. Категории определяют, какие позиции заказа
попадают на этот принтер.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Optional, List
import logging

from database import get_db
from models import PrinterDevice
from routers.auth import get_current_user, require_manager_or_admin

log = logging.getLogger("oguzon.printers")

router = APIRouter(dependencies=[Depends(get_current_user)])


# ── Pydantic-схемы ──────────────────────────────────────────

class PrinterIn(BaseModel):
    name: str
    printer_type: str = "kitchen"          # kitchen | receipt
    connection_type: str = "network"       # network | system
    ip: Optional[str] = None
    port: int = 9100
    printer_url: Optional[str] = None
    assigned_client_id: Optional[str] = None
    categories: Optional[List[str]] = None  # ["cold", "hot", …] или null=все
    is_active: bool = True


class PrinterOut(BaseModel):
    id: int
    name: str
    printer_type: str
    connection_type: str
    ip: Optional[str]
    port: int
    printer_url: Optional[str]
    assigned_client_id: Optional[str]
    categories: Optional[List[str]]
    is_active: bool

    class Config:
        from_attributes = True


# ── Эндпоинты ───────────────────────────────────────────────

@router.get("", response_model=List[PrinterOut])
async def list_printers(db: Session = Depends(get_db)):
    return db.query(PrinterDevice).order_by(PrinterDevice.id).all()


@router.post("", response_model=PrinterOut)
async def create_printer(
    data: PrinterIn,
    db: Session = Depends(get_db),
    user=Depends(require_manager_or_admin),
):
    p = PrinterDevice(
        name=data.name,
        printer_type=data.printer_type,
        connection_type=data.connection_type,
        ip=data.ip,
        port=data.port,
        printer_url=data.printer_url,
        assigned_client_id=data.assigned_client_id,
        categories=data.categories,
        is_active=data.is_active,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    log.info("Принтер создан: %s (id=%d, type=%s)", p.name, p.id, p.printer_type)
    return p


@router.get("/{printer_id}", response_model=PrinterOut)
async def get_printer(printer_id: int, db: Session = Depends(get_db)):
    p = db.query(PrinterDevice).filter(PrinterDevice.id == printer_id).first()
    if not p:
        raise HTTPException(404, "Принтер не найден")
    return p


@router.put("/{printer_id}", response_model=PrinterOut)
async def update_printer(
    printer_id: int,
    data: PrinterIn,
    db: Session = Depends(get_db),
    user=Depends(require_manager_or_admin),
):
    p = db.query(PrinterDevice).filter(PrinterDevice.id == printer_id).first()
    if not p:
        raise HTTPException(404, "Принтер не найден")
    p.name = data.name
    p.printer_type = data.printer_type
    p.connection_type = data.connection_type
    p.ip = data.ip
    p.port = data.port
    p.printer_url = data.printer_url
    p.assigned_client_id = data.assigned_client_id
    p.categories = data.categories
    p.is_active = data.is_active
    db.commit()
    db.refresh(p)
    log.info("Принтер обновлён: %s (id=%d)", p.name, p.id)
    return p


@router.delete("/{printer_id}")
async def delete_printer(
    printer_id: int,
    db: Session = Depends(get_db),
    user=Depends(require_manager_or_admin),
):
    p = db.query(PrinterDevice).filter(PrinterDevice.id == printer_id).first()
    if not p:
        raise HTTPException(404, "Принтер не найден")
    db.delete(p)
    db.commit()
    log.info("Принтер удалён: id=%d", printer_id)
    return {"success": True}


@router.get("/online-clients/list")
async def online_clients_for_printers(
    request=None,
    user=Depends(get_current_user),
):
    """Список подключённых WS-клиентов для выбора assigned_client_id."""
    from fastapi import Request as _Req
    # request inject via FastAPI
    pass


# Переопределяем с корректной сигнатурой
from fastapi import Request as _FReq


@router.get("/clients/online")
async def online_clients(request: _FReq, user=Depends(get_current_user)):
    """Список подключённых WS-клиентов для выбора assigned_client_id."""
    mgr = request.app.state.ws_manager
    return {"clients": mgr.get_online_list()}
