"""Google Calendar .ics export → records table (one row per VEVENT).

Each record has id (the event id the Calendar API and the agent's tool use: the UID without Google's
"@google.com"), uid (as written), start, end, title, attendee_emails (a list; attendee_email is the same
list, so a setup can name either), last_modified and status.
"""
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_GOOGLE_UID_SUFFIX = "@google.com"


def _unfold(text):
    """ICS folds long lines with CRLF + space/tab; unfold before parsing."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\n ", "").replace("\n\t", "")


def _zone(tzid):
    """The zone a TZID names; None when it isn't an IANA name we know (left as wall clock time)."""
    if not tzid:
        return None
    try:
        return ZoneInfo(tzid.strip('"'))
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _parse_dt(value, tzid=None):
    value = value.strip()
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
    if "T" in value:
        try:
            local = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
        except ValueError:
            return value
        zone = _zone(tzid)
        if zone is None:
            return local.strftime("%Y-%m-%dT%H:%M:%S")
        return local.replace(tzinfo=zone).isoformat()
    if len(value) == 8:
        return datetime.strptime(value, "%Y%m%d").strftime("%Y-%m-%d")
    return value


def _param_value(line):
    """ATTENDEE;CN=Dana:mailto:x@y.com → (params dict, value)."""
    if ":" not in line:
        return {}, line
    meta, value = line.split(":", 1)
    params = {}
    if ";" in meta:
        for part in meta.split(";")[1:]:
            if "=" in part:
                k, v = part.split("=", 1)
                params[k.upper()] = v
    return params, value


def read_ics_records(text):
    records = []
    current = None
    for raw in _unfold(text).split("\n"):
        line = raw.strip()
        if not line:
            continue
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            current = {"id": "", "uid": "", "start": "", "end": "", "title": "", "attendee_emails": [],
                       "attendee_email": [], "last_modified": "", "status": ""}
            attendees = []
        elif upper == "END:VEVENT" and current is not None:
            current["attendee_emails"] = attendees
            current["attendee_email"] = attendees
            records.append(current)
            current = None
        elif current is None:
            continue
        elif upper.startswith("UID:"):
            uid = line.split(":", 1)[1]
            current["uid"] = uid
            current["id"] = uid[:-len(_GOOGLE_UID_SUFFIX)] if uid.lower().endswith(_GOOGLE_UID_SUFFIX) else uid
        elif upper.startswith("DTSTART"):
            params, value = _param_value(line)
            current["start"] = _parse_dt(value, params.get("TZID"))
        elif upper.startswith("DTEND"):
            params, value = _param_value(line)
            current["end"] = _parse_dt(value, params.get("TZID"))
        elif upper.startswith("SUMMARY:"):
            current["title"] = line.split(":", 1)[1]
        elif upper.startswith("STATUS:"):
            current["status"] = line.split(":", 1)[1]
        elif upper.startswith("LAST-MODIFIED"):
            _, value = _param_value(line)
            current["last_modified"] = _parse_dt(value)
        elif upper.startswith("ATTENDEE"):
            _, value = _param_value(line)
            email = value[7:] if value.lower().startswith("mailto:") else value
            if email:
                attendees.append(email)
    return records
