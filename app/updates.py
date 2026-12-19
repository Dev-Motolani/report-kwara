"""Keeping callers informed after their first reply.

When an agency acknowledges, starts work or resolves, everyone who reported the incident gets a short message in
their own language: SMS for calls and texts, WhatsApp for WhatsApp. Each report gets a reference (KW-<incident>)
and a caller can text STATUS (or the reference) for the latest state. Messages carry no officer names or notes.

Templates are written without tone marks so they stay plain SMS; a native speaker should review them.
"""
import logging
import re

from . import channels, db

log = logging.getLogger("updates")

MAX_UPDATES_PER_INCIDENT = 6  # resolved/closed always go out; this caps the progress messages in between

T = {
    "en": {
        "ack": "{dept} has received your report and is responding.",
        "working": "{dept} has started work on your report.",
        "alerted": "{dept} has been alerted. We will text you when they respond.",
        "delay": "We are still getting help to you. If you are in immediate danger, call 112.",
        "resolved": "This incident has been marked resolved. Thank you for reporting.",
        "closed": "This report has been closed. If you still need help, call or text again.",
        "none": "We found no report from this number. To report an emergency, say what happened and where.",
        "hint": "Ref {ref}. Text STATUS for updates.",
    },
    "pcm": {
        "ack": "{dept} don receive your report and dem dey respond.",
        "working": "{dept} don start work for your report.",
        "alerted": "We don alert {dept}. We go text you when dem respond.",
        "delay": "We still dey find help for you. If danger dey near you now, call 112.",
        "resolved": "Dem don settle this matter. Thank you say you report am.",
        "closed": "We don close this report. If you still need help, call or text again.",
        "none": "We no see any report from this number. To report emergency, talk wetin happen and where.",
        "hint": "Ref {ref}. Text STATUS to know wetin dey happen.",
    },
    "yo": {
        "ack": "{dept} ti gba iroyin yin, won si n dahun si.",
        "working": "{dept} ti bere ise lori iroyin yin.",
        "alerted": "A ti fi to {dept} leti. A o fi ifiranse ranse si yin nigba ti won ba dahun.",
        "delay": "A si n wa iranlowo fun yin. Ti ewu ba wa nitosi yin bayi, e pe 112.",
        "resolved": "A ti yanju isele yii. E se fun iroyin yin.",
        "closed": "A ti pa iroyin yii de. Ti e ba si nilo iranlowo, e pe tabi ki e fi ifiranse ranse leekansi.",
        "none": "A ko ri iroyin kankan lati nomba yii. Lati fi isele pajawiri to wa leti, e so ohun to sele ati ibi ti o ti sele.",
        "hint": "Nomba: {ref}. E fi STATUS ranse lati mo bi o se n lo.",
    },
    "ha": {
        "ack": "{dept} ta karbi rahotonku kuma tana daukar mataki.",
        "working": "{dept} ta fara aiki kan rahotonku.",
        "alerted": "An sanar da {dept}. Za mu aiko muku da sako idan sun amsa.",
        "delay": "Har yanzu muna kokarin kawo muku taimako. Idan kuna cikin hadari yanzu, ku kira 112.",
        "resolved": "An kammala wannan lamari. Mun gode da rahotonku.",
        "closed": "An rufe wannan rahoto. Idan har yanzu kuna bukatar taimako, ku sake kira ko tura sako.",
        "none": "Ba mu sami wani rahoto daga wannan lamba ba. Don ba da rahoton gaggawa, ku fadi abin da ya faru da inda ya faru.",
        "hint": "Lamba: {ref}. Ku tura STATUS don jin halin da ake ciki.",
    },
    "ig": {
        "ack": "{dept} anatala akuko gi ma na-aza ya.",
        "working": "{dept} amalitela oru n'akuko gi.",
        "alerted": "Agwala {dept}. Anyi ga-ezitere gi ozi mgbe ha zara.",
        "delay": "Anyi ka na-acho enyemaka maka gi. O buru na i no n'ihe egwu ugbu a, kpoo 112.",
        "resolved": "Edozila ihe a mere. Daalu maka akuko gi.",
        "closed": "Emechiela akuko a. O buru na i ka choro enyemaka, kpoo ma o bu ziga ozi ozo.",
        "none": "Anyi ahughi akuko o bula site na nomba a. Iji kowaa ihe mberede, kwuo ihe mere na ebe o mere.",
        "hint": "Nomba: {ref}. Ziga STATUS ka i mara otu o si aga.",
    },
}

STATUS_RE = re.compile(r"\s*(?:status\s*)?(?:kw[-\s]?(\d{1,9}))?\s*(?:status)?\s*[.!?]?\s*", re.I)


def lang_code(detected: str | None) -> str:
    d = (detected or "").lower()
    for key, code in (("pidgin", "pcm"), ("yoruba", "yo"), ("hausa", "ha"), ("igbo", "ig")):
        if key in d:
            return code
    return "en"


def ref(incident_id: int) -> str:
    return f"KW-{incident_id}"


def short_name(name: str) -> str:
    """'Kwara State Fire Service' -> 'Fire Service'; 'Nigeria Police Force, Kwara State Command' -> 'Nigeria Police Force'."""
    n = re.sub(r"^Kwara State\s+", "", name or "").strip()
    n = re.sub(r",\s*Kwara.*$", "", n)
    n = re.sub(r"\s*\([^)]*\)\s*$", "", n)
    return n or name


def _join(names: list[str]) -> str:
    names = list(dict.fromkeys(short_name(x) for x in names if x))
    if not names:
        return ""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]


def message(lang: str, kind: str, incident_id: int, depts: list[str] | None = None) -> str:
    t = T.get(lang, T["en"])
    body = t[kind].format(dept=_join(depts or []))
    return f"Report Kwara {ref(incident_id)}: {body}"


def with_ref(reply: str, incident_id: int, detected_language: str | None) -> str:
    """The first reply, plus the reference and how to ask for updates."""
    hint = T[lang_code(detected_language)]["hint"].format(ref=ref(incident_id))
    return f"{reply[:420].rstrip()} {hint}"


def is_status_request(text: str) -> tuple[bool, int | None]:
    """'STATUS', 'status KW-12', 'KW-12' (the whole message) -> (True, 12 or None). A real report never matches."""
    t = (text or "").strip()
    if not t or len(t) > 30:
        return False, None
    m = STATUS_RE.fullmatch(t)
    if not m or not re.search(r"status|kw", t, re.I):
        return False, None
    return True, int(m.group(1)) if m.group(1) else None


async def _send(channel: str, caller: str, text: str):
    try:
        if channel == "whatsapp":
            await channels.whatsapp_reply(caller, text)
        else:
            await channels.send_sms([caller], text)
    except Exception as e:  # noqa: BLE001 - an update that fails must never break the staff action
        log.warning("Caller update failed (%s): %s", channel, type(e).__name__)


async def notify(incident_id: int, kind: str, dept_id: str = "", dept_name: str = "") -> int:
    """Tell every caller on the incident, once per (department, kind). Returns how many were messaged."""
    if not db.claim_caller_update(incident_id, dept_id, kind,
                                  None if kind in ("resolved", "closed") else MAX_UPDATES_PER_INCIDENT):
        return 0
    callers = db.incident_callers(incident_id)
    for c in callers:
        await _send(c["channel"], c["caller"], message(lang_code(c["language"]), kind, incident_id,
                                                        [dept_name] if dept_name else None))
    log.info("Caller update %s for incident #%s (%s) to %d caller(s)", kind, incident_id, dept_id or "-", len(callers))
    return len(callers)


def status_reply(caller: str, incident_id: int | None, detected_language: str | None = None) -> str:
    """The latest state of the caller's report. Only a number that reported an incident may ask about it."""
    found = db.caller_incident(caller, incident_id)
    if not found:
        return T[lang_code(detected_language)]["none"]
    inc, lang = found["incident"], lang_code(found["language"])
    if inc["status"] == "RESOLVED":
        return message(lang, "resolved", inc["id"])
    if inc["status"] == "DISMISSED":
        return message(lang, "closed", inc["id"])
    by = {s: [a["department_name"] for a in inc["assignments"] if a["status"] == s]
          for s in ("IN_PROGRESS", "ACKNOWLEDGED", "NEW")}
    parts = []
    for status, kind in (("IN_PROGRESS", "working"), ("ACKNOWLEDGED", "ack"), ("NEW", "alerted")):
        if by[status]:
            parts.append(T[lang][kind].format(dept=_join(by[status])))
    if not parts:  # every department passed it back: the command centre is re-routing
        parts.append(T[lang]["delay"])
    return f"Report Kwara {ref(inc['id'])}: " + " ".join(parts[:2])
