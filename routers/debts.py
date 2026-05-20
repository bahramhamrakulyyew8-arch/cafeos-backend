"""
Oguzon — Роутер долгов v2 (клиенты, поставщики, прочие обязательства).

Ключевые отличия от v1:
  • Сущности Client / Supplier — контрагенты-должники.
  • DebtPayment / SupplierPayment — журнал частичных платежей
    (по бух-стандарту: каждое погашение = отдельная операция).
  • Агрегация долгов по контрагенту с разворотом в карточку.
  • FIFO-погашение общей суммой: сумма распределяется по самым старым
    долгам контрагента (под каждый создаётся свой Payment+FinanceTransaction).

Обратная совместимость:
  • Старые эндпоинты «плоского» списка оставлены по адресу
    GET /debts/clients/legacy-flat и GET /debts/suppliers/legacy-flat
    (их использует старый POS до перехода на v2).
  • POST .../pay принимает те же параметры, но теперь создаёт
    дополнительно запись в журнале платежей.
"""

from fastapi import APIRouter, Depends, HTTPException, Body, Request
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, or_, and_
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime

from database import get_db
from models import (
    Debt, DebtPayment, Client,
    SupplierInvoice, SupplierPayment, Supplier,
    StockReceipt, StockItem,
    Expense, FinanceTransaction, User, Order, Settings,
    OrderStatus, PaymentMethod, CashShift
)
from routers.auth import (
    get_current_user, require_manager_or_admin, require_permission,
    require_effective_permission,
)

router = APIRouter(dependencies=[Depends(get_current_user)])


async def _ws_debts_changed(request: Request):
    """P108: WS broadcast при изменении долгов."""
    ws = getattr(request.app.state, 'ws_manager', None)
    if ws:
        await ws.broadcast({"event": "debts_changed"})


def _require_open_cashbox(db: Session):
    """Проверяет, что касса открыта. Бросает 400, если закрыта."""
    shift = (
        db.query(CashShift)
        .filter(CashShift.is_open == True)
        .order_by(CashShift.opened_at.desc())
        .first()
    )
    if not shift:
        raise HTTPException(
            400,
            "Касса закрыта. Откройте кассу перед выполнением денежных операций.",
        )


# ============================================================
# Утилиты контрагентов
# ============================================================

def _norm(s: Optional[str]) -> str:
    return (s or "").strip().casefold()


def _norm_phone(p: Optional[str]) -> str:
    """Только цифры, без пробелов/плюсов/скобок. Пустая строка = нет телефона."""
    if not p:
        return ""
    return "".join(ch for ch in str(p) if ch.isdigit())


def find_or_create_client(db: Session, name: str, phone: Optional[str]) -> Client:
    """Ищет клиента по (casefold(name), digits(phone)) или создаёт.

    Python-сторона, а не SQL LOWER — важно для кириллицы на SQLite.
    """
    name = (name or "").strip() or "Неизвестный"
    phone = (phone or "").strip() or None
    n_name = _norm(name)
    n_phone = _norm_phone(phone)

    # SQL-фильтрация вместо полного сканирования (O(1) по индексу).
    query = db.query(Client).filter(func.lower(Client.name) == n_name)
    if n_phone:
        query = query.filter(Client.phone.isnot(None))
    for c in query.all():
        if _norm_phone(c.phone) == n_phone:
            return c
    cli = Client(name=name, phone=phone)
    db.add(cli)
    db.flush()
    return cli


def find_or_create_supplier(db: Session, name: Optional[str], phone: Optional[str] = None) -> Optional[Supplier]:
    name = (name or "").strip()
    if not name:
        return None
    phone = (phone or "").strip() or None
    n_name = _norm(name)
    n_phone = _norm_phone(phone)
    for s in db.query(Supplier).all():
        if _norm(s.name) != n_name:
            continue
        # Телефон у поставщиков заполняется реже — если пусто у одной из сторон,
        # считаем совпадением по имени.
        if n_phone and _norm_phone(s.phone) and _norm_phone(s.phone) != n_phone:
            continue
        if phone and not s.phone:
            s.phone = phone
        return s
    sup = Supplier(name=name, phone=phone)
    db.add(sup)
    db.flush()
    return sup


# ============================================================
# Сериализаторы
# ============================================================

def _debt_to_dict(d: Debt, with_order: bool = False) -> dict:
    remaining = (d.amount or 0) - (d.paid_amount or 0)
    out = {
        "id": d.id,
        "client_id": d.client_id,
        "client_name": d.client_name,
        "client_phone": d.client_phone,
        "amount": d.amount or 0,
        "paid_amount": d.paid_amount or 0,
        "remaining": remaining,
        "is_paid": bool(d.is_paid),
        "order_id": d.order_id,
        "kind": getattr(d, "kind", None) or ("manual" if d.order_id is None else "order"),
        "created_at": d.created_at.isoformat() if d.created_at else None,
        "paid_at": d.paid_at.isoformat() if d.paid_at else None,
        "note": d.note,
    }
    if with_order and d.order:
        out["order"] = {
            "id": d.order.id,
            "order_number": d.order.order_number,
            "total_amount": d.order.total_amount,
            "discount_amount": d.order.discount_amount,
            "created_at": d.order.created_at.isoformat() if d.order.created_at else None,
            "items": [
                {
                    "name": it.menu_item.name_ru if it.menu_item else "?",
                    "quantity": it.quantity,
                    "price": it.price,
                    "is_cancelled": bool(it.is_cancelled),
                }
                for it in d.order.items
            ],
        }
    return out


def _user_display(u) -> Optional[str]:
    if not u:
        return None
    return getattr(u, "full_name", None) or getattr(u, "username", None) or None


def _payment_to_dict(p: DebtPayment) -> dict:
    return {
        "id": p.id,
        "debt_id": p.debt_id,
        "amount": p.amount or 0,
        "method": p.method,
        "note": p.note,
        "paid_by_user_id": p.paid_by_user_id,
        "paid_by": _user_display(p.paid_by_user),
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _invoice_to_dict(inv: SupplierInvoice, with_receipts: bool = False) -> dict:
    remaining = (inv.amount or 0) - (inv.paid_amount or 0)
    out = {
        "id": inv.id,
        "supplier_id": inv.supplier_id,
        "supplier": inv.supplier,
        "invoice_number": inv.invoice_number,
        "amount": inv.amount or 0,
        "paid_amount": inv.paid_amount or 0,
        "remaining": remaining,
        "is_paid": bool(inv.is_paid),
        "kind": getattr(inv, "kind", None) or "stock",
        "created_at": inv.created_at.isoformat() if inv.created_at else None,
        "paid_at": inv.paid_at.isoformat() if inv.paid_at else None,
        "note": inv.note,
    }
    if with_receipts:
        out["receipts"] = [
            {
                "id": r.id,
                "stock_item_id": r.stock_item_id,
                "stock_item_name": r.stock_item.name if r.stock_item else "?",
                "quantity": r.quantity,
                "price_per_unit": r.price_per_unit,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in (inv.receipts or [])
        ]
    return out


def _supplier_payment_to_dict(p: SupplierPayment) -> dict:
    return {
        "id": p.id,
        "supplier_invoice_id": p.supplier_invoice_id,
        "amount": p.amount or 0,
        "method": p.method,
        "note": p.note,
        "paid_by_user_id": p.paid_by_user_id,
        "paid_by": _user_display(p.paid_by_user),
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


# ============================================================
# Legacy-совместимый плоский список
# ============================================================

@router.get("/")
def get_debts_legacy(db: Session = Depends(get_db), user: User = Depends(require_effective_permission("debts"))):
    """Совместимость: плоский список клиентских долгов."""
    debts = db.query(Debt).filter(Debt.is_paid == False).all()
    return {"debts": [_debt_to_dict(d) for d in debts]}


@router.get("/clients/legacy-flat")
def get_client_debts_flat(db: Session = Depends(get_db), user: User = Depends(require_effective_permission("debts"))):
    """Старый формат для POS (будет удалён после перехода клиента на v2)."""
    debts = db.query(Debt).filter(Debt.is_paid == False).all()
    return {"debts": [_debt_to_dict(d) for d in debts]}


@router.get("/suppliers/legacy-flat")
def get_supplier_debts_flat(db: Session = Depends(get_db), user: User = Depends(require_effective_permission("debts"))):
    invoices = db.query(SupplierInvoice).filter(SupplierInvoice.is_paid == False).all()
    return {"invoices": [_invoice_to_dict(inv) for inv in invoices]}


# ============================================================
# Клиенты (агрегаты + карточка)
# ============================================================

@router.get("/clients")
def get_client_debts_aggregated(
    include_paid: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Агрегированный список клиентов-должников.

    По каждому клиенту возвращает общую сумму, остаток, число чеков,
    дату последнего долга. Карточка клиента — отдельный эндпоинт.
    """
    q = db.query(Debt)
    if not include_paid:
        q = q.filter(Debt.is_paid == False)
    debts = q.all()

    # Группировка: client_id если есть, иначе (lower(name), phone)
    buckets: dict = {}
    for d in debts:
        if d.client_id:
            key = ("id", d.client_id)
        else:
            key = ("free", _norm(d.client_name), _norm_phone(d.client_phone))
        b = buckets.setdefault(key, {
            "client_id": d.client_id,
            "name": d.client_name,
            "phone": d.client_phone,
            "total_amount": 0.0,
            "total_paid": 0.0,
            "remaining": 0.0,
            "debts_count": 0,
            "last_debt_at": None,
            "has_unpaid": False,
        })
        b["total_amount"] += (d.amount or 0)
        b["total_paid"] += (d.paid_amount or 0)
        b["remaining"] += (d.amount or 0) - (d.paid_amount or 0)
        b["debts_count"] += 1
        if not d.is_paid:
            b["has_unpaid"] = True
        if d.created_at and (b["last_debt_at"] is None or d.created_at.isoformat() > b["last_debt_at"]):
            b["last_debt_at"] = d.created_at.isoformat()

    # Дотащим актуальные имя/телефон из Client для сгруппированных по id
    client_ids = [k[1] for k in buckets if k[0] == "id"]
    if client_ids:
        for c in db.query(Client).filter(Client.id.in_(client_ids)).all():
            key = ("id", c.id)
            if key in buckets:
                buckets[key]["name"] = c.name
                buckets[key]["phone"] = c.phone

    clients = sorted(buckets.values(), key=lambda b: (-b["remaining"], b["name"].lower()))
    for b in clients:
        b["total_amount"] = round(b["total_amount"], 2)
        b["total_paid"]   = round(b["total_paid"], 2)
        b["remaining"]    = round(b["remaining"], 2)
    return {"clients": clients}


@router.get("/clients/{client_id}")
def get_client_card(
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Карточка клиента: агрегаты + все долги + вся история платежей."""
    cli = db.query(Client).filter(Client.id == client_id).first()
    if not cli:
        raise HTTPException(404, "Клиент не найден")

    debts = db.query(Debt).filter(Debt.client_id == client_id)\
              .options(joinedload(Debt.order).joinedload(Order.items))\
              .order_by(Debt.created_at.asc()).all()
    debt_ids = [d.id for d in debts]

    payments = []
    if debt_ids:
        payments = db.query(DebtPayment)\
                     .options(joinedload(DebtPayment.paid_by_user))\
                     .filter(DebtPayment.debt_id.in_(debt_ids))\
                     .order_by(DebtPayment.created_at.desc()).all()

    total_amount = sum(d.amount or 0 for d in debts)
    total_paid   = sum(d.paid_amount or 0 for d in debts)
    remaining    = total_amount - total_paid

    return {
        "client": {
            "id": cli.id, "name": cli.name, "phone": cli.phone,
            "note": cli.note,
            "created_at": cli.created_at.isoformat() if cli.created_at else None,
        },
        "summary": {
            "total_amount": round(total_amount, 2),
            "total_paid":   round(total_paid, 2),
            "remaining":    round(remaining, 2),
            "debts_count":  len(debts),
            "unpaid_count": sum(1 for d in debts if not d.is_paid),
        },
        "debts":    [_debt_to_dict(d, with_order=True) for d in debts],
        "payments": [_payment_to_dict(p) for p in payments],
    }


# ============================================================
# Оплата: один долг (существующий эндпоинт, расширенный)
# ============================================================

class PayDebtBody(BaseModel):
    amount: float
    method: str = "cash"
    note: Optional[str] = None


def _record_debt_payment(
    db: Session, debt: Debt, amount: float, method: str, note: Optional[str], user: User
) -> DebtPayment:
    """Создаёт DebtPayment + FinanceTransaction (включая сервисный сбор
    пропорционально), обновляет debt.paid_amount. Возвращает payment.

    Коммит не делает — это задача вызывающего кода.
    """
    remaining = (debt.amount or 0) - (debt.paid_amount or 0)
    # P053: если долг уже полностью оплачен (remaining <= 0) — сообщаем
    if remaining <= 0:
        raise HTTPException(400, "Долг уже полностью оплачен")
    if amount > remaining:
        amount = remaining
    if amount <= 0:
        raise HTTPException(400, "Сумма должна быть положительной")

    debt.paid_amount = (debt.paid_amount or 0) + amount
    fully_paid = debt.paid_amount >= (debt.amount or 0) - 1e-6

    if fully_paid:
        debt.is_paid = True
        debt.paid_at = datetime.utcnow()
        # ВАЖНО: исходный заказ НЕ переводим в `paid`.
        #
        # Раньше при полной оплате долга `Order.status` выставлялся в
        # `paid`, и в отчёте за день, когда заказ был ВЫПИСАН в долг,
        # сумма задним числом мигрировала из `total_debt` в
        # `total_revenue`. Это ломало «закрытые» отчёты прошлых дней.
        #
        # Теперь учёт полностью cash-basis: заказ остаётся `debt` во
        # всех исторических отчётах, а приход денег виден через
        # `DebtPayment.method` и `FinanceTransaction(debt_repayment)`
        # в день фактической оплаты. В /report/day,
        # /report/dashboard и /finance/pnl погашения долгов уже
        # прибавляются к cash/card/transfer на дату платежа
        # (см. debt_repayments_* в этих эндпоинтах).

    # Основная финансовая транзакция — приход кассы
    trans = FinanceTransaction(
        type="income",
        category="debt_repayment",
        amount=amount,
        comment=f"Погашение долга клиента {debt.client_name}"
                + (f" — {note}" if note else ""),
        debt_id=debt.id,
    )
    db.add(trans)
    db.flush()  # нужно id для связи с payment

    # Сервисный сбор пропорционально оплаченной сумме (по режиму
    # из настроек — см. services/service_fee.py).
    if debt.order:
        order = debt.order
        base = (order.total_amount or 0) - (order.discount_amount or 0)
        ratio = amount / base if base > 0 else 0
        from services.service_fee import load_config as _svc_load
        cfg = _svc_load(db)
        if cfg.enabled:
            service_amount = round(base * cfg.percent / 100.0 * ratio, 2)
            if service_amount > 0:
                emp_id = order.waiter_id if cfg.accrues_to_waiter else None
                db.add(FinanceTransaction(
                    type="income",
                    category="service_fee",
                    employee_id=emp_id,
                    amount=service_amount,
                    comment=f"{cfg.comment_prefix()} Сервисный сбор с погашения долга по заказу #{order.order_number}",
                    order_id=order.id,
                    debt_id=debt.id,
                ))

    payment = DebtPayment(
        debt_id=debt.id,
        amount=amount,
        method=method,
        paid_by_user_id=user.id if user else None,
        note=note,
        finance_transaction_id=trans.id,
    )
    db.add(payment)
    return payment


@router.post("/clients/{debt_id}/pay")
async def pay_client_debt(
    debt_id: int,
    request: Request,
    amount: float = 0.0,
    method: str = "cash",
    note: Optional[str] = None,
    body: Optional[PayDebtBody] = Body(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Частичное/полное погашение одного долга.

    Поддерживает старый интерфейс через query-параметры
    (amount, method) — POS и десктоп обратно-совместимы —
    и новый JSON-body с полем note.
    """
    if body is not None:
        amount = body.amount
        method = body.method or method
        note = body.note if body.note is not None else note

    _require_open_cashbox(db)

    debt = db.query(Debt).filter(Debt.id == debt_id).first()
    if not debt:
        raise HTTPException(404, "Долг не найден")

    # Если у долга нет client_id — подцепим или создадим
    if not debt.client_id and debt.client_name:
        debt.client_id = find_or_create_client(db, debt.client_name, debt.client_phone).id

    payment = _record_debt_payment(db, debt, amount, method, note, user)
    db.commit()
    await _ws_debts_changed(request)
    return {
        "success": True,
        "payment_id": payment.id,
        "remaining": round((debt.amount or 0) - (debt.paid_amount or 0), 2),
        "is_paid": bool(debt.is_paid),
    }


# ============================================================
# Оплата: общая сумма на клиента (FIFO)
# ============================================================

class PayByClientBody(BaseModel):
    amount: float
    method: str = "cash"
    note: Optional[str] = None


@router.post("/clients/by-client/{client_id}/pay")
async def pay_client_total_fifo(
    client_id: int,
    body: PayByClientBody,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Принимает от клиента общую сумму; распределяет по его долгам FIFO.

    Под каждый покрытый частично/полностью долг создаётся свой
    DebtPayment + FinanceTransaction.
    """
    _require_open_cashbox(db)

    cli = db.query(Client).filter(Client.id == client_id).first()
    if not cli:
        raise HTTPException(404, "Клиент не найден")

    if body.amount <= 0:
        raise HTTPException(400, "Сумма должна быть положительной")

    unpaid = db.query(Debt).filter(Debt.client_id == client_id, Debt.is_paid == False)\
               .order_by(Debt.created_at.asc()).all()
    if not unpaid:
        raise HTTPException(400, "У клиента нет непогашенных долгов")

    remaining_to_apply = body.amount
    payments = []
    for d in unpaid:
        if remaining_to_apply <= 0:
            break
        debt_remaining = (d.amount or 0) - (d.paid_amount or 0)
        if debt_remaining <= 0:
            continue
        pay_now = min(debt_remaining, remaining_to_apply)
        p = _record_debt_payment(db, d, pay_now, body.method, body.note, user)
        payments.append(p)
        remaining_to_apply -= pay_now

    db.commit()
    await _ws_debts_changed(request)
    return {
        "success": True,
        "applied": round(body.amount - remaining_to_apply, 2),
        "not_applied": round(remaining_to_apply, 2),
        "payments": [_payment_to_dict(p) for p in payments],
    }


# ============================================================
# История платежей
# ============================================================

@router.get("/{debt_id}/payments")
def get_debt_payments(
    debt_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    payments = db.query(DebtPayment)\
                 .options(joinedload(DebtPayment.paid_by_user))\
                 .filter(DebtPayment.debt_id == debt_id)\
                 .order_by(DebtPayment.created_at.desc()).all()
    return {"payments": [_payment_to_dict(p) for p in payments]}


@router.get("/clients/{client_id}/payments")
def get_client_payments(
    client_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    debt_ids = [d.id for d in db.query(Debt.id).filter(Debt.client_id == client_id).all()]
    if not debt_ids:
        return {"payments": []}
    payments = db.query(DebtPayment)\
                 .options(joinedload(DebtPayment.paid_by_user))\
                 .filter(DebtPayment.debt_id.in_(debt_ids))\
                 .order_by(DebtPayment.created_at.desc()).all()
    return {"payments": [_payment_to_dict(p) for p in payments]}


# ============================================================
# Поставщики (агрегаты + карточка + оплаты)
# ============================================================

@router.get("/suppliers")
def get_supplier_debts_aggregated(
    include_paid: bool = False,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    q = db.query(SupplierInvoice)
    if not include_paid:
        q = q.filter(SupplierInvoice.is_paid == False)
    invoices = q.all()

    buckets: dict = {}
    for inv in invoices:
        if inv.supplier_id:
            key = ("id", inv.supplier_id)
        else:
            key = ("free", _norm(inv.supplier))
        b = buckets.setdefault(key, {
            "supplier_id": inv.supplier_id,
            "name": inv.supplier or "—",
            "phone": None,
            "total_amount": 0.0,
            "total_paid": 0.0,
            "remaining": 0.0,
            "invoices_count": 0,
            "last_invoice_at": None,
            "has_unpaid": False,
        })
        b["total_amount"] += (inv.amount or 0)
        b["total_paid"]   += (inv.paid_amount or 0)
        b["remaining"]    += (inv.amount or 0) - (inv.paid_amount or 0)
        b["invoices_count"] += 1
        if not inv.is_paid:
            b["has_unpaid"] = True
        if inv.created_at and (b["last_invoice_at"] is None or inv.created_at.isoformat() > b["last_invoice_at"]):
            b["last_invoice_at"] = inv.created_at.isoformat()

    supplier_ids = [k[1] for k in buckets if k[0] == "id"]
    if supplier_ids:
        for s in db.query(Supplier).filter(Supplier.id.in_(supplier_ids)).all():
            key = ("id", s.id)
            if key in buckets:
                buckets[key]["name"]  = s.name
                buckets[key]["phone"] = s.phone

    suppliers = sorted(buckets.values(), key=lambda b: (-b["remaining"], b["name"].lower()))
    for b in suppliers:
        b["total_amount"] = round(b["total_amount"], 2)
        b["total_paid"]   = round(b["total_paid"], 2)
        b["remaining"]    = round(b["remaining"], 2)

    # Для обратной совместимости со старым POS — отдаём плоский invoices тоже
    return {"suppliers": suppliers,
            "invoices": [_invoice_to_dict(inv) for inv in invoices]}


@router.get("/suppliers/{supplier_id}")
def get_supplier_card(
    supplier_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    sup = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not sup:
        raise HTTPException(404, "Поставщик не найден")

    invoices = db.query(SupplierInvoice)\
                 .options(joinedload(SupplierInvoice.receipts).joinedload(StockReceipt.stock_item))\
                 .filter(SupplierInvoice.supplier_id == supplier_id)\
                 .order_by(SupplierInvoice.created_at.asc()).all()

    inv_ids = [i.id for i in invoices]
    payments = []
    if inv_ids:
        payments = db.query(SupplierPayment)\
                     .options(joinedload(SupplierPayment.paid_by_user))\
                     .filter(SupplierPayment.supplier_invoice_id.in_(inv_ids))\
                     .order_by(SupplierPayment.created_at.desc()).all()

    total_amount = sum(i.amount or 0 for i in invoices)
    total_paid   = sum(i.paid_amount or 0 for i in invoices)

    return {
        "supplier": {
            "id": sup.id, "name": sup.name, "phone": sup.phone,
            "inn": sup.inn, "note": sup.note,
            "created_at": sup.created_at.isoformat() if sup.created_at else None,
        },
        "summary": {
            "total_amount": round(total_amount, 2),
            "total_paid":   round(total_paid, 2),
            "remaining":    round(total_amount - total_paid, 2),
            "invoices_count": len(invoices),
            "unpaid_count":   sum(1 for i in invoices if not i.is_paid),
        },
        "invoices": [_invoice_to_dict(inv, with_receipts=True) for inv in invoices],
        "payments": [_supplier_payment_to_dict(p) for p in payments],
    }


def _record_supplier_payment(
    db: Session, invoice: SupplierInvoice, amount: float, method: str,
    note: Optional[str], user: User
) -> SupplierPayment:
    remaining = (invoice.amount or 0) - (invoice.paid_amount or 0)
    if amount > remaining:
        amount = remaining
    if amount <= 0:
        raise HTTPException(400, "Сумма должна быть положительной")

    invoice.paid_amount = (invoice.paid_amount or 0) + amount
    if invoice.paid_amount >= (invoice.amount or 0) - 1e-6:
        invoice.is_paid = True
        invoice.paid_at = datetime.utcnow()

    trans = FinanceTransaction(
        type="expense",
        category="supplier_payment",
        amount=amount,
        comment=f"Оплата счёта №{invoice.id} поставщику {invoice.supplier or '—'}"
                + (f" — {note}" if note else ""),
        supplier_invoice_id=invoice.id,
    )
    db.add(trans)
    db.flush()

    payment = SupplierPayment(
        supplier_invoice_id=invoice.id,
        amount=amount,
        method=method,
        paid_by_user_id=user.id if user else None,
        note=note,
        finance_transaction_id=trans.id,
    )
    db.add(payment)
    return payment


class PaySupplierBody(BaseModel):
    amount: float
    method: str = "cash"
    note: Optional[str] = None


@router.post("/suppliers/{invoice_id}/pay")
async def pay_supplier_invoice(
    invoice_id: int,
    request: Request,
    amount: float = 0.0,
    method: str = "cash",
    note: Optional[str] = None,
    body: Optional[PaySupplierBody] = Body(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    if body is not None:
        amount = body.amount
        method = body.method or method
        note = body.note if body.note is not None else note

    _require_open_cashbox(db)

    invoice = db.query(SupplierInvoice).filter(SupplierInvoice.id == invoice_id).first()
    if not invoice:
        raise HTTPException(404, "Счёт не найден")
    if invoice.is_paid:
        raise HTTPException(400, "Счёт уже оплачен")

    if not invoice.supplier_id and invoice.supplier:
        sup = find_or_create_supplier(db, invoice.supplier)
        invoice.supplier_id = sup.id if sup else None

    payment = _record_supplier_payment(db, invoice, amount, method, note, user)
    db.commit()
    await _ws_debts_changed(request)
    return {
        "success": True,
        "payment_id": payment.id,
        "remaining": round((invoice.amount or 0) - (invoice.paid_amount or 0), 2),
        "is_paid": bool(invoice.is_paid),
    }


@router.post("/suppliers/by-supplier/{supplier_id}/pay")
async def pay_supplier_total_fifo(
    supplier_id: int,
    body: PaySupplierBody,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    _require_open_cashbox(db)

    sup = db.query(Supplier).filter(Supplier.id == supplier_id).first()
    if not sup:
        raise HTTPException(404, "Поставщик не найден")

    if body.amount <= 0:
        raise HTTPException(400, "Сумма должна быть положительной")

    unpaid = db.query(SupplierInvoice)\
               .filter(SupplierInvoice.supplier_id == supplier_id,
                       SupplierInvoice.is_paid == False)\
               .order_by(SupplierInvoice.created_at.asc()).all()
    if not unpaid:
        raise HTTPException(400, "У поставщика нет неоплаченных счетов")

    remaining = body.amount
    out = []
    for inv in unpaid:
        if remaining <= 0:
            break
        need = (inv.amount or 0) - (inv.paid_amount or 0)
        if need <= 0:
            continue
        pay_now = min(need, remaining)
        p = _record_supplier_payment(db, inv, pay_now, body.method, body.note, user)
        out.append(p)
        remaining -= pay_now

    db.commit()
    await _ws_debts_changed(request)
    return {
        "success": True,
        "applied":     round(body.amount - remaining, 2),
        "not_applied": round(remaining, 2),
        "payments":    [_supplier_payment_to_dict(p) for p in out],
    }


@router.get("/suppliers/{supplier_id}/payments")
def get_supplier_payments(
    supplier_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    inv_ids = [i.id for i in db.query(SupplierInvoice.id)\
                                 .filter(SupplierInvoice.supplier_id == supplier_id).all()]
    if not inv_ids:
        return {"payments": []}
    payments = db.query(SupplierPayment)\
                 .options(joinedload(SupplierPayment.paid_by_user))\
                 .filter(SupplierPayment.supplier_invoice_id.in_(inv_ids))\
                 .order_by(SupplierPayment.created_at.desc()).all()
    return {"payments": [_supplier_payment_to_dict(p) for p in payments]}


# ============================================================
# Прочие долги (Expense с is_debt=True) — частичная оплата
# ============================================================

@router.get("/expenses")
def get_expense_debts(db: Session = Depends(get_db), user: User = Depends(require_effective_permission("debts"))):
    debts = db.query(Expense).filter(Expense.is_debt == True, Expense.debt_paid == False).all()
    return {
        "expenses": [
            {
                "id": e.id,
                "title": e.title,
                "amount": e.amount or 0,
                "paid_amount": e.paid_amount or 0,
                "remaining": (e.amount or 0) - (e.paid_amount or 0),
                "supplier": e.supplier,
                "note": e.note,
                "day_date": e.day_date,
            }
            for e in debts
        ]
    }


class PayExpenseBody(BaseModel):
    amount: float
    method: str = "cash"
    note: Optional[str] = None


@router.post("/expenses/{expense_id}/pay")
async def pay_expense_debt(
    expense_id: int,
    request: Request,
    amount: float = 0.0,
    method: str = "cash",
    note: Optional[str] = None,
    body: Optional[PayExpenseBody] = Body(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    if body is not None:
        amount = body.amount
        method = body.method or method
        note = body.note if body.note is not None else note

    _require_open_cashbox(db)

    expense = db.query(Expense).filter(Expense.id == expense_id).first()
    if not expense:
        raise HTTPException(404, "Расход не найден")
    if expense.debt_paid:
        raise HTTPException(400, "Долг уже оплачен")

    remaining = (expense.amount or 0) - (expense.paid_amount or 0)
    if amount > remaining:
        amount = remaining
    if amount <= 0:
        raise HTTPException(400, "Сумма должна быть положительной")

    expense.paid_amount = (expense.paid_amount or 0) + amount
    if expense.paid_amount >= (expense.amount or 0) - 1e-6:
        expense.debt_paid = True

    db.add(FinanceTransaction(
        type="expense",
        category="debt_payment",
        amount=amount,
        comment=f"Оплата долга: {expense.title}" + (f" — {note}" if note else ""),
        expense_id=expense.id,
    ))
    db.commit()
    await _ws_debts_changed(request)
    return {
        "success": True,
        "remaining": round((expense.amount or 0) - (expense.paid_amount or 0), 2),
        "debt_paid": bool(expense.debt_paid),
    }


# ============================================================
# Сводка
# ============================================================

@router.get("/summary")
def get_debts_summary(db: Session = Depends(get_db), user: User = Depends(require_effective_permission("debts"))):
    client_total   = db.query(func.coalesce(func.sum(Debt.amount - Debt.paid_amount), 0.0))\
                       .filter(Debt.is_paid == False).scalar() or 0.0
    supplier_total = db.query(func.coalesce(func.sum(SupplierInvoice.amount - SupplierInvoice.paid_amount), 0.0))\
                       .filter(SupplierInvoice.is_paid == False).scalar() or 0.0
    expense_total  = db.query(func.coalesce(func.sum(Expense.amount - func.coalesce(Expense.paid_amount, 0.0)), 0.0))\
                       .filter(Expense.is_debt == True, Expense.debt_paid == False).scalar() or 0.0
    return {
        "client_debts":   round(client_total, 2),
        "supplier_debts": round(supplier_total, 2),
        "expense_debts":  round(expense_total, 2),
        "our_debts":      round(supplier_total + expense_total, 2),
    }


# ============================================================
# Ручной ввод долгов (manual entry)
#
# Бух. подход (важно для отчётов):
#   * При создании ручного долга НИКАКАЯ FinanceTransaction не создаётся.
#     Долг — балансовая статья (дебиторка/кредиторка), а не движение денег.
#   * P&L ручные долги НЕ затрагивает: выручка/себестоимость возникают
#     только при продаже/закупке через заказы и склад.
#   * При погашении используются стандартные эндпоинты
#     /clients/{debt_id}/pay и /suppliers/{invoice_id}/pay — они уже
#     создают FinanceTransaction (income/debt_repayment либо
#     expense/supplier_payment), и корректно попадают в Cashflow в
#     день фактической оплаты. Частичные платежи поддержаны.
# ============================================================

class ManualClientDebtCreate(BaseModel):
    """«Нам должны» — ручной долг клиента без привязки к заказу."""
    client_name:  str
    amount:       float
    client_phone: Optional[str] = None
    note:         Optional[str] = None
    created_at:   Optional[str] = None  # ISO 8601, по умолчанию now()


@router.post("/clients/manual")
async def create_manual_client_debt(
    body: ManualClientDebtCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    name = (body.client_name or "").strip()
    if not name:
        raise HTTPException(400, "Не указано имя клиента")
    if not body.amount or body.amount <= 0:
        raise HTTPException(400, "Сумма долга должна быть положительной")

    cli = find_or_create_client(db, name, body.client_phone)

    created = None
    if body.created_at:
        try:
            created = datetime.fromisoformat(body.created_at.replace("Z", "+00:00"))
        except ValueError:
            created = None

    debt = Debt(
        order_id=None,
        client_id=cli.id if cli else None,
        client_name=name,
        client_phone=(body.client_phone or "").strip() or None,
        amount=round(body.amount, 2),
        paid_amount=0.0,
        is_paid=False,
        note=body.note,
        kind="manual",
    )
    if created is not None:
        debt.created_at = created
    db.add(debt)
    db.commit()
    db.refresh(debt)
    await _ws_debts_changed(request)
    return {"success": True, "debt": _debt_to_dict(debt)}


class ManualSupplierDebtCreate(BaseModel):
    """«Мы должны» — ручной долг заведения без StockReceipt."""
    supplier:       str
    amount:         float
    invoice_number: Optional[str] = None
    note:           Optional[str] = None
    created_at:     Optional[str] = None  # ISO 8601


@router.post("/suppliers/manual")
async def create_manual_supplier_debt(
    body: ManualSupplierDebtCreate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    name = (body.supplier or "").strip()
    if not name:
        raise HTTPException(400, "Не указан контрагент")
    if not body.amount or body.amount <= 0:
        raise HTTPException(400, "Сумма долга должна быть положительной")

    sup = find_or_create_supplier(db, name)

    created = None
    if body.created_at:
        try:
            created = datetime.fromisoformat(body.created_at.replace("Z", "+00:00"))
        except ValueError:
            created = None

    inv = SupplierInvoice(
        supplier_id=sup.id if sup else None,
        supplier=name,
        invoice_number=(body.invoice_number or "").strip() or None,
        amount=round(body.amount, 2),
        paid_amount=0.0,
        is_paid=False,
        note=body.note,
        kind="manual",
        created_by=user.id if user else None,
    )
    if created is not None:
        inv.created_at = created
    db.add(inv)
    db.commit()
    db.refresh(inv)
    await _ws_debts_changed(request)
    return {"success": True, "invoice": _invoice_to_dict(inv)}


# ============================================================
# Удаление ошибочно введённых ручных долгов
# ============================================================

@router.delete("/clients/{debt_id}")
async def delete_client_debt(
    debt_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Удаление ручного долга клиента.

    Разрешено только если:
      • это ручной долг (kind='manual', не привязан к заказу);
      • по нему ещё не было платежей (paid_amount = 0).
    """
    debt = db.query(Debt).filter(Debt.id == debt_id).first()
    if not debt:
        raise HTTPException(404, "Долг не найден")
    if (getattr(debt, "kind", None) or "order") != "manual" or debt.order_id:
        raise HTTPException(
            400,
            "Удалять можно только ручные долги. Долг по заказу удаляется через отмену заказа."
        )
    if (debt.paid_amount or 0) > 0:
        raise HTTPException(
            400,
            "Нельзя удалить долг с принятыми платежами — отмените платежи в журнале."
        )
    db.delete(debt)
    db.commit()
    await _ws_debts_changed(request)
    return {"success": True}


class ManualClientDebtUpdate(BaseModel):
    client_name: Optional[str] = None
    amount: Optional[float] = None
    client_phone: Optional[str] = None
    note: Optional[str] = None


@router.put("/clients/{debt_id}")
async def update_manual_client_debt(
    debt_id: int,
    data: ManualClientDebtUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Обновить ручной долг клиента (kind='manual')."""
    debt = db.query(Debt).filter(Debt.id == debt_id).first()
    if not debt:
        raise HTTPException(404, "Долг не найден")
    if (getattr(debt, "kind", None) or "order") != "manual" or debt.order_id:
        raise HTTPException(400, "Редактировать можно только ручные долги")
    if data.amount is not None:
        paid = debt.paid_amount or 0
        if data.amount < paid:
            raise HTTPException(
                400,
                f"Нельзя уменьшить сумму ниже уже оплаченных {paid:.2f}"
            )
        debt.amount = data.amount
    if data.client_name is not None:
        debt.client_name = data.client_name
        client = find_or_create_client(db, data.client_name, data.client_phone)
        debt.client_id = client.id
    if data.client_phone is not None:
        debt.client_phone = data.client_phone
    if data.note is not None:
        debt.note = data.note
    db.commit()
    db.refresh(debt)
    await _ws_debts_changed(request)
    return {"success": True, "debt": _debt_to_dict(debt)}


class ManualSupplierDebtUpdate(BaseModel):
    supplier: Optional[str] = None
    amount: Optional[float] = None
    invoice_number: Optional[str] = None
    note: Optional[str] = None


@router.put("/suppliers/{invoice_id}")
async def update_manual_supplier_debt(
    invoice_id: int,
    data: ManualSupplierDebtUpdate,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Обновить ручной долг поставщика (kind='manual')."""
    inv = db.query(SupplierInvoice).filter(SupplierInvoice.id == invoice_id).first()
    if not inv:
        raise HTTPException(404, "Счёт не найден")
    if (getattr(inv, "kind", None) or "stock") != "manual":
        raise HTTPException(400, "Редактировать можно только ручные долги")
    if data.amount is not None:
        paid = inv.paid_amount or 0
        if data.amount < paid:
            raise HTTPException(
                400,
                f"Нельзя уменьшить сумму ниже уже оплаченных {paid:.2f}"
            )
        inv.amount = data.amount
    if data.supplier is not None:
        supplier = find_or_create_supplier(db, data.supplier)
        inv.supplier_id = supplier.id
        inv.supplier = data.supplier
    if data.invoice_number is not None:
        inv.invoice_number = data.invoice_number
    if data.note is not None:
        inv.note = data.note
    db.commit()
    db.refresh(inv)
    await _ws_debts_changed(request)
    return {"success": True, "invoice": _invoice_to_dict(inv)}


@router.delete("/suppliers/{invoice_id}")
async def delete_supplier_invoice(
    invoice_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_effective_permission("debts"))
):
    """Удаление ручного долга поставщика/контрагента.

    Разрешено только для kind='manual' и paid_amount = 0. Счета,
    привязанные к складским приходам (kind='stock'), удаляются
    через отмену прихода в разделе «Склад».
    """
    inv = db.query(SupplierInvoice).filter(SupplierInvoice.id == invoice_id).first()
    if not inv:
        raise HTTPException(404, "Счёт не найден")
    if (getattr(inv, "kind", None) or "stock") != "manual":
        raise HTTPException(
            400,
            "Удалять можно только ручные долги. Счёт по складу — через отмену прихода."
        )
    if (inv.paid_amount or 0) > 0:
        raise HTTPException(
            400,
            "Нельзя удалить долг с принятыми платежами — отмените платежи в журнале."
        )
    db.delete(inv)
    db.commit()
    await _ws_debts_changed(request)
    return {"success": True}
