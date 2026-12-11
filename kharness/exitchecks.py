"""Exit checks: every figure in an answer must carry a verified source pointer or formula call record.

A "figure" is any quantity the answer states, however it is written:
digits (1,200,000 / 1.2 / .5 / 5e6), signed (-5, U+2212 minus 5, (1,200) as an accounting negative),
with a percent sign or word, with a scale suffix (1.2k, 3.4M, 2bn, 1.5 million; compared at full magnitude, so
"2.1 billion" must match a source value of 2,100,000,000, never 2.1; a single-letter suffix counts only when glued,
so "5 m" is five metres, not five million),
glued to a currency (SAR1,200, US$5, $3),
spelled in words (twelve thousand, a million, forty-two percent), or glued to letters (x5, AB12).
Each figure must be followed, within a short gap that holds no other figure, by a [[src:POINTER]] or
[[calc:CALL_ID]] tag that this session really produced, for a file the user can still read, and whose value matches.
Exempt: figures the question itself contains, valid ISO dates (2026-10-31) and year-months (2026-10),
period labels (Q3, H1, FY2026), ordinals (3rd), list markers numbered 1, 2, 3 at line starts, and identifiers that
appear in a pointer or file id the session saw.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .catalogue import Catalogue
from .formulas import FormulaRegistry
from .sandbox import Evidence

TAG = re.compile(r"\[\[(src|calc):([^\]]+)\]\]")
GAP = 16  # characters allowed between a figure and its tag (a unit, a currency code, a table bar)

_SCALES = {
    "k": 1e3,
    "thousand": 1e3,
    "m": 1e6,
    "mn": 1e6,
    "million": 1e6,
    "b": 1e9,
    "bn": 1e9,
    "billion": 1e9,
    "tn": 1e12,
    "trillion": 1e12,
}
DIGIT_FIGURE = re.compile(
    r"""
    (?<!\w)
    (?P<cur>[A-Z]{3}(?=[\d(\-\u2212])|US\$|[$\u20ac\u00a3\u00a5])?
    (?P<open>\()?
    (?P<sign>[-\u2212\u2013])?
    [$\u20ac\u00a3\u00a5]?
    (?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)
    (?:[eE](?P<exp>[-+]?\d{1,3})(?!\w))?
    (?P<close>\))?
    (?P<scale>\s?(?:%|per\s?cent\b|percent\b|thousand\b|million\b|billion\b|trillion\b|bn\b|mn\b|tn\b)|[kKmMbB]\b)?
    """,
    re.VERBOSE,
)
_UNIT_WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen"
)
_UNITS = {w: i for i, w in enumerate(_UNIT_WORDS.split())}
_TEN_WORDS = "twenty thirty forty fifty sixty seventy eighty ninety"
_TENS = {w: 10 * (i + 2) for i, w in enumerate(_TEN_WORDS.split())}
_WORD_SCALES = {"hundred": 100, "thousand": 1000, "million": 10**6, "billion": 10**9, "trillion": 10**12}
_NUMWORD = "|".join(sorted([*_UNITS, *_TENS, *_WORD_SCALES], key=len, reverse=True))
WORD_FIGURE = re.compile(
    rf"\b(?P<words>(?:a\s+(?=(?:{'|'.join(_WORD_SCALES)})\b))?(?:{_NUMWORD})(?:(?:\s+and\s+|\s+|-)(?:{_NUMWORD}))*)\b"
    r"(?P<scale>\s+(?:percent|per\s?cent)\b)?",
    re.IGNORECASE,
)
GLUED = re.compile(r"\b[A-Za-z_]+\d\w*\b")
DATE = re.compile(r"(?<![\w.])(\d{4})-(\d{2})(?:-(\d{2}))?(?![\w.])")
ORDINAL = re.compile(r"(?<!\w)\d+(?:st|nd|rd|th)\b", re.IGNORECASE)
PERIOD = re.compile(r"^(?:Q[1-4]|H[12]|FY\d{2,4}|CY\d{2,4})$", re.IGNORECASE)
LIST_MARKER = re.compile(r"^[ \t]*(\d{1,2})[.)][ \t]", re.MULTILINE)


@dataclass
class Figure:
    start: int
    end: int
    text: str
    base: float  # the number as written, sign included, before any scale
    decimals: int
    scale: float | None = None  # k/M/bn/million...: the figure states base * scale, and only that
    percent: bool = False
    paren_negative: bool = False

    @property
    def key(self) -> str:
        """Normalised form used to compare with figures the question contains."""
        s = f"{self.base:.{max(self.decimals, 0)}f}"
        if self.scale:
            s += f"x{self.scale:g}"
        if self.percent:
            s += "%"
        return s

    def candidates(self) -> list[tuple[float, float]]:
        """(value, tolerance) readings of this figure.

        A scaled figure ("2.1 billion", "4.5bn", "3M") is read at its full magnitude only: 2.1 billion is 2.1e9
        (within the rounding of its last written digit), never 2.1.
        """
        tol = 0.5 * 10 ** (-self.decimals) + 1e-9
        vals = [(self.base, tol)]
        if self.paren_negative:
            vals.append((-abs(self.base), tol))
        if self.scale:
            vals = [(v * self.scale, t * self.scale) for v, t in vals]
        return vals


@dataclass
class CheckedAnswer:
    text: str
    sources: list[dict] = field(default_factory=list)
    removed: list[dict] = field(default_factory=list)
    passed: bool = True


def _words_value(words: str) -> int | None:
    tokens = [t for t in re.split(r"[\s-]+", words.lower()) if t and t != "and"]
    if tokens and tokens[0] == "a":
        tokens[0] = "one"
    total = current = 0
    for t in tokens:
        if t in _UNITS:
            current += _UNITS[t]
        elif t in _TENS:
            current += _TENS[t]
        elif t == "hundred":
            current = max(current, 1) * 100
        elif t in _WORD_SCALES:
            total += max(current, 1) * _WORD_SCALES[t]
            current = 0
        else:
            return None
    return total + current if tokens else None


def _valid_date(m: re.Match[str]) -> bool:
    try:
        date(int(m.group(1)), int(m.group(2)), int(m.group(3)) if m.group(3) else 1)
    except ValueError:
        return False
    return True


def find_figures(
    text: str, skip: list[tuple[int, int]] | None = None, known_ids: set[str] | None = None
) -> list[Figure]:
    """Every figure in `text`, outside the `skip` spans, in order."""
    spans: list[tuple[int, int]] = list(skip or [])
    spans += [(m.start(), m.end()) for m in DATE.finditer(text) if _valid_date(m)]
    spans += [(m.start(), m.end()) for m in ORDINAL.finditer(text)]

    def blocked(a: int, b: int) -> bool:
        return any(a < e and s < b for s, e in spans)

    out: list[Figure] = []
    for m in DIGIT_FIGURE.finditer(text):
        if blocked(m.start(), m.end()):
            continue
        num = m.group("num").replace(",", "")
        decimals = len(num.split(".")[1]) if "." in num else 0
        base = float(num)
        if m.group("exp"):
            exp = int(m.group("exp"))
            base *= 10.0**exp
            decimals -= exp
        if m.group("sign"):
            base = -base
        opened, closed = bool(m.group("open")), bool(m.group("close"))
        start, end = m.start(), m.end()
        raw_scale = (m.group("scale") or "").strip().lower().replace(" ", "")
        if closed and not opened:  # "5)" closes a parenthesis, it is not part of the figure
            end, raw_scale = m.start("close"), ""
        if opened and not closed:  # "(5 SAR" opens one
            start = m.start("open") + 1
        percent = raw_scale in ("%", "percent", "percent") or raw_scale.startswith("per")
        scale = None if percent or not raw_scale else _SCALES.get(raw_scale)
        out.append(Figure(start, end, text[start:end], base, decimals, scale, percent, opened and closed))
        spans.append((start, end))
    for m in WORD_FIGURE.finditer(text):
        if blocked(m.start(), m.end()):
            continue
        words = m.group("words")
        if words.strip().lower() == "one":  # "one of", "no one": a pronoun far more often than a figure
            continue
        value = _words_value(words)
        if value is None:
            continue
        out.append(Figure(m.start(), m.end(), m.group(0), float(value), 0, None, bool(m.group("scale"))))
        spans.append((m.start(), m.end()))
    for m in GLUED.finditer(text):
        if blocked(m.start(), m.end()):
            continue
        token = m.group(0)
        if PERIOD.match(token) or (known_ids and any(token in i for i in known_ids)):
            continue
        digits = re.search(r"\d+(?:\.\d+)?", token)
        if digits is None:
            continue
        num = digits.group(0)
        decimals = len(num.split(".")[1]) if "." in num else 0
        out.append(Figure(m.start(), m.end(), token, float(num), decimals))
        spans.append((m.start(), m.end()))
    out.sort(key=lambda f: f.start)
    return out


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol or math.isclose(a, b, rel_tol=1e-12)


def figure_matches(fig: Figure, value: object) -> bool:
    """True when the figure states `value`: a number, or a text whose own figures include the same quantity.

    Text values are compared figure by figure (never by substring), so "5" does not match "1500" and "-5" does not
    match "5".
    """
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, str):
        return any(same_quantity(fig, other) for other in find_figures(value))
    if not isinstance(value, (int, float)):
        return False
    v = float(value)
    if math.isnan(v):
        return False
    readings = [v * 100, v] if fig.percent else [v]  # a percentage may be stored as 0.25 or as 25
    return any(_close(r, num, tol) for num, tol in fig.candidates() for r in readings)


def same_quantity(fig: Figure, other: Figure) -> bool:
    """Two written figures state the same quantity: the stated one rounds to the source one."""
    if fig.percent != other.percent:
        return False
    return any(_close(s, num, tol) for num, tol in fig.candidates() for s, _ in other.candidates())


def _list_markers(answer: str) -> set[int]:
    """Start offsets of line-start numbers that form a 1, 2, 3 ... sequence (list markers, not figures)."""
    accepted: set[int] = set()
    expected = 1
    for m in LIST_MARKER.finditer(answer):
        n = int(m.group(1))
        if n == 1:
            expected = 1
        if n == expected:
            accepted.add(m.start(1))
            expected += 1
    return accepted


def check_answer(
    answer: str,
    question: str,
    evidence: Evidence,
    registry: FormulaRegistry,
    call_ids: set[str],
    catalogue: Catalogue,
    user_id: str,
    groups: set[str],
    admin: bool = False,
) -> CheckedAnswer:
    known_ids = set(evidence.values) | set(evidence.files)
    question_figures = {f.key for f in find_figures(question)}
    tags = list(TAG.finditer(answer))
    tag_spans = [(m.start(), m.end()) for m in tags]
    markers = _list_markers(answer)

    def tag_after(pos: int) -> re.Match[str] | None:
        for m in tags:
            if m.start() >= pos:
                between = answer[pos : m.start()]
                if len(between) <= GAP and not find_figures(between, known_ids=known_ids):
                    return m
                return None
        return None

    def tag_ok(m: re.Match[str]) -> tuple[bool, Any, dict | None]:
        kind, ref = m.group(1), m.group(2).strip()
        if kind == "src":
            if ref not in evidence.values:
                return False, None, None
            fid = ref.split("@", 1)[0]
            # re-check readability at exit: a file the user can no longer read is not a source
            if not catalogue.can_read(fid, user_id, groups, admin):
                return False, None, None
            e = catalogue.entries[fid]
            return (
                True,
                evidence.values[ref],
                {"kind": "file", "pointer": ref, "path": e.path, "version": e.version[:12]},
            )
        if ref not in call_ids or ref not in registry.calls:
            return False, None, None
        rec = registry.calls[ref]
        return (
            True,
            rec.output,
            {
                "kind": "formula",
                "call": ref,
                "formula": rec.formula,
                "version": rec.version,
                "inputs": rec.inputs,
                "output": rec.output,
                "unit": rec.unit,
            },
        )

    removals: list[tuple[int, int, str, str]] = []  # (start, end, figure, reason)
    used_tags: dict[int, dict] = {}
    for fig in find_figures(answer, tag_spans, known_ids):
        if fig.start in markers and fig.decimals == 0 and not fig.percent and not fig.scale:
            continue
        t = tag_after(fig.end)
        if t is None:
            if fig.key in question_figures:
                continue
            removals.append((fig.start, fig.end, fig.text, "no source"))
            continue
        ok, value, src = tag_ok(t)
        if not ok or src is None:
            removals.append((fig.start, t.end(), fig.text, "source not verified"))
            continue
        if not figure_matches(fig, value):
            removals.append((fig.start, t.end(), fig.text, f"does not match its source value {value!r}"))
            continue
        used_tags[t.start()] = src

    # rebuild the text: removed figures are marked, verified tags become numbered references,
    # unverified tags with no figure are dropped
    out: list[str] = []
    pos = 0
    removed: list[dict] = []
    numbering: dict[str, int] = {}
    sources: list[dict] = []

    def cite(src: dict) -> str:
        key = str(src.get("pointer") or src.get("call"))
        if key not in numbering:
            numbering[key] = len(numbering) + 1
            sources.append({"n": numbering[key], **src})
        return f"[{numbering[key]}]"

    events = sorted(
        [(s, e, "remove", tok, why) for s, e, tok, why in removals]
        + [(m.start(), m.end(), "tag", "", "") for m in tags]
    )
    for start, end, kind, tok, why in events:
        if start < pos:
            continue
        out.append(answer[pos:start])
        if kind == "remove":
            out.append("[figure removed]")
            removed.append({"figure": tok, "reason": why})
        else:
            src = used_tags.get(start)
            if src is None:
                m = TAG.match(answer, start)
                if m is not None:
                    ok, _, src2 = tag_ok(m)
                    src = src2 if ok else None
            if src:
                out.append(cite(src))
        pos = end
    out.append(answer[pos:])
    return CheckedAnswer(text="".join(out), sources=sources, removed=removed, passed=not removed)
