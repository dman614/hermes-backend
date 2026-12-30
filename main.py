"""
Hermes - Home Services Lead Capture Agent
FastAPI + LangChain + Twilio

Answers incoming calls, records the caller's message,
extracts service type / urgency / contact info, and logs the lead.
Falls back to keyword-based extraction when no OpenAI key is set.
"""

import os
import json
import logging
import csv
import io
import zipfile
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv

from db import db
from quote_agent import generate_quote, set_quote_status
from schedule_agent import schedule_job
from billing_agent import generate_invoice, record_payment, run_followups, find_overdue
from invoice_view import render_invoice_html
from voice_bridge import register_end_callback, handle_twilio_stream
from eleven_sync import sync_new_conversations
from sms import send_sms, send_appointment_reminder, send_technician_job_card
import auth as auth

load_dotenv()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hermes")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
PORT = int(os.getenv("PORT", "8000"))

# ---------------------------------------------------------------------------
# LLM (optional — the agent works without it; Anthropic or OpenAI)
# ---------------------------------------------------------------------------
LLM_AVAILABLE = False
client = None

if ANTHROPIC_API_KEY:
    try:
        from anthropic import Anthropic
        client = Anthropic(api_key=ANTHROPIC_API_KEY)
        LLM_AVAILABLE = True
        log.info("LLM: Anthropic client ready")
    except ImportError:
        log.warning("anthropic SDK not installed — checking OpenAI")
    except Exception as exc:
        log.warning("Anthropic init failed: %s — checking OpenAI", exc)

if not LLM_AVAILABLE and OPENAI_API_KEY:
    try:
        from openai import OpenAI
        client = OpenAI(api_key=OPENAI_API_KEY)
        LLM_AVAILABLE = True
        log.info("LLM: OpenAI client ready")
    except ImportError:
        log.warning("OpenAI SDK not installed — running in keyword mode")
    except Exception as exc:
        log.warning("OpenAI init failed: %s — running in keyword mode", exc)

if not LLM_AVAILABLE:
    log.info("No LLM key — running in keyword-extraction mode")

# Base URL for this server (used in TwiML action URLs)
BASE_URL = os.getenv("BASE_URL", "")  # e.g. https://hermes-backend-8j16.onrender.com

# Per-client identity, injected into the static HTML pages (dashboard, login).
_BUSINESS_NAME = os.getenv("BUSINESS_NAME", "Comox Valley Home Services")
_page_cache = {}


def _render_page(filename: str) -> str:
    """Serve an HTML page with {{TOKEN}} placeholders replaced by env values
    (per-client instance identity). Cached per file — env is fixed at boot."""
    if filename not in _page_cache:
        with open(filename, encoding="utf-8") as fh:
            _page_cache[filename] = fh.read()
    return _page_cache[filename].replace("{{BUSINESS_NAME}}", _BUSINESS_NAME)

app = FastAPI(
    title="Hermes Lead Capture Agent",
    description="AI agent that answers phone calls and captures job details",
    version="0.2.0",
)

# Pre-recorded ElevenLabs voice clips (greeting, prompts) for Twilio <Play>
app.mount("/static", StaticFiles(directory="static"), name="static")

# ---------------------------------------------------------------------------
# Auth middleware: protect the dashboard + business APIs.
# Public by design: webhook endpoints (Twilio/ElevenLabs reach them without
# a session), /health, /login, and static assets.
# ---------------------------------------------------------------------------
@app.middleware("http")
async def owner_auth_middleware(request: Request, call_next):
    from starlette.responses import RedirectResponse

    path = request.url.path
    if not auth.is_public_path(path):
        if not auth.is_authenticated(request):
            # API calls -> 401 JSON (dashboard JS redirects to /login itself);
            # page navigations -> login page, remembering where to return.
            if path.startswith("/api/"):
                return Response(
                    content=json.dumps({"detail": "Not authenticated"}),
                    status_code=401, media_type="application/json")
            from urllib.parse import quote
            return RedirectResponse(f"/login?next={quote(path)}", status_code=302)
    return await call_next(request)
# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class CallMetadata(BaseModel):
    call_sid: str
    from_phone: str
    to_phone: str
    call_status: str
    timestamp: str = ""

class JobDetail(BaseModel):
    service_type: str
    problem_description: str
    urgency: str
    address: str
    customer_name: Optional[str] = None
    customer_phone: str

class AgentResponse(BaseModel):
    next_question: str
    job_details: JobDetail
    needs_human_handoff: bool
    confidence: float

# ---------------------------------------------------------------------------
# Extraction helpers (used by both LLM and keyword paths)
# ---------------------------------------------------------------------------

def classify_service_type(transcript: str) -> str:
    """Classify the service needed from the caller's words."""
    t = transcript.lower()
    if any(w in t for w in ("leak", "toilet", "pipe", "plumb", "drain", "water", "faucet")):
        return "plumbing"
    if any(w in t for w in ("heat", "air", "furnace", "hvac", "cool", "ac ", "a/c")):
        return "hvac"
    if any(w in t for w in ("wire", "electr", "outlet", "breaker", "panel", "light")):
        return "electrical"
    return "unknown"

def assess_urgency(transcript: str) -> str:
    """Assess if this is an emergency, routine, or scheduling request."""
    t = transcript.lower()
    if any(w in t for w in ("emergency", "urgent", "right now", "immediately",
                             "overflowing", "flooding", "broken", "down", "no heat",
                             "no water", "gas smell", "sparking")):
        return "emergency"
    if any(w in t for w in ("schedule", "appointment", "next week", "available")):
        return "scheduling"
    return "routine"

def extract_contact_info(transcript: str, phone: str) -> dict:
    """Extract customer contact info from the transcript."""
    return {
        "customer_phone": phone,
        "customer_name": "Caller",
        "address": "(address not yet extracted)",
    }

def save_lead_to_database(job_details: dict) -> dict:
    """Save the extracted lead to PostgreSQL (the central jobs table)."""
    job = db.create_job({
        "job_ref": f"JOB-{int(datetime.now().timestamp())}",
        "customer_name": job_details.get("customer_name"),
        "customer_phone": job_details.get("customer_phone"),
        "customer_address": job_details.get("address"),
        "service_type": job_details.get("service_type"),
        "urgency": job_details.get("urgency"),
        "problem_description": job_details.get("problem_description"),
        "status": "incoming",
        "source": "phone",
    })
    return {"job_id": job.get("id"), "job_ref": job.get("job_ref"),
            "status": job.get("status", "saved"),
            "timestamp": datetime.now().isoformat()}

def _summary(transcript: str, service_type: str) -> str:
    """Short plain-language summary for the dashboard — never the raw transcript.

    Prefers the caller's most descriptive utterance (often the first answer is
    a one-word reply to the greeting); caps it so a long conversation can't
    spill into the job card."""
    lines = [l.strip() for l in (transcript or "").splitlines() if l.strip()]
    candidates = []
    for l in lines:
        low = l.lower()
        if low.startswith(("eric:", "bill:", "agent:", "assis")):
            continue
        text = l.split(":", 1)[1].strip() if ":" in l else l
        if text:
            candidates.append(text)
    caller_text = max(candidates, key=lambda t: len(t.split())) if candidates else ""
    caller_text = caller_text[:180].rsplit(" ", 1)[0]
    label = (service_type or "service").strip(" .").lower()
    return f"{label} — {caller_text}" if caller_text else (label or "service request")


# ---------------------------------------------------------------------------
# Lead Capture Agent
# ---------------------------------------------------------------------------

def _parse_json_response(raw: str) -> dict:
    """Parse an LLM JSON response, tolerating markdown fences, prose, and
    leading/trailing junk that some models emit around the JSON block."""
    if not raw:
        return {}
    text = raw.strip()
    # Strip ```json ... ``` fences
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    # Find the first { ... } block if surrounding prose exists
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start:end + 1]
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        log.warning("LLM returned non-JSON response: %r", raw[:200])
        return {}

class LeadCaptureAgent:
    def __init__(self):
        self.client = client  # shared: Anthropic or OpenAI, or None
        if self.client:
            log.info("LLM extraction enabled")

    def process_transcript(self, transcript: str, meta: CallMetadata) -> AgentResponse:
        if self.client:
            try:
                return self._llm_extract(transcript, meta)
            except Exception as exc:
                log.error("LLM extraction failed: %s — falling back", exc)
        return self._keyword_extract(transcript, meta)

    def _llm_extract(self, transcript: str, meta: CallMetadata) -> AgentResponse:
        system_prompt = (
            "You extract job details from a home-services customer call transcript. "
            "Return ONLY JSON with keys: service_type (plumbing|hvac|electrical|unknown), "
            "urgency (emergency|routine|scheduling), customer_name (string or null), "
            "address (string or null), problem_description (short summary). "
            'Example: {"service_type": "plumbing", "urgency": "emergency", '
            '"customer_name": "Sarah Chen", "address": "482 Maple Ave", '
            '"problem_description": "Kitchen sink leaking, water on floor"}'
        )
        user_content = f'Transcript: "{transcript}"'

        if ANTHROPIC_API_KEY:
            resp = self.client.messages.create(
                model="claude-sonnet-5-5",
                max_tokens=300,
                temperature=0,
                system=system_prompt,
                messages=[{"role": "user", "content": user_content}],
            )
            raw = (resp.content[0].text
                   if resp.content and getattr(resp.content[0], "text", None)
                   else "{}")
        else:
            resp = self.client.chat.completions.create(
                model="gpt-4o-mini",
                temperature=0,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                max_tokens=300,
            )
            raw = resp.choices[0].message.content or "{}"
        data = _parse_json_response(raw)

        svc = data.get("service_type") or classify_service_type(transcript)
        urg = data.get("urgency") or assess_urgency(transcript)
        if svc not in ("plumbing", "hvac", "electrical", "unknown"):
            svc = classify_service_type(transcript)
        if urg not in ("emergency", "routine", "scheduling"):
            urg = assess_urgency(transcript)
        name = data.get("customer_name") or "Caller"
        addr = data.get("address") or "(ask caller to confirm)"
        problem = (data.get("problem_description") or "").strip() or _summary(transcript, svc)

        return AgentResponse(
            next_question="Can you confirm your address?",
            job_details=JobDetail(
                service_type=svc,
                problem_description=problem[:240],
                urgency=urg,
                address=addr,
                customer_name=name,
                customer_phone=meta.from_phone,
            ),
            needs_human_handoff=(urg == "emergency"),
            confidence=0.92,
        )

    def _keyword_extract(self, transcript: str, meta: CallMetadata) -> AgentResponse:
        svc = classify_service_type(transcript)
        urg = assess_urgency(transcript)
        return AgentResponse(
            next_question="Can you confirm your address?",
            job_details=JobDetail(
                service_type=svc,
                problem_description=_summary(transcript, svc)[:240],
                urgency=urg,
                address="(ask caller to confirm)",
                customer_name="Caller",
                customer_phone=meta.from_phone,
            ),
            needs_human_handoff=(urg == "emergency"),
            confidence=0.70,
        )

lead_agent = LeadCaptureAgent()

# Initialise the database schema at startup (no-op if DATABASE_URL unset)
db.init_schema()

# ---------------------------------------------------------------------------
# Live voice: Twilio WS <-> ElevenLabs
# ---------------------------------------------------------------------------
@app.websocket("/ws/live-call")
async def live_call(ws: WebSocket):
    """Twilio connects here (via <Connect><Stream>); we bridge to ElevenLabs."""
    await ws.accept()
    try:
        await handle_twilio_stream(ws)
    except WebSocketDisconnect:
        log.info("Twilio WS disconnected")
    except Exception as exc:
        log.error("Live call bridge error: %s", exc)
    finally:
        try:
            await ws.close()
        except Exception:
            pass


def conversation_to_lead(result: dict):
    """Persist a finished ElevenLabs conversation as a job (via Claude extraction)."""
    try:
        transcript = ""
        trans = result.get("transcript")
        if isinstance(trans, list):
            transcript = "\n".join(
                f"{t.get('role','')}: {t.get('message','')}" for t in trans if t.get("message"))
        elif isinstance(trans, str):
            transcript = trans
        if not transcript:
            transcript = "\n".join(result.get("_stream_transcript", []) or [])
        if not transcript:
            log.info("Conversation ended with no transcript (likely short/abandoned call)")
            return

        meta = CallMetadata(
            call_sid=result.get("conversation_id") or "LIVE",
            from_phone=result.get("metadata", {}).get("caller_number") or "unknown",
            to_phone="+17789094293",
            call_status="completed",
            timestamp=datetime.now().isoformat(),
        )
        resp = lead_agent.process_transcript(transcript, meta)
        # persist explicitly (process_transcript is now a pure extractor).
        conv_id = result.get("conversation_id") or ""
        if conv_id:
            db.create_job({
                "job_ref": f"conv_{conv_id}",
                "customer_name": resp.job_details.customer_name,
                "customer_phone": meta.from_phone,
                "customer_address": resp.job_details.address,
                "service_type": resp.job_details.service_type,
                "urgency": resp.job_details.urgency,
                "problem_description": resp.job_details.problem_description,
                "status": "incoming",
                "source": "elevenlabs_voice",
            })
        log.info("Live call lead: service=%s urgency=%s conf=%.2f",
                 resp.job_details.service_type, resp.job_details.urgency, resp.confidence)
    except Exception as exc:
        log.error("conversation_to_lead failed: %s", exc)


register_end_callback(conversation_to_lead)

# ---------------------------------------------------------------------------
# Twilio webhook endpoints
# ---------------------------------------------------------------------------

def _recording_action_url() -> str:
    """Absolute URL for the <Record action=...> callback."""
    if BASE_URL:
        return f"{BASE_URL.rstrip('/')}/webhook/call/recording"
    return "/webhook/call/recording"


def _elevenlabs_register_call(from_number: str, to_number: str) -> str:
    """Register the call with ElevenLabs' Twilio integration; returns TwiML.

    ElevenLabs operates the Twilio MediaStreams bridge server-side, so no
    WebSocket bridge is needed here - the returned TwiML points Twilio's
    media at ElevenLabs' own endpoint.
    """
    try:
        from elevenlabs import ElevenLabs
        client = ElevenLabs(api_key=os.getenv("ELEVENLABS_API_KEY", ""))
        twiml = client.conversational_ai.twilio.register_call(
            agent_id=os.getenv("ELEVENLABS_AGENT_ID", ""),
            from_number=from_number,
            to_number=to_number,
            direction="inbound",
        )
        return twiml
    except Exception as exc:
        log.error("register_call failed: %s", exc)
        return ""


@app.post("/webhook/call")
@app.post("/api/calls/incoming")
async def handle_incoming_call(request: Request):
    """
    Twilio webhook: a customer is calling.
    With ElevenLabs configured: register the call with their Twilio
    integration (they run the media bridge) and return their TwiML.
    Otherwise: fall back to the classic greeting + voicemail flow.
    """
    from_number = "unknown"
    to_number = "unknown"
    try:
        form_data = await request.form()
        from_number = str(form_data.get("From", "unknown"))
        to_number = str(form_data.get("To", "unknown"))
        log.info("Incoming call: %s -> %s", from_number, to_number)
    except Exception:
        pass

    if os.getenv("ELEVENLABS_API_KEY") and os.getenv("ELEVENLABS_AGENT_ID"):
        twiml = _elevenlabs_register_call(from_number, to_number)
        if twiml:
            log.info("ElevenLabs taking the call (register_call OK)")

            # The call is now handled by ElevenLabs; poll for the finished
            # transcript so it lands in the DB and notifies the owner.
            import asyncio as _asyncio

            async def _sync_loop():
                for _ in range(10):   # up to ~5 min of polling
                    await _asyncio.sleep(30)
                    sync_new_conversations()

            _asyncio.create_task(_sync_loop())
            return Response(content=twiml, media_type="application/xml")

    action = _recording_action_url()
    base = BASE_URL.rstrip('/') if BASE_URL else ""
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Play>{base}/static/audio/greeting.mp3</Play>
    <Record maxLength="120" action="{action}" method="POST"
            transcribe="true" transcribeCallback="{action}" />
    <Play>{base}/static/audio/no_recording.mp3</Play>
</Response>"""
    return Response(content=twiml, media_type="application/xml")


@app.post("/webhook/call/recording")
@app.post("/webhook/sms")
async def sms_reply(request: Request):
    """Twilio Messaging webhook: customer replies to a quote/invoice SMS.

    Matches the sender's phone to the most recent 'sent' quote for that
    customer; a yes/approve reply marks the quote accepted and notifies
    the owner. Unknown numbers are logged and ignored.
    """
    form = await request.form()
    from_phone = str(form.get("From", ""))
    body = (str(form.get("Body", "")) or "").strip().lower()
    log.info("SMS reply from %s: %s", from_phone, body[:80])

    if not from_phone:
        return Response(content="<Response></Response>", media_type="application/xml")

    # find the customer's most recent sent quote
    jobs = db.list_jobs(limit=200)
    match = None
    for j in jobs:
        if (j.get("customer_phone") or "").replace(" ", "") == from_phone.replace(" ", ""):
            quotes = db.get_quotes_for_job(j["id"])
            sent = [q for q in quotes if q.get("status") == "sent"]
            if sent:
                match = (j, sent[0])
                break

    if not match:
        log.info("no sent quote for %s — ignoring", from_phone)
        return Response(content="<Response></Response>", media_type="application/xml")

    job, quote = match
    yes_words = ("yes", "ok", "okay", "approve", "approved", "book", "book it",
                 "go ahead", "sounds good", "confirm", "y", "yeah", "do it")
    if any(w in body for w in yes_words):
        db.update_quote_status(quote["id"], "approved")
        db.update_job(job["id"], {"status": "quote_sent"})
        owner = os.getenv("OWNER_PHONE", "")
        if owner:
            send_sms(owner, f"✅ {job.get('customer_name')} approved quote "
                             f"#{quote['id']} (${quote.get('total')}) by text.")
        log.info("quote %s approved by SMS reply", quote["id"])
        reply = (f"Thanks {job.get('customer_name')}! Your quote is approved — "
                 f"we'll confirm your appointment shortly.")
    else:
        reply = (f"Thanks for your message! We've passed it to the team — "
                 f"we'll be in touch shortly.")
    return Response(
            content=f"<Response><Message>{reply}</Message></Response>",
            media_type="application/xml")


@app.post("/webhook/call/recording")
@app.post("/api/calls/recording")
async def handle_recording(request: Request):
    """
    Twilio callback after the caller's recording finishes.
    Process the transcript and respond.
    """
    try:
        form_data = await request.form()
        call_sid = str(form_data.get("CallSid", ""))
        from_phone = str(form_data.get("From", "unknown"))
        to_phone = str(form_data.get("To", "unknown"))

        # Twilio sends TranscriptionText when transcription is ready,
        # or we fall back to a placeholder until real STT is wired.
        transcript = str(form_data.get("TranscriptionText")
                         or form_data.get("SpeechResult")
                         or "(no transcript received)")

        log.info("Recording from %s — transcript: %s", from_phone, transcript)

        meta = CallMetadata(
            call_sid=call_sid,
            from_phone=from_phone,
            to_phone=to_phone,
            call_status="recording_received",
            timestamp=datetime.now().isoformat(),
        )
        result = lead_agent.process_transcript(transcript, meta)

        # persist explicitly (process_transcript is a pure extractor).
        if call_sid:
            ref = f"CA{call_sid}"
            if not db.is_deleted_ref(ref):
                db.create_job({
                    "job_ref": ref,
                    "customer_name": result.job_details.customer_name,
                    "customer_phone": from_phone,
                    "customer_address": result.job_details.address,
                    "service_type": result.job_details.service_type,
                    "urgency": result.job_details.urgency,
                    "problem_description": result.job_details.problem_description,
                    "status": "incoming",
                    "source": "phone",
                })

        log.info("Extracted: service=%s  urgency=%s  confidence=%.2f",
                 result.job_details.service_type,
                 result.job_details.urgency,
                 result.confidence)

        twiml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Play>%s/static/audio/thank_you.mp3</Play>
    <Hangup />
</Response>""" % (BASE_URL.rstrip('/') if BASE_URL else "")
        return Response(content=twiml, media_type="application/xml")

    except Exception as exc:
        log.error("Error processing recording: %s", exc)
        return Response(
            content="""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Play>%s/static/audio/sorry.mp3</Play>
    <Hangup />
</Response>""" % (BASE_URL.rstrip('/') if BASE_URL else ""),
            media_type="application/xml",
        )

# ---------------------------------------------------------------------------
# Health / test / utility endpoints
# ---------------------------------------------------------------------------

@app.get("/")
async def root():
    return {"message": "Hermes is running!", "version": "0.2.0"}

@app.get("/login")
async def login_page():
    """Owner sign-in page (styling matches the dashboard)."""
    return Response(content=_render_page("login.html"), media_type="text/html")

class LoginBody(BaseModel):
    password: str

@app.post("/api/auth/login")
async def api_login(body: LoginBody):
    """Verify owner password, set session cookie."""
    if not auth.check_password(body.password):
        return Response(content=json.dumps({"detail": "Wrong password"}),
                        status_code=401, media_type="application/json")
    resp = Response(content=json.dumps({"ok": True}),
                    media_type="application/json")
    auth.set_session_cookie(resp)
    return resp

@app.post("/api/auth/logout")
async def api_logout():
    resp = Response(content=json.dumps({"ok": True}),
                    media_type="application/json")
    auth.clear_session_cookie(resp)
    return resp

@app.get("/dashboard")
async def dashboard():
    """Owner dashboard (single-file UI listing jobs + drive the flow)."""
    return Response(content=_render_page("dashboard.html"), media_type="text/html")

@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": "Hermes Lead Capture Agent",
        "llm_available": lead_agent.client is not None,
        "timestamp": datetime.now().isoformat(),
    }

@app.get("/debug/bridge")
async def debug_bridge():
    """Diagnose the ElevenLabs integration (agent reachable, recent calls)."""
    import eleven_sync
    convs = eleven_sync.list_done_conversations(limit=3)
    return {
        "has_api_key": bool(os.getenv("ELEVENLABS_API_KEY", "")),
        "has_agent_id": bool(os.getenv("ELEVENLABS_AGENT_ID", "")),
        "recent_conversations": [
            {"id": c.get("conversation_id"), "status": c.get("status")}
            for c in convs],
        "ok": True,
    }

@app.post("/api/test/transcript")
async def test_transcript(request: Request):
    """
    Test the extraction pipeline without Twilio.

    curl -X POST .../api/test/transcript \\
         -H "Content-Type: application/json" \\
         -d '{"transcript": "Emergency plumbing at 123 Main St", "phone": "+1-250-555-1234"}'
    """
    body = await request.json()
    transcript = body.get("transcript", "")
    phone = body.get("phone", "+1-250-555-0000")

    meta = CallMetadata(
        call_sid="TEST",
        from_phone=phone,
        to_phone="+1-250-555-PLUMB",
        call_status="test",
        timestamp=datetime.now().isoformat(),
    )
    resp = lead_agent.process_transcript(transcript, meta)
    return {
        "success": True,
        "transcript": transcript,
        "extracted": {
            "service_type": resp.job_details.service_type,
            "urgency": resp.job_details.urgency,
            "address": resp.job_details.address,
            "customer_phone": resp.job_details.customer_phone,
        },
        "confidence": resp.confidence,
        "needs_human_handoff": resp.needs_human_handoff,
        "next_question": resp.next_question,
    }

@app.get("/api/jobs")
async def list_jobs(status: str = "", limit: int = 50):
    """List captured leads/jobs from PostgreSQL."""
    jobs = db.list_jobs(limit=limit, status=status)
    return {"jobs": jobs, "count": len(jobs), "database": db.available}

@app.post("/api/jobs/{job_id}/phone")
async def update_job_phone(job_id: int, phone: str):
    """Correct a customer's phone number (SMS goes to this number)."""
    ok = db.update_job(job_id, {"customer_phone": phone})
    if not ok:
        return {"success": False, "error": f"Job {job_id} not found"}
    return {"success": True, "job_id": job_id, "customer_phone": phone}

@app.get("/api/ops/snapshot")
async def ops_snapshot(request: Request):
    """Owner's live company snapshot: techs, shifts, current jobs, today's
    and tomorrow's schedules, unassigned leads. (Owner session only.)"""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    return db.ops_snapshot()

@app.get("/api/parts/search")
async def parts_search(request: Request, q: str = "", category: str = "", limit: int = 20):
    """Parts catalog search (Agent 2 tool): description or part number.

    Authorized by owner session OR a technician bearer token (the tech app
    searches parts on site to build the job's parts list).
    """
    if not (auth.is_authenticated(request) or _tech_from_token(request)):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    results = db.search_parts(query=q, category=category, limit=limit)
    return {"parts": results, "count": len(results)}

@app.get("/api/parts/stats")
async def parts_stats():
    """Catalog size by category."""
    return db.parts_stats()

@app.post("/api/parts/import")
async def parts_import_endpoint():
    """Re-import bundled manufacturer price lists (upsert by part number)."""
    import parts_import
    result = parts_import.load_all()
    return {"success": True, **result}

@app.post("/api/jobs/{job_id}/quotes")
async def create_quote(job_id: int, parts_cost: float = 0, parts: str = "",
                       qty: str = ""):
    """Quote Generation Agent: build a quote for a captured job.

    parts: comma-separated catalog part ids ("3,17,42"), qty: matching
    comma-separated quantities; catalog prices are frozen into line items.
    """
    part_ids = [int(p) for p in parts.split(",") if p.strip().isdigit()]
    quantities = ([int(x) for x in qty.split(",") if x.strip().isdigit()]
                  if qty else [])
    try:
        quote = generate_quote(job_id, parts_cost=parts_cost,
                               part_ids=part_ids or None,
                               quantities=quantities or None)
        return {"success": True, "quote": quote}
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

@app.get("/api/jobs/{job_id}/quotes")
async def get_quotes(job_id: int):
    """List quotes for a job (each with its parts line items)."""
    quotes = db.get_quotes_for_job(job_id)
    for q in quotes:
        q["parts"] = db.get_quote_lines(q["id"])
    return {"job_id": job_id, "quotes": quotes, "count": len(quotes)}

@app.post("/api/quotes/{quote_id}/status")
async def update_quote(quote_id: int, status: str):
    """Owner approval: set draft -> approved -> sent, or rejected."""
    try:
        result = set_quote_status(quote_id, status)
        return {"success": True, **result}
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

@app.get("/api/technicians")
async def list_techs(service_type: str = "", all: str = ""):
    """List technicians. Default = active only; ?all=1 includes sick/off."""
    if all in ("1", "true", "yes"):
        techs = db.list_all_technicians()
    else:
        techs = db.list_technicians(service_type=service_type)
    return {"technicians": techs, "count": len(techs)}

@app.post("/api/technicians")
async def add_tech(name: str, specialties: str = "", phone: str = ""):
    """Add a technician (specialties comma-separated, e.g. 'plumbing,hvac')."""
    tech = db.create_technician({
        "name": name,
        "specialties": [s.strip() for s in specialties.split(",") if s.strip()],
        "phone": phone,
        "max_jobs_per_day": 3,
    })
    return {"success": True, "technician": tech}

@app.post("/api/technicians/{tech_id}/pin")
async def set_pin(tech_id: int, pin: str):
    """Set a technician's app PIN (6 digits)."""
    if not pin.isdigit() or len(pin) != 6:
        return {"success": False, "error": "PIN must be exactly 6 digits"}
    ok = db.set_technician_pin(tech_id, pin)
    return {"success": ok, "technician_id": tech_id}

@app.post("/api/technicians/{tech_id}/delete")
async def delete_tech(tech_id: int):
    """Remove a technician (housekeeping, e.g. after intake test data)."""
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM technicians WHERE id = %s", (tech_id,))
        return {"deleted": cur.rowcount}

@app.post("/api/jobs/{job_id}/schedule")
async def book_job(job_id: int, when: str = "", technician_id: int = 0):
    """Scheduling Agent: book the best available tech for the job."""
    try:
        result = schedule_job(job_id, when=when, technician_id=technician_id)
        return result
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

@app.get("/api/jobs/{job_id}/appointments")
async def get_appointments(job_id: int):
    """Appointments for a job."""
    appts = db.list_appointments(job_id=job_id)
    return {"job_id": job_id, "appointments": appts, "count": len(appts)}

@app.post("/api/jobs/{job_id}/invoice")
async def invoice_job(job_id: int, total: float = 0):
    """Billing Agent: generate an invoice for a job (uses quote amount by default)."""
    try:
        result = generate_invoice(job_id, total=total if total else None)
        return {"success": True, **result}
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

@app.get("/api/invoices/{invoice_id}")
async def get_invoice(invoice_id: int):
    """Invoice data joined with its job."""
    inv = db.get_invoice_with_job(invoice_id)
    if not inv:
        return {"success": False, "error": f"Invoice {invoice_id} not found"}
    return {"success": True, "invoice": inv}

@app.get("/invoices/{invoice_id}")
async def invoice_page(request: Request, invoice_id: int, t: str = ""):
    """Print-ready HTML invoice (browser print = PDF).

    Public with a valid view token (?t=...) so the customer can open the
    invoice from the SMS link; owner sessions (cookie) also work.
    """
    inv = db.get_invoice_with_job(invoice_id)
    if not inv:
        return Response(content="Invoice not found", status_code=404)
    # token check (customer link) OR owner session
    if t and inv.get("view_token") and t == inv["view_token"]:
        return Response(content=render_invoice_html(inv), media_type="text/html")
    if auth.is_authenticated(request):
        return Response(content=render_invoice_html(inv), media_type="text/html")
    return RedirectResponse("/login", status_code=302)

@app.get("/pay/{invoice_id}")
async def pay_page(request: Request, invoice_id: int, t: str = ""):
    """Customer payment page (token-gated): shows the amount and lets the
    customer confirm an e-transfer, which marks the invoice paid and
    notifies the owner. (Stripe/online card comes later.)"""
    inv = db.get_invoice_with_job(invoice_id)
    if not inv:
        return Response(content="Invoice not found", status_code=404)
    if not (t and inv.get("view_token") and t == inv["view_token"]):
        return RedirectResponse("/login", status_code=302)
    amount = float(inv.get("total") or 0)
    paid = inv.get("status") == "paid"
    BUSINESS_NAME = db.get_setting("business_name", "") or "Your Business"
    etransfer = db.get_setting("etransfer_email", "") or "payments@yourbusiness.ca"
    html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pay invoice #{invoice_id}</title>
<style>
  body {{ font-family: system-ui, sans-serif; background:#f5f1e8; color:#1a1713;
         display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; }}
  .card {{ background:#fff; border:1px solid #d8cdb6; border-radius:16px;
          padding:36px 32px; max-width:420px; width:92%; text-align:center; }}
  h1 {{ font-size:20px; margin:0 0 6px; }}
  .amt {{ font-size:40px; font-weight:800; color:#b2672f; margin:18px 0 6px; }}
  .sub {{ color:#736a5a; font-size:14px; }}
  .btn {{ display:block; width:100%; padding:15px; margin-top:22px; border:0;
         border-radius:10px; background:#b2672f; color:#fff; font-size:16px;
         font-weight:700; cursor:pointer; }}
  .btn:disabled {{ background:#8a8a8a; cursor:default; }}
  .ok {{ color:#2e7d32; font-weight:700; margin-top:16px; }}
</style></head><body>
<div class="card">
  <h1>Invoice #{invoice_id}</h1>
  <div class="amt">${amount:,.2f}</div>
  <div class="sub">${BUSINESS_NAME} · {inv.get('customer_name') or ''}</div>
  <div class="sub" style="margin-top:8px">E-transfer to <b>{etransfer}</b> — then confirm below.</div>
  <button class="btn" id="pay" {'disabled' if paid else ''}>{'✓ Paid — thank you!' if paid else 'I have sent the e-transfer'}</button>
  <div class="ok" id="msg"></div>
</div>
<script>
document.getElementById('pay').onclick = async () => {{
  const r = await fetch('/api/invoices/{invoice_id}/pay?t={t}', {{method:'POST'}});
  const d = await r.json();
  if (d.success) {{ document.getElementById('msg').textContent = 'Payment recorded — thank you!';
    document.getElementById('pay').disabled = true; document.getElementById('pay').textContent = '✓ Paid — thank you!'; }}
  else {{ document.getElementById('msg').textContent = d.error || 'Something went wrong — call us.'; }}
}};
</script>
</body></html>"""
    return Response(content=html, media_type="text/html")

@app.post("/api/invoices/{invoice_id}/pay")
async def pay_invoice(request: Request, invoice_id: int, amount: float = 0, t: str = ""):
    """Record payment against an invoice.

    Owner session OR the customer's view token (?t=...) authorizes this —
    the customer's payment page calls it with their token.
    """
    inv = db.get_invoice(invoice_id)
    if not inv:
        return {"success": False, "error": f"Invoice {invoice_id} not found"}
    authed = auth.is_authenticated(request) or (
        t and inv.get("view_token") and t == inv["view_token"])
    if not authed:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    try:
        result = record_payment(invoice_id, amount=amount if amount else None)
        return {"success": True, **result}
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

@app.get("/api/invoices/overdue")
async def overdue(days: int = 3):
    """Invoices needing payment reminders."""
    items = find_overdue(days)
    return {"overdue": items, "count": len(items)}

@app.get("/api/accounting/export")
async def accounting_export(since: str = ""):
    """Paid invoices for the accounting sync (owner dashboard -> spreadsheet).

    The local sync script (sync_books.py) pulls this and appends rows to the
    Sales sheet of the accounting workbook. `since` = ISO timestamp to only
    fetch invoices paid after a given point (incremental sync).
    """
    rows = db.paid_invoices_since(since=since)
    return {"invoices": rows, "count": len(rows)}


# ---------------------------------------------------------------------------
# Owner data export (jobs.csv + invoices.csv + receipt photos + books.xlsx)
# ---------------------------------------------------------------------------

_JOBS_COLS = ["id", "job_ref", "customer_name", "customer_phone", "customer_address",
              "service_type", "urgency", "problem_description", "status", "source",
              "quote_amount", "appointment_at", "technician_id", "created_at", "updated_at"]
_INVOICE_COLS = ["invoice_id", "total", "status", "paid_amount", "paid_at",
                 "created_at", "customer_name", "service_type", "job_ref",
                 "customer_address", "customer_phone"]


def _build_owner_export(mode: str) -> tuple[bytes, str, int]:
    """Assemble the owner's data-export zip in memory. Returns (bytes, filename, count)."""
    new_mode = mode == "new"   # remember the caller's intent — used for the watermark
    cutoff = ""
    if new_mode:
        cutoff = db.get_setting("last_export_at", "")

    jobs = db.list_jobs(limit=10000)
    invoices = db.list_invoices_all()
    receipts = db.list_receipts(limit=10000)

    if cutoff:
        jobs = [j for j in jobs if (j.get("created_at") or "") > cutoff]
        invoices = [i for i in invoices if (i.get("created_at") or "") > cutoff]
        receipts = [r for r in receipts if (r.get("created_at") or "") > cutoff]

    gst = 0.0
    try:
        gst = float(db.get_setting("gst_rate", "") or 0.05)
    except (ValueError, TypeError):
        gst = 0.05

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # jobs.csv
        sj = io.StringIO()
        w = csv.writer(sj)
        w.writerow(_JOBS_COLS)
        for j in jobs:
            w.writerow([j.get(c, "") or "" for c in _JOBS_COLS])
        zf.writestr("jobs.csv", sj.getvalue())

        # invoices.csv
        si = io.StringIO()
        w = csv.writer(si)
        w.writerow(_INVOICE_COLS)
        for inv in invoices:
            w.writerow([inv.get(c, "") or "" for c in _INVOICE_COLS])
        zf.writestr("invoices.csv", si.getvalue())

        # receipt photos
        for r in receipts:
            rid = r.get("id")
            img = db.get_receipt_image(rid) if rid is not None else None
            if not img or not img.get("image"):
                continue
            fname = img.get("filename") or f"receipt_{rid}.jpg"
            fname = fname.replace("/", "_").replace("\\", "_")
            if "." not in fname.split("/")[-1]:
                fname += ".jpg"
            zf.writestr(f"receipts/receipt_{rid}_{fname}", img["image"])

        # books.xlsx (Sales / Bills / GST — filled with this window's data)
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Sales"
        ws.append(["Date", "Invoice #", "Customer", "Service", "Job ref",
                   "Amount", "GST", "Total", "Status"])
        for inv in invoices:
            paid = inv.get("status") == "paid"
            amt = float(inv.get("total") or 0)
            ws.append([(inv.get("paid_at") or inv.get("created_at") or "")[:10],
                       inv.get("invoice_id") or "", inv.get("customer_name") or "",
                       inv.get("service_type") or "", inv.get("job_ref") or "",
                       round(amt, 2), round(amt * gst, 2), round(amt * (1 + gst), 2),
                       "Paid" if paid else "Unpaid"])
        wb2 = wb.create_sheet("Bills")
        wb2.append(["Date", "Vendor", "Receipt #", "Amount", "GST"])
        for r in receipts:
            amt = float(r.get("amount") or 0)
            wb2.append([(r.get("created_at") or "")[:10], r.get("vendor") or "",
                        r.get("id") or "", round(amt, 2), round(amt * gst, 2)])
        wb3 = wb.create_sheet("GST")
        wb3.append(["Rate", "Note"])
        wb3.append([gst, "collected = Sales GST total; see Sales/Bills sheets"])
        xl = io.BytesIO()
        wb.save(xl)
        zf.writestr("books.xlsx", xl.getvalue())

    # advance the watermark only after a successful assembly, and only for "new"
    if new_mode:
        newest = max([(j.get("created_at") or "") for j in jobs]
                     + [(i.get("created_at") or "") for i in invoices]
                     + [(r.get("created_at") or "") for r in receipts]
                     or [""])
        if newest:
            db.set_setting("last_export_at", newest)

    slug = "".join(ch for ch in (_BUSINESS_NAME or "business") if ch.isalnum() or ch in "-_").rstrip("-").strip("-") or "business"
    stamp = datetime.utcnow().strftime("%Y-%m-%d")
    label = f"new-since-{cutoff[:10]}" if (new_mode and cutoff) else "full-backup"
    fname = f"{slug}-{label}-{stamp}.zip"
    return buf.getvalue(), fname, len(jobs) + len(invoices) + len(receipts)


@app.get("/api/export/data")
async def owner_export_data(request: Request, mode: str = "full"):
    """One-click data export: full backup or incremental ('new') zip.

    Owner session only. `mode=new` returns only rows created after the last
    download (watermark in settings.last_export_at); `mode=full` returns
    everything. Downloading is a copy — nothing is deleted from the platform.
    """
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    data, fname, count = _build_owner_export(mode)
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"',
                 "X-Export-Count": str(count)},
    )


@app.get("/api/export/status")
async def owner_export_status(request: Request):
    """Last-export watermark, so the button can show its real cutoff date."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    return {"last_export_at": db.get_setting("last_export_at", "")}

@app.post("/api/followups/run")
async def run_followups_endpoint():
    """Nightly follow-up pass (reminders + review requests)."""
    return run_followups()

@app.post("/api/sync/calls")
async def sync_calls():
    """Import finished ElevenLabs calls into jobs (+ owner SMS)."""
    result = sync_new_conversations()
    return {"success": True, **result}

@app.post("/api/jobs/cleanup")
async def cleanup_jobs(request: Request, keep_last: int = 10):
    """Delete test/noise jobs (empty refs, unknown service, abandoned).
    Keeps genuine entries by default; pass keep_last to adjust.
    Owner session only."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    jobs = db.list_jobs(limit=200)
    keep = []
    for j in jobs:
        service = j.get("service_type") or ""
        name = j.get("customer_name") or ""
        ref = j.get("job_ref") or ""
        # keep: real service_types with names, or conversation imports
        if service in ("plumbing", "hvac", "electrical") and name not in ("Caller",):
            keep.append(j["id"])
        elif ref.startswith("conv_"):
            keep.append(j["id"])
    delete_ids = [j["id"] for j in jobs if j["id"] not in keep]
    deleted = db.delete_jobs(delete_ids) if delete_ids else 0
    return {"deleted": deleted, "kept": len(keep), "remaining": len(jobs) - deleted}

@app.post("/api/jobs/delete")
async def delete_jobs_endpoint(request: Request, job_id: int):
    """Delete a single job by id (dashboard housekeeping). Owner session only."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    deleted = db.delete_jobs([job_id])
    return {"deleted": deleted}

class JobUpdateBody(BaseModel):
    customer_name: str | None = None
    customer_phone: str | None = None
    customer_address: str | None = None
    service_type: str | None = None
    problem_description: str | None = None
    urgency: str | None = None
    status: str | None = None

@app.post("/api/jobs/{job_id}/update")
async def update_job_fields(request: Request, job_id: int, body: JobUpdateBody):
    """Owner edits a job's details (customer info, service, problem, status)."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    fields = {k: v for k, v in body.model_dump().items() if v is not None}
    if not fields:
        return {"success": False, "error": "no fields to update"}
    ok = db.update_job(job_id, fields)
    if not ok:
        return {"success": False, "error": f"job {job_id} not found"}
    return {"success": True, "job_id": job_id, "updated": list(fields.keys())}

@app.post("/api/jobs/{job_id}/reassign")
async def reassign_job(request: Request, job_id: int, technician_id: int):
    """Owner reassigns a job to a different tech (sick day / change of plan).
    Replaces the tech on the next appointment without re-scheduling."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    tech = db.get_technician(technician_id)
    if not tech:
        return {"success": False, "error": f"technician {technician_id} not found"}
    if not tech.get("is_active"):
        return {"success": False, "error": f"{tech['name']} is marked inactive"}
    appts = db.list_appointments(job_id=job_id)
    if appts:
        db.update_appointment(appts[0]["id"], technician_id=technician_id)
    db.update_job(job_id, {"technician_id": technician_id})

    # Notify the newly-assigned tech (the whole point of reassigning is that
    # the tech finds out). The schedule path already sends a job card; this
    # path was silently skipping it.
    job = db.get_job(job_id) or {}
    when_str = ""
    if appts:
        try:
            when_str = appts[0]["scheduled_at"].strftime("%a %b %-d at %-I:%M %p")
        except Exception:
            when_str = str(appts[0].get("scheduled_at", ""))
    sms_tech = send_technician_job_card(
        tech.get("phone"), tech["name"], job.get("job_ref"),
        job.get("service_type") or "unknown",
        job.get("customer_address") or "(address on file)",
        when_str or "(date not set)")
    return {"success": True, "job_id": job_id,
            "technician": {"id": tech["id"], "name": tech["name"]},
            "technician_sms": sms_tech}

@app.post("/api/technicians/{tech_id}/active")
async def set_tech_active(request: Request, tech_id: int, active: str = "true"):
    """Mark a tech active/inactive (sick day, leave). Inactive techs can't
    be assigned new jobs and can't sign in to the tech app."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    ok = db.set_technician_active(tech_id, active.lower() in ("true", "1", "yes"))
    return {"success": ok, "technician_id": tech_id}

# ---------------------------------------------------------------------------
# Technician app (mobile time tracking). PIN auth, separate from owner auth.
# ---------------------------------------------------------------------------

@app.get("/owner")
async def owner_app_page():
    """Owner-operator mobile app: dashboard-lite + full field tools.
    Single password login; the owner uses every tech tool too."""
    return Response(content=_render_page("owner.html"), media_type="text/html")

@app.get("/tech")
async def tech_page():
    """Phone-first app for service techs (static page, PIN-gated below)."""
    return FileResponse("tech.html")

@app.get("/wheel")
async def wheel_page():
    """Client-facing 'call to cash' full-circle diagram (sales visual)."""
    return FileResponse("wheel.html")

@app.get("/owner-map")
async def owner_map_page():
    """Editable mind map of the wheel from the owner's perspective."""
    return FileResponse("ownermap.html")

@app.get("/ops-map")
async def ops_map_page():
    """Live company snapshot mind map (owner session required)."""
    resp = Response(content=_render_page("opsmap.html"), media_type="text/html")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp

@app.get("/intake")
async def intake_page():
    """Client onboarding questionnaire (fills technicians + business settings)."""
    return FileResponse("intake.html")

class IntakeBody(BaseModel):
    # Business
    business_name: str = ""
    legal_name: str = ""
    business_address: str = ""
    business_phone: str = ""
    business_hours: str = ""
    service_area: str = ""
    owner_phone: str = ""
    owner_email: str = ""
    cra_number: str = ""
    # Money
    hourly_rate: float = 0
    dispatch_fee: float = 0
    parts_markup_pct: float = 0
    min_job_charge: float = 0
    gst_rate: float = 5.0
    gst_number: str = ""
    etransfer_email: str = ""
    payment_terms: str = ""
    # Voice
    agent_name: str = ""
    greeting: str = ""
    after_hours_message: str = ""
    # Team
    services: list = []
    technicians: list = []
    # Extras
    website: str = ""
    google_business: str = ""
    bookkeeper_contact: str = ""

@app.post("/api/intake/submit")
async def intake_submit(body: IntakeBody):
    """Store the questionnaire, then auto-import: create technicians with
    PINs + per-trade skill levels, save business pricing settings."""
    if not db.available:
        return {"success": False, "error": "no database configured"}
    payload = body.model_dump()

    # persist draft first
    intake = db.save_intake(payload)

    # 1) business pricing + identity -> settings table (survives restarts,
    #    read by quote engine, invoice view, pay page, SMS templates)
    if body.hourly_rate > 0:
        db.set_setting("hourly_rate", str(body.hourly_rate))
    if body.dispatch_fee >= 0:
        db.set_setting("dispatch_fee", str(body.dispatch_fee))
    db.set_setting("business_name", body.business_name)
    db.set_setting("service_area", body.service_area)
    db.set_setting("owner_phone", body.owner_phone)
    for key, val in [
        ("legal_name", body.legal_name),
        ("business_address", body.business_address),
        ("business_phone", body.business_phone),
        ("business_hours", body.business_hours),
        ("owner_email", body.owner_email),
        ("cra_number", body.cra_number),
        ("parts_markup_pct", str(body.parts_markup_pct)),
        ("min_job_charge", str(body.min_job_charge)),
        ("gst_rate", str(body.gst_rate) if body.gst_rate else "5.0"),
        ("gst_number", body.gst_number),
        ("etransfer_email", body.etransfer_email),
        ("payment_terms", body.payment_terms),
        ("agent_name", body.agent_name),
        ("greeting", body.greeting),
        ("after_hours_message", body.after_hours_message),
        ("website", body.website),
        ("google_business", body.google_business),
        ("bookkeeper_contact", body.bookkeeper_contact),
    ]:
        if val:
            db.set_setting(key, val)
    # 2) technicians -> tech table with PIN + skills map
    import secrets as _sec
    created = []
    for t in body.technicians:
        if not t.get("name"):
            continue
        trades = [x.lower() for x in t.get("trades", []) if x]
        skills = {trade: int(t.get("skill") or 3) for trade in trades}
        pin = str(_sec.randbelow(900000) + 100000).zfill(6)
        tech = db.create_technician({
            "name": t["name"],
            "phone": t.get("phone", ""),
            "specialties": trades,
            "max_jobs_per_day": 3,
            "pin": pin,
            "skills": skills,
        })
        created.append({"id": tech["id"], "name": tech["name"],
                        "pin": pin, "specialties": trades,
                        "skills": skills})
    db.mark_intake_applied(intake["id"])

    return {"success": True, "intake_id": intake["id"],
            "technicians_created": len(created),
            "technicians": created,
            "next_steps": ["Confirm AI voice + greeting (we send samples)",
                           "Phone number: port or new (we start this)",
                           "ElevenLabs agent prompt finalized"]}

class TechLoginBody(BaseModel):
    pin: str

@app.post("/api/owner/field-access")
async def owner_field_access(request: Request, tech_id: int = 0):
    """Owner-operator mode: the owner works in the field too. Returns a
    tech bearer token so the /owner app can use every tech tool (clock,
    timers, parts, receipt camera). owner session only."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    techs = db.list_technicians()
    if not techs:
        return {"success": False, "error": "no technicians exist yet — add one in the dashboard first"}
    # pick the requested tech, else the first active one, else the first
    t = next((x for x in techs if x["id"] == tech_id), None)
    if not t:
        t = next((x for x in techs if x.get("active")), None) or techs[0]

    import hashlib as _hl, hmac as _hm, time as _t
    payload = f"{t['id']}.{int(_t.time()) + 86400}"
    sig = _hm.new(auth._secret(), payload.encode(), _hl.sha256).hexdigest()
    return {"success": True, "tech": {"id": t["id"], "name": t["name"]},
            "token": f"{payload}.{sig}"}
@app.post("/api/tech/login")
async def tech_login(body: TechLoginBody):
    """Verify a tech's PIN; return a signed tech token (24h)."""
    tech = db.get_technician_by_pin(body.pin.strip())
    if not tech:
        return Response(content=json.dumps({"detail": "Wrong PIN"}),
                        status_code=401, media_type="application/json")

    import hashlib as _hl, hmac as _hm, time as _t
    payload = f"{tech['id']}.{int(_t.time()) + 86400}"
    sig = _hm.new(auth._secret(), payload.encode(), _hl.sha256).hexdigest()
    return {"ok": True, "tech": {"id": tech["id"], "name": tech["name"]},
            "token": f"{payload}.{sig}"}

def _tech_from_token(request: Request) -> dict | None:
    """Resolve a tech from the Authorization bearer token."""
    import hashlib as _hl, hmac as _hm, time as _t
    authz = request.headers.get("Authorization", "")
    if not authz.startswith("Bearer "):
        return None
    token = authz[7:].strip()
    try:
        tid, exp, sig = token.split(".")
        if int(exp) < _t.time():
            return None
        payload = f"{tid}.{exp}"
        if not _hm.compare_digest(
                sig, _hm.new(auth._secret(), payload.encode(), _hl.sha256).hexdigest()):
            return None
        tech = db.get_technician(int(tid))
        return tech if tech and tech.get("is_active") else None
    except Exception:
        return None

@app.get("/api/tech/me")
async def tech_me(request: Request):
    """Current tech + today's summary (shift status, job times)."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    today = datetime.now().date().isoformat()
    summary = db.day_summary(tech["id"], today)
    jobs = db.jobs_for_technician(tech["id"])
    return {
        "tech": {"id": tech["id"], "name": tech["name"]},
        "summary": summary,
        "jobs": jobs,
        "shift_open": summary["shift_status"] == "on",
    }

class ClockBody(BaseModel):
    kind: str                     # shift_start | shift_end | job_start | job_end
    job_id: int | None = None
    note: str = ""

@app.post("/api/tech/clock")
async def tech_clock(request: Request, body: ClockBody):
    """Clock in/out of shift or a specific job."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    if body.kind not in ("shift_start", "shift_end", "shift_pause", "shift_resume",
                         "job_start", "job_end"):
        return {"success": False, "error": f"unknown kind: {body.kind}"}
    if body.kind in ("job_start", "job_end") and not body.job_id:
        return {"success": False, "error": "job_id required"}

    auto_stopped = None
    if body.kind == "job_start" and body.job_id:
        # One tech, one job: starting another job timer stops any other
        # open timer for this tech (and returns that job to scheduled).
        open_job = db.open_job_for_technician(tech["id"])
        if open_job and open_job["job_id"] != int(body.job_id):
            db.add_time_entry(tech["id"], "job_end", job_id=open_job["job_id"],
                              note="auto-stopped: another job started")
            db.update_job(open_job["job_id"], {"status": "scheduled"})
            other = db.get_job(open_job["job_id"])
            auto_stopped = {"job_id": open_job["job_id"],
                            "customer_name": (other or {}).get("customer_name")}

    entry = db.add_time_entry(tech["id"], body.kind,
                              job_id=body.job_id, note=body.note)
    if body.kind == "job_start" and body.job_id:
        db.update_job(int(body.job_id), {"status": "in_progress"})
    elif body.kind == "job_end" and body.job_id:
        # Timer stopped -> job is no longer being worked; back to scheduled
        # (not 'done' - completion is decided by the owner/invoice step).
        db.update_job(int(body.job_id), {"status": "scheduled"})
    result = {"success": True, "entry": entry}
    if auto_stopped:
        result["auto_stopped"] = auto_stopped
    return result

@app.get("/api/tech/summary/{day}")
async def tech_summary_day(request: Request, day: str):
    """Time summary for a tech on a specific day (YYYY-MM-DD)."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    return db.day_summary(tech["id"], day)

class JobPartBody(BaseModel):
    part_id: int
    qty: int = 1

@app.get("/api/tech/jobs/{job_id}/parts")
async def tech_job_parts(request: Request, job_id: int):
    """Parts the tech has attached to a job (feeds the quote)."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    parts = db.get_job_parts(job_id)
    return {"job_id": job_id, "parts": parts,
            "total": db.job_parts_total(job_id)}

@app.post("/api/tech/jobs/{job_id}/parts")
async def tech_add_job_part(request: Request, job_id: int, body: JobPartBody):
    """Tech attaches a catalog part to a job (search -> add -> quote picks it up)."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    catalog = db.get_parts_by_ids([body.part_id])
    if not catalog:
        return {"success": False, "error": f"part {body.part_id} not found"}
    row = db.add_job_part(job_id, catalog[0], qty=body.qty, added_by=tech["name"])
    return {"success": True, "part": row, "total": db.job_parts_total(job_id)}

@app.post("/api/tech/job-parts/{job_part_id}/remove")
async def tech_remove_job_part(request: Request, job_part_id: int):
    """Tech removes a part from a job's list."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    removed = db.remove_job_part(job_part_id)
    return {"success": removed > 0, "removed": removed}

@app.post("/api/tech/receipts")
async def tech_upload_receipt(request: Request, job_id: int = 0, vendor: str = ""):
    """Tech photographs a supplier receipt on the job and uploads it.
    The photo is stored in the DB; the owner's sync script pulls it into
    the accounting workbook (bill_scan.py reads it)."""
    tech = _tech_from_token(request)
    if not tech:
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    form = await request.form()
    file = form.get("file")
    if not file or not getattr(file, "filename", ""):
        return {"success": False, "error": "no file uploaded"}
    data = await file.read()
    if not data:
        return {"success": False, "error": "empty file"}
    if len(data) > 15 * 1024 * 1024:
        return {"success": False, "error": "photo too large (max 15 MB)"}
    row = db.add_receipt(
        tech_id=tech["id"],
        job_id=int(job_id) if job_id else None,
        filename=file.filename or "receipt.jpg",
        content_type=file.content_type or "image/jpeg",
        image=data,
        vendor=vendor,
    )
    return {"success": True, "receipt": row}

@app.get("/api/receipts")
async def owner_list_receipts(request: Request, status: str = ""):
    """Owner: list receipt metadata (photos downloadable by id)."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    receipts = db.list_receipts(status=status)
    return {"receipts": receipts, "count": len(receipts)}

@app.post("/api/reminders/run")
async def run_appointment_reminders(request: Request):
    """Send day-before SMS reminders for upcoming appointments.

    Owner session required (the nightly server-side job calls this with the
    dashboard password). One pass: sends reminders for every appointment in
    the ~24-30h window and marks them so they're not re-sent.
    """
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    due = db.appointments_due_reminder()
    sent, skipped = 0, 0
    for a in due:
        when = ""
        try:
            when = a["scheduled_at"].strftime("%a %b %-d at %-I:%M %p")
        except Exception:
            when = str(a["scheduled_at"])
        r = send_appointment_reminder(
            a.get("customer_phone"), when, a.get("tech_name") or "",
            a.get("customer_name") or "")
        if r.get("sent"):
            db.mark_appointment_reminded(a["id"])
            sent += 1
        else:
            skipped += 1
            log.warning("Reminder failed for appointment %s: %s", a["id"], r)
    return {"success": True, "reminders_sent": sent, "skipped": skipped,
            "due_found": len(due)}

@app.get("/api/reminders/due")
async def reminders_due(request: Request):
    """Owner info: which appointments are currently in the reminder window."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    due = db.appointments_due_reminder()
    return {"due": due, "count": len(due)}

@app.get("/api/receipts/{receipt_id}/image")
async def owner_receipt_image(request: Request, receipt_id: int):
    """Owner: download a receipt photo (also used by the sync script)."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    r = db.get_receipt_image(receipt_id)
    if not r:
        return Response(content="not found", status_code=404)
    return Response(content=r["image"],
                    media_type=r.get("content_type") or "image/jpeg",
                    headers={"Content-Disposition": f'inline; filename="{r.get("filename") or "receipt.jpg"}"'})

@app.post("/api/receipts/{receipt_id}/processed")
async def owner_mark_receipt_processed(request: Request, receipt_id: int):
    """Owner/sync: mark a receipt as processed (entered into the books)."""
    if not auth.is_authenticated(request):
        return Response(content=json.dumps({"detail": "Not authenticated"}),
                        status_code=401, media_type="application/json")
    ok = db.mark_receipt_processed(receipt_id)
    return {"success": ok, "receipt_id": receipt_id}

# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    log.info("Starting Hermes on port %d", PORT)
    uvicorn.run("main:app", host="0.0.0.0", port=PORT, log_level="info")
