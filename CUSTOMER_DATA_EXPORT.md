# Owner Data Export — Feature Spec

**Status: BUILT** (Dec 2026) — implemented in `main.py` (`/api/export/data`,
`/api/export/status`, `_build_owner_export`) + two controls in `owner.html`'s
Money tab, gated to desktop viewports (`@media (min-width:701px)`).

**Goal:** Let a customer-owner download *all of their business data* to their own
office computer in one click, so the answer to "can I take my books to my
accountant?" is yes — without calling Full Circle.

**Where:** the owner app (`owner.html`), **Money** tab.

---

## What the button does

**Primary — "Download new since [date]"** (main button at the bottom of the
**Money** tab): downloads only what changed since the owner's last download.
The server remembers the customer's **last download timestamp** (a `settings`
row, `last_export_at`) and filters every record to `created_at > last_export_at`.
A weekly ritual produces a small zip of just that week's new receipts and
invoices — no repeat of old photos.

**Secondary — "Download full backup"** (a plain text link right under the main
button): downloads everything, always. This is the "hand it all to my
accountant once a year" escape hatch, and the recovery path if the owner loses
their local copy.

The button label shows the real cutoff date (e.g. "New since Dec 15"), so an
owner sees exactly what "new" means. Downloading is a *copy*; nothing is
deleted from the platform — state that in the helper text.

The `.zip` file is named like `RimRock-Plumbing-2026-12-22.zip` (full) or
`RimRock-Plumbing-new-since-2026-12-15.zip` (incremental).

Inside it, everything the owner — or their accountant — could want:

```
jobs.csv              jobs (customer, address, service, status, dates)
invoices.csv          invoices (number, total, GST, paid/unpaid, date)
receipts/             receipt photos the techs took
  receipt_1.jpg
  receipt_2.jpg
  ...
books.xlsx            the same workbook the Full Circle sync already builds
                      (Sales / Bills / GST / P&L sheets) — filled with their data
```

An accountant can open the CSVs in Excel, and `books.xlsx` gives them a
ready-made set of books with the GST split out.

### Incremental behaviour — the honest caveats

"New since last time" is a **timestamp cutoff**, not a true sync:

- Skip three weeks → one download grabs all three weeks. Correct, not a bug.
- Delete the local copy, re-download "new" → you get nothing (server thinks
  you already have it). Use "full backup" to recover.
- It's latest-state, not an audit trail — a corrected address shows the
  current value, not a diff. Fine for bookkeeping; worth knowing.

### What the "marker" is NOT

Do **not** reuse the receipt `status` field (`new` → `processed`) for this.
That flag means "already pulled by Full Circle's own bookkeeping sync," and
it's flipped by `sync_books.py`. The customer-download watermark must be a
separate timestamp (`last_export_at`) so the two never fight over the same
value.

---

## One new endpoint

`GET /api/export/data?mode=new|full`  (owner session only — 401 otherwise)

What it does, in order:

1. Resolve the cutoff. `mode=full` → no cutoff. `mode=new` → read the customer's
   `last_export_at` setting; default to "no cutoff" (behave like full) when
   there's no prior download yet, so a first-time owner never gets an empty zip.
2. Pull jobs since the cutoff (`db.list_jobs(limit=10000)` then filter in
   Python, or add a `since` param — one line, `created_at` already exists).
3. Pull invoices joined with jobs (`db.paid_invoices_since()` + `db.overdue_invoices()`
   to include unpaid ones) and filter by the same cutoff.
4. Pull receipt photos (`db.list_receipts()` + `db.get_receipt_image(id)` for
   each; add a `since` param to `list_receipts`, which already orders by
   `created_at`).
5. Build two CSVs in memory (Python `csv` + `io.StringIO` — no new dependency).
6. Build `books.xlsx` by reusing the exact sheet logic in `sync_books.py` /
   `bill_scan.py` — for a `new` download the workbook reflects the window only.
7. If `mode=new`, write the current time back to `last_export_at`
   (`db.set_setting("last_export_at", now)` — exists). Do this **after** the
   zip succeeds, so a broken download doesn't burn the watermark.
8. Zip everything in memory (`zipfile` + `io.BytesIO` — stdlib) and return it
   with `Content-Disposition: attachment`.

**Reused, no new work:**
- `db.list_jobs`, `db.paid_invoices_since`, `db.overdue_invoices`,
  `db.list_receipts`, `db.get_receipt_image`, `db.set_setting` — all exist.
- The Sales/Bills/GST/P&L sheet layout — already in `sync_books.py` /
  `bill_scan.py` / `FullCircle_Accounting_spec.json`.

**New work:**
- The endpoint itself (~120 lines, incl. the `since` filtering).
- Two controls in `owner.html` Money tab (~20 lines): the primary button
  ("New since [date]") + a plain "Download full backup" link beneath it.
- Generate `books.xlsx` from a data object instead of a file path
  (already parameterised in `sync_books.py` — sheets are built in memory).

---

## Scope decisions to make (before building)

1. **Receipts or not.** Receipt photos are the bulky part of the zip. Always
   include them, or offer a "books only (no photos)" second button? *(Recommend:
   always include — owners want the pictures as proof for the accountant.)*

2. **Frequency / size.** A busy shop could have hundreds of receipts. A zip of a
   few hundred photos is fine (a few dozen MB). No special handling needed yet;
   revisit only if someone hits a limit.

3. **Deletion after download.** The export is a copy — nothing is deleted from
   the platform. State this in the button's helper text so owners know
   downloading ≠ removing.

4. **Tenant safety.** Under option 1 (one instance per customer) this is
   naturally isolated — the endpoint only ever sees that customer's database.
   No extra work. If you later go multi-tenant on one server, the endpoint must
   filter by the logged-in account (the same `WHERE` a tenant column would add
   everywhere else — a non-issue today).

---

## Effort

Small and self-contained. No new dependencies (Python stdlib `csv`, `zipfile`,
`io`; `openpyxl` is already installed for `sync_books.py`). Roughly 1–2 focused
work sessions end to end, including testing the download by hand.

---

## Acceptance check

- Log in as owner → Money tab → main button reads "Download new since [date]"
  with a real cutoff date, and a "Download full backup" link sits beneath it.
- **First download** (no prior `last_export_at`): "new" behaves like full — a
  complete zip, no empty-file surprise.
- **Second download** with one new receipt added since: the "new" zip contains
  only that receipt (and any new invoices/jobs), not the earlier ones.
- Delete local copies, click "full backup": complete zip again.
- Unzip on a normal Windows/Office machine:
  - `jobs.csv` and `invoices.csv` open in Excel cleanly.
  - `receipts/` contains the photos in scope.
  - `books.xlsx` opens with Sales, Bills, GST, P&L populated and formulas intact.
- A non-owner (no session / wrong password) gets a 401, not the data.
- A failed/broken download does **not** advance `last_export_at` (re-running
  "new" gets the same data, not nothing).
