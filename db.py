"""
Hermes - Database layer (PostgreSQL).

The database is the central hub (see home-services-agents-explained.md Part 3):
every agent reads and writes here. This module owns the connection, schema,
and the simple CRUD helpers the agents use.
"""

import json
import logging
import os
from datetime import datetime, timezone, timedelta

import psycopg
from psycopg.rows import dict_row

log = logging.getLogger("hermes.db")

DATABASE_URL = os.getenv("DATABASE_URL", "")

# Tables created in dependency order (jobs first, then quoting/scheduling/billing).
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id              SERIAL PRIMARY KEY,
    job_ref         TEXT UNIQUE NOT NULL,
    customer_name   TEXT,
    customer_phone  TEXT,
    customer_address TEXT,
    service_type    TEXT,
    urgency         TEXT,
    problem_description TEXT,
    status          TEXT NOT NULL DEFAULT 'incoming',
    source          TEXT NOT NULL DEFAULT 'phone',
    quote_amount    NUMERIC(10,2),
    quote_doc_path  TEXT,
    appointment_at  TIMESTAMPTZ,
    technician_id   INTEGER,
    invoice_id      INTEGER,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS quotes (
    id          SERIAL PRIMARY KEY,
    job_id      INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    labor_cost  NUMERIC(10,2) NOT NULL DEFAULT 0,
    parts_cost  NUMERIC(10,2) NOT NULL DEFAULT 0,
    dispatch_fee NUMERIC(10,2) NOT NULL DEFAULT 0,
    tax         NUMERIC(10,2) NOT NULL DEFAULT 0,
    total       NUMERIC(10,2) NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'draft',   -- draft | approved | sent | rejected
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS technicians (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL,
    specialties  TEXT[] NOT NULL DEFAULT '{}',
    phone        TEXT,
    max_jobs_per_day INTEGER NOT NULL DEFAULT 3,
    is_active    BOOLEAN NOT NULL DEFAULT TRUE,
    pin          TEXT NOT NULL DEFAULT '000000',
    skills       JSONB NOT NULL DEFAULT '{}'   -- per-specialty level 1-5, e.g. {"plumbing": 3}
);

-- live DBs already have technicians without `pin`; add if missing
ALTER TABLE technicians ADD COLUMN IF NOT EXISTS pin TEXT NOT NULL DEFAULT '000000';
ALTER TABLE technicians ADD COLUMN IF NOT EXISTS skills JSONB NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS client_intake (
    id           SERIAL PRIMARY KEY,
    payload      JSONB NOT NULL,               -- the filled questionnaire
    status       TEXT NOT NULL DEFAULT 'draft',-- draft | applied
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    applied_at   TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS settings (
    key          TEXT PRIMARY KEY,
    value        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS time_entries (
    id           SERIAL PRIMARY KEY,
    technician_id INTEGER NOT NULL REFERENCES technicians(id),
    job_id       INTEGER REFERENCES jobs(id),
    kind         TEXT NOT NULL,            -- shift_start | shift_end | job_start | job_end
    at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    note         TEXT
);

CREATE TABLE IF NOT EXISTS appointments (
    id           SERIAL PRIMARY KEY,
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    technician_id INTEGER REFERENCES technicians(id),
    scheduled_at TIMESTAMPTZ NOT NULL,
    status       TEXT NOT NULL DEFAULT 'scheduled',  -- scheduled | in_progress | done | cancelled
    customer_address TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- live DBs already have appointments without `reminder_sent_at`; add if missing
ALTER TABLE appointments ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS invoices (
    id           SERIAL PRIMARY KEY,
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    total        NUMERIC(10,2) NOT NULL,
    status       TEXT NOT NULL DEFAULT 'sent',       -- sent | paid | overdue
    paid_amount  NUMERIC(10,2) NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at      TIMESTAMPTZ,
    view_token   TEXT NOT NULL DEFAULT '',
    breakdown    JSONB NOT NULL DEFAULT '{}'        -- full itemized charges snapshot
);

-- live DBs already have invoices without `view_token`; add if missing
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS view_token TEXT NOT NULL DEFAULT '';
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS breakdown JSONB NOT NULL DEFAULT '{}';

-- Tombstone for conversations the owner deleted, so the ElevenLabs sync never
-- re-imports them (job_ref survives the jobs row itself).
CREATE TABLE IF NOT EXISTS deleted_refs (
    job_ref    TEXT PRIMARY KEY,
    deleted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS parts (
    id           SERIAL PRIMARY KEY,
    part_number  TEXT NOT NULL,
    description  TEXT NOT NULL,
    category     TEXT NOT NULL DEFAULT 'plumbing', -- plumbing | electrical | hvac | fittings
    list_price   NUMERIC(10,2) NOT NULL,
    upc          TEXT,
    supplier     TEXT NOT NULL,
    unit         TEXT NOT NULL DEFAULT 'ea',        -- ea | per_100 | per_1000
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (supplier, part_number)
);

CREATE TABLE IF NOT EXISTS quote_lines (
    id           SERIAL PRIMARY KEY,
    quote_id     INTEGER NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
    part_id      INTEGER REFERENCES parts(id),
    part_number  TEXT,
    description  TEXT,
    qty          INTEGER NOT NULL DEFAULT 1,
    unit_price   NUMERIC(10,2) NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS job_parts (
    id           SERIAL PRIMARY KEY,
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    part_id      INTEGER REFERENCES parts(id),
    part_number  TEXT,
    description  TEXT,
    qty          INTEGER NOT NULL DEFAULT 1,
    unit_price   NUMERIC(10,2) NOT NULL DEFAULT 0,
    added_by     TEXT NOT NULL DEFAULT 'tech',   -- tech | owner
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS receipts (
    id           SERIAL PRIMARY KEY,
    technician_id INTEGER REFERENCES technicians(id),
    job_id       INTEGER REFERENCES jobs(id),
    filename     TEXT,
    content_type TEXT,
    image        BYTEA,                          -- the photo itself
    vendor       TEXT,
    amount       NUMERIC(10,2),
    status       TEXT NOT NULL DEFAULT 'new',     -- new | processed
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


class Database:
    """Thin wrapper over a psycopg connection pool."""

    def __init__(self, url: str = ""):
        self.url = url or DATABASE_URL
        self.available = bool(self.url)

    def connect(self):
        return psycopg.connect(self.url, row_factory=dict_row)

    def init_schema(self):
        if not self.available:
            log.warning("No DATABASE_URL set — skipping schema init")
            return False
        try:
            with self.connect() as conn:
                conn.execute(SCHEMA_SQL)
            log.info("Database schema ready")
            return True
        except Exception as exc:
            log.error("Schema init failed: %s", exc)
            return False

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def create_job(self, job: dict) -> dict:
        if not self.available:
            log.info("(no DB) job: %s", job.get("job_ref"))
            return {"job_id": 0, "status": "no_db", "note": "DATABASE_URL not set"}

        job_ref = job.get("job_ref") or f"JOB-{int(datetime.now().timestamp())}"
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO jobs (job_ref, customer_name, customer_phone,
                                  customer_address, service_type, urgency,
                                  problem_description, status, source)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (job_ref) DO NOTHING
                RETURNING id, job_ref, status, created_at
                """,
                (
                    job_ref,
                    job.get("customer_name"),
                    job.get("customer_phone"),
                    job.get("customer_address"),
                    job.get("service_type"),
                    job.get("urgency"),
                    job.get("problem_description"),
                    job.get("status", "incoming"),
                    job.get("source", "phone"),
                ),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT id, job_ref, status, created_at FROM jobs WHERE job_ref = %s",
                (job_ref,),
            ).fetchone()
        log.info("Job created: %s (%s) service=%s urgency=%s",
                 row["job_ref"], row["id"], job.get("service_type"), job.get("urgency"))
        return dict(row)

    def list_jobs(self, limit: int = 50, status: str = "") -> list:
        if not self.available:
            return []
        sql = """
            SELECT j.*, t.name AS technician_name
            FROM jobs j
            LEFT JOIN technicians t ON t.id = j.technician_id
        """
        params = []
        if status:
            sql += " WHERE j.status = %s"
            params.append(status)
        sql += " ORDER BY j.created_at DESC LIMIT %s"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._serialize(r) for r in rows]

    def ops_snapshot(self) -> dict:
        """Owner's live company snapshot: every tech's shift status, current
        job, today's and tomorrow's schedule, plus unassigned leads."""
        today = datetime.now().date()
        tomorrow = today + timedelta(days=1)
        techs = self.list_technicians()
        out = []
        for t in techs:
            summary = self.day_summary(t["id"], today.isoformat())
            open_job = self.open_job_for_technician(t["id"])
            open_job_row = None
            if open_job:
                open_job_row = self.get_job(open_job["job_id"])
            today_jobs = self.jobs_on_date(t["id"], today)
            tomorrow_jobs = self.jobs_on_date(t["id"], tomorrow)
            out.append({
                "id": t["id"], "name": t["name"],
                "specialties": t.get("specialties", []),
                "phone": t.get("phone", ""),
                "shift_status": summary["shift_status"],
                "shift_minutes": summary.get("shift_minutes", 0),
                "open_job": open_job_row,
                "today_jobs": today_jobs,
                "tomorrow_jobs": tomorrow_jobs,
            })
        unassigned = self.jobs_without_tech()
        return {"date": today.isoformat(), "tomorrow": tomorrow.isoformat(),
                "techs": out, "unassigned": unassigned}

    def jobs_on_date(self, tech_id: int, day) -> list:
        """Jobs assigned to a tech with an appointment on the given date."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT j.* FROM jobs j
                WHERE j.technician_id = %s
                  AND j.appointment_at::date = %s
                ORDER BY j.appointment_at
                """,
                (tech_id, day.isoformat()),
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def jobs_without_tech(self) -> list:
        """Leads not yet assigned to a technician (incoming/quote_sent)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE technician_id IS NULL
                  AND status IN ('incoming', 'quote_sent', 'scheduled')
                ORDER BY created_at DESC
                LIMIT 20
                """
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def get_job(self, job_id: int) -> dict | None:
        if not self.available:
            return {}
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()
        return self._serialize(row) if row else {}

    def update_job(self, job_id: int, fields: dict) -> bool:
        if not self.available or not fields:
            return False
        cols = ", ".join(f"{k} = %s" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self.connect() as conn:
            cur = conn.execute(
                f"UPDATE jobs SET {cols}, updated_at = now() WHERE id = %s", vals)
            return cur.rowcount > 0

    @staticmethod
    def _serialize(row: dict) -> dict:
        d = dict(row)
        for k, v in d.items():
            if isinstance(v, datetime):
                d[k] = v.isoformat()
        return d

    # ------------------------------------------------------------------
    # Quotes
    # ------------------------------------------------------------------
    def create_quote(self, quote: dict) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO quotes (job_id, labor_cost, parts_cost, dispatch_fee,
                                    tax, total, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id, job_id, total, status, created_at
                """,
                (
                    quote["job_id"],
                    quote.get("labor_cost", 0),
                    quote.get("parts_cost", 0),
                    quote.get("dispatch_fee", 0),
                    quote.get("tax", 0),
                    quote.get("total", 0),
                    quote.get("status", "draft"),
                ),
            ).fetchone()
        return self._serialize(row)

    def get_quote(self, quote_id: int) -> dict:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM quotes WHERE id = %s", (quote_id,)).fetchone()
        return self._serialize(row) if row else {}

    def get_quotes_for_job(self, job_id: int) -> list:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM quotes WHERE job_id = %s ORDER BY created_at DESC", (job_id,)
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def update_quote_status(self, quote_id: int, status: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("UPDATE quotes SET status = %s WHERE id = %s",
                               (status, quote_id))
            return cur.rowcount > 0

    def pricing_history(self, service_type: str) -> dict:
        """Average/min/max totals for completed jobs of a service type."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT quote_amount FROM jobs
                WHERE service_type = %s AND status = 'completed' AND quote_amount IS NOT NULL
                """,
                (service_type,),
            ).fetchall()
        amounts = [float(r["quote_amount"]) for r in rows]
        if not amounts:
            return {"avg": None, "min": None, "max": None, "samples": 0}
        return {"avg": sum(amounts) / len(amounts),
                "min": min(amounts), "max": max(amounts), "samples": len(amounts)}

    # ------------------------------------------------------------------
    # Technicians
    # ------------------------------------------------------------------
    def list_technicians(self, service_type: str = "") -> list:
        with self.connect() as conn:
            if service_type:
                rows = conn.execute(
                    "SELECT * FROM technicians WHERE is_active = TRUE AND %s = ANY(specialties)",
                    (service_type,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM technicians WHERE is_active = TRUE").fetchall()
        return [self._serialize(r) for r in rows]

    def create_technician(self, tech: dict) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO technicians (name, specialties, phone, max_jobs_per_day,
                                         pin, skills)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, name, specialties, phone, pin, skills
                """,
                (tech["name"], tech.get("specialties", []),
                 tech.get("phone"), tech.get("max_jobs_per_day", 3),
                 tech.get("pin", "000000"),
                 json.dumps(tech.get("skills", {}))),
            ).fetchone()
        result = self._serialize(row)
        result["skills"] = row["skills"]
        return result

    # ------------------------------------------------------------------
    # Client intake (onboarding questionnaire -> auto-import)
    # ------------------------------------------------------------------
    def save_intake(self, payload: dict) -> dict:
        """Store a filled questionnaire as a draft (first row only per DB)."""
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT id FROM client_intake ORDER BY id LIMIT 1").fetchone()
            if existing:
                row = conn.execute(
                    """
                    UPDATE client_intake
                    SET payload = %s, status = 'draft', created_at = now()
                    WHERE id = %s
                    RETURNING id, status, created_at
                    """,
                    (json.dumps(payload), existing["id"]),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    INSERT INTO client_intake (payload) VALUES (%s)
                    RETURNING id, status, created_at
                    """,
                    (json.dumps(payload),),
                ).fetchone()
        return self._serialize(row)

    def get_intake(self) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM client_intake ORDER BY id LIMIT 1").fetchone()
        if not row:
            return None
        d = self._serialize(row)
        d["payload"] = row["payload"]
        return d

    def mark_intake_applied(self, intake_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE client_intake SET status = 'applied', applied_at = now() "
                "WHERE id = %s", (intake_id,))
            return cur.rowcount > 0

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """, (key, value))

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = %s", (key,)).fetchone()
        return row["value"] if row else default

    def count_technician_appointments(self, technician_id: int, on_date: str) -> int:
        """How many appointments a technician already has on a date (yyyy-mm-dd)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM appointments
                WHERE technician_id = %s
                  AND scheduled_at::date = %s::date
                  AND status != 'cancelled'
                """,
                (technician_id, on_date),
            ).fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # Appointments
    # ------------------------------------------------------------------
    def create_appointment(self, appt: dict) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO appointments (job_id, technician_id, scheduled_at,
                                          customer_address, status)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, job_id, technician_id, scheduled_at, status
                """,
                (appt["job_id"], appt.get("technician_id"),
                 appt["scheduled_at"], appt.get("customer_address"),
                 appt.get("status", "scheduled")),
            ).fetchone()
        return self._serialize(row)

    def list_appointments(self, job_id: int = 0, technician_id: int = 0) -> list:
        with self.connect() as conn:
            sql = "SELECT * FROM appointments"
            params = []
            clauses = []
            if job_id:
                clauses.append("job_id = %s")
                params.append(job_id)
            if technician_id:
                clauses.append("technician_id = %s")
                params.append(technician_id)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY scheduled_at"
            rows = conn.execute(sql, params).fetchall()
        return [self._serialize(r) for r in rows]

    def update_appointment(self, appointment_id: int, technician_id: int) -> bool:
        """Swap the tech on an existing appointment (owner reassign)."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE appointments SET technician_id = %s WHERE id = %s",
                (technician_id, appointment_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Invoices / Payments
    # ------------------------------------------------------------------
    def create_invoice(self, job_id: int, total: float, status: str = "sent",
                       breakdown: dict | None = None) -> dict:
        import secrets as _sec
        token = _sec.token_urlsafe(16)
        import json as _json
        bd = _json.dumps(breakdown or {})
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO invoices (job_id, total, status, view_token, breakdown)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING id, job_id, total, status, created_at, view_token, breakdown
                """,
                (job_id, total, status, token, bd),
            ).fetchone()
        return self._serialize(row)

    def get_invoice(self, invoice_id: int) -> dict:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM invoices WHERE id = %s", (invoice_id,)).fetchone()
        return self._serialize(row) if row else {}

    def get_invoice_for_job(self, job_id: int) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM invoices WHERE job_id = %s ORDER BY created_at DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        return self._serialize(row) if row else {}

    def get_invoice_with_job(self, invoice_id: int) -> dict:
        """Invoice joined with its job (customer, service, address)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT i.*, j.customer_name, j.customer_phone, j.customer_address,
                       j.service_type, j.urgency, j.problem_description,
                       j.quote_amount
                FROM invoices i JOIN jobs j ON j.id = i.job_id
                WHERE i.id = %s
                """,
                (invoice_id,),
            ).fetchone()
        return self._serialize(row) if row else {}

    def mark_invoice_paid(self, invoice_id: int, amount: float) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE invoices SET status = 'paid', paid_amount = %s,
                                    paid_at = now() WHERE id = %s
                """,
                (amount, invoice_id),
            )
            return cur.rowcount > 0

    def overdue_invoices(self, days: int = 3) -> list:
        with self.connect() as conn:
            rows = conn.execute(
                    """
                    SELECT * FROM invoices
                    WHERE status = 'sent' AND created_at < now() - make_interval(days => %s)
                    """,
                    (days,),
                ).fetchall()
        return [self._serialize(r) for r in rows]

    def paid_invoices_since(self, since: str = "") -> list:
        """Paid invoices joined with their job (for the accounting sync)."""
        sql = """
            SELECT i.id AS invoice_id, i.total, i.paid_amount, i.paid_at,
                   i.created_at, j.customer_name, j.service_type, j.job_ref
            FROM invoices i JOIN jobs j ON j.id = i.job_id
            WHERE i.status = 'paid'
        """
        params = []
        if since:
            # tolerate unencoded '+' (urllib sends raw + in query strings)
            since = since.replace(" ", "+")
            sql += " AND i.paid_at > %s"
            params.append(since)
        sql += " ORDER BY i.paid_at"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._serialize(r) for r in rows]

    def list_invoices_all(self) -> list:
        """Every invoice joined with its job (for the owner data export)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT i.id AS invoice_id, i.total, i.status, i.paid_amount,
                       i.paid_at, i.created_at, j.customer_name, j.service_type,
                       j.job_ref, j.customer_address, j.customer_phone
                FROM invoices i JOIN jobs j ON j.id = i.job_id
                ORDER BY i.created_at
                """,
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def delete_jobs(self, ids: list) -> int:
        """Delete jobs by id. Children that lack ON DELETE CASCADE
        (time_entries, receipts) are removed first, then the job. Tombstones
        the deleted job_ref so the ElevenLabs sync won't re-import them."""
        if not ids:
            return 0
        with self.connect() as conn:
            # remember the refs we're about to remove (ElevenLabs re-import guard)
            rows = conn.execute(
                "SELECT job_ref FROM jobs WHERE id = ANY(%s::int[])", (ids,)
            ).fetchall()
            tombstones = [r["job_ref"] for r in rows if (r["job_ref"] or "")
                          .startswith(("conv_", "CA", "JOB-"))]
            for ref in tombstones:
                conn.execute(
                    "INSERT INTO deleted_refs (job_ref) VALUES (%s) "
                    "ON CONFLICT (job_ref) DO NOTHING", (ref,))
            # these two tables reference jobs WITHOUT cascade — clear them first
            conn.execute("DELETE FROM time_entries WHERE job_id = ANY(%s::int[])", (ids,))
            conn.execute("DELETE FROM receipts WHERE job_id = ANY(%s::int[])", (ids,))
            cur = conn.execute("DELETE FROM jobs WHERE id = ANY(%s::int[])", (ids,))
            return cur.rowcount

    def is_deleted_ref(self, job_ref: str) -> bool:
        """True if this job_ref was previously deleted (sync should skip it)."""
        if not job_ref:
            return False
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM deleted_refs WHERE job_ref = %s", (job_ref,)
            ).fetchone()
        return row is not None
    # Parts catalog (pricing data imported from manufacturers)
    # ------------------------------------------------------------------
    def upsert_part(self, part: dict) -> dict:
        """Insert a part or update its price on conflict (supplier, part_number)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO parts (part_number, description, category,
                                   list_price, upc, supplier, unit)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (supplier, part_number) DO UPDATE SET
                    description = EXCLUDED.description,
                    category = EXCLUDED.category,
                    list_price = EXCLUDED.list_price,
                    upc = EXCLUDED.upc,
                    unit = EXCLUDED.unit,
                    updated_at = now()
                RETURNING id, part_number, description, list_price, supplier
                """,
                (
                    part.get("part_number"),
                    part.get("description"),
                    part.get("category", "plumbing"),
                    part.get("list_price"),
                    part.get("upc"),
                    part.get("supplier"),
                    part.get("unit", "ea"),
                ),
            ).fetchone()
        return dict(row)

    def upsert_parts(self, parts: list) -> int:
        """Bulk upsert in one connection (fast path for 1000s of rows)."""
        if not parts:
            return 0
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO parts (part_number, description, category,
                                       list_price, upc, supplier, unit)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (supplier, part_number) DO UPDATE SET
                        description = EXCLUDED.description,
                        category = EXCLUDED.category,
                        list_price = EXCLUDED.list_price,
                        upc = EXCLUDED.upc,
                        unit = EXCLUDED.unit,
                        updated_at = now()
                    """,
                    [
                        (
                            p.get("part_number", ""),
                            p.get("description", ""),
                            p.get("category", "plumbing"),
                            p.get("list_price", 0),
                            p.get("upc"),
                            p.get("supplier", ""),
                            p.get("unit", "ea"),
                        )
                        for p in parts
                    ],
                )
        return len(parts)

    def search_parts(self, query: str = "", category: str = "",
                     limit: int = 20) -> list:
        """Search the parts catalog by description or part number."""
        sql = "SELECT * FROM parts"
        where, params = [], []
        if query.strip():
            where.append("(description ILIKE %s OR part_number ILIKE %s)")
            like = f"%{query.strip()}%"
            params += [like, like]
        if category.strip():
            where.append("category = %s")
            params.append(category)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY description LIMIT %s"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._serialize(r) for r in rows]

    def parts_stats(self) -> dict:
        """Count of catalog parts by category + total."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM parts GROUP BY category"
            ).fetchall()
        by_cat = {r["category"]: r["n"] for r in rows}
        total = sum(by_cat.values())
        return {"by_category": by_cat, "total": total}

    def get_parts_by_ids(self, part_ids: list) -> list:
        """Fetch catalog rows for the given part ids."""
        if not part_ids:
            return []
        with self.connect() as conn:
            ids = [int(i) for i in part_ids if str(i).strip().isdigit()]
            if not ids:
                return []
            rows = conn.execute(
                "SELECT * FROM parts WHERE id = ANY(%s)", (ids,)
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def add_quote_line(self, quote_id: int, part: dict, qty: int = 1) -> dict:
        """Record a quoted part line (price frozen at quote time)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO quote_lines (quote_id, part_id, part_number,
                                         description, qty, unit_price)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id, part_number, description, qty, unit_price
                """,
                (
                    quote_id,
                    part.get("id"),
                    part.get("part_number", ""),
                    part.get("description", ""),
                    qty,
                    part.get("list_price", 0),
                ),
            ).fetchone()
        return self._serialize(row)

    def get_quote_lines(self, quote_id: int) -> list:
        """Line items on a quote (parts with frozen prices)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM quote_lines WHERE quote_id = %s ORDER BY id",
                (quote_id,),
            ).fetchall()
        return [self._serialize(r) for r in rows]

    # ------------------------------------------------------------------
    # Job parts (tech adds parts on site; quote picks them up)
    # ------------------------------------------------------------------
    def add_job_part(self, job_id: int, part: dict, qty: int = 1,
                     added_by: str = "tech") -> dict:
        """Attach a catalog part to a job (tech's on-site parts list)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO job_parts (job_id, part_id, part_number,
                                       description, qty, unit_price, added_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id, job_id, part_id, part_number, description, qty, unit_price
                """,
                (job_id, part.get("id"), part.get("part_number", ""),
                 part.get("description", ""), qty, part.get("list_price", 0),
                 added_by),
            ).fetchone()
        return self._serialize(row)

    def get_job_parts(self, job_id: int) -> list:
        """Parts attached to a job (tech's list, feeds the quote)."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_parts WHERE job_id = %s ORDER BY id",
                (job_id,),
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def remove_job_part(self, job_part_id: int) -> int:
        with self.connect() as conn:
            cur = conn.execute("DELETE FROM job_parts WHERE id = %s", (job_part_id,))
            return cur.rowcount

    def job_parts_total(self, job_id: int) -> float:
        """Sum of the job's attached parts (list prices × qty)."""
        parts = self.get_job_parts(job_id)
        return round(sum(float(p["unit_price"]) * int(p["qty"]) for p in parts), 2)

    # ------------------------------------------------------------------
    # Receipts (tech photographs supplier bills on the job)
    # ------------------------------------------------------------------
    def add_receipt(self, tech_id: int, job_id: int | None, filename: str,
                    content_type: str, image: bytes, vendor: str = "",
                    amount: float | None = None) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO receipts (technician_id, job_id, filename,
                                      content_type, image, vendor, amount)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id, technician_id, job_id, filename, vendor, amount, status, created_at
                """,
                (tech_id, job_id, filename, content_type, image, vendor, amount),
            ).fetchone()
        return self._serialize(row)

    def list_receipts(self, status: str = "", limit: int = 50) -> list:
        """Receipt metadata (no image bytes) for the owner + sync script."""
        with self.connect() as conn:
            sql = ("SELECT id, technician_id, job_id, filename, vendor, amount, "
                   "status, created_at FROM receipts")
            params = []
            if status:
                sql += " WHERE status = %s"
                params.append(status)
            sql += " ORDER BY created_at DESC LIMIT %s"
            params.append(limit)
            rows = conn.execute(sql, params).fetchall()
        return [self._serialize(r) for r in rows]

    def get_receipt_image(self, receipt_id: int) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT id, filename, content_type, image FROM receipts WHERE id = %s",
                (receipt_id,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["image"] = bytes(d["image"]) if d.get("image") else b""
        return d

    def mark_receipt_processed(self, receipt_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE receipts SET status = 'processed' WHERE id = %s",
                (receipt_id,),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Appointment reminders (day-before SMS)
    # ------------------------------------------------------------------
    def appointments_due_reminder(self, window_h: float = 24) -> list:
        """Appointments happening in ~24-48h that haven't had a reminder yet.

        Window: scheduled_at between now+h and now+(h+24), status scheduled,
        a customer phone on file, and reminder_sent_at still empty. Joins the
        job for the customer's name/phone and the tech for the booking.
        A 24h-wide window suits a once-daily cron: every appointment 1-2 days
        out is caught on the nightly pass.
        """
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.scheduled_at, j.customer_phone, j.customer_name,
                       t.name AS tech_name
                FROM appointments a
                JOIN jobs j ON j.id = a.job_id
                LEFT JOIN technicians t ON t.id = a.technician_id
                WHERE a.status = 'scheduled'
                  AND a.reminder_sent_at IS NULL
                  AND j.customer_phone IS NOT NULL
                  AND j.customer_phone <> ''
                  AND a.scheduled_at > now() + make_interval(hours => %s)
                  AND a.scheduled_at <= now() + make_interval(hours => %s)
                ORDER BY a.scheduled_at
                """,
                (window_h, window_h + 24),
            ).fetchall()
        return [self._serialize(r) for r in rows]
    def mark_appointment_reminded(self, appointment_id: int) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE appointments SET reminder_sent_at = now() WHERE id = %s",
                (appointment_id,),
            )
            return cur.rowcount > 0
    # Technician app (time tracking)
    # ------------------------------------------------------------------
    def get_technician(self, tech_id: int) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM technicians WHERE id = %s", (tech_id,)
            ).fetchone()
        return self._serialize(row) if row else None

    def set_technician_active(self, tech_id: int, active: bool) -> bool:
        """Mark a tech active or inactive (sick day / leave)."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE technicians SET is_active = %s WHERE id = %s",
                (active, tech_id),
            )
            return cur.rowcount > 0

    def list_all_technicians(self) -> list:
        """All techs (active and inactive) — owner roster view."""
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM technicians ORDER BY is_active DESC, id").fetchall()
        return [self._serialize(r) for r in rows]

    def get_technician_by_pin(self, pin: str) -> dict | None:
        """Find an active technician by their sign-in PIN."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM technicians WHERE pin = %s AND is_active = TRUE",
                (pin,),
            ).fetchone()
        return self._serialize(row) if row else None

    def set_technician_pin(self, tech_id: int, pin: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute("UPDATE technicians SET pin = %s WHERE id = %s",
                               (pin, tech_id))
            return cur.rowcount > 0

    def add_time_entry(self, tech_id: int, kind: str,
                       job_id: int | None = None, note: str = "") -> dict:
        """Record shift/job clock-in or clock-out."""
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO time_entries (technician_id, job_id, kind, at, note)
                VALUES (%s, %s, %s, now(), %s)
                RETURNING id, technician_id, job_id, kind, at
                """,
                (tech_id, job_id, kind, note or None),
            ).fetchone()
        return self._serialize(row)

    def last_open_entry(self, tech_id: int, kind: str) -> dict | None:
        """Most recent entry of a kind for a tech (unclosed shift/job)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM time_entries
                WHERE technician_id = %s AND kind = %s
                ORDER BY at DESC LIMIT 1
                """,
                (tech_id, kind),
            ).fetchone()
        return self._serialize(row) if row else None

    def open_job_for_technician(self, tech_id: int) -> dict | None:
        """The tech's currently-open job timer: a job_start with no later
        job_end for that job (so restarting a timer on the same job is not
        mistaken for a second open job)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT te.* FROM time_entries te
                WHERE te.technician_id = %s AND te.kind = 'job_start'
                  AND NOT EXISTS (
                      SELECT 1 FROM time_entries te2
                      WHERE te2.technician_id = te.technician_id
                        AND te2.job_id = te.job_id
                        AND te2.kind = 'job_end'
                        AND te2.at > te.at
                  )
                ORDER BY te.at DESC LIMIT 1
                """,
                (tech_id,),
            ).fetchone()
        return self._serialize(row) if row else None

    def day_entries(self, tech_id: int, day: str) -> list:
        """All time entries for a tech on a date (YYYY-MM-DD, local)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM time_entries
                WHERE technician_id = %s
                  AND at::date = %s::date
                ORDER BY at
                """,
                (tech_id, day),
            ).fetchall()
        return [self._serialize(r) for r in rows]

    def day_summary(self, tech_id: int, day: str) -> dict:
        """Shift + per-job totals in minutes for a tech/day.

        Open segments (shift started but not ended, job timer running) count
        up to *now*, so the app can show live totals instead of 0:00 all
        day. Pause/resume kinds exclude breaks from both shift and job time.
        """
        entries = self.day_entries(tech_id, day)
        now = datetime.now(timezone.utc)
        shift_open_at = None       # when the current on-shift segment began
        shift_paused = False
        job_opens = {}             # job_id -> segment start (for running timer)
        shift_minutes = 0
        per_job = {}

        def close_shift(at):
            nonlocal shift_minutes, shift_open_at
            if shift_open_at:
                shift_minutes += _minutes_between(shift_open_at, at)
                shift_open_at = None

        for e in entries:
            at = e["at"]
            if isinstance(at, str):        # _serialize stringifies datetimes
                at = datetime.fromisoformat(at)
            kind = e["kind"]
            if kind == "shift_start":
                close_shift(at)          # safety: a fresh start closes any prior
                shift_open_at = at
                shift_paused = False
            elif kind == "shift_pause":
                close_shift(at)
                shift_paused = True
                # lunch is not billable: stop any running job timers too.
                # (Tech restarts jobs manually after the break.)
                for jid, started in list(job_opens.items()):
                    per_job[jid] = per_job.get(jid, 0) + _minutes_between(started, at)
                    job_opens.pop(jid)
            elif kind == "shift_resume":
                shift_open_at = at
                shift_paused = False
            elif kind == "shift_end":
                close_shift(at)
                shift_paused = False
            elif kind == "job_start":
                job_opens[e["job_id"]] = at
            elif kind == "job_end" and e["job_id"] in job_opens:
                mins = _minutes_between(job_opens.pop(e["job_id"]), at)
                per_job[e["job_id"]] = per_job.get(e["job_id"], 0) + mins

        # status + started timestamp must be read BEFORE the live tail closes
        # open segments (close_shift(nulls) both open markers)
        status = ("paused" if shift_paused
                  else "on" if shift_open_at else "off")
        started_at_iso = (shift_open_at.isoformat()
                          if shift_open_at and not shift_paused else None)

        # live tails: open shift / running job timers count up to now
        if shift_open_at and not shift_paused:
            close_shift(now)
        for jid, started in list(job_opens.items()):
            per_job[jid] = per_job.get(jid, 0) + _minutes_between(started, now)

        open_job = None
        if job_opens:
            jid = next(iter(job_opens))
            open_job = {"job_id": jid,
                        "started_at": job_opens[jid].isoformat()}
        return {
            "date": day,
            "shift_minutes": shift_minutes,
            "job_minutes": per_job,
            "shift_status": status,       # on | paused | off
            "shift_started_at": started_at_iso,
            "open_job": open_job,
            "entries": entries,
        }

    def jobs_for_technician(self, tech_id: int, limit: int = 30) -> list:
        """Jobs assigned to a tech (scheduled or in-progress first)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT j.* FROM jobs j
                WHERE j.technician_id = %s
                ORDER BY (j.status IN ('scheduled','in_progress')) DESC,
                         j.created_at DESC
                LIMIT %s
                """,
                (tech_id, limit),
            ).fetchall()
        return [self._serialize(r) for r in rows]


def _minutes_between(start, end) -> int:
    """Whole minutes between two timestamps (0 if invalid/negative)."""
    try:
        delta = (end - start).total_seconds() / 60
        return max(0, int(delta))
    except Exception:
        return 0


db = Database()
