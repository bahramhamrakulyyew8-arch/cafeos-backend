"""
CaféOS — Роутер долгов (клиенты, поставщики, прочие обязательства)
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func
from pydantic import BaseModel
from typing import Optional
from datetime import datetime

from database import get_db
from models import Debt, Expense, SupplierInvoice, FinanceTransaction, User, Order, Settings
from routers.auth import get_current_user, require_manager_or_admin, require_permission

router = APIRouter()


@router.get("/")
def get_debts_legacy(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Совместимость со старым API: возвращает клиентские долги"""
    debts = db.query(Debt).filter(Debt.is_paid == False).all()
    return {
        "debts": [
            {
                "id": d.id,
                "client_name": d.client_name,
                "client_phone": d.client_phone,
                "amount": d.amount,
                "paid_amount": d.paid_amount,
                "remaining": d.amount - d.paid_amount
            }
            for d in debts
        ]
    }


# ---------- Клиентские долги ----------
@router.get("/clients")
def get_client_debts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    debts = db.query(Debt).filter(Debt.is_paid == False).all()
    return {"debts": [{"id": d.id, "client_name": d.client_name, "client_phone": d.client_phone,
                       "amount": d.amount, "paid_amount": d.paid_amount,
                       "remaining": d.amount - d.paid_amount,
                       "order_id": d.order_id} for d in debts]}


@router.post("/clients/{debt_id}/pay")
def pay_client_debt(debt_id: int, amount: float, method: str = "cash",
                    db: Session = Depends(get_db), user: User = Depends(require_permission("debts"))):
    debt = db.query(Debt).filter(Debt.id == debt_id).first()
    if not debt:
        raise HTTPException(404, "Долг не найден")

    remaining = debt.amount - debt.paid_amount
    if amount > remaining:
        amount = remaining

    debt.paid_amount += amount
    if debt.paid_amount >= debt.amount:
        debt.is_paid = True
        debt.paid_at = datetime.utcnow()

    # Создаём кассовую транзакцию (приход)
    trans = FinanceTransaction(
        type="income",
        category="debt_repayment",
        amount=amount,
        comment=f"Погашение долга клиента {debt.client_name}",
        debt_id=debt.id
    )
    db.add(trans)

    # Начисляем сервисный сбор официанту пропорционально оплаченной сумме
    if debt.order and debt.order.waiter_id:
        order = debt.order
        ratio = amount / order.total_amount if order.total_amount > 0 else 0
        service_fee_percent = 10.0
        setting = db.query(Settings).filter(Settings.key == "service_fee_percent").first()
        if setting:
            try:
                service_fee_percent = float(setting.value)
            except:
                pass
        service_amount = order.total_amount * service_fee_percent / 100.0 * ratio
        if service_amount > 0:
            trans_service = FinanceTransaction(
                type="income",
                category="service_fee",
                employee_id=order.waiter_id,
                amount=service_amount,
                comment=f"Сервисный сбор с погашения долга по заказу #{order.order_number}",
                order_id=order.id,
                debt_id=debt.id
            )
            db.add(trans_service)

    db.commit()
    return {"success": True, "remaining": debt.amount - debt.paid_amount}


# ---------- Долги перед поставщиками ----------
@router.get("/suppliers")
def get_supplier_debts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    invoices = db.query(SupplierInvoice).filter(SupplierInvoice.is_paid == False).all()
    return {
        "invoices": [
            {
                "id": inv.id,
                "supplier": inv.supplier,
                "invoice_number": inv.invoice_number,
                "amount": inv.amount,
                "paid_amount": inv.paid_amount,
                "remaining": inv.amount - inv.paid_amount,
                "created_at": inv.created_at.isoformat() if inv.created_at else None
            }
            for inv in invoices
        ]
    }


@router.post("/suppliers/{invoice_id}/pay")
def pay_supplier_invoice(
    invoice_id: int,
    amount: float,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
):
    invoice = db.query(SupplierInvoice).filter(SupplierInvoice.id == invoice_id).first()
    if not invoice:
        raise HTTPException(404, "Счёт не найден")
    if invoice.is_paid:
        raise HTTPException(400, "Счёт уже оплачен")

    invoice.paid_amount += amount
    if invoice.paid_amount >= invoice.amount:
        invoice.is_paid = True
        invoice.paid_at = datetime.utcnow()

    trans = FinanceTransaction(
        type="expense",
        category="supplier_payment",
        amount=amount,
        comment=f"Оплата счёта №{invoice.id} поставщику {invoice.supplier}",
        supplier_invoice_id=invoice.id
    )
    db.add(trans)
    db.commit()
    return {"success": True, "remaining": invoice.amount - invoice.paid_amount}


# ---------- Прочие долги (расходы) ----------
@router.get("/expenses")
def get_expense_debts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    debts = db.query(Expense).filter(Expense.is_debt == True, Expense.debt_paid == False).all()
    return {
        "expenses": [
            {
                "id": e.id,
                "title": e.title,
                "amount": e.amount,
                "supplier": e.supplier,
                "note": e.note,
                "day_date": e.day_date
            }
            for e in debts
        ]
    }


@router.post("/expenses/{expense_id}/pay")
def pay_expense_debt(
    expense_id: int,
    amount: float,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("debts"))
):
    expense = db.query(Expense).filter(Expense.id == expense_id).first()
    if not expense:
        raise HTTPException(404, "Расход не найден")
    if expense.debt_paid:
        raise HTTPException(400, "Долг уже оплачен")

    if amount >= expense.amount:
        expense.debt_paid = True

    trans = FinanceTransaction(
        type="expense",
        category="debt_payment",
        amount=amount,
        comment=f"Оплата долга: {expense.title}",
        expense_id=expense.id
    )
    db.add(trans)
    db.commit()
    return {"success": True}


# ---------- Сводка ----------
@router.get("/summary")
def get_debts_summary(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # Клиентские долги (нам должны)
    client_debts = db.query(Debt).filter(Debt.is_paid == False).all()
    client_total = sum(d.amount - d.paid_amount for d in client_debts)

    # Долги поставщикам (мы должны)
    supplier_total = db.query(func.sum(SupplierInvoice.amount - SupplierInvoice.paid_amount)) \
                       .filter(SupplierInvoice.is_paid == False).scalar() or 0.0

    # Прочие долги (мы должны по расходам)
    expense_total = db.query(func.sum(Expense.amount)) \
                       .filter(Expense.is_debt == True, Expense.debt_paid == False).scalar() or 0.0

    our_debts = supplier_total + expense_total

    return {
        "client_debts": round(client_total, 2),      # нам должны клиенты
        "supplier_debts": round(supplier_total, 2),  # мы должны поставщикам
        "expense_debts": round(expense_total, 2),    # мы должны по прочим расходам
        "our_debts": round(our_debts, 2)             # всего должны мы
    }