"""AI triage: transcript -> structured ticket routed to one or more departments (Claude), with an offline
rule-based fallback so no report is ever dropped."""
import logging
import os
import re
from typing import Literal

import anthropic
from pydantic import BaseModel, create_model

log = logging.getLogger("triage")

MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
Severity = Literal["CRITICAL", "HIGH", "MODERATE", "LOW"]
SEVERITY_RANK = {"LOW": 0, "MODERATE": 1, "HIGH": 2, "CRITICAL": 3}

SYSTEM_PROMPT = """You are the triage and routing engine for "Report Kwara," the single public emergency and civic reporting line for all 16 Local Government Areas (LGAs) of Kwara State, Nigeria. Citizens call one number; you decide which government departments must act.

You receive raw, possibly noisy voice transcripts in English, Nigerian Pidgin, Yoruba, Nupe, Bariba or Hausa, and return a structured ticket.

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

### OTHER FIELDS
- incident_summary: concise ~10-word summary
- requires_community_verification: true for non-urgent INFRASTRUCTURE reports, false for emergencies
- trust_score: 0-100, how credible and specific the report is (prank-like or vague = low)
- citizen_reply_audio_script: one short, calm, reassuring sentence in the SAME language the caller used (simple Pidgin/Yoruba if mixed) confirming that the right officials have been notified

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


def _ticket_schema(dept_ids: list[str]) -> type[BaseModel]:
    """Same shape as Ticket, but department_id may only be one of the departments that currently exist."""
    DeptId = Literal[tuple(dept_ids)]  # type: ignore[valid-type]
    A = create_model("Assignment", department_id=(DeptId, ...), severity=(Severity, ...),
                     action_required=(str, ...), reason=(str, ...))
    fields = {k: (v.annotation, ...) for k, v in Ticket.model_fields.items() if k != "assignments"}
    return create_model("Ticket", assignments=(list[A], ...), **fields)


def _system_prompt(departments: list[dict]) -> str:
    lines = [f'- "{d["id"]}": {d["name"]}. Handles: {d["handles"]}' for d in departments]
    return SYSTEM_PROMPT + "\n".join(lines)


_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic | None:
    global _client
    if _client is None and os.getenv("ANTHROPIC_API_KEY"):
        _client = anthropic.Anthropic()
    return _client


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


def triage(transcript: str, departments: list[dict]) -> tuple[Ticket, str]:
    """Returns (ticket, engine) where engine is 'claude' or 'rules'."""
    client = _get_client()
    if client and departments:
        try:
            resp = client.messages.parse(
                model=MODEL,
                max_tokens=4000,
                system=_system_prompt(departments),
                output_config={"effort": "low"},  # fast triage; raise if routing quality needs it
                messages=[{"role": "user", "content": f"Caller transcript:\n{transcript}"}],
                output_format=_ticket_schema([d["id"] for d in departments]),
            )
            if resp.stop_reason == "refusal" or resp.parsed_output is None:
                log.warning("Claude returned no ticket (stop_reason=%s); using rules", resp.stop_reason)
            else:
                return Ticket.model_validate(resp.parsed_output.model_dump()), "claude"
        except anthropic.RateLimitError:
            log.exception("Rate limited; using rules")
        except anthropic.APIStatusError as e:
            log.error("Claude API error %s; using rules", e.status_code)
        except anthropic.APIConnectionError:
            log.exception("Cannot reach Claude; using rules")
    return rule_triage(transcript, departments), "rules"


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
