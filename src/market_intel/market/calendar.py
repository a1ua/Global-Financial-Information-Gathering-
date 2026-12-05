"""Version and validate deterministic trading calendars."""

from datetime import date, datetime, time, timedelta, timezone
import re

from ..contracts import ID, SHA256
from ..contracts.candidate_snapshot import payload_sha256
from ..review.protocol import SESSION_CALENDAR_SCHEMA, _timezone, build_session_calendar, utc_instant


MARKET_SYNC_RULES_VERSION = "mkt02-market-sync/0.1"
MARKET_CALENDAR_SPEC_SCHEMA = "market-calendar-spec/0.1"
MARKET_CALENDAR_VERSION_SCHEMA = "market-calendar-version/0.1"

_CALENDAR_INVALID = "market_calendar_invalid"
_EXCHANGES = {"SSE", "SZSE", "US", "GLOBAL"}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_WALL_TIME = re.compile(r"[0-9]{2}:[0-9]{2}:[0-9]{2}")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f]")
_CALENDAR_FIELDS = (
    "calendar_snapshot_id", "supersedes_calendar_snapshot_id", "exchange", "timezone",
    "is_synthetic", "start_date", "end_date", "regular_open_local", "regular_close_local", "holidays",
)
_SPEC_FIELDS = {*_CALENDAR_FIELDS, "schema_version", "early_closes"}
_VERSION_FIELDS = {
    *_CALENDAR_FIELDS, "schema_version", "rules_version", "early_closes_count",
    "dst_transitions_count", "sessions", "evaluation_calendar_sha256", "version_sha256",
}
_EVALUATION_FIELDS = ("calendar_snapshot_id", "exchange", "timezone", "is_synthetic")
_EVALUATION_SESSION_FIELDS = ("session_id", "session_date", "opens_at", "closes_at")
_SESSION_TEXT_FIELDS = (*_EVALUATION_SESSION_FIELDS, "open_local", "close_local")
_OFFSET_FIELDS = ("open_utc_offset_minutes", "close_utc_offset_minutes")
_SESSION_FIELDS = {*_SESSION_TEXT_FIELDS, *_OFFSET_FIELDS, "is_early_close", "early_close_reason"}
_HOLIDAY_FIELDS = {"date", "reason"}
_EARLY_CLOSE_FIELDS = {"date", "open_local", "close_local", "reason"}


def _record(value, fields):
    if type(value) is not dict or any(type(key) is not str for key in value) or value.keys() != fields:
        raise ValueError(_CALENDAR_INVALID)
    return value


def _date(value):
    if type(value) is str and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(_CALENDAR_INVALID)


def _instant(value):
    return utc_instant(value, "utc_timestamp")


def _identifier(value, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or ID.fullmatch(value) is None:
        raise ValueError(_CALENDAR_INVALID)


def _digest(value):
    if type(value) is not str or SHA256.fullmatch(value) is None:
        raise ValueError(_CALENDAR_INVALID)


def _local_time(value):
    if type(value) is str and _WALL_TIME.fullmatch(value):
        try:
            return time.fromisoformat(value)
        except ValueError:
            pass
    raise ValueError(_CALENDAR_INVALID)


def _reason(value):
    if type(value) is not str or not value.strip() or len(value) > 120 or _CONTROLS.search(value):
        raise ValueError(_CALENDAR_INVALID)
    value.encode("utf-8")


def _dated_entries(entries, fields, start, end, maximum):
    if type(entries) is not list or len(entries) > maximum:
        raise ValueError(_CALENDAR_INVALID)
    dates = {}
    previous = None
    for entry in entries:
        _record(entry, fields)
        day = _date(entry["date"])
        if not start <= day <= end or (previous is not None and day <= previous):
            raise ValueError(_CALENDAR_INVALID)
        _reason(entry["reason"])
        dates[day] = entry
        previous = day
    return dates


def _spec_parts(spec):
    _record(spec, _SPEC_FIELDS)
    if type(spec["schema_version"]) is not str or spec["schema_version"] != MARKET_CALENDAR_SPEC_SCHEMA:
        raise ValueError(_CALENDAR_INVALID)
    _identifier(spec["calendar_snapshot_id"])
    _identifier(spec["supersedes_calendar_snapshot_id"], nullable=True)
    exchange = spec["exchange"]
    if (spec["supersedes_calendar_snapshot_id"] == spec["calendar_snapshot_id"]
            or type(exchange) is not str or exchange not in _EXCHANGES
            or type(spec["is_synthetic"]) is not bool):
        raise ValueError(_CALENDAR_INVALID)
    zone = _timezone(spec["timezone"])
    start, end = _date(spec["start_date"]), _date(spec["end_date"])
    if not 1900 <= start.year <= end.year <= 9998 or not 0 <= (end - start).days <= 730:
        raise ValueError(_CALENDAR_INVALID)
    regular_open = _local_time(spec["regular_open_local"])
    regular_close = _local_time(spec["regular_close_local"])
    if regular_open >= regular_close:
        raise ValueError(_CALENDAR_INVALID)
    holidays = _dated_entries(spec["holidays"], _HOLIDAY_FIELDS, start, end, 200)
    early = _dated_entries(spec["early_closes"], _EARLY_CLOSE_FIELDS, start, end, 100)
    for day, entry in early.items():
        opens, closes = _local_time(entry["open_local"]), _local_time(entry["close_local"])
        if day.weekday() >= 5 or day in holidays or not opens < closes < regular_close:
            raise ValueError(_CALENDAR_INVALID)
    return zone, start, end, holidays, early


def _unique_utc(day, clock, zone):
    wall = datetime.combine(day, time.fromisoformat(clock))
    first = wall.replace(tzinfo=zone, fold=0)
    second = wall.replace(tzinfo=zone, fold=1)
    utc = first.astimezone(timezone.utc)
    offset = first.utcoffset()
    if utc.astimezone(zone).replace(tzinfo=None) != wall or offset != second.utcoffset():
        raise ValueError(_CALENDAR_INVALID)
    return utc, offset.days * 1440 + offset.seconds // 60


def _format_utc(moment):
    return moment.isoformat(timespec="seconds").removesuffix("+00:00") + "Z"


def _calendar_sessions(spec, zone, start, end, holidays, early):
    sessions = []
    for index in range((end - start).days + 1):
        day = start + timedelta(days=index)
        if day.weekday() >= 5 or day in holidays:
            continue
        early_close = early.get(day)
        if early_close is None:
            open_local, close_local = spec["regular_open_local"], spec["regular_close_local"]
        else:
            open_local, close_local = early_close["open_local"], early_close["close_local"]
        opens, open_offset = _unique_utc(day, open_local, zone)
        closes, close_offset = _unique_utc(day, close_local, zone)
        if opens >= closes or (opens.astimezone(zone).date(), closes.astimezone(zone).date()) != (day, day):
            raise ValueError(_CALENDAR_INVALID)
        sessions.append({
            "session_id": f"{spec['exchange'].lower()}_{day.isoformat()}",
            "session_date": day.isoformat(),
            "opens_at": _format_utc(opens),
            "closes_at": _format_utc(closes),
            "open_local": open_local,
            "close_local": close_local,
            "open_utc_offset_minutes": open_offset,
            "close_utc_offset_minutes": close_offset,
            "is_early_close": early_close is not None,
            "early_close_reason": None if early_close is None else early_close["reason"],
        })
    return sessions


def validate_market_calendar_spec(spec):
    """Check exact specification fields and unambiguous local trading times."""
    try:
        _calendar_sessions(spec, *_spec_parts(spec))
    except (TypeError, ValueError, OSError, OverflowError):
        raise ValueError(_CALENDAR_INVALID) from None


def _evaluation_calendar(calendar):
    return build_session_calendar({
        "schema_version": SESSION_CALENDAR_SCHEMA,
        **{field: calendar[field] for field in _EVALUATION_FIELDS},
        "sessions": [
            {field: session[field] for field in _EVALUATION_SESSION_FIELDS}
            for session in calendar["sessions"]
        ],
    })


def _compile_calendar(spec):
    sessions = _calendar_sessions(spec, *_spec_parts(spec))
    if not 1 <= len(sessions) <= 500:
        raise ValueError(_CALENDAR_INVALID)
    transitions = sum(
        session["open_utc_offset_minutes"] != session["close_utc_offset_minutes"] for session in sessions
    ) + sum(
        after["open_utc_offset_minutes"] != before["close_utc_offset_minutes"]
        for before, after in zip(sessions, sessions[1:])
    )
    calendar = {
        "schema_version": MARKET_CALENDAR_VERSION_SCHEMA,
        "rules_version": MARKET_SYNC_RULES_VERSION,
        **{key: spec[key] for key in _CALENDAR_FIELDS},
        "holidays": [holiday.copy() for holiday in spec["holidays"]],
        "early_closes_count": len(spec["early_closes"]),
        "dst_transitions_count": transitions,
        "sessions": sessions,
    }
    export = _evaluation_calendar(calendar)
    calendar["evaluation_calendar_sha256"] = export["calendar_snapshot_sha256"]
    calendar["version_sha256"] = payload_sha256(calendar)
    return calendar, export


def build_market_calendar_version(spec):
    """Compile weekday sessions, applying holidays and early closes before sealing."""
    try:
        calendar, _ = _compile_calendar(spec)
        return calendar
    except (TypeError, ValueError, OSError, OverflowError):
        raise ValueError(_CALENDAR_INVALID) from None


def _validate_version(calendar):
    _record(calendar, _VERSION_FIELDS)
    for key in ("schema_version", "rules_version"):
        if type(calendar[key]) is not str:
            raise ValueError(_CALENDAR_INVALID)
    for key in ("early_closes_count", "dst_transitions_count"):
        if type(calendar[key]) is not int or calendar[key] < 0:
            raise ValueError(_CALENDAR_INVALID)
    for key in ("evaluation_calendar_sha256", "version_sha256"):
        _digest(calendar[key])
    sessions = calendar["sessions"]
    if type(sessions) is not list or not 1 <= len(sessions) <= 500:
        raise ValueError(_CALENDAR_INVALID)
    early_closes = []
    for session in sessions:
        _record(session, _SESSION_FIELDS)
        if (any(type(session[key]) is not str for key in _SESSION_TEXT_FIELDS)
                or any(type(session[key]) is not int or not -1440 < session[key] < 1440 for key in _OFFSET_FIELDS)
                or type(session["is_early_close"]) is not bool):
            raise ValueError(_CALENDAR_INVALID)
        if session["is_early_close"]:
            early_closes.append({
                "date": session["session_date"],
                "open_local": session["open_local"],
                "close_local": session["close_local"],
                "reason": session["early_close_reason"],
            })
        elif session["early_close_reason"] is not None:
            raise ValueError(_CALENDAR_INVALID)
    expected, export = _compile_calendar({
        "schema_version": MARKET_CALENDAR_SPEC_SCHEMA,
        **{key: calendar[key] for key in _CALENDAR_FIELDS},
        "early_closes": early_closes,
    })
    if calendar != expected:
        raise ValueError(_CALENDAR_INVALID)
    return export


def validate_market_calendar_version(calendar):
    """Recompute every session, transition, and hash from the version's scope."""
    try:
        _validate_version(calendar)
    except (TypeError, ValueError, OSError, OverflowError):
        raise ValueError(_CALENDAR_INVALID) from None


def export_evaluation_session_calendar(calendar):
    """Export the exact seven-field REV-01 calendar from a validated version."""
    try:
        return _validate_version(calendar)
    except (TypeError, ValueError, OSError, OverflowError):
        raise ValueError(_CALENDAR_INVALID) from None
