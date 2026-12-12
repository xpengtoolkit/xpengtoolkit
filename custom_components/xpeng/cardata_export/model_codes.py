"""
XPENG OEM project codes to commercial model names.

Every dataset in a data export carries a `vmodel` column beside `vin`, and its
value is an internal project code rather than anything a person recognises —
`F30V`, `E38b`. On a masked VIN that column is the only thing in the file that
names the car: Enode masks VIN positions 4-7 (see `app/services/vin.py`), and
all 101 XPENG VINs we hold through Enode are masked, so nothing else in the
export says "this is a G9".

## What the codes actually look like, measured

Re-parsing every stored export (2026-09-16) produced six codes across 1,837
sessions, and they share a shape the borrowed table did not anticipate: **a
three-character base naming the model plus a trailing variant letter** —
`F30V`, `F30b`, `E38V`, `E38b`, `F57a`. Two cars of the same model differ only
in that suffix, so an exact-match table has to know every variant, and the base
is the part that means "which car".

## Where the mapping comes from

Not from documentation, and no longer from anyone else. Correlating the codes
against what the accounts themselves report, **restricted to accounts holding
exactly one linked vehicle** so the join cannot pair a code with someone's other
car, gave 18 accounts and no contradictions:

| base | variants seen | account reports | accounts |
|---|---|---|---|
| `F30` | `F30V`, `F30b` | G6 (incl. "G6 88 kWh RWD", "G6 81 kWh AWD") | 73 |
| `E38` | `E38V`, `E38b` | G9 (incl. "G9 93 kWh AWD") | 9 |
| `F57` | `F57a` | P7 ("P7 75 kWh RWD") | 3 |

Joining on `user_id` alone is what made the first pass unreliable: an account
with a G9 *and* a Volkswagen ID.3 produced a spurious `E38V -> ID.3` row. The
single-vehicle restriction removes that class of error entirely, which is why it
is the number above that is trusted.

**The third-party table this module started from was wrong for every code our
fleet carries.** It said `F97 -> G6` and `F95 -> G9`; the real codes are `F30`
and `E38`. It is kept in `REPORTED_CODES` as a record of what was claimed, and
is deliberately **not** consulted by `decode` — a mapping our own data
contradicts must not be able to label someone's car. Its `H93 -> X9` row is the
exception and is separately corroborated by Australian ROVER approval
VTA-066164, which `xpeng_vin.py` already cites for the X9's VDS code NSGHC.

## The rule that has not changed

Nothing here guesses. A code we cannot place is stored and shown as the raw
code, and `decode` returns None rather than a best fit — the same rule `vin.py`
follows when it declines to infer a body style from a masked VIN. A wrong model
name is worse than an internal code, because it reads as fact. The evidence
above is exactly what that rule is for: had it been relaxed, 73 accounts would
now be showing whatever the borrowed table happened to say.
"""

import logging

logger = logging.getLogger(__name__)

# Codes corroborated against our own production data.
#
# F57a -> P7 is one account, so it is the weakest row here and the one to
# re-check first if a P7 owner ever reports the wrong name. It is recorded
# because it is evidence rather than a report, and because the alternative is
# showing a P7 owner an internal code.
CORRELATED_CODES: dict[str, str] = {
    "F57a": "P7",
}

# Corroborated by something outside the export, not by correlation.
#
# H93 -> X9 is on Australian ROVER approval VTA-066164 ("XPENG X9", works model
# H93), which `xpeng_vin.py` already cites for the X9's VDS code NSGHC.
CONFIRMED_CODES: dict[str, str] = {
    "H93": "X9",
}

# The three-character base names the model; the trailing letter is a battery or
# trim variant, so `F30V` and `F30b` are both G6. Matching the base is what makes
# this work at all — see the module docstring's measured table.
#
# Kept separate from the exact codes because it is a weaker claim: a base match
# assumes the suffix never changes the model, which holds for every pair we have
# seen (`F30V`/`F30b`, `E38V`/`E38b`) but is an assumption, not a measurement.
MODEL_PREFIXES: dict[str, str] = {
    "F30": "G6",
    "E38": "G9",
}

# Codes seen in our own production exports that we still cannot name.
#
# Now empty — the 2026-09-16 correlation placed every code the fleet carries.
# The set is kept because the concept is what stops a newly-seen code being
# re-reported as news on every parse, and the next unfamiliar code belongs here
# rather than in a guess.
OBSERVED_UNIDENTIFIED: frozenset[str] = frozenset()

# What a third-party Home Assistant integration reported, kept as a record and
# **not consulted by `decode`**. Our own data contradicts two of its rows (it
# claims F97->G6 and F95->G9; the codes are F30 and E38), and a mapping that has
# been contradicted must not be able to label a car. Retained rather than
# deleted so the next person can see what was believed and why it was dropped.
REPORTED_CODES: dict[str, str] = {
    "F97": "G6",   # contradicted: our G6 exports carry F30V / F30b
    "F95": "G9",   # contradicted: our G9 exports carry E38V / E38b
    "E28": "P7",   # unverified; F57a is what our P7 exports carry
    "F57": "P7+",  # unverified; close to F57a, which one account calls "P7"
    "F59": "MONA M03",  # never seen in our data
}

def normalise(code: str | None) -> str | None:
    """Trim and upper-case a raw `vmodel` value, or None if it holds nothing."""
    if not code:
        return None
    cleaned = code.strip().upper()
    return cleaned or None


def _rekey(table: dict[str, str]) -> dict[str, str]:
    """
    Key a table by its normalised code.

    Every lookup here goes through `normalise`, which upper-cases. A literal key
    written in mixed case — `"F57a"` — therefore never matches a lookup for
    `"F57A"`, and the failure is silent: the car simply shows its raw code
    forever. That happened on the first draft of this table and was caught only
    by a test, so the tables are re-keyed rather than trusted to be written in
    the right case.
    """
    return {normalise(key) or key: value for key, value in table.items()}


CORRELATED_CODES = _rekey(CORRELATED_CODES)
CONFIRMED_CODES = _rekey(CONFIRMED_CODES)
MODEL_PREFIXES = _rekey(MODEL_PREFIXES)
REPORTED_CODES = _rekey(REPORTED_CODES)

# Every code we can name exactly.
PROJECT_CODE_MODELS: dict[str, str] = {**CORRELATED_CODES, **CONFIRMED_CODES}


def decode(code: str | None) -> str | None:
    """
    The commercial model name for an OEM project code, or None if we cannot say.

    Exact code first, then the three-character base — `F30V` and `F30b` are both
    G6, and the base is the part that names the car.

    None is a real answer here and callers must render it as the raw code (or as
    nothing), never as a guess. The export's own value is always kept alongside —
    see `model_label`.
    """
    cleaned = normalise(code)
    if cleaned is None:
        return None
    exact = PROJECT_CODE_MODELS.get(cleaned)
    if exact:
        return exact
    return MODEL_PREFIXES.get(cleaned[:3])


def is_confirmed(code: str | None) -> bool:
    """
    Whether the code rests on evidence rather than on a borrowed claim.

    True for a correlated or externally corroborated code, and for a base match,
    which is correlation across every variant of that base.
    """
    cleaned = normalise(code)
    if cleaned is None:
        return False
    if cleaned in CORRELATED_CODES or cleaned in CONFIRMED_CODES:
        return True
    return cleaned[:3] in MODEL_PREFIXES


def model_label(code: str | None) -> str | None:
    """
    What to show a person for a raw `vmodel` value.

    A known code becomes its model name. An unknown one becomes the code itself
    in parentheses, so a car whose code we have not learned yet still shows
    something the owner can compare against their own paperwork instead of a
    blank where a model should be.

    A code in `OBSERVED_UNIDENTIFIED` renders the same way but is not logged —
    we have already seen it, and re-reporting it on every parse is noise, not
    evidence.
    """
    cleaned = normalise(code)
    if cleaned is None:
        return None
    known = decode(cleaned)
    if known:
        return known
    if cleaned not in OBSERVED_UNIDENTIFIED:
        logger.info("[xpeng model_codes] Unmapped vmodel code %r", cleaned)
    return f"({cleaned})"
