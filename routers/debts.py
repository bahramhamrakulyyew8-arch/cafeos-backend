"""
CaféOS — Роутер долгов v2 (клиенты, поставщики, прочие обязательства).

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

from fastapi import APIRouter, Depends, HTTPException, Body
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
    OrderStatus, PaymentMethod
)
from routers.auth import (
    get_current_user, require_manager_or_admin, require_permission,
    require_effective_permission,
)

router = APIRouter()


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

    # Ищем среди всех клиентов в памяти (их немного), сравниваем в Python.
    # При необходимости можно ограничить по первому префиксу имени, но для
    # типового объёма хватит полного сканирования.
    for c in db.query(Client).all():
        if _norm(c.name) != n_name:
            continue
        if _norm_phone(c.phone) != n_phone:
            continue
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
    if amount > remaining:
        amount = remaining
    if amount <= 0:
        raise HTTPException(400, "Сумма должна быть положительной")

    debt.paid_amount = (debt.paid_amount or 0) + amount
    fully_paid = debt.paid_amount >= (debt.amount or 0) - 1e-6

    if fully_paid:
        debt.is_paid = True
        debt.paid_at = datetime.utcnow()
        if debt.order:
            # Выручка признаётся по начислению в день закрытия заказа
            # (status=paid), сумма войдёт в gross_revenue/revenue. Способ
            # оплаты заказа оставляем debt — реальный денежный поток уже
            # отражён в FinanceTransaction(debt_repayment) и DebtPayment.method
            # на день погашения. Так в отчётах не возникает «задним числом
            # кассы» за старый день.
            debt.order.status = OrderStatus.paid
            debt.order.closed_at = debt.order.closed_at or datetime.utcnow()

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

    # Сервисный сбор официанту пропорционально оплаченной сумме
    if debt.order and debt.order.waiter_id:
        order = debt.order
        base = (order.total_amount or 0) - (order.discount_amount or 0)
        ratio = amount / base if base > 0 else 0
        service_fee_percent = 10.0
        setting = db.query(Settings).filter(Settings.key == "service_fee_percent").first()
        if setting:
            try:
                service_fee_percent = float(setting.value)
            except Exception:
                pass
        service_amount = base * service_fee_percent / 100.0 * ratio
        if service_amount > 0:
            db.add(FinanceTransaction(
                type="income",
                category="service_fee",
                employee_id=order.waiter_id,
                amount=service_amount,
                comment=f"Сервисный сбор с погашения долга по заказу #{order.order_number}",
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
def pay_client_debt(
    debt_id: int,
    amount: float = 0.0,
    method: str = "cash",
    note: Optional[str] = None,
    body: Optional[PayDebtBody] = Body(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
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

    debt = db.query(Debt).filter(Debt.id == debt_id).first()
    if not debt:
        raise HTTPException(404, "Долг не найден")

    # Если у долга нет client_id — подцепим или создадим
    if not debt.client_id and debt.client_name:
        debt.client_id = find_or_create_client(db, debt.client_name, debt.client_phone).id

    payment = _record_debt_payment(db, debt, amount, method, note, user)
    db.commit()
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
def pay_client_total_fifo(
    client_id: int,
    body: PayByClientBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
):
    """Принимает от клиента общую сумму; распределяет по его долгам FIFO.

    Под каждый покрытый частично/полностью долг создаётся свой
    DebtPayment + FinanceTransaction.
    """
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
def pay_supplier_invoice(
    invoice_id: int,
    amount: float = 0.0,
    method: str = "cash",
    note: Optional[str] = None,
    body: Optional[PaySupplierBody] = Body(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
):
    if body is not None:
        amount = body.amount
        method = body.method or method
        note = body.note if body.note is not None else note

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
    return {
        "success": True,
        "payment_id": payment.id,
        "remaining": round((invoice.amount or 0) - (invoice.paid_amount or 0), 2),
        "is_paid": bool(invoice.is_paid),
    }


@router.post("/suppliers/by-supplier/{supplier_id}/pay")
def pay_supplier_total_fifo(
    supplier_id: int,
    body: PaySupplierBody,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
):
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
def pay_expense_debt(
    expense_id: int,
    amount: float = 0.0,
    method: str = "cash",
    note: Optional[str] = None,
    body: Optional[PayExpenseBody] = Body(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
):
    if body is not None:
        amount = body.amount
        method = body.method or method
        note = body.note if body.note is not None else note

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
