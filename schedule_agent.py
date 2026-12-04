"""
Hermes - Scheduling Agent (Week 4).

Picks the best available technician for a job and books the appointment:
1. Find active technicians qualified for the service type
2. Filter out those at their daily job cap
3. Prefer the least-loaded technician (with more hires this becomes
   distance scoring per the explainer doc)
4. Create the appointment, update the job status
"""

import logging
import re
from datetime import datetime, time, timedelta

from db import db
from sms import send_customer_confirmation, send_technician_job_card

log = logging.getLogger("hermes.schedule")


def _parse_datetime(when: str) -> datetime:
    """Parse a scheduling request into a datetime.

    Accepts 'YYYY-MM-DD', 'YYYY-MM-DD HH:MM', full ISO, and natural
    language: 'tomorrow 9am', 'today 2pm', 'next week', '9am',
    'tomorrow morning/afternoon'. Defaults to 09:00 today.
    """
    text = (when or "").strip().lower()
    now = datetime.now()
    today = now.date()

    # explicit formats first
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue

    def _time(t: str) -> time:
        t = t.strip()
        # '8:30am' -> '8:30 am' (strptime %p needs the space)
        t = re.sub(r"(\d)(am|pm)$", r"\1 \2", t)
        for fmt in ("%I:%M %p", "%I %p", "%H:%M", "%H"):
            try:
                return datetime.strptime(t, fmt).time()
            except ValueError:
                continue
        return time(9, 0)
    day = today
    if "tomorrow" in text:
        day = today + timedelta(days=1)
    elif "next week" in text:
        day = today + timedelta(days=7)
    elif "today" in text or "now" in text:
        day = today

    # pull the time out of the remaining text
    t = time(9, 0)
    for token in text.replace(",", " ").split():
        if ":" in token or "am" in token or "pm" in token:
            t = _time(token)
            break
    if "afternoon" in text:
        t = time(13, 0)
    elif "evening" in text:
        t = time(17, 0)
    elif "morning" in text:
        t = time(9, 0)
    return datetime.combine(day, t)


def find_available_technicians(service_type: str, on_date: str) -> list:
    """Qualified techs who still have room on their day."""
    techs = db.list_technicians(service_type=service_type)
    available = []
    for t in techs:
        booked = db.count_technician_appointments(t["id"], on_date)
        if booked < (t.get("max_jobs_per_day") or 3):
            available.append({**t, "already_booked": booked})
    return available


def schedule_job(job_id: int, when: str = "", technician_id: int = 0) -> dict:
    """Book the best available technician for the job."""
    job = db.get_job(job_id)
    if not job:
        raise ValueError(f"Job {job_id} not found")

    service_type = job.get("service_type") or "unknown"
    scheduled_at = _parse_datetime(when)
    on_date = scheduled_at.date().isoformat()

    techs = find_available_technicians(service_type, on_date)
    if not techs:
        return {"success": False,
                "message": "No technician available for that service/date",
                "suggested": "Try another date or add a technician"}

    if technician_id:
        chosen = next((t for t in techs if t["id"] == technician_id), None)
        if not chosen:
            return {"success": False,
                    "message": f"Technician {technician_id} unavailable for {service_type} on {on_date}"}
    else:
        # Least-loaded, then first by id for determinism
        chosen = min(techs, key=lambda t: (t["already_booked"], t["id"]))

    appt = db.create_appointment({
        "job_id": job_id,
        "technician_id": chosen["id"],
        "scheduled_at": scheduled_at.isoformat(),
        "customer_address": job.get("customer_address"),
        "status": "scheduled",
    })
    db.update_job(job_id, {"status": "scheduled",
                           "appointment_at": scheduled_at.isoformat(),
                           "technician_id": chosen["id"]})

    when_display = scheduled_at.strftime("%a %b %-d at %-I:%M %p")
    sms_customer = send_customer_confirmation(
        job.get("customer_phone"), chosen["name"], when_display)
    sms_tech = send_technician_job_card(
        chosen.get("phone"), chosen["name"], job.get("job_ref"),
        service_type, job.get("customer_address") or "(address on file)",
        when_display)

    log.info("Job %s scheduled: tech %s at %s", job_id, chosen["name"], scheduled_at)
    return {
        "success": True,
        "appointment": appt,
        "technician": {"id": chosen["id"], "name": chosen["name"],
                       "specialties": chosen.get("specialties", [])},
        "when": scheduled_at.isoformat(),
        "job_status": "scheduled",
        "notifications": {"customer_sms": sms_customer, "technician_sms": sms_tech},
    }
