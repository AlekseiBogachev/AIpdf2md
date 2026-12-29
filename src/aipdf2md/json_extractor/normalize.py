"""Normalization of raw catalog cell text into typed parameter values.

The LLM copies cell values verbatim into ``raw``; the functions here
turn them into typed values deterministically. Domain assumption:
tooling dimensions in these catalogs are below 1000 (mm or kg), so a
comma is ALWAYS a decimal separator — thousands are spaced (``4 000``).
"""

import logging
import re

logger = logging.getLogger(__name__)

_NUMBER_RE = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")
_RANGE_RE = re.compile(
    r"^([+-]?\d+(?:[.,]\d+)?)\s*[-–—]\s*([+-]?\d+(?:[.,]\d+)?)$"
)
_THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(?:[ \u00a0]\d{3})+$")


def _to_number(text: str) -> float | int:
    """Convert a normalized numeric string to int or float.

    Parameters
    ----------
    text : str
        A string matching ``_NUMBER_RE`` (comma already allowed).

    Returns
    -------
    float | int
        int for plain integers, float otherwise.
    """
    normalized = text.replace(",", ".")
    return float(normalized) if "." in normalized else int(normalized)


def normalize_value(raw: str) -> float | int | str | list[float | int]:
    """Normalize one raw cell value into a typed value.

    Rules (by example): ``2,000`` -> ``2.0``; ``4 000`` -> ``4000``;
    ``0.40`` -> ``0.4``; ``10-20`` / ``10–20`` -> ``[10, 20]`` (only
    when BOTH sides are numeric — ``M2-M10`` stays a string);
    ``12/3``, ``M4``, ``D6R0.5``, ``●`` stay verbatim strings.

    Parameters
    ----------
    raw : str
        The cell text as printed.

    Returns
    -------
    float | int | str | list[float | int]
        The typed value: a number, a ``[lo, hi]`` numeric range, or the
        verbatim string when nothing matches.
    """
    text = raw.strip()
    if _THOUSANDS_RE.match(text):
        return int(re.sub(r"[ \u00a0]", "", text))
    if _NUMBER_RE.match(text):
        return _to_number(text)
    range_match = _RANGE_RE.match(text)
    if range_match is not None:
        return [_to_number(group) for group in range_match.groups()]
    return raw


def normalize_unit(unit: str | None) -> str | None:
    """Normalize a unit string.

    Parameters
    ----------
    unit : str | None
        The unit as extracted (may be empty or a placeholder like
        ``"unknown"``).

    Returns
    -------
    str | None
        The stripped unit, or None when undetermined.
    """
    if unit is None:
        return None
    stripped = unit.strip()
    if not stripped or stripped.lower() in {"unknown", "n/a", "-", "—"}:
        return None
    return stripped
