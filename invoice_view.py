"""
Hermes - Invoice document rendering.

Builds a clean, print-ready HTML invoice from the joined invoice+job row,
with the quote breakdown as line items. The owner opens /invoices/{id}
in a browser and prints/saves as PDF (browser print-to-PDF, no extra deps).
"""

import html
import json
import os

# Business identity per client instance (env-configurable).
BUSINESS_NAME = os.getenv("BUSINESS_NAME", "Comox Valley Home Services")
BUSINESS_REGION = os.getenv("BUSINESS_REGION", "Comox Valley, BC")
BUSINESS_PHONE = os.getenv("BUSINESS_PHONE", "+1 (778) 909-4293")

def _gst_number() -> str:
    """Client's GST number: settings table (set by intake form) first,
    then env var, then empty (invoice omits the line if unknown)."""
    try:
        from db import db
        val = db.get_setting("gst_number", "")
        if val:
            return val
    except Exception:
        pass
    return os.getenv("GST_NUMBER", "") or ""

DISPATCH_FEE = 75.0
TAX_RATE = 0.05


def render_invoice_html(inv: dict) -> str:
    e = html.escape
    inv_id = inv.get("id", 0)
    total = float(inv.get("total") or 0)
    paid_amount = float(inv.get("paid_amount") or 0)
    paid = inv.get("status") == "paid"
    balance = max(total - paid_amount, 0.0)

    job_ref = inv.get("job_ref") or f"JOB-{inv.get('job_id')}"
    service = inv.get("service_type") or "Home service"
    created = (inv.get("created_at") or "")[:10]

    # Full itemized breakdown snapped at invoice time (JSONB string -> dict).
    bd = inv.get("breakdown") or {}
    if isinstance(bd, str):
        try:
            bd = json.loads(bd)
        except Exception:
            bd = {}

    def money(x) -> str:
        return f"${float(x or 0):,.2f}"

    labor = float(bd.get("labor_cost") or 0)
    dispatch = float(bd.get("dispatch_fee") or 0)
    parts = bd.get("parts") or []
    subtotal = float(bd.get("subtotal") or 0)
    tax = float(bd.get("tax") or 0)
    svc = bd.get("service_type") or service

    status_badge = "PAID" if paid else "SENT"

    # Build the line-item rows from the REAL breakdown.
    line_rows_list = []
    if labor or not (parts or dispatch):
        line_rows_list.append(
            f"<tr><td>Labour and service — {e(svc)}</td>"
            f"<td class='num'>{money(labor)}</td></tr>")
    for p in parts:
        desc = e(p.get("description") or "Part")
        qty = p.get("qty") or 1
        unit = float(p.get("unit_price") or 0)
        line_rows_list.append(
            f"<tr><td>{desc} × {qty} @ {money(unit)}</td>"
            f"<td class='num'>{money(p.get('line_total'))}</td></tr>")
    if dispatch:
        line_rows_list.append(
            f"<tr><td>Dispatch &amp; admin fee</td>"
            f"<td class='num'>{money(dispatch)}</td></tr>")
    line_rows = "\n".join(line_rows_list)

    if not subtotal:
        subtotal = round(total / 1.05, 2)
    if not tax:
        tax = round(total - subtotal, 2)
    tax_pct = round((tax / subtotal * 100) if subtotal else 5)

    # Build conditional rows as plain strings BEFORE the f-string template
    # (f-strings on Python 3.11 cannot nest double quotes in expressions).
    paid_row = (
        f"<tr><td>Amount paid</td><td class='num'>-{money(paid_amount)}</td></tr>"
        if paid_amount else "")
    balance_row = (
        f"<tr class='grand'><td>Balance</td><td class='num'>{money(balance)}</td></tr>"
        if not paid else "")
    payment_note = "" if paid else """
  <div class="paid-note">
    Payment can be arranged by phone at (778) 909-4293.
    Thank you for your business.
  </div>"""

    name = e(inv.get("customer_name") or "Customer")
    address = e(inv.get("customer_address") or "")
    phone = e(inv.get("customer_phone") or "")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Invoice #{inv_id} — {BUSINESS_NAME}</title>
<style>
  body {{ font-family: system-ui, sans-serif; color:#111; margin:0; padding:40px; }}
  .head {{ display:flex; justify-content:space-between; align-items:flex-start;
           border-bottom:2px solid #111; padding-bottom:16px; }}
  .co h1 {{ font-size:20px; margin:0; }}
  .co p {{ margin:2px 0; color:#444; font-size:13px; }}
  .doc-title {{ text-align:right; }}
  .doc-title h2 {{ font-size:26px; margin:0; }}
  .doc-title .badge {{ display:inline-block; margin-top:8px; padding:4px 14px;
    border-radius:999px; font-size:13px; font-weight:700; }}
  .badge.paid {{ background:#22c55e; color:#fff; }}
  .badge.sent {{ background:#3b82f6; color:#fff; }}
  .bill {{ display:flex; justify-content:space-between; margin:24px 0; }}
  .bill .to {{ font-size:14px; }}
  .bill .to b {{ display:block; margin-bottom:4px; }}
  table {{ width:100%; border-collapse:collapse; font-size:14px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid #ddd; text-align:left; }}
  th {{ background:#f4f4f4; }}
  .num {{ text-align:right; }}
  .total td {{ border-top:2px solid #111; font-weight:700; font-size:15px; }}
  .grand td {{ border-top:2px solid #111; font-weight:800; font-size:18px; }}
  .paid-note {{ margin-top:20px; padding:10px 14px; border-radius:8px;
    background:#f0fdf4; border:1px solid #86efac; font-size:14px; }}
  .foot {{ margin-top:40px; font-size:12px; color:#555; border-top:1px solid #ccc; padding-top:12px; }}
  @media print {{ body {{ padding:0; }} }}
</style>
</head>
<body>
  <div class="head">
    <div class="co">
      <h1>{BUSINESS_NAME}</h1>
      <p>{BUSINESS_REGION} &nbsp;•&nbsp; {BUSINESS_PHONE}</p>
      {f"<p>GST # {_gst_number()}</p>" if _gst_number() else ""}
    </div>
    <div class="doc-title">
      <h2>INVOICE</h2>
      <p>#{inv_id} &nbsp;•&nbsp; {created}</p>
      <span class="badge { 'paid' if paid else 'sent' }">{status_badge}</span>
    </div>
  </div>

  <div class="bill">
    <div class="to">
      <b>Bill to</b>
      {name}<br>
      {address}<br>
      {phone}
    </div>
    <div class="to">
      <b>Work order</b>
      {e(job_ref)}<br>
      {e(service.capitalize())}
    </div>
  </div>

  <table>
    <tr><th>Description</th><th class="num">Amount</th></tr>
    {line_rows}
    <tr class="total"><td>Subtotal</td><td class="num">{money(subtotal)}</td></tr>
    <tr><td>GST ({tax_pct}%)</td><td class="num">{money(tax)}</td></tr>
    <tr class="grand"><td>Total due</td><td class="num">{money(total)}</td></tr>
    {paid_row}
    {balance_row}
  </table>

  {payment_note}

  <div class="foot">
    Invoice #{inv_id} • {BUSINESS_NAME} • Questions? Call {BUSINESS_PHONE}
  </div>
</body>
</html>"""
