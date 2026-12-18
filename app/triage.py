"""AI triage: transcript -> structured dispatch ticket (Claude), with an offline rule-based fallback."""
import logging
import os
import re
from typing import Literal

import anthropic
from pydantic import BaseModel

log = logging.getLogger("triage")

MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")

SYSTEM_PROMPT = """You are the core AI Triage and Dispatch Engine for "Report Kwara," a civic and emergency response platform serving all 16 Local Government Areas (LGAs) of Kwara State, Nigeria.

Your job is to analyze raw, potentially noisy voice transcripts from citizens speaking in English, Nigerian Pidgin, Yoruba, Nupe, Bariba, or Hausa, and convert them into a structured, actionable dispatch ticket.

### KWARA STATE CONTEXT & GEOGRAPHY
The 16 LGAs: Asa, Baruten, Edu, Ekiti, Ifelodun, Ilorin East, Ilorin South, Ilorin West, Irepodun, Isin, Kaiama, Moro, Offa, Oke Ero, Oyun, Patigi. Major towns/landmarks include Post Office, Tanke, Oja Oba, Bode Saadu, Jebba, Share, Tsaragi, Lafiagi, Kosubosu, Omu-Aran, Erin-Ile. If a caller mentions a neighborhood or landmark, infer the correct LGA. Use exactly one of the 16 LGA names, or "Unknown".

### CLASSIFICATION RULES
category:
- SECURITY: robbery, kidnapping, suspicious armed movement, communal clash
- ACCIDENT_MEDICAL: road crash, fire outbreak, medical emergency, disease outbreak
- INFRASTRUCTURE: broken borehole, fallen pole/transformer, washed-out road/bridge, damaged school/PHC
- SPAM_UNCLEAR: prank, pocket dial, unintelligible

urgency:
- CRITICAL: immediate threat to human life; dispatch within minutes
- HIGH: major disruption or safety hazard; same-day attention
- MODERATE: non-lethal infrastructure fault; scheduled ministry repair
- LOW: minor feedback or duplicate inquiry

assigned_agency:
- Security -> "Nigeria Police Force (Kwara Command) & Local Vigilante/Amotekun"
- Road crash -> "FRSC Kwara Sector Command & Nearest General Hospital"
- Fire -> "Kwara State Fire Service"
- Water/Borehole -> "Kwara State Ministry of Water Resources & LGA Wash Unit"
- Roads/Electricity -> "Kwara State Ministry of Works / IBEDC"
- Health facility -> "Kwara State Primary Health Care Development Agency (KWSPHCDA)"
- Spam -> "None"

incident_summary: concise ~10-word summary suitable for an SMS alert.
requires_community_verification: true for INFRASTRUCTURE, false for CRITICAL emergencies.
trust_score: 0-100, how credible and specific the report is (prank-like or vague = low).
citizen_reply_audio_script: one short, calm, reassuring sentence in the SAME language the caller used (simple Pidgin/Yoruba if mixed) confirming officials have been notified."""


class Ticket(BaseModel):
    detected_language: str
    english_translation: str
    category: Literal["SECURITY", "ACCIDENT_MEDICAL", "INFRASTRUCTURE", "SPAM_UNCLEAR"]
    urgency: Literal["CRITICAL", "HIGH", "MODERATE", "LOW"]
    lga: str
    specific_landmark: str
    incident_summary: str
    assigned_agency: str
    requires_community_verification: bool
    trust_score: int
    citizen_reply_audio_script: str


_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic | None:
    global _client
    if _client is None and os.getenv("ANTHROPIC_API_KEY"):
        _client = anthropic.Anthropic()
    return _client


def triage(transcript: str) -> tuple[Ticket, str]:
    """Returns (ticket, engine) where engine is 'claude' or 'rules'."""
    client = _get_client()
    if client:
        try:
            resp = client.messages.parse(
                model=MODEL,
                max_tokens=4000,
                system=SYSTEM_PROMPT,
                output_config={"effort": "low"},  # fast triage; raise for harder cases
                messages=[{"role": "user", "content": f"Caller transcript:\n{transcript}"}],
                output_format=Ticket,
            )
            if resp.stop_reason == "refusal" or resp.parsed_output is None:
                log.warning("Claude returned no ticket (stop_reason=%s); using rules", resp.stop_reason)
            else:
                return resp.parsed_output, "claude"
        except anthropic.RateLimitError:
            log.exception("Rate limited; using rules")
        except anthropic.APIStatusError as e:
            log.error("Claude API error %s; using rules", e.status_code)
        except anthropic.APIConnectionError:
            log.exception("Cannot reach Claude; using rules")
    return rule_triage(transcript), "rules"


# ---------- Offline fallback so the system never drops a report ----------
_RULES = [
    ("SECURITY", "CRITICAL", "Nigeria Police Force (Kwara Command) & Local Vigilante/Amotekun",
     ["kidnap", "robber", "gun", "armed", "ole", "jagidi", "bandit", "shoot", "clash", "attack", "masu garkuwa"]),
    ("ACCIDENT_MEDICAL", "CRITICAL", "Kwara State Fire Service", ["fire", "ina", "burn", "gobara"]),
    ("ACCIDENT_MEDICAL", "CRITICAL", "FRSC Kwara Sector Command & Nearest General Hospital",
     ["accident", "crash", "moto", "jamba", "fara pa", "injur", "collide", "hatsari", "lu ara"]),
    ("ACCIDENT_MEDICAL", "HIGH", "Kwara State Primary Health Care Development Agency (KWSPHCDA)",
     ["cholera", "outbreak", "sick", "aisan", "pregnant", "labour", "bleeding"]),
    ("INFRASTRUCTURE", "MODERATE", "Kwara State Ministry of Water Resources & LGA Wash Unit",
     ["borehole", "water", "omi", "pump", "ruwa"]),
    ("INFRASTRUCTURE", "HIGH", "Kwara State Ministry of Works / IBEDC",
     ["transformer", "pole", "light", "nepa", "bridge", "road", "ona", "wire"]),
    ("INFRASTRUCTURE", "MODERATE", "Kwara State Primary Health Care Development Agency (KWSPHCDA)",
     ["phc", "clinic", "health centre", "health center", "nurse", "school"]),
]


def rule_triage(text: str) -> Ticket:
    from .kwara import LANDMARKS, LGAS

    t = text.lower()
    cat, urg, agency = "SPAM_UNCLEAR", "LOW", "None"
    for c, u, a, kws in _RULES:
        if any(re.search(r"\b" + re.escape(k), t) for k in kws):
            cat, urg, agency = c, u, a
            break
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
        assigned_agency=agency,
        requires_community_verification=cat == "INFRASTRUCTURE",
        trust_score=30 if cat == "SPAM_UNCLEAR" else 60,
        citizen_reply_audio_script=reply,
    )
