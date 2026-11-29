"""
Hermes - parts catalog importer.

Reads manufacturer price-list spreadsheets (public list prices) bundled in
parts_data/ and upserts them into the central `parts` table. Handles the
three distinct formats we seed from:

  - Canplas  : plumbing sundries  (part#, desc, list price ea)
  - Apollo   : copper press fittings (item#, desc, list/NA net price ea)
  - IPEX     : electrical conduit/fittings (P-Code, desc, list price per 100)

Run on the server (or any machine with the DB url) via `import_parts()`.
"""

import logging
import os
import re

from db import db

log = logging.getLogger("hermes.parts")

DATA_DIR = os.path.join(os.path.dirname(__file__), "parts_data")


# ---------------------------------------------------------------------------
# Parsers: each returns a list of dicts for parts upsert.
# ---------------------------------------------------------------------------
def _clean_num(value) -> float | None:
    """None-safe numeric extraction (handles '1,234.56', '=(...)', etc)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    m = re.search(r"[-+]?\d[\d,]*\.?\d*", text)
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_canplas(path: str) -> list:
    """Canplas plumbing sundries: [UPC, Product Number, Desc, List Price]."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    parts = []
    for row in ws.iter_rows(values_only=True):
        if not row or not row[2]:
            continue
        price = _clean_num(row[4])
        if price is None:
            continue
        parts.append({
            "part_number": str(row[2]).strip(),
            "description": str(row[3] or "").strip(),
            "category": "plumbing",
            "list_price": round(price, 2),
            "upc": str(row[1] or "").strip("=(\")\" "),
            "supplier": "Canplas",
            "unit": "ea",
        })
    return [p for p in parts if p["description"]]


def parse_apollo(path: str) -> list:
    """Apollo press copper fittings (CAD list price ea, col 21)."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = list(ws.iter_rows(values_only=True))
    parts = []
    for row in rows[5:]:  # skip title/header block
        if not row or not row[3]:
            continue
        item = str(row[3]).strip()
        desc = str(row[13] or "").strip() if len(row) > 13 else ""
        price = _clean_num(row[20]) if len(row) > 20 else None  # List Price Ea.
        if not item or not desc or price is None:
            continue
        parts.append({
            "part_number": item,
            "description": desc,
            "category": "fittings",
            "list_price": round(price, 2),
            "upc": str(row[18] or "") if len(row) > 18 else "",
            "supplier": "Apollo",
            "unit": "ea",
        })
    return parts


def parse_ipex(path: str, category: str = "electrical", unit: str = "ea") -> list:
    """IPEX electrical: [P-Code, UPC, Prod-Desc, List Price] — published per 100.

    The list price column is per 100 units ("All Prices are Per 100 Unless
    Otherwise Indicated"); we divide by 100 so the stored price is per unit,
    matching every other supplier in the catalog.
    """
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    parts = []
    for row in ws.iter_rows(values_only=True):
        if not row or not row[3]:
            continue
        code = str(row[3]).strip()
        desc = str(row[6] or "").strip() if len(row) > 6 else ""
        price = _clean_num(row[7]) if len(row) > 7 else None
        if not code or not desc or price is None:
            continue
        parts.append({
            "part_number": code,
            "description": desc,
            "category": category,
            "list_price": round(price / 100, 4),   # normalize per-100 -> each
            "upc": str(row[4] or "") if len(row) > 4 else "",
            "supplier": "IPEX",
            "unit": unit,
        })
    return parts


def parse_alltemp(path: str) -> list:
    """Acme (via ALLTEMP Canada) heating controls: catalog, desc, list price."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    parts = []
    for row in ws.iter_rows(values_only=True):
        if not row or len(row) < 4:
            continue
        cat = str(row[2] or "").strip()
        desc = " ".join(str(x or "").strip() for x in row[3:5]).strip()
        price = _clean_num(row[5]) if len(row) > 5 else None
        if not cat or not desc or price is None:
            continue
        parts.append({
            "part_number": cat,
            "description": desc[:160],
            "category": "hvac",
            "list_price": round(price, 2),
            "upc": "",
            "supplier": "Acme",
            "unit": "ea",
        })
    return parts


def parse_unico(path: str) -> list:
    """Unico HVAC price book flat file: part#, desc, list price."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    parts = []
    for row in ws.iter_rows(values_only=True):
        if not row or not row[0] or row[0] == "Part Number":
            continue
        pn = str(row[0]).strip()
        desc = str(row[1] or "").strip()
        price = _clean_num(row[5]) if len(row) > 5 else None
        if not pn or not desc or price is None:
            continue
        parts.append({
            "part_number": pn,
            "description": desc,
            "category": "hvac",
            "list_price": round(price, 2),
            "upc": "",
            "supplier": "Unico",
            "unit": "ea",
        })
    return parts


def parse_fieldcontrols(path: str) -> list:
    """Field Controls: sectioned MAP pricing (part#, model, desc, price)."""
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    parts = []
    for row in ws.iter_rows(values_only=True):
        if not row or len(row) < 4:
            continue
        first = str(row[0] or "").strip()
        if not first or first == "PART #":
            continue
        desc = str(row[2] or "").strip()
        price = _clean_num(row[3])
        if price is None:
            continue
        parts.append({
            "part_number": first,
            "description": desc[:160],
            "category": "hvac",
            "list_price": round(price, 2),
            "upc": "",
            "supplier": "Field Controls",
            "unit": "ea",
        })
    return parts


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def load_all() -> dict:
    """Import every bundled price list. Returns per-source row counts."""
    result = {"sources": {}, "total_upserted": 0}

    jobs = [
        ("Canplas plumbing sundries",  os.path.join(DATA_DIR, "canplas.xlsx"),  parse_canplas),
        ("Apollo copper press fittings", os.path.join(DATA_DIR, "apollo.xlsx"), parse_apollo),
        ("IPEX rigid conduit",        os.path.join(DATA_DIR, "ipex_conduit.xlsx"), parse_ipex),
        ("IPEX INEXO boxes",          os.path.join(DATA_DIR, "ipex_inexo.xlsx"), parse_ipex),
        ("Acme heating controls",     os.path.join(DATA_DIR, "alltemp.xlsx"),  parse_alltemp),
        ("Unico HVAC price book",     os.path.join(DATA_DIR, "unico.xlsx"),    parse_unico),
        ("Field Controls",            os.path.join(DATA_DIR, "fieldcontrols.xlsx"), parse_fieldcontrols),
    ]
    for name, path, parser in jobs:
        if not os.path.exists(path):
            log.warning("price list missing: %s", path)
            result["sources"][name] = {"skipped": "file missing"}
            continue
        try:
            parsed = parser(path)
            written = db.upsert_parts(parsed)
            result["sources"][name] = {"parsed": len(parsed), "upserted": written}
            result["total_upserted"] += written
        except Exception as exc:
            log.error("import %s failed: %s", name, exc)
            result["sources"][name] = {"error": str(exc)[:200]}

    result["stats"] = db.parts_stats()
    return result
