"""Prompts and the JSON schema the model must fill.

Bump PROMPT_VERSION whenever the prompt or schema changes in a way that should
trigger re-extraction (`python -m extractor.extract --reextract`).
"""

from __future__ import annotations

from .reference import prompt_reference

PROMPT_VERSION = "2026-12-21.1"


def _nullable(t: str) -> dict:
    return {"type": [t, "null"]}


def _obj(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


CALL = _obj(
    {
        "port": {"type": "string", "description": "Port code from the reference list, or the name as written if unknown"},
        "arr": {**_nullable("string"), "description": "Arrival time HH:MM (24h), or null"},
        "dep": {**_nullable("string"), "description": "Departure time HH:MM (24h), or null"},
    }
)

VESSEL_DAY = _obj(
    {
        "vessel": {"type": "string"},
        "date": {"type": "string", "description": "YYYY-MM-DD"},
        "status": {"type": "string", "enum": ["scheduled", "additional", "standby", "lay_up", "no_service", "cancelled"]},
        "calls": {"type": "array", "items": CALL},
        "note": _nullable("string"),
    }
)

CHANGE = _obj(
    {
        "vessel": {"type": "string"},
        "date": {"type": "string", "description": "YYYY-MM-DD of the sailing affected"},
        "route": {**_nullable("string"), "description": "Route as port codes joined by '-', e.g. KVT-AND-KVT"},
        "action": {"type": "string", "enum": ["cancelled", "postponed", "advanced", "delayed", "retimed", "rerouted", "reinstated", "additional"]},
        "new_date": _nullable("string"),
        "new_calls": {"type": "array", "items": CALL},
        "reason": _nullable("string"),
    }
)

BOOKING = _obj(
    {
        "vessel": _nullable("string"),
        "service_date": {**_nullable("string"), "description": "YYYY-MM-DD the sailing departs"},
        "route": {**_nullable("string"), "description": "Port codes joined by '-'"},
        "opens_at": {**_nullable("string"), "description": "YYYY-MM-DDTHH:MM when booking opens"},
        "quota": {"type": "string", "enum": ["general", "student", "eq", "other"]},
        "notes": _nullable("string"),
    }
)

MOVEMENT = _obj(
    {
        "vessel": {"type": "string"},
        "port": {"type": "string"},
        "event": {"type": "string", "enum": ["departed", "arrived", "berthed", "eta", "boarding"]},
        "at": {"type": "string", "description": "YYYY-MM-DDTHH:MM, local time (IST)"},
    }
)

RESULT_PROPS = {
    "kind": {
        "type": "string",
        "enum": ["full_schedule", "daily_programme", "revision", "booking_notice", "movement", "fares_or_rules", "other"],
    },
    "summary": {"type": "string", "description": "One short sentence"},
    "coverage_from": _nullable("string"),
    "coverage_to": _nullable("string"),
    "vessels_covered": {"type": "array", "items": {"type": "string"}},
    "vessel_days": {"type": "array", "items": VESSEL_DAY},
    "changes": {"type": "array", "items": CHANGE},
    "bookings": {"type": "array", "items": BOOKING},
    "movements": {"type": "array", "items": MOVEMENT},
}
RESULT = _obj(RESULT_PROPS)

TELEGRAM_BATCH = _obj(
    {
        "posts": {
            "type": "array",
            "items": _obj({"post_id": {"type": "integer"}, **RESULT_PROPS}),
        }
    }
)

SYSTEM = f"""You turn announcements about Lakshadweep passenger ships and high speed craft (HSC) into structured data. The data feeds a public timetable archive, so copy what the source says and never invent sailings, times or dates.

{prompt_reference()}

All times are Indian Standard Time. Write dates as YYYY-MM-DD, times as HH:MM (24 hour), and timestamps as YYYY-MM-DDTHH:MM. Use port codes from the list above; if a port is not in the list, write its name as given. Use vessel names from the list above (e.g. "MV Lakshadweep Sea" for "L/Sea", "HSC Cheriyapani" for "C/PANI").

How to fill each part:

kind: full_schedule for a timetable covering many days (usually a PDF grid); daily_programme for a list of the routes sailing on one day; revision for a cancellation, postponement, delay, retiming or added sailing; booking_notice when the main point is when ticket booking opens; movement for live reports of a vessel departing, arriving or an ETA; fares_or_rules for fare tables, freight charges, quota rules and other notices with no sailings; other for anything else.

coverage_from, coverage_to, vessels_covered: only for a full_schedule, the date range and the vessels it says it covers. Otherwise null, null and [].

vessel_days: one entry per vessel per date shown in a schedule grid or daily programme. calls lists the ports for that vessel on that date in sailing order, each with the arrival and departure time printed for it. Conventions in these schedules:
- "Arrival and departure times are given below each port name". In "KVT/AGT/KVT 0600-0630/1100-1130/1500" the first port's pair is reporting and departure, so KVT dep 06:30 (arr null), AGT arr 11:00 dep 11:30, the last KVT arr 15:00 (dep null). Pairs separate with "/" or ". ".
- In ship grids "KVT AGT 0800-1100. 1400-1600" means KVT arr 08:00 dep 11:00, AGT arr 14:00 dep 16:00. "KOCHI Arr.0700" is an arrival, "KOCHI Dept.1430" a departure, "KOCHI/KOCHI Arr.0700/Dept.1800" one call with both.
- A missing time (e.g. "1530-" at the end) is null. Fix obvious typos ("070-0830" is 07:00-08:30, "150 0" is 15:00, "1230-1400//1600" is 12:30-14:00 then 16:00) and mention each fix in note. If a time cannot be read sensibly, use null and say so in note.
- STANDBY, LAY UP, "###" or an empty cell: status standby, lay_up or no_service with no calls. A daily programme that lists routes without times gives calls with null times.
- If a column header does not name a vessel (for example it shows only a number), set vessel to "UNKNOWN column N: <header text>" with N counted from 1 for the first vessel column. Do not guess the vessel.

changes: one entry per sailing that the source cancels, postpones, advances, delays, retimes, reroutes, reinstates or adds. date is the original sailing date. For postponed/advanced give new_date. Give new_calls only when new times or ports are stated; otherwise [].

bookings: one entry per sailing (or per group of sailings) whose booking opening is announced. opens_at is when booking opens. Quota is student or eq when the seats are reserved for that group; otherwise general. When a student or EQ window is announced next to the general opening, add a separate entry for it.

A booking notice or daily programme that names a vessel's route for a date also gives one vessel_days entry per vessel and date (status additional if it says additional, otherwise scheduled), with the route's ports as calls. Fill a time only where the notice states it (e.g. "ETD from Kavaratti 0630hrs" is dep 06:30 at KVT). For a ship notice listing several dates and ports ("22.12.2026 Kochi, 23.12.2026 Minicoy"), give one entry per date.

movements: live reports. "Departed Kadmath 1235, ETA Agatti 1445" gives two entries: departed KDT at 12:35 and eta AGT at 14:45. "Arrived", "reached", "anchored" are arrived; "berthed", "alongside" are berthed; "boarding commenced" is boarding. Use the post date unless another date is stated, and roll over midnight when an ETA is clearly the next day. Only passenger ships and HSCs from the list; skip cargo vessels, MSVs, fishing boats, tankers and helicopters.

Leave arrays empty when they do not apply. summary is one short sentence in English."""


def irctc_user_text(item: dict, layout_text: str | None) -> str:
    parts = [
        "Source: IRCTC Lakshadweep alerts page.",
        f"Announcement type: {item.get('announcementType')}",
        f"Published (site time, IST): {item.get('updatedAt')}",
        f"Title: {(item.get('title') or '').strip()}",
        f"Text:\n{(item.get('description') or '').strip() or '(none)'}",
    ]
    if layout_text:
        parts.append(
            "The attached PDF is the announcement's document. Its text layer, extracted with "
            "pdftotext -layout, follows. Read the table from the PDF itself and use the text to "
            "check characters; the text columns are often misaligned.\n\n" + layout_text
        )
    return "\n".join(parts)


def telegram_user_text(posts: list[dict]) -> str:
    lines = [
        "Source: posts from the @lakport Telegram channel, written by port and ship staff. "
        "Return one entry in posts for every post below, in the same order, with its post_id. "
        "Most posts are movement reports; posts about cargo vessels, helicopters or anything else "
        "irrelevant get kind other and empty arrays.",
        "",
    ]
    for p in posts:
        lines.append(f"--- post_id {p['id']}, posted {p['posted_ist']} IST")
        lines.append(p["text"].strip())
    return "\n".join(lines)
