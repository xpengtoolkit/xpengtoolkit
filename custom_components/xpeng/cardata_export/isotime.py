"""
Parsing the ISO timestamps Postgres actually returns.

`datetime.fromisoformat` looks like the obvious tool and is a trap on any
runtime before 3.11: it accepts exactly 3 or 6 fractional digits, while
Postgres trims trailing zeros and hands back `2026-02-23T22:06:57.49+00:00`.

That failure is silent — callers get None and carry on with a value missing.
Measured on one production account, 11 of 121 charging sessions were
unparseable under Python 3.10 and all 121 parsed under 3.12, which is how a
duplicate-detection pass came out three rows different on a developer's
machine than in the container. Whichever answer that produced, one of them was
wrong and nothing said so.

So fractional seconds are normalised to six digits before parsing, and `Z` is
translated. The result is the same on every supported runtime.

The other half of reading a time out of a file is refusing one that cannot be
true. `read_epoch` does that for the export's own `timer` column — see
`MIN_PLAUSIBLE_EPOCH`.
"""

import re
from datetime import datetime, timezone

# The fractional part of an ISO timestamp, up to the offset or the end.
_FRACTION = re.compile(r"\.(\d+)")


def _normalise(value: str) -> str:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"

    match = _FRACTION.search(text)
    if match:
        digits = match.group(1)
        # Pad short fractions, truncate long ones. Postgres gives microseconds
        # at most; anything longer is another system's nanoseconds, and the
        # extra digits are below the resolution of everything downstream.
        fixed = (digits + "000000")[:6]
        text = text[: match.start()] + "." + fixed + text[match.end() :]
    return text


def parse_iso(value: object) -> datetime | None:
    """
    An aware datetime, or None if the value is genuinely not a timestamp.

    A naive timestamp is read as UTC: every timestamp this application stores is
    UTC, and guessing local time would move an event by hours.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None

    try:
        parsed = datetime.fromisoformat(_normalise(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# Nothing in an XPENG export is older than this. Both malformed timestamps
# measured in real exports fall below it: an empty `timer` cell reads as 1970,
# and a car whose clock had reset stamped a couple of samples in 2010. Kept,
# either one stretches every window it lands in — a measured month with two
# 2010 rows "spans sixteen years", and the gap either side becomes a park the
# car never took. 2015 is a floor no XPENG vehicle predates, which is the only
# claim that matters here: this decides whether a row is *datable*, not whether
# it is plausible for a particular model.
MIN_PLAUSIBLE_EPOCH = 1420070400  # 2015-01-01T00:00:00Z


def read_epoch(value: object) -> int | None:
    """
    A believable epoch-second timestamp from an export's `timer` column.

    Returns None for a value that is absent, not an integer, or dated before
    `MIN_PLAUSIBLE_EPOCH`. Callers drop the row: a row whose time is not
    datable cannot be placed in any window, and keeping it would put it in
    all of them.
    """
    if value is None:
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return None
    return ts if ts >= MIN_PLAUSIBLE_EPOCH else None


def utc_iso(value: object) -> str | None:
    """
    A timestamp as the data API states it: ISO 8601, always UTC, suffixed `Z`.

    PostgREST hands back `2026-08-01T00:00:00+00:00` and Postgres trims trailing
    zeros from the fraction, so the same instant can appear in several shapes
    across tables. A public API cannot make a consumer parse three of them, and
    an offset that is not `+00:00` would make a lexicographic cursor order
    disagree with the true order.

    Sub-second precision is preserved. Positions are pushed at up to 1 Hz and a
    store-and-forward logger can send several points in one second, so
    truncating here would collapse distinct rows onto one cursor value.
    """
    parsed = parse_iso(value)
    if parsed is None:
        return None
    text = parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    # Whole seconds are the common case (1 Hz samples, hour buckets) and the
    # fraction is noise on every one of them. A value that genuinely has
    # sub-second precision keeps it, which is what stops two positions in the
    # same second collapsing onto one cursor.
    return text.replace(".000000Z", "Z")
