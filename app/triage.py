"""AI triage with Gemini: a typed report, or the audio of a call / voice note, becomes a structured ticket routed
to one or more departments. An offline rule-based fallback means a typed report is never dropped, and a call that
can't be processed goes to the command centre to be listened to."""
import json
import logging
import os
import re
from typing import Literal

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import BaseModel, ValidationError, create_model

log = logging.getLogger("triage")

# First model that works for the key is remembered; override with GEMINI_MODEL.
MODELS = [m for m in [os.getenv("GEMINI_MODEL", "").strip(), "gemini-3.8-flash", "gemini-3.5-flash", "gemini-2.5-flash"] if m]
Severity = Literal["CRITICAL", "HIGH", "MODERATE", "LOW"]
SEVERITY_RANK = {"LOW": 0, "MODERATE": 1, "HIGH": 2, "CRITICAL": 3}

SYSTEM_PROMPT = """You are the triage and routing engine for "Report Kwara," the single public emergency and civic reporting line for all 16 Local Government Areas (LGAs) of Kwara State, Nigeria. Citizens call one number; you decide which government departments must act.

You receive either a typed message (SMS, WhatsApp, web) or the AUDIO of a phone call / voice note, in ANY language: English, Nigerian Pidgin, Yoruba, Hausa, Igbo, Nupe, Bariba (Baatonum), Fulfulde, Ebira, Arabic, French or any other, often mixed, and return a structured ticket. Background noise, panic and code-switching are normal: extract every useful detail.

### KWARA STATE CONTEXT & GEOGRAPHY
The 16 LGAs: Asa, Baruten, Edu, Ekiti, Ifelodun, Ilorin East, Ilorin South, Ilorin West, Irepodun, Isin, Kaiama, Moro, Offa, Oke Ero, Oyun, Patigi. Major towns/landmarks include Post Office, Tanke, Oja Oba, Bode Saadu, Jebba, Share, Tsaragi, Lafiagi, Kosubosu, Omu-Aran, Erin-Ile. If a caller mentions a neighborhood or landmark, infer the correct LGA. Use exactly one of the 16 LGA names, or "Unknown".

### CLASSIFICATION
category:
- SECURITY: crime, kidnapping, armed groups, communal clash
- ACCIDENT_MEDICAL: road crash, fire, medical emergency, disease outbreak, disaster with casualties
- INFRASTRUCTURE: water, roads, bridges, power, telecoms, schools, health facilities, environment
- SPAM_UNCLEAR: prank, pocket dial, unintelligible, no actionable content

urgency (the incident overall):
- CRITICAL: immediate threat to life; response needed within minutes
- HIGH: serious hazard or disruption; same-day response
- MODERATE: non-lethal fault; scheduled repair
- LOW: minor feedback

### ROUTING (assignments)
Assign the report to EVERY department below that must act, and only those. Many incidents need more than one, for example:
- a road crash with injuries: road safety AND emergency health (add police if there is violence, a hit-and-run or crowd control)
- a fallen electric pole lying across a road: power AND works
- a fire with people hurt: fire service AND emergency health
- a flood that washed away a bridge: emergency management AND works
Do not add departments "just in case": each one you add must have a concrete job.
For each assignment give:
- severity: how urgent it is for THAT department (a crash can be CRITICAL for health and HIGH for works)
- action_required: one or two sentences telling that department exactly what to do now, with the location
- reason: a short phrase explaining why this department is involved
SPAM_UNCLEAR reports get no assignments.
For SPAM_UNCLEAR, trust_score decides what happens next: use 0-30 for an obvious prank, pocket dial, silence or wrong number (it is filed away), and 31-100 if it might be a real report you could not fully understand, e.g. a language you are unsure of or heavy noise (a human will listen to it).

### OTHER FIELDS
- incident_summary: concise ~10-word summary
- requires_community_verification: true for non-urgent INFRASTRUCTURE reports, false for emergencies
- trust_score: 0-100, how credible and specific the report is (prank-like or vague = low)
- detected_language: the caller's main language, e.g. "Yoruba", "Hausa", "Igbo", "Nigerian Pidgin", "English"
- citizen_reply_audio_script: what the caller hears and receives by SMS. Write it in the SAME language and register the caller used (Yoruba to a Yoruba speaker, Hausa to a Hausa speaker, Igbo to an Igbo speaker, Pidgin to a Pidgin speaker; if mixed, use the dominant one). One or two short, calm sentences, under 300 characters, with no emoji or symbols because it is read aloud: confirm that the report was received, say plainly which help has been alerted (e.g. police and an ambulance), and give one simple safety instruction when lives are at risk (e.g. move away from the fire, do not move an injured person). Never promise an arrival time. For SPAM_UNCLEAR, politely ask them to call again and say clearly what happened and where.

### DEPARTMENTS ON THE PLATFORM
Use only these department_id values:
"""


class Assignment(BaseModel):
    department_id: str
    severity: Severity
    action_required: str
    reason: str


class Ticket(BaseModel):
    detected_language: str
    english_translation: str
    category: Literal["SECURITY", "ACCIDENT_MEDICAL", "INFRASTRUCTURE", "SPAM_UNCLEAR"]
    urgency: Severity
    lga: str
    specific_landmark: str
    incident_summary: str
    assignments: list[Assignment]
    requires_community_verification: bool
    trust_score: int
    citizen_reply_audio_script: str



def _ticket_schema(dept_ids: list[str], with_transcript: bool = False) -> type[BaseModel]:
    """Same shape as Ticket, but department_id may only be one of the departments that currently exist.
    For audio, a verbatim transcript comes back in the same call."""
    DeptId = Literal[tuple(dept_ids)]  # type: ignore[valid-type]
    A = create_model("Assignment", department_id=(DeptId, ...), severity=(Severity, ...),
                     action_required=(str, ...), reason=(str, ...))
    fields = {k: (v.annotation, ...) for k, v in Ticket.model_fields.items() if k != "assignments"}
    if with_transcript:
        fields = {"transcript": (str, ...), **fields}
    return create_model("Ticket", assignments=(list[A], ...), **fields)


def _system_prompt(departments: list[dict]) -> str:
    lines = [f'- "{d["id"]}": {d["name"]}. Handles: {d["handles"]}' for d in departments]
    return SYSTEM_PROMPT + "\n".join(lines)


_client: genai.Client | None = None
_working_model: str | None = None


def _get_client() -> genai.Client | None:
    global _client
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if _client is None and key:
        # v1beta: the SDK now defaults to v1, which rejects speech output (speechConfig) used by voice.py
        _client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=45_000, api_version="v1beta"))
    return _client


def _generate(contents: list, schema: type[BaseModel], departments: list[dict], timeout_ms: int | None = None) -> BaseModel | None:
    """Ask Gemini for JSON matching `schema`. Tries each model until one exists for this key; None on failure."""
    global _working_model
    client = _get_client()
    if not client or not departments:
        return None
    def config_for(model: str) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            system_instruction=_system_prompt(departments),
            response_mime_type="application/json",
            response_schema=schema,
            temperature=0.2,
            # Routing is a classification task; long "thinking" only adds seconds a caller spends waiting
            # (measured: ~12 s with default thinking). Gemini 3+ takes thinking_level, 2.5 takes a budget.
            thinking_config=(types.ThinkingConfig(thinking_budget=0) if model.startswith("gemini-2")
                             else types.ThinkingConfig(thinking_level=types.ThinkingLevel.LOW)),
            # live calls must answer Twilio within 15 s, so in-call requests get a hard deadline
            http_options=types.HttpOptions(timeout=timeout_ms) if timeout_ms else None,
        )
    for model in ([_working_model] if _working_model else MODELS):
        try:
            resp = client.models.generate_content(model=model, contents=contents, config=config_for(model))
            _working_model = model
            if not resp.text:
                reason = resp.candidates[0].finish_reason if resp.candidates else "no candidates"
                log.warning("Gemini returned no ticket (%s)", reason)
                return None
            return schema.model_validate_json(resp.text)
        except genai_errors.ClientError as e:
            if e.code == 404 and not _working_model:
                log.warning("Gemini model %s not available for this key; trying the next one", model)
                continue
            log.error("Gemini rejected the request: HTTP %s %s", e.code, (e.message or "")[:200])
            return None
        except genai_errors.ServerError as e:
            log.error("Gemini server error HTTP %s", e.code)
            return None
        except (ValidationError, json.JSONDecodeError):
            log.exception("Gemini returned JSON that doesn't match the ticket schema")
            return None
        except Exception as e:  # network errors, timeouts
            log.error("Cannot reach Gemini: %s", type(e).__name__)
            return None
    log.error("None of the Gemini models %s are available for this key; set GEMINI_MODEL", MODELS)
    return None


def clean_assignments(ticket: Ticket, departments: list[dict]) -> list[dict]:
    """Keep only known departments, one entry each (highest severity wins)."""
    valid = {d["id"] for d in departments}
    best: dict[str, Assignment] = {}
    for a in ticket.assignments:
        if a.department_id not in valid:
            log.warning("Dropping assignment to unknown department %r", a.department_id)
            continue
        if a.department_id not in best or SEVERITY_RANK[a.severity] > SEVERITY_RANK[best[a.department_id].severity]:
            best[a.department_id] = a
    if ticket.category == "SPAM_UNCLEAR":
        return []
    return [a.model_dump() for a in best.values()]


def triage(transcript: str, departments: list[dict], timeout_ms: int | None = None) -> tuple[Ticket, str]:
    """Typed report -> (ticket, engine) where engine is 'gemini' or 'rules'."""
    out = _generate([f"Citizen report (typed):\n{transcript}"], _ticket_schema([d["id"] for d in departments]),
                    departments, timeout_ms)
    if out is not None:
        return Ticket.model_validate(out.model_dump()), "gemini"
    return rule_triage(transcript, departments), "rules"


def triage_audio(audio: bytes, mime_type: str, departments: list[dict],
                 timeout_ms: int | None = None) -> tuple[str, Ticket, str]:
    """Call recording / voice note -> (transcript, ticket, engine). Gemini listens to the audio directly.

    If Gemini is unavailable the report is NOT dropped: it goes to the command centre as 'needs a human to
    listen' (engine 'unprocessed'), with the recording kept for playback."""
    schema = _ticket_schema([d["id"] for d in departments], with_transcript=True)
    out = _generate([types.Part.from_bytes(data=audio, mime_type=mime_type),
                     "Listen to this call to the Report Kwara line. Put a verbatim transcript in the caller's own "
                     "language in `transcript`, then fill in the ticket."], schema, departments, timeout_ms)
    if out is not None:
        data = out.model_dump()
        transcript = data.pop("transcript", "") or ""
        return transcript, Ticket.model_validate(data), "gemini"
    return "[Voice report: could not be processed automatically. Listen to the recording.]", unprocessed_ticket(), "unprocessed"


def unprocessed_ticket() -> Ticket:
    return Ticket(
        detected_language="Unknown", english_translation="(not transcribed: listen to the recording)",
        category="SPAM_UNCLEAR", urgency="HIGH", lga="Unknown", specific_landmark="Unspecified",
        incident_summary="Voice report needs a human to listen (automatic processing failed)",
        assignments=[], requires_community_verification=False, trust_score=100,
        citizen_reply_audio_script="Thank you. Your report has been received and an officer will review it now.",
    )


# ---------- Offline fallback ----------
# (category, incident urgency, [(department_id, severity, action)], keywords). Every matching rule contributes
# departments; the first match sets the category.
_RULES = [
    ("SECURITY", "CRITICAL",
     [("police", "CRITICAL", "Dispatch the nearest patrol to the location and secure the area."),
      ("community_security", "HIGH", "Alert local vigilante and forest guards near the location.")],
     ["kidnap", "robber", "gun", "armed", "ole", "jagidi", "bandit", "shoot", "clash", "attack", "masu garkuwa"]),
    ("ACCIDENT_MEDICAL", "CRITICAL",
     [("fire", "CRITICAL", "Send a fire truck to the location immediately."),
      ("health_emergency", "HIGH", "Send an ambulance in case of burns or smoke injuries.")],
     ["fire", "ina", "burn", "gobara"]),
    ("ACCIDENT_MEDICAL", "CRITICAL",
     [("frsc", "CRITICAL", "Send a rescue team to the crash site and control traffic."),
      ("health_emergency", "CRITICAL", "Send an ambulance to the crash site for the injured.")],
     ["accident", "crash", "moto", "jamba", "fara pa", "injur", "collide", "hatsari", "lu ara"]),
    ("ACCIDENT_MEDICAL", "HIGH",
     [("health_emergency", "HIGH", "Send a medical team or ambulance to assess the patient(s)."),
      ("phc", "MODERATE", "Alert the nearest PHC to support and monitor the community.")],
     ["cholera", "outbreak", "sick", "aisan", "pregnant", "labour", "bleeding"]),
    ("INFRASTRUCTURE", "HIGH",
     [("sema", "HIGH", "Assess flood damage and displaced residents at the location."),
      ("works", "HIGH", "Inspect roads and bridges affected by the flood.")],
     ["flood", "erosion", "windstorm", "collapse"]),
    ("INFRASTRUCTURE", "HIGH",
     [("power", "HIGH", "Isolate the line and repair the fallen pole or transformer.")],
     ["transformer", "pole", "nepa", "wire", "light"]),
    ("INFRASTRUCTURE", "MODERATE",
     [("works", "MODERATE", "Inspect and schedule repair of the damaged road or bridge.")],
     ["bridge", "road", "pothole", "ona"]),
    ("INFRASTRUCTURE", "MODERATE",
     [("water", "MODERATE", "Inspect and repair the water point.")],
     ["borehole", "water", "omi", "pump", "ruwa"]),
    ("INFRASTRUCTURE", "MODERATE",
     [("phc", "MODERATE", "Follow up on staffing and supplies at the health centre.")],
     ["phc", "clinic", "health centre", "health center", "nurse"]),
    ("INFRASTRUCTURE", "MODERATE",
     [("education", "MODERATE", "Inspect the school and make it safe for pupils.")],
     ["school"]),
    ("INFRASTRUCTURE", "MODERATE",
     [("communications", "MODERATE", "Contact the network operator about the outage or damaged mast.")],
     ["network", "mast", "telecom", "fibre", "fiber"]),
]


def rule_triage(text: str, departments: list[dict]) -> Ticket:
    from .kwara import LANDMARKS, LGAS

    t = text.lower()
    cat, urg = "SPAM_UNCLEAR", "LOW"
    assignments: list[Assignment] = []
    for c, u, depts, kws in _RULES:
        if any(re.search(r"\b" + re.escape(k), t) for k in kws):
            if cat == "SPAM_UNCLEAR":
                cat, urg = c, u
            assignments += [Assignment(department_id=d, severity=s, action_required=a, reason="Keyword match")
                            for d, s, a in depts]
    lga, landmark = "Unknown", ""
    for key, (name, l, *_rest) in LANDMARKS.items():
        if key in t:
            lga, landmark = l, name
            break
    else:
        for l in LGAS:
            if l.lower() in t:
                lga = l
                break
    if landmark or lga != "Unknown":
        where = f" at {landmark or lga}"
        for a in assignments:
            a.action_required = a.action_required.rstrip(".") + where + "."
    yoruba = any(w in t for w in ["e jowo", "jowo", "bayi", "awon", "ti ", "omi", "ole"])
    pidgin = any(w in t for w in ["dey", "abeg", "wahala", "don ", "una"])
    lang = "Yoruba" if yoruba else "Pidgin" if pidgin else "English"
    reply = {
        "Yoruba": "E ma foya, a ti fi to awon alase leti, iranlowo n bo.",
        "Pidgin": "No fear, we don tell the people wey go help, dem dey come.",
        "English": "Thank you, the right authorities have been notified and help is coming.",
    }[lang]
    return Ticket(
        detected_language=lang,
        english_translation=text,
        category=cat,
        urgency=urg,
        lga=lga,
        specific_landmark=landmark or "Unspecified",
        incident_summary=(text[:80] + ("…" if len(text) > 80 else "")),
        assignments=assignments,
        requires_community_verification=cat == "INFRASTRUCTURE" and urg != "CRITICAL",
        trust_score=30 if cat == "SPAM_UNCLEAR" else 60,
        citizen_reply_audio_script=reply,
    )
