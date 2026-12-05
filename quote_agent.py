"""
Hermes - Quote Generation Agent (Week 3).

Takes a job from the central DB, looks up pricing history, estimates labor,
computes a cost breakdown with tax, stores the quote, and supports the
owner approval flow (draft -> approved -> sent, or rejected).
"""

import logging

from db import db
from sms import send_quote_notice

log = logging.getLogger("hermes.quote")

# Your company's markups (from the explainer doc Part 2).
# Client-instance overrides live in the settings table (filled by the
# onboarding questionnaire); constants are the fallback defaults.
def _rate() -> float:
    try:
        return float(db.get_setting("hourly_rate", "") or 0) or HOURLY_RATE
    except Exception:
        return HOURLY_RATE

def _dispatch() -> float:
    try:
        return float(db.get_setting("dispatch_fee", "") or -1)
    except Exception:
        return -1.0

def _tax_rate() -> float:
    """GST/HST rate from intake (default 5% GST)."""
    try:
        return float(db.get_setting("gst_rate", "") or 0) / 100 or TAX_RATE
    except Exception:
        return TAX_RATE

def _parts_markup() -> float:
    """Parts markup multiplier from intake (e.g. 25 -> 1.25)."""
    try:
        pct = float(db.get_setting("parts_markup_pct", "") or 0)
        return 1.0 + pct / 100.0
    except Exception:
        return 1.0

def _min_charge() -> float:
    try:
        return float(db.get_setting("min_job_charge", "") or 0)
    except Exception:
        return 0.0


HOURLY_RATE = 95.0
DISPATCH_FEE = 75.0
TAX_RATE = 0.05  # GST

# Base labor estimates per service type (hours), adjusted by complexity words.
BASE_LABOR_HOURS = {
    "plumbing": {"simple": 1.5, "moderate": 3.0, "complex": 5.0},
    "hvac": {"simple": 2.0, "moderate": 4.0, "complex": 6.0},
    "electrical": {"simple": 2.0, "moderate": 3.5, "complex": 5.0},
}

COMPLEX_WORDS = ("multiple", "complex", "old", "replace", "rewire", "reroute",
                 "panel", "furnace", "boiler", "whole", "extensive", "main")
SIMPLE_WORDS = ("quick", "simple", "small", "minor", "tighten", "filter", "switch")


def estimate_labor_hours(service_type: str, problem_description: str) -> float:
    """Estimate job duration from service type + complexity cues in the text."""
    base = BASE_LABOR_HOURS.get(service_type, {"simple": 2.0, "moderate": 3.0, "complex": 4.0})
    text = (problem_description or "").lower()
    complex_hits = sum(1 for w in COMPLEX_WORDS if w in text)
    simple_hits = sum(1 for w in SIMPLE_WORDS if w in text)
    if complex_hits > simple_hits:
        return base["complex"]
    if simple_hits > 0 and complex_hits == 0:
        return base["simple"]
    return base["moderate"]


def calculate_total_cost(service_type: str, problem_description: str,
                         parts_cost: float = 0.0) -> dict:
    """Full quote math: labor @ _rate(), marked-up parts, dispatch, tax."""
    rate = _rate()
    dispatch = _dispatch() if _dispatch() >= 0 else DISPATCH_FEE
    markup = _parts_markup()
    parts = round(parts_cost * markup, 2)   # parts margin from intake
    labor_hours = estimate_labor_hours(service_type, problem_description)
    labor_cost = round(labor_hours * rate, 2)
    subtotal = round(labor_cost + parts + dispatch, 2)
    if _min_charge() > 0 and subtotal < _min_charge():
        subtotal = round(_min_charge(), 2)
    tax_rate = _tax_rate()
    tax = round(subtotal * tax_rate, 2)
    return {
        "labor_hours": labor_hours,
        "labor_cost": labor_cost,
        "hourly_rate": rate,
        "parts_cost": round(parts, 2),
        "parts_markup_pct": round((markup - 1) * 100, 1),
        "dispatch_fee": dispatch,
        "subtotal": subtotal,
        "tax_rate": tax_rate,
        "tax": tax,
        "total_with_tax": round(subtotal + tax, 2),
    }


def generate_quote(job_id: int, parts_cost: float = 0.0,
                   part_ids: list | None = None,
                   quantities: list | None = None) -> dict:
    """Generate a quote for a job, informed by pricing history + parts catalog.

    part_ids: catalog part ids to include; each line's list price is frozen
    at quote time (quantities optional, default 1 each). Supplying parts
    overrides a manually-passed parts_cost.
    """
    job = db.get_job(job_id)
    if not job:
        raise ValueError(f"Job {job_id} not found")

    # Resolve catalog parts -> line items with frozen prices.
    # Priority: explicit part_ids (owner picker) > job_parts (tech's on-site
    # list) > manual parts_cost. Tech parts flow into the quote automatically.
    lines, parts_total = [], 0.0
    if part_ids:
        quantities = quantities or [1] * len(part_ids)
        catalog = db.get_parts_by_ids(part_ids)
        by_id = {p["id"]: p for p in catalog}
        for pid, qty in zip(part_ids, quantities):
            p = by_id.get(int(pid))
            if not p:
                continue
            qty = max(1, int(qty or 1))
            lines.append({**p, "_qty": qty})
            parts_total += float(p["list_price"]) * qty
    else:
        job_parts = db.get_job_parts(job_id)
        for jp in job_parts:
            lines.append({
                "id": jp.get("part_id"),
                "part_number": jp.get("part_number", ""),
                "description": jp.get("description", ""),
                "list_price": float(jp.get("unit_price") or 0),
                "_qty": max(1, int(jp.get("qty") or 1)),
            })
            parts_total += float(jp.get("unit_price") or 0) * max(1, int(jp.get("qty") or 1))
    effective_parts_cost = round(parts_total, 2) if (part_ids or job_parts) else parts_cost

    history = db.pricing_history(job.get("service_type") or "")
    costs = calculate_total_cost(
        job.get("service_type") or "unknown",
        job.get("problem_description") or "",
        effective_parts_cost,
    )

    quote_row = db.create_quote({
        "job_id": job_id,
        "labor_cost": costs["labor_cost"],
        "parts_cost": costs["parts_cost"],
        "dispatch_fee": costs["dispatch_fee"],
        "tax": costs["tax"],
        "total": costs["total_with_tax"],
        "status": "draft",
    })
    for line in lines:
        db.add_quote_line(quote_row["id"], line, qty=line["_qty"])
    db.update_job(job_id, {"quote_amount": costs["total_with_tax"]})

    quote_lines = db.get_quote_lines(quote_row["id"])
    return {
        "quote_id": quote_row["id"],
        "job_id": job_id,
        "customer_name": job.get("customer_name"),
        "service_type": job.get("service_type"),
        "urgency": job.get("urgency"),
        "breakdown": costs,
        "parts": quote_lines,
        "pricing_history": history,
        "status": "draft",
        "next_step": "Owner approval required before sending to customer",
    }


def set_quote_status(quote_id: int, status: str) -> dict:
    """Owner approval flow: draft -> approved -> sent, or rejected."""
    if status not in ("approved", "sent", "rejected", "draft"):
        raise ValueError(f"Invalid quote status: {status}")
    ok = db.update_quote_status(quote_id, status)
    quote = db.get_quote(quote_id)
    sms = {"sent": False, "error": "no customer phone"}
    if ok and quote:
        db.update_job(quote["job_id"], {"status": "quote_sent" if status == "sent"
                                        else "incoming"})
        if status == "sent":
            job = db.get_job(quote["job_id"])
            sms = send_quote_notice(
                (job or {}).get("customer_phone"), quote_id,
                float(quote.get("total") or 0),
                (job or {}).get("service_type") or "")
    return {"quote_id": quote_id, "status": status, "updated": ok,
            "quote": quote, "customer_sms": sms}
