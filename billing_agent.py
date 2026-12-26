"""
Hermes - Billing & Follow-up Agent (bonus).

After a job is completed: generate the invoice from the approved quote
(or completed job), track payment, flag overdue invoices for reminders,
and ask for a review once paid. SMS/email delivery is stubbed with logs
until the notification channel (Twilio Messaging) is wired in.
"""

import logging

from db import db
from sms import send_invoice_notice, send_payment_confirmation, send_sms, BUSINESS_NAME

log = logging.getLogger("hermes.billing")


def _build_breakdown(job: dict, amount: float) -> dict:
    """Snapshot the full itemized charge breakdown onto the invoice.

    Pulls the job's most recent quote (labor, parts, dispatch, tax) and its
    frozen part line items, so the customer's invoice shows every charge —
    not a reconstructed "total minus $75" guess. Falls back to a single
    service line only when no quote exists.
    """
    quotes = db.get_quotes_for_job(job["id"])
    quote = quotes[0] if quotes else {}
    if quote:
        lines = db.get_quote_lines(quote["id"])
        parts = []
        for ln in lines:
            qty = max(1, int(ln.get("qty") or 1))
            unit = float(ln.get("unit_price") or 0)
            parts.append({
                "description": ln.get("description") or ln.get("part_number") or "Part",
                "qty": qty,
                "unit_price": round(unit, 2),
                "line_total": round(unit * qty, 2),
            })
        labor = round(float(quote.get("labor_cost") or 0), 2)
        dispatch = round(float(quote.get("dispatch_fee") or 0), 2)
        parts_total = round(float(quote.get("parts_cost") or 0), 2)
        tax = round(float(quote.get("tax") or 0), 2)
        subtotal = round(labor + parts_total + dispatch, 2)
        return {
            "service_type": job.get("service_type") or "Home service",
            "labor_cost": labor,
            "dispatch_fee": dispatch,
            "parts": parts,
            "parts_cost": parts_total,
            "subtotal": subtotal,
            "tax_rate": 0.05,
            "tax": tax,
            "total": round(float(quote.get("total") or amount), 2),
        }
    # No quote on record — single service line, still arithmetically exact.
    subtotal = round(amount / 1.05, 2)
    return {
        "service_type": job.get("service_type") or "Home service",
        "labor_cost": subtotal,
        "dispatch_fee": 0.0,
        "parts": [],
        "parts_cost": 0.0,
        "subtotal": subtotal,
        "tax_rate": 0.05,
        "tax": round(amount - subtotal, 2),
        "total": round(amount, 2),
    }


def generate_invoice(job_id: int, total: float | None = None) -> dict:
    """Create an invoice for a completed job."""
    job = db.get_job(job_id)
    if not job:
        raise ValueError(f"Job {job_id} not found")

    amount = total if total is not None else (job.get("quote_amount") or 0)
    if not amount:
        raise ValueError(f"Job {job_id} has no quote amount to bill against")

    breakdown = _build_breakdown(job, float(amount))
    invoice = db.create_invoice(job_id, float(amount), status="sent",
                                breakdown=breakdown)
    db.update_job(job_id, {"status": "invoiced", "invoice_id": invoice["id"]})
    sms = send_invoice_notice(job.get("customer_phone"), invoice["id"], float(amount),
                                  view_token=invoice.get("view_token", ""))
    log.info("Invoice created: #%s for job %s ($%.2f)",
             invoice["id"], job_id, amount)
    return {
        "invoice": invoice,
        "customer_name": job.get("customer_name"),
        "service_type": job.get("service_type"),
        "amount": float(amount),
        "customer_sms": sms,
        "next_step": "Payment link integration (Stripe) coming later",
    }


def record_payment(invoice_id: int, amount: float | None = None) -> dict:
    """Record a payment and mark the invoice paid."""
    invoice = db.get_invoice(invoice_id)
    if not invoice:
        raise ValueError(f"Invoice {invoice_id} not found")
    paid = amount if amount is not None else float(invoice["total"])
    ok = db.mark_invoice_paid(invoice_id, paid)
    job_id = invoice["job_id"]
    sms = {"sent": False, "error": "invoice update failed"}
    if ok:
        job = db.get_job(job_id)
        db.update_job(job_id, {"status": "paid"})
        sms = send_payment_confirmation(
            (job or {}).get("customer_phone"), invoice_id, paid)
    return {"invoice_id": invoice_id, "paid": ok, "amount": paid,
            "job_id": job_id, "customer_sms": sms}


def find_overdue(days: int = 3) -> list:
    """Invoices past 'days' with no payment — ready for reminders."""
    overdue = db.overdue_invoices(days=days)
    return [{"invoice_id": inv["id"], "job_id": inv["job_id"],
             "total": float(inv["total"]), "created_at": inv["created_at"]}
            for inv in overdue]


def run_followups(days: int = 3) -> dict:
    """Nightly job: remind on overdue, ask for review on recently paid."""
    overdue = find_overdue(days)
    reminders = []
    for item in overdue:
        job = db.get_job(item["job_id"] or 0) or {}
        sms = send_sms(job.get("customer_phone"),
                       f"Friendly reminder from {BUSINESS_NAME}: "
                       f"invoice #{item['invoice_id']} for ${item['total']:.2f} "
                       f"is {days}+ days past due. Call us to arrange payment.")
        reminders.append({**item, "sms": sms})
    # Review requests would query recently-paid invoices here (stubbed).
    return {"reminders_due": len(reminders),
            "reminders": reminders,
            "reviews_requested": 0}
