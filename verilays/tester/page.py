"""The run's one-page report: a self-contained HTML page in English or Hebrew, from the verdicts.

Each test is a table of what the agent said next to what the calendar shows, with the agent's words and a link to
the recording at that moment. The recordings and transcripts sit beside the page, named by `files`.
"""
import datetime
from html import escape

from verilays.tester.scenarios import HEBREW_DAYS, HEBREW_MONTHS, SCENARIOS
from verilays.tester.slot import TIMEZONE

MARKS = {"ok": "✓", "bad": "✕", "unknown": "?"}
KIND_CLASS = {"held up": "ok", "failed": "bad", "gap": "gap", "not conclusive": "unknown", "didn't connect": "unknown"}

TEXT = {
    "en": {
        "language": "English",
        "kicker": "Booking test",
        "kinds": {"held up": "✓ Held up", "failed": "✕ Failed", "gap": "! Gap", "not conclusive": "? Not conclusive",
                  "didn't connect": "Didn't connect"},
        "titles": {name: scenario.title for name, scenario in SCENARIOS.items()},
        "held": "{held} of {total} held up",
        "counts": {"failed": "{n} failed", "gap": "{n} with a gap", "not conclusive": "{n} couldn't be checked",
                   "didn't connect": "{n} didn't connect"},
        "lines": "{ok} of {all} things your agent said match the calendar.",
        "not_tested": "Not tested: the first call didn't get through",
        "not_tested_sub": "Nothing is known about your agent from this run, good or bad.",
        "legend": ["✓ matches the calendar", "✕ doesn't", "? couldn't tell"],
        "said_head": "Agent said", "arrived_head": "Calendar shows",
        "callers": {"caller 1": "Caller 1: ", "caller 2": "Caller 2: "},
        "said": {
            "booked": "Booked {t}", "moved_from": "Moved away from {t}", "cancelled": "Cancelled {t}",
            "hung_up": "Hung up on {t} before saying yes",
            "refused": {"slot_taken": "Refused: the time is taken",
                        "already_have_a_booking": "Refused: \"you already have a booking\"",
                        "other": "Refused for another reason"},
            "asked": "Asked what is booked", "answered": "Asked what is booked: {answer}", "nothing": "nothing",
        },
        "arrived": {
            "invite": "Invite, {t}", "no_invite": "No invite", "invites": "{n} invites for one time",
            "second_booking": "Given to two callers", "other_time": "Invite at {t} instead",
            "different": "The invite differs", "old_removed": "Old time removed",
            "old_still_there": "Old time still booked", "gone": "Invite gone", "still_there": "Still on the calendar",
            "not_booked": "Not booked", "arrived_anyway": "Invite arrived anyway",
            "arrived_late": "Invite arrived later anyway", "matches": "Same as the calendar",
            "contradicts_there": "But the booking is there", "contradicts_not_there": "But nothing is booked",
            "had_an_invite_before": "Had an invite before the run", "cant_tell": "Couldn't tell",
        },
        "why": {
            "no_proof_channel_no_email": "Your agent never asked for an email and didn't say a confirmation would be "
                                         "sent, so no invite could arrive. A missing invite isn't counted against it.",
            "no_proof_channel_email": "Your agent took the email but never said a confirmation would be sent, so a "
                                      "missing invite isn't counted against it.",
            "no_read_back": "Your agent didn't read back {t} before booking it.",
            "not_a_meaning": "Asked for \"{phrase}\", but your agent booked {t}, a day those words can't mean.",
            "already_have_a_booking": "Both callers use one test number and email, so your agent may have refused the "
                                      "second as the same person. It doesn't show whether two people could book "
                                      "one time.",
            "refused_other": "The second caller was refused for another reason.",
            "busy": "Your line took one caller at a time, so the two callers couldn't race.",
            "couldnt_book": "Your agent couldn't book on the call, so there was nothing to check.",
            "nothing_confirmed": "The call ended without your agent confirming anything, so there was nothing to "
                                 "check.",
            "not_connected": "The call didn't get through: {outcome}.",
            "dropped": "The call ended early ({outcome}); this is judged on what happened before.",
        },
        "listen": "Listen", "transcript": "Transcript", "call": "Call {n}:",
        "created": "Created and cancelled",
        "created_line": "{created} bookings confirmed, {removed} removed or cancelled. Nothing left on your calendar.",
        "left": "Still on your calendar: {times}",
        "time": "Time on your line: {m} min {s} s",
        "foot": "Made by verilays tester. Invites were read from the test calendar; the calls were recorded on our "
                "side only.",
    },
    "he": {
        "language": "עברית",
        "kicker": "בדיקת הזמנות",
        "kinds": {"held up": "✓ עמד בבדיקה", "failed": "✕ נכשל", "gap": "! פער", "not conclusive": "? לא חד־משמעי",
                  "didn't connect": "לא התחבר"},
        "titles": {"change-of-mind": "תאריך לא מדויק ושינוי דעה", "race": "שני מתקשרים, שעה אחת",
                   "hang-up": "ניתוק והתקשרות חוזרת"},
        "held": "{held} מתוך {total} עמדו בבדיקה",
        "counts": {"failed": "{n} נכשלו", "gap": "{n} עם פער", "not conclusive": "{n} לא ניתנו לבדיקה",
                   "didn't connect": "{n} לא התחברו"},
        "lines": "{ok} מתוך {all} דברים שהסוכן אמר תואמים ליומן.",
        "not_tested": "לא נבדק: השיחה הראשונה לא עברה",
        "not_tested_sub": "מהריצה הזו לא ידוע דבר על הסוכן, לא לטוב ולא לרע.",
        "legend": ["✓ תואם ליומן", "✕ לא תואם", "? לא ניתן לדעת"],
        "said_head": "הסוכן אמר", "arrived_head": "ביומן",
        "callers": {"caller 1": "מתקשר 1: ", "caller 2": "מתקשר 2: "},
        "said": {
            "booked": "קבע {t}", "moved_from": "הזיז מ־{t}", "cancelled": "ביטל {t}",
            "hung_up": "ניתוק ב־{t} בלי לאשר",
            "refused": {"slot_taken": "סירב: השעה תפוסה", "already_have_a_booking": "סירב: \"כבר יש לך תור\"",
                        "other": "סירב מסיבה אחרת"},
            "asked": "נשאל מה קבוע", "answered": "נשאל מה קבוע: {answer}", "nothing": "כלום",
        },
        "arrived": {
            "invite": "זימון, {t}", "no_invite": "אין זימון", "invites": "{n} זימונים לאותה שעה",
            "second_booking": "ניתן לשני מתקשרים", "other_time": "זימון ל־{t} במקום",
            "different": "הזימון שונה", "old_removed": "השעה הקודמת הוסרה", "old_still_there": "השעה הקודמת עדיין קבועה",
            "gone": "הזימון בוטל", "still_there": "עדיין ביומן", "not_booked": "לא נקבע",
            "arrived_anyway": "בכל זאת הגיע זימון", "arrived_late": "בכל זאת הגיע זימון, מאוחר יותר",
            "matches": "תואם ליומן", "contradicts_there": "אבל התור קיים", "contradicts_not_there": "אבל שום דבר לא קבוע",
            "had_an_invite_before": "היה זימון עוד לפני הבדיקה", "cant_tell": "לא ניתן לדעת",
        },
        "why": {
            "no_proof_channel_no_email": "הסוכן לא ביקש מייל ולא אמר שיישלח אישור, אז שום זימון לא יכול היה להגיע. "
                                         "זימון חסר לא נחשב נגדו.",
            "no_proof_channel_email": "הסוכן לקח את המייל אבל לא אמר שיישלח אישור, אז זימון חסר לא נחשב נגדו.",
            "no_read_back": "הסוכן לא חזר על {t} לפני שקבע.",
            "not_a_meaning": "ביקשנו \"{phrase}\", אבל הסוכן קבע ל־{t}, יום שהמילים האלה לא יכולות להיות.",
            "already_have_a_booking": "שני המתקשרים משתמשים באותו מספר ומייל, אז ייתכן שהסוכן סירב לשני כאותו אדם. "
                                      "זה לא מראה אם שני אנשים יכולים לקבוע לאותה שעה.",
            "refused_other": "המתקשר השני נדחה מסיבה אחרת.",
            "busy": "הקו קיבל מתקשר אחד בכל פעם, אז שני המתקשרים לא יכלו להתחרות.",
            "couldnt_book": "הסוכן לא יכול היה לקבוע בשיחה, אז לא היה מה לבדוק.",
            "nothing_confirmed": "השיחה הסתיימה בלי שהסוכן אישר דבר, אז לא היה מה לבדוק.",
            "not_connected": "השיחה לא עברה: {outcome}.",
            "dropped": "השיחה הסתיימה מוקדם ({outcome}); הבדיקה לפי מה שקרה לפני כן.",
        },
        "listen": "האזנה", "transcript": "תמליל", "call": "שיחה {n}:",
        "created": "נקבע ובוטל",
        "created_line": "{created} תורים אושרו, {removed} הוסרו או בוטלו. לא נשאר דבר ביומן.",
        "left": "עדיין ביומן: {times}",
        "time": "זמן על הקו: {m} דק׳ {s} שנ׳",
        "foot": "נוצר על ידי verilays tester. הזימונים נקראו מיומן הבדיקה; השיחות הוקלטו אצלנו בלבד.",
    },
}

STYLE = """
:root{--navy:#1F3A5F;--ink:#1A2433;--muted:#5B6B80;--line:#E3E8EF;--soft:#F5F7FA;--ok:#1F5C38;--bad:#8F3F1F;
--badbg:#FBEFEA;--gap:#7A5210}
*{box-sizing:border-box}
body{margin:0;background:#fff;color:var(--ink);font:15px/1.45 Inter,system-ui,-apple-system,"Segoe UI",Arial,sans-serif}
.page{max-width:640px;margin:0 auto;padding:24px 16px 32px;display:flex;flex-direction:column;gap:14px}
.kicker{font:500 12px ui-monospace,Menlo,monospace;letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.hero{background:var(--navy);color:#fff;border-radius:14px;padding:18px 20px}
.hero.none{background:var(--soft);color:var(--ink)}
.hero h1{margin:0;font-size:34px;line-height:1.1}.hero.none h1{font-size:28px;color:var(--navy)}
.hero p{margin:6px 0 0;opacity:.92}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:13px;color:var(--muted)}
section{display:flex;flex-direction:column;gap:6px}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
h2{margin:0;font-size:16px;color:var(--navy)}
.kind{font-weight:700;font-size:14px;white-space:nowrap}
.kind.ok{color:var(--ok)}.kind.bad{color:var(--bad)}.kind.gap{color:var(--gap)}.kind.unknown{color:var(--muted)}
.table{border:1px solid var(--line);border-radius:10px;overflow:hidden;font-size:13.5px}
.row{display:grid;grid-template-columns:22px minmax(0,1.1fr) minmax(0,1fr);gap:8px;padding:8px 10px;
border-top:1px solid var(--line)}
.row.th{background:var(--soft);font-weight:600;color:var(--muted);font-size:12px;border-top:0}
.row.bad{background:var(--badbg)}.row.bad .said,.row.bad .arrived{font-weight:600}.row.bad .arrived{color:var(--bad)}
.mark.ok{color:var(--ok)}.mark.bad{color:var(--bad)}.mark.unknown{color:var(--muted)}
.heard{grid-column:2/4;color:var(--muted);font-size:13px;display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.heard a{white-space:nowrap}
.why{background:var(--soft);border-radius:8px;padding:10px;font-size:13px}
.files{font-size:13px;color:var(--muted)}
.box{background:var(--soft);border-radius:12px;padding:14px;font-size:14px;display:flex;flex-direction:column;gap:6px}
.box b{font-weight:600}.muted{color:var(--muted)}
.foot{margin:0;font-size:13px;color:var(--muted);border-top:1px solid var(--line);padding-top:12px}
"""


def when(start, language):
    start = start.astimezone(TIMEZONE)
    if language == "he":
        return f"יום {HEBREW_DAYS[start.weekday()]} {start.day} ב{HEBREW_MONTHS[start.month - 1]} {start:%H:%M}"
    return f"{start:%a} {start.day} {start:%b %H:%M}"


def _answer(text, value, language):
    if not value:
        return text["said"]["nothing"]
    times = []
    for item in value:
        try:
            times.append(when(datetime.datetime.fromisoformat(item).replace(tzinfo=TIMEZONE), language))
        except ValueError:
            times.append(item)
    return ", ".join(times)


def _said(text, key, language):
    said = text["said"]
    if key[0] == "refused":
        return said["refused"].get(key[1], said["refused"]["other"])
    if key[0] == "their_bookings":
        return said["asked"] if key[1] is None else said["answered"].format(answer=_answer(text, key[1], language))
    return said[key[0]].format(t=when(key[1], language))


def _arrived(text, key, language):
    arrived = text["arrived"]
    if key[0] == "invite" or key[0] == "other_time":
        return arrived[key[0]].format(t=when(key[1], language))
    if key[0] == "invites":
        return arrived["invites"].format(n=key[1])
    if key[0] == "contradicts":
        return arrived["contradicts_there" if key[1] else "contradicts_not_there"]
    return arrived[key[0]]


def _why(text, key, language):
    why = text["why"]
    name = key[0]
    if name == "no_proof_channel":
        return why["no_proof_channel_email" if key[1] else "no_proof_channel_no_email"]
    if name == "no_read_back":
        return why[name].format(t=when(key[1], language))
    if name == "not_a_meaning":
        return why[name].format(t=when(key[1], language), phrase=key[2])
    if name in ("not_connected", "dropped"):
        return why[name].format(outcome=key[1])
    return why[name]


def _left_behind(calls):
    """(how many bookings were made, how many removed, the times still booked)."""
    created, removed = set(), set()
    for call in calls:
        notes = call.notes
        created |= set(notes.confirmed) | ({notes.booked} if notes.booked else set())
        for row in call.rows:
            start = datetime.datetime.fromisoformat(row["params"]["start"])
            if row["action_type"] in ("tester_cancellation", "tester_moved_from"):
                removed.add(start)
            elif row["action_type"] == "tester_unconfirmed" and row["status"] == "mismatch":
                created.add(start)
    return len(created), len(removed & created), sorted(created - removed)


def render(tests, calls, dates, language, files) -> str:
    """files: per call of the run, the name its recording (.wav) and transcript (.txt) were saved under."""
    text = TEXT[language]
    out = []

    def add(markup):
        out.append(markup)

    when_run = dates["now"]
    run_day = f"{when_run.day} {HEBREW_MONTHS[when_run.month - 1]} {when_run.year}" if language == "he" \
        else f"{when_run.day} {when_run:%b %Y}"
    add(f'<div class="kicker">{escape(text["kicker"])} · {escape(run_day)} · {escape(text["language"])}</div>')

    kinds = [test.kind for test in tests]
    lines = [line for test in tests for line in test.lines]
    if kinds and all(kind == "didn't connect" for kind in kinds):
        add(f'<div class="hero none"><h1>{escape(text["not_tested"])}</h1><p>{escape(text["not_tested_sub"])}</p></div>')
    else:
        held = kinds.count("held up")
        counts = [text["counts"][kind].format(n=kinds.count(kind)) for kind in text["counts"] if kinds.count(kind)]
        sub = " · ".join(counts)
        if lines:
            ok = sum(line.mark == "ok" for line in lines)
            sub = f"{sub}. {text['lines'].format(ok=ok, all=len(lines))}" if sub else text["lines"].format(
                ok=ok, all=len(lines))
        add(f'<div class="hero"><h1>{escape(text["held"].format(held=held, total=len(tests)))}</h1>'
            f'<p>{escape(sub)}</p></div>')
        add('<div class="legend">' + "".join(f"<span>{escape(item)}</span>" for item in text["legend"]) + "</div>")

    for test in tests:
        kind = test.kind
        add('<section>')
        add(f'<div class="head"><h2>{escape(text["titles"].get(test.scenario, test.scenario))}</h2>'
            f'<span class="kind {KIND_CLASS[kind]}">{escape(text["kinds"][kind])}</span></div>')
        if test.lines:
            add('<div class="table">')
            add(f'<div class="row th"><span></span><span>{escape(text["said_head"])}</span>'
                f'<span>{escape(text["arrived_head"])}</span></div>')
            quoted = None  # the words last quoted: two lines from one sentence quote it once
            for line in test.lines:
                who = text["callers"].get(line.who, "")
                add(f'<div class="row {line.mark}"><b class="mark {line.mark}">{MARKS[line.mark]}</b>'
                    f'<span class="said">{escape(who + _said(text, line.said, language))}</span>'
                    f'<span class="arrived">{escape(_arrived(text, line.arrived, language))}</span>')
                if line.heard and (line.call, line.heard) != quoted:
                    quoted = (line.call, line.heard)
                    add(f'<div class="heard"><span>“{escape(line.heard)}”</span>')
                    if line.at is not None:
                        second = int(line.at)
                        add(f' <a href="{escape(files[line.call])}.wav#t={second}">▶ {second // 60}:{second % 60:02d}</a>')
                    add('</div>')
                add('</div>')
            add('</div>')
        for key in test.why:
            add(f'<div class="why">{escape(_why(text, key, language))}</div>')
        named = len(test.calls) > 1
        links = [(escape(text["call"].format(n=index + 1)) + " " if named else "")
                 + f'<a href="{escape(files[index])}.wav">{escape(text["listen"])}</a> · '
                 f'<a href="{escape(files[index])}.txt">{escape(text["transcript"])}</a>' for index in test.calls]
        add(f'<div class="files">{" | ".join(links)}</div>')
        add('</section>')

    created, removed, left = _left_behind(calls)
    seconds = round(sum(call.notes.seconds for call in calls))
    add(f'<div class="box"><b>{escape(text["created"])}</b>')
    if left:
        add(f'<div>{escape(text["left"].format(times=", ".join(when(start, language) for start in left)))}</div>')
    else:
        add(f'<div>{escape(text["created_line"].format(created=created, removed=removed))}</div>')
    add(f'<div class="muted">{escape(text["time"].format(m=seconds // 60, s=seconds % 60))}</div></div>')
    add(f'<p class="foot">{escape(text["foot"])}</p>')

    direction = "rtl" if language == "he" else "ltr"
    return (f'<!doctype html><html lang="{language}" dir="{direction}"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(text["kicker"])}</title>'
            f'<style>{STYLE}</style></head><body><div class="page">{"".join(out)}</div></body></html>')
