"""Google Calendar .ics export → records table (one row per VEVENT)."""
from datetime import datetime


def _unfold(text):
    """ICS folds long lines with CRLF + space/tab; unfold before parsing."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.replace("\n ", "").replace("\n\t", "")


def _parse_dt(value):
    value = value.strip()
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
    if "T" in value:
        try:
            return datetime.strptime(value[:15], "%Y%m%dT%H%M%S").strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return value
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
            current = {"id": "", "start": "", "end": "", "title": "", "attendee_emails": "",
                       "last_modified": "", "status": ""}
            attendees = []
        elif upper == "END:VEVENT" and current is not None:
            current["attendee_emails"] = ",".join(attendees)
            records.append(current)
            current = None
        elif current is None:
            continue
        elif upper.startswith("UID:"):
            current["id"] = line.split(":", 1)[1]
        elif upper.startswith("DTSTART"):
            _, value = _param_value(line)
            current["start"] = _parse_dt(value)
        elif upper.startswith("DTEND"):
            _, value = _param_value(line)
            current["end"] = _parse_dt(value)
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
