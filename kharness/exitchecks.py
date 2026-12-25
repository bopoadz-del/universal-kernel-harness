"""Exit checks: every figure in an answer must carry a verified source pointer or formula call record.

A "figure" is a quantity the answer states in one of these forms:
digits (1,200,000 / 1.2 / .5 / 5e6), signed (-5, U+2212 minus 5, (1,200) as an accounting negative),
with a percent sign or word, glued to a currency (EUR1,200, US$5, $3),
spelled in words (twelve thousand, two lakh, forty-two percent), or glued to letters (x5, AB12).

Vague quantities (VAGUE_QUANTITY) are found but never verified, so they are always removed with a reason that
starts "cannot be verified": vulgar fractions (½, or 3/4 with a fraction slash), fraction words (a quarter, two thirds,
half of), dozens (a dozen), multiplier words (doubled, tripled, twofold) and Roman numerals stated as a quantity
(a Roman numeral next to a currency or a scale, as in "XII million"). A quantity written in any other way (for example
"a couple of", "several") is not a figure and is not checked: the check covers the forms listed here, not every
way English can state an amount.

Scales. A figure with a scale is compared at full magnitude only ("2.1 billion" must match 2,100,000,000, never 2.1).
The scale words are listed in SCALE_WORDS (thousand(s), million(s), mn, mln, mio, billion(s), bn, bln, trillion(s),
tn, lakh(s) = 1e5, crore(s) = 1e7; any letter case), SCALE_LETTERS (k, K, M, B: glued, as in 1.2k, or next to a
currency) and CURRENCY_SCALES (MM, m, b, L = lakh, Cr = crore, and lac/lacs = lakh in any case: only next to a
currency code or symbol, as in USD 5MM, $5m, INR 5 L, ₹5L, INR 2 Cr). A spaced "5 m" is five metres, "5 mm" five
millimetres and a spaced "5 L" five litres; a glued "5m" or "5L" with no currency is ambiguous and fails closed.

Currencies. A three-letter code is a currency only when it is an ISO 4217 code (kharness/iso4217.py), so "ABC-123" is
an identifier, never currency ABC with a negative figure. Symbols: US$, $, €, £, ¥, ₹.

Fail closed. A word glued to a figure or one space after it must be a known scale, a known unit or currency (UNITS,
CURRENCY_CODES, CURRENCY_WORDS) or, when spaced, a plain word that cannot be a scale (PLAIN_WORDS). Any other word
("5 Cr" or "5MM" with no currency, "2b", "5m", "5L") makes the figure unverifiable: it never matches a source and is
removed.

Ratios and percents. A value whose unit (a formula's output unit, or the header of a cell's column) is a ratio is
stated as a percent only at value * 100 and as a bare figure only at the value: 0.25 is "25%" or "0.25", never
"0.25%". A spreadsheet cell displayed as a percent (an XLSX number format with an unquoted %) stores the fraction and
is read the same way: 0.25 is "25%" (or "0.25"), never "0.25%". A value in percent units (a formula unit, or a column
header with a "%" sign or naming percent or pct, and no percent number format) holds 25 for 25% and is shown as
written: a CSV "Margin %" column holding 12.5 is "12.5%", never "1250%".
See figure_matches.

Each figure must be followed, within a short gap that holds no other figure, by a [[src:POINTER]],
[[calc:CALL_ID]], [[own:CALL_ID]] or [[assume:ID]] tag that this session really produced, for a file the user can still
read, and whose value matches within half a unit of the figure's last written digit. An [[own:...]] tag names a
calculation the model wrote itself and code ran, an [[assume:...]] tag a general figure it stated with its reason
(``assumptions``): both are kept, and marked as such in the text (LABELS). The one other source is the user's own
figure: a [[note:NOTE_ID]] tag naming a live user_choice note in this user's notebook (``user_choices``), whose chosen
value matches. Any other note is context, never evidence, so a [[note:...]] tag on it verifies nothing, and neither does
a [[memory:...]] tag. A [[src:POINTER]] may also name a sheet's cell or a received message that a tool of this turn
returned as a span (kharness/contract.py).
Exempt: figures the question itself contains (see in_question: the same numeric value at the same magnitude; a
currency or unit must match only when both carry one; trailing nouns never matter), valid ISO dates (2026-10-31) and
year-months (2026-10), period labels (Q3, H1, FY2026), ordinals (3rd), list markers numbered 1, 2, 3 at line starts,
and identifiers that appear in a pointer or file id the session saw.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .catalogue import Catalogue
from .formulas import OWN, CallRecord, FormulaRegistry
from .iso4217 import CODES as ISO_CODES
from .sandbox import Evidence

TAG = re.compile(r"\[\[(src|calc|own|assume|note|memory):([^\]]+)\]\]")
OWN_WORKING, ASSUMPTION = "own_working", "assumption"  # the kinds of source that are the model's own
LABELS = {OWN_WORKING: " (own working)", ASSUMPTION: " (assumed)"}  # what the reader sees beside each
GAP = 16  # characters allowed between a figure and its tag (a unit, a currency code, a table bar)

# Scale words, compared case-insensitively. A figure with one of these states base * scale, and only that.
SCALE_WORDS: dict[str, float] = {
    "thousand": 1e3,
    "thousands": 1e3,
    "million": 1e6,
    "millions": 1e6,
    "mn": 1e6,
    "mln": 1e6,
    "mio": 1e6,
    "billion": 1e9,
    "billions": 1e9,
    "bn": 1e9,
    "bln": 1e9,
    "trillion": 1e12,
    "trillions": 1e12,
    "tn": 1e12,
    "lakh": 1e5,
    "lakhs": 1e5,
    "crore": 1e7,
    "crores": 1e7,
}
# Single-letter scales, case-sensitive: a scale when glued to the figure (1.2k, 3M, 2B), or next to a currency.
SCALE_LETTERS: dict[str, float] = {"k": 1e3, "K": 1e3, "M": 1e6, "B": 1e9}
# Scales only next to a currency (USD 5MM, $5m, EUR 2b, 5MM USD). Elsewhere "5 m" (spaced) is metres, while a glued
# "5m", "MM" and "b" are ambiguous, so the figure cannot be verified. Lower-case "mm" is always millimetres.
# After a currency code or symbol, "L" is lakh (INR 5 L, ₹5L) and "Cr" crore (INR 2 Cr); anywhere else a glued "5L"
# (lakh or litres) is ambiguous and fails closed, a spaced "5 L" is litres and "5 Cr" fails closed.
CURRENCY_SCALES: dict[str, float] = {"MM": 1e6, "m": 1e6, "b": 1e9, "L": 1e5, "Cr": 1e7, "cr": 1e7, "CR": 1e7}
# Lakh spellings read as 1e5 only next to a currency (any letter case): "INR 5 lac", "₹2 Lacs"; alone they fail closed.
CURRENCY_SCALE_WORDS: dict[str, float] = {"lac": 1e5, "lacs": 1e5}
# Letters that, glued to a figure with no currency next to it, may be a scale or a unit: the figure fails closed.
AMBIGUOUS_GLUED = {"m": "million or metres", "L": "lakh or litres"}
# Three-letter codes read as a currency: ISO 4217 only (kharness/iso4217.py), so "ABC-123" names no currency.
CURRENCY_CODES = ISO_CODES
# Currency symbols and the ISO code each stands for ("$" and "¥" name several currencies: kept as written).
CURRENCY_SYMBOLS = {"US$": "USD", "$": "$", "€": "EUR", "£": "GBP", "¥": "¥", "₹": "INR"}
CURRENCY_WORDS = frozenset(
    [
        "riyal",
        "riyals",
        "dollar",
        "dollars",
        "euro",
        "euros",
        "pound",
        "pounds",
        "dirham",
        "dirhams",
        "dinar",
        "dinars",
        "rupee",
        "rupees",
        "yen",
        "yuan",
        "franc",
        "francs",
    ]
)
# Units a figure may carry: the figure states the number as written, in that unit (case-sensitive).
MEASURE_UNITS = frozenset(
    [
        "m",
        "mm",
        "cm",
        "km",
        "m2",
        "m3",
        "m²",
        "m³",
        "sqm",
        "sqft",
        "ft",
        "ft2",
        "kg",
        "g",
        "t",
        "tonne",
        "tonnes",
        "ton",
        "tons",
        "l",
        "L",
        "kWh",
        "MWh",
        "GWh",
        "kW",
        "MW",
        "GW",
        "h",
        "hr",
        "hrs",
        "hour",
        "hours",
        "min",
        "mins",
        "minute",
        "minutes",
        "s",
        "sec",
        "secs",
        "second",
        "seconds",
        "day",
        "days",
        "week",
        "weeks",
        "month",
        "months",
        "year",
        "years",
        "yr",
        "yrs",
        "x",
        "pts",
        "points",
        "bps",
        "pp",
        "percentage",
    ]
)
# Count words: the figure is read as written, and the word is a plain noun (it names what is counted, not a unit).
COUNT_WORDS = frozenset(
    ["unit", "units", "pcs", "piece", "pieces", "item", "items", "people", "persons", "employees", "staff"]
)
UNITS = MEASURE_UNITS | COUNT_WORDS
# Lower-case words that look like nouns but may abbreviate a scale: never read as a plain noun.
SCALE_LIKE = frozenset(["mil", "mils", "mill", "bil", "bill", "bils", "thou", "tril", "crs", "lks", "lk", "mio"])
# Words that cannot be a scale: a figure directly followed by one of these is read as written.
PLAIN_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "between",
        "by",
        "compared",
        "during",
        "each",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "last",
        "next",
        "of",
        "on",
        "or",
        "over",
        "per",
        "since",
        "than",
        "that",
        "the",
        "then",
        "this",
        "to",
        "under",
        "until",
        "up",
        "down",
        "versus",
        "vs",
        "was",
        "were",
        "which",
        "while",
        "with",
        "within",
        "across",
        "against",
        "about",
        "around",
        "after",
        "before",
        "respectively",
        "overall",
        "total",
        "net",
        "gross",
        "only",
        "more",
        "less",
    ]
)
_ISO_ALT = "|".join(sorted(CURRENCY_CODES))
_SYMBOLS = r"US\$|[$€£¥₹]"
DIGIT_FIGURE = re.compile(
    rf"""
    (?<!\w)
    (?<![A-Za-z]-)  # "ABC-123": an identifier (GLUED below), not currency ABC with a negative figure
    (?P<cur>(?:{_ISO_ALT})(?=[\d(\-\u2212])|{_SYMBOLS})?
    (?P<open>\()?
    (?P<sign>[-\u2212\u2013])?
    (?P<sym>[$€£¥₹])?
    (?P<num>\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d+(?:\.\d+)?|\.\d+)
    (?:[eE](?P<exp>[-+]?\d{{1,3}})(?![^\W\d_]))?
    (?P<close>\))?
    (?P<pct>[ \t\u00a0]?(?:%|per[ \t\u00a0]?cent\b|percent\b))?
    (?P<suffix>(?P<sp>[ \t\u00a0])?(?P<word>[^\W\d_][^\W_]*))?
    """,
    re.VERBOSE,
)
_CURRENCY_BEFORE = re.compile(rf"(?:(?<![A-Za-z])(?P<code>[A-Z]{{3}})|(?P<sym>{_SYMBOLS}))[ \t\u00a0]?$")
_CURRENCY_AFTER = re.compile(r"^[ \t\u00a0]?(?P<code>[A-Z]{3})\b")
RATIO_UNITS = frozenset({"ratio", "fraction", "proportion", "decimal"})
PERCENT_UNITS = frozenset({"percent", "percentage", "pct", "pp"})
_UNIT_WORDS = (
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen"
)
_UNITS = {w: i for i, w in enumerate(_UNIT_WORDS.split())}
_TEN_WORDS = "twenty thirty forty fifty sixty seventy eighty ninety"
_TENS = {w: 10 * (i + 2) for i, w in enumerate(_TEN_WORDS.split())}
_WORD_SCALES = {
    "hundred": 100,
    "thousand": 1000,
    "thousands": 1000,
    "lakh": 10**5,
    "lakhs": 10**5,
    "million": 10**6,
    "millions": 10**6,
    "crore": 10**7,
    "crores": 10**7,
    "billion": 10**9,
    "billions": 10**9,
    "trillion": 10**12,
    "trillions": 10**12,
}
_PLURAL_SCALES = {w for w in _WORD_SCALES if w.endswith("s")}
_NUMWORD = "|".join(sorted([*_UNITS, *_TENS, *_WORD_SCALES], key=len, reverse=True))
WORD_FIGURE = re.compile(
    rf"\b(?P<words>(?:a\s+(?=(?:{'|'.join(_WORD_SCALES)})\b))?(?:{_NUMWORD})(?:(?:\s+and\s+|\s+|-)(?:{_NUMWORD}))*)\b"
    r"(?P<scale>\s+(?:percent|per\s?cent)\b)?"
    r"(?P<suffix>[ \t\u00a0](?P<word>[^\W\d_][^\W_]*))?",
    re.IGNORECASE,
)
GLUED = re.compile(r"\b(?:[A-Za-z_]+\d\w*|[A-Za-z]+-\d\w*)\b")

# Quantities stated without digits or number words, which no source value can confirm: each is unverifiable.
VULGAR_FRACTIONS = "½⅓⅔¼¾⅕⅖⅗⅘⅙⅚⅐⅛⅜⅝⅞⅑⅒↉"  # with U+2044 FRACTION SLASH between digits (3\u20444)
FRACTION_WORDS = [
    "half",
    "halves",
    "third",
    "thirds",
    "quarter",
    "quarters",
    "fifth",
    "fifths",
    "sixth",
    "sixths",
    "seventh",
    "sevenths",
    "eighth",
    "eighths",
    "ninth",
    "ninths",
    "tenth",
    "tenths",
    "hundredth",
    "hundredths",
    "thousandth",
    "thousandths",
]
_FRACTIONS = "|".join(FRACTION_WORDS)
_COUNTS = "|".join([*(w for w in _UNITS if w not in ("zero", "one")), *_TENS])
# a fraction word after "a"/"one" states a share only when "of" follows ("a quarter of the budget"); "a third party"
# and "one quarter" (a period) do not. After any other number word ("two thirds") it always does.
_FRACTION_PHRASE = (
    rf"\b(?:(?:a|an|one)[ -](?:{_FRACTIONS})(?=\s+of\b)|(?:{_COUNTS})[ -](?:{_FRACTIONS})|(?:a|one)[ -]half)\b"
)
_HALF = (
    r"(?<![\w-])(?<!first )(?<!second )(?<!latter )(?<!former )(?<!back )(?<!front )"
    r"half(?=\s+(?:of|the|a|an|as|its|their|our|his|her|that|this|those|these|again)\b)"
    r"|(?<=\bby )half\b|(?<=\bin )half\b"
)
_DOZEN = rf"\b(?:a|half\s+a|{'|'.join(w for w in _UNITS if w != 'zero')}|{'|'.join(_TENS)})\s+dozens?\b"
MULTIPLIER_WORDS = [
    "doubled",
    "doubling",
    "tripled",
    "tripling",
    "quadrupled",
    "quadrupling",
    "quintupled",
    "halved",
    "halving",
    "twice",
    "thrice",
    "twofold",
    "threefold",
    "fourfold",
    "fivefold",
    "sixfold",
    "sevenfold",
    "eightfold",
    "ninefold",
    "tenfold",
    "hundredfold",
]
_ROMAN = r"(?=[MDCLXVI]{2,}\b)M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
_SCALE_AFTER = r"thousands?|millions?|billions?|trillions?|lakhs?|crores?|bn|mn|mln|bln|tn|k|K|M|B|MM"
VAGUE_QUANTITY: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"(?<![\d.,])[\d,]*\.?\d*(?:[{VULGAR_FRACTIONS}]|\u2044\d+)"), "a fraction written as a symbol"),
    (re.compile(_FRACTION_PHRASE, re.IGNORECASE), "a fraction written in words"),
    (re.compile(_HALF, re.IGNORECASE), "a fraction written in words"),
    (re.compile(_DOZEN, re.IGNORECASE), "a count written as dozens"),
    (re.compile(rf"\b(?:{'|'.join(MULTIPLIER_WORDS)})\b", re.IGNORECASE), "a multiple written in words"),
    (
        re.compile(rf"(?:(?:\b[A-Z]{{3}}|{_SYMBOLS})[ \t\u00a0]?)?\b{_ROMAN}\b(?:[ \t\u00a0](?:{_SCALE_AFTER})\b)?"),
        "a Roman numeral",
    ),
]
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
    # why the figure cannot be verified (a word next to it that is neither a known scale nor a known unit);
    # such a figure never matches any source value
    unverifiable: str = ""

    # the currency or unit stated with the figure ("EUR", "$", "%", "kg"), normalised; None for a bare figure or a
    # plain trailing noun ("5 projects", "1,200 units")
    unit: str | None = None
    # the word after the figure is a plain noun ("projects"): unknown to the scale and unit lists, so the figure
    # cannot be verified against a source, but it cannot be a scale either, so it still states `base`
    noun: bool = False

    def magnitudes(self) -> list[float]:
        """The full values the figure can state (sign and scale applied); empty when its magnitude is unknown."""
        if self.unverifiable and not self.noun:
            return []
        vals = [self.base] + ([-abs(self.base)] if self.paren_negative else [])
        return [v * (self.scale or 1.0) for v in vals]

    def candidates(self) -> list[tuple[float, float]]:
        """(value, tolerance) readings of this figure.

        A scaled figure ("2.1 billion", "4.5bn", "3M") is read at its full magnitude only: 2.1 billion is 2.1e9
        (within the rounding of its last written digit), never 2.1. The tolerance is half a unit of the last
        written digit: "25.4" covers [25.35, 25.45].
        """
        if self.unverifiable:
            return []
        tol = 0.5 * 10 ** (-self.decimals) + 1e-9
        vals = [(self.base, tol)]
        if self.paren_negative:
            vals.append((-abs(self.base), tol))
        if self.scale:
            vals = [(v * self.scale, t * self.scale) for v, t in vals]
        return vals


def in_question(fig: Figure, question_figures: list[Figure]) -> bool:
    """The question-figure exemption: `fig` restates a figure the question itself contains.

    Exempt when the question holds the same numeric value at the same magnitude (scale applied: "2.1 billion" and
    "2,100,000,000" are the same, "5" and "5 million" are not). A currency or unit must also be the same only when
    both the question's figure and the answer's figure carry one ("1,200 EUR" never restates "1,200 USD"); one side
    with a currency or unit and the other without is still the same figure. Plain trailing words (nouns) never
    matter: "5 sites" restates "5 projects". A figure whose magnitude is unknown (an unrecognised scale-like word,
    as in "5 Cr" with no currency) is exempt only when the question states it in exactly the same words.
    """
    mine = fig.magnitudes()
    for q in question_figures:
        theirs = q.magnitudes()
        if not mine or not theirs:
            if fig.unverifiable and q.unverifiable and _norm(fig.text) == _norm(q.text):
                return True
            continue
        if not any(math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12) for a in mine for b in theirs):
            continue
        if fig.unit is not None and q.unit is not None and fig.unit != q.unit:
            continue
        return True
    return False


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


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


@dataclass
class _Suffix:
    """How a word directly after a figure reads: a scale, a unit (the figure as written) or not verifiable."""

    scale: float | None = None
    include: bool = False  # the word is part of the figure (a scale or a unit)
    unverifiable: str = ""


def read_suffix(word: str, glued: bool, currency: bool) -> _Suffix:
    """Classify the word glued to (`glued`) or one space after a figure. Unknown words fail closed."""
    if word in CURRENCY_SCALES and currency:
        return _Suffix(CURRENCY_SCALES[word], True)
    if word.lower() in CURRENCY_SCALE_WORDS and currency:
        return _Suffix(CURRENCY_SCALE_WORDS[word.lower()], True)
    if word in AMBIGUOUS_GLUED and glued:  # "5m", "5L": only a currency ("$5m", "₹5L") or a space decides
        return _Suffix(None, True, f"ambiguous {word!r} glued to a figure ({AMBIGUOUS_GLUED[word]})")
    if word in SCALE_LETTERS and (glued or currency):
        return _Suffix(SCALE_LETTERS[word], True)
    if len(word) > 1 and word not in ("MM", "Mm", "mM") and word.lower() in SCALE_WORDS:
        return _Suffix(SCALE_WORDS[word.lower()], True)
    if word in UNITS or word in CURRENCY_CODES or word.lower() in CURRENCY_WORDS:
        return _Suffix(None, True)
    if not glued and word.lower() in PLAIN_WORDS:
        return _Suffix(None, False)
    return _Suffix(None, True, f"unrecognised scale or unit {word!r}")


def is_plain_noun(word: str) -> bool:
    """A word that names what is counted ("projects", "Sites"), never a scale: at least three letters, lower case
    (or capitalised), not a known scale, unit or currency, and not a scale-like abbreviation ("mil", "bil")."""
    if len(word) < 3 or not word.isalpha() or not (word.islower() or word[1:].islower()):
        return False
    low = word.lower()
    scale_like = low in SCALE_WORDS or low in SCALE_LIKE or low in CURRENCY_SCALE_WORDS
    return not (scale_like or word in UNITS or low in CURRENCY_WORDS)


def _unit_word(word: str) -> str | None:
    """The unit a suffix word names (normalised), or None for a count word or a plain noun."""
    if word in CURRENCY_CODES:
        return word
    if word.lower() in CURRENCY_WORDS:
        return word.lower().removesuffix("s")
    if word in MEASURE_UNITS:
        return word
    return None


def _currency_code(text: str, start: int, end: int, cur: str | None, sym: str | None = None) -> str | None:
    """The currency stated next to the figure (glued or one space before it, or one space after its suffix):
    an ISO 4217 code, or the symbol's code (see CURRENCY_SYMBOLS); None when there is none."""
    for mark in (cur, sym):
        if mark:
            return CURRENCY_SYMBOLS.get(mark, mark)
    before = _CURRENCY_BEFORE.search(text[max(0, start - 5) : start])
    if before is not None:
        if before.group("sym"):
            return CURRENCY_SYMBOLS[before.group("sym")]
        if before.group("code") in CURRENCY_CODES:
            return before.group("code")
    after = _CURRENCY_AFTER.match(text[end : end + 5])
    if after is not None and after.group("code") in CURRENCY_CODES:
        return after.group("code")
    return None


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
    for pattern, reason in VAGUE_QUANTITY:
        for m in pattern.finditer(text):
            if not m.group(0).strip() or blocked(m.start(), m.end()) or not _states_quantity(m, reason, text):
                continue
            out.append(Figure(m.start(), m.end(), m.group(0), 0.0, 0, unverifiable=reason))
            spans.append((m.start(), m.end()))
    for m in DIGIT_FIGURE.finditer(text):
        num_end = m.end("close") if m.group("close") else m.end("exp") if m.group("exp") else m.end("num")
        if blocked(m.start(), num_end):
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
        start = m.start()
        if closed and not opened:  # "5)" closes a parenthesis, it is not part of the figure
            num_end = m.start("close")
            closed = False
        if opened and not closed:  # "(5 EUR" opens one
            start = m.start("open") + 1
        end = num_end
        percent = bool(m.group("pct")) and num_end == (m.start("pct") if m.group("pct") else -1)
        scale: float | None = None
        unverifiable = ""
        unit: str | None = None
        noun = False
        word_end = m.end("word") if m.group("word") and m.start("suffix") == num_end else num_end
        currency = _currency_code(text, start, word_end, m.group("cur"), m.group("sym"))
        if percent:
            end = m.end("pct")
        elif m.group("word") and m.start("suffix") == num_end:
            word = m.group("word")
            glued = not m.group("sp")
            token = text[m.start("num") : m.end("word")]
            if glued and known_ids and any(token in i for i in known_ids):
                continue  # an identifier the session saw (a pointer or file id), not a figure
            sfx = read_suffix(word, glued, currency is not None)
            scale, unverifiable = sfx.scale, sfx.unverifiable
            if not sfx.scale and not sfx.unverifiable and sfx.include:
                unit = _unit_word(word)
            noun = bool(unverifiable) and not glued and is_plain_noun(word)
            # a scale and an unknown word belong to the figure; a unit only when it holds a digit (m2), so that
            # it is never read as a figure of its own
            if sfx.include and (scale or unverifiable or any(ch.isdigit() for ch in word)):
                end = m.end("word")
        if percent:
            unit = "%"
        elif currency is not None:
            unit = currency
        if blocked(start, end):
            continue
        out.append(
            Figure(
                start,
                end,
                text[start:end],
                base,
                decimals,
                scale,
                percent,
                opened and closed,
                unverifiable,
                unit,
                noun,
            )
        )
        spans.append((start, end))
    for m in WORD_FIGURE.finditer(text):
        words_end = m.end("scale") if m.group("scale") else m.end("words")
        if blocked(m.start(), words_end):
            continue
        words = m.group("words")
        first = words.split()[0].lower()
        if words.strip().lower() == "one" or first in _PLURAL_SCALES:
            continue  # "one of", "no one", "millions of": not a stated quantity
        value = _words_value(words)
        if value is None:
            continue
        end, unverifiable, unit, noun = words_end, "", None, False
        if m.group("scale"):
            unit = "%"
        elif m.group("word"):
            word = m.group("word")
            sfx = read_suffix(word, False, False)
            unverifiable = sfx.unverifiable
            noun = bool(unverifiable) and is_plain_noun(word)
            if unverifiable:
                end = m.end("word")
            elif sfx.include:
                unit = _unit_word(word)
        if blocked(m.start(), end):
            continue
        out.append(
            Figure(
                m.start(),
                end,
                text[m.start() : end],
                float(value),
                0,
                None,
                bool(m.group("scale")),
                False,
                unverifiable,
                unit,
                noun,
            )
        )
        spans.append((m.start(), end))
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


def _states_quantity(m: re.Match[str], reason: str, text: str) -> bool:
    """A Roman numeral is a quantity only with a currency or a scale ("XII million", "USD IV bn"); alone it is a
    label ("Phase II"). Every other vague-quantity match is one."""
    if reason != "a Roman numeral":
        return True
    token = m.group(0)
    roman = re.search(_ROMAN, token)
    if roman is None:
        return False
    before, after = token[: roman.start()].strip(), token[roman.end() :].strip()
    has_currency = bool(before) and (before in CURRENCY_CODES or before in CURRENCY_SYMBOLS)
    return has_currency or bool(after)


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol or math.isclose(a, b, rel_tol=1e-12)


def unit_kind(unit: str | None) -> str | None:
    """ "ratio" (0.25 means 25%), "percent" (25 means 25%), "quantity" (any other named unit) or None (unknown).

    Read from a formula's output unit, or from the header of the column a cell sits in.
    """
    if unit is None:
        return None
    if "%" in unit:
        return "percent"
    words = set(re.findall(r"[a-z]+", unit.lower()))
    if words & RATIO_UNITS:
        return "ratio"
    if words & PERCENT_UNITS:
        return "percent"
    return "quantity" if words else None


def figure_matches(fig: Figure, value: object, unit: str | None = None, percent_format: bool = False) -> bool:
    """True when the figure states `value`: a number, or a text whose own figures include the same quantity.

    `unit` is the value's unit (a formula's output unit) or the header of its column. A value in a ratio unit is
    stated as a percent only at value * 100 ("25%" for 0.25) and as a bare figure only at the value itself ("0.25");
    "0.25%" never matches 0.25. A percent figure of a value in any other named unit never matches; a value of
    unknown unit is matched as written. Only one reading is ever accepted.

    `percent_format` marks a spreadsheet cell displayed as a percent (an XLSX number format with an unquoted %): the
    cell stores the fraction (0.25) and shows 25%, so it is read exactly like a ratio. A "%" in a column header is not
    a display format: it names percent units, so the value is the percent as shown (12.5 is 12.5%).

    Text values are compared figure by figure (never by substring), so "5" does not match "1500" and "-5" does not
    match "5".
    """
    if fig.unverifiable or isinstance(value, bool) or value is None:
        return False
    if isinstance(value, str):
        return any(same_quantity(fig, other) for other in find_figures(value))
    if not isinstance(value, (int, float)):
        return False
    v = float(value)
    if math.isnan(v):
        return False
    kind = "ratio" if percent_format else unit_kind(unit)
    if fig.percent:
        if kind == "quantity":
            return False
        reading = v * 100 if kind == "ratio" else v
    else:
        reading = v
    return any(_close(reading, num, tol) for num, tol in fig.candidates())


def same_quantity(fig: Figure, other: Figure) -> bool:
    """Two written figures state the same quantity: the stated one rounds to the source one."""
    if fig.percent != other.percent or fig.unverifiable or other.unverifiable:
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
    call_ids: set[str] | Mapping[str, CallRecord],
    catalogue: Catalogue,
    user_id: str,
    groups: set[str],
    admin: bool = False,
    user_choices: Mapping[str, Mapping[str, Any]] | None = None,
    assumptions: Mapping[str, Mapping[str, Any]] | None = None,
) -> CheckedAnswer:
    known_ids = set(evidence.values) | set(evidence.files)
    question_figures = find_figures(question)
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

    def tag_ok(m: re.Match[str]) -> tuple[bool, Any, str | None, bool, dict | None]:
        """(verified, value, unit or column header of the value, shown as a percent, source record)."""
        kind, ref = m.group(1), m.group(2).strip()
        if kind == "memory":  # what the model kept for itself is never evidence
            return False, None, None, False, None
        if kind == "src":
            if ref not in evidence.values:
                return False, None, None, False, None
            if ref in evidence.spans:  # a sheet's cell or a received message, read or written in this turn
                return True, evidence.values[ref], evidence.labels.get(ref), False, evidence.spans[ref]
            fid = ref.split("@", 1)[0]
            # re-check readability at exit: a file the user can no longer read, or since deleted, is not a source
            e = catalogue.readable(fid, user_id, groups, admin)
            if e is None:
                return False, None, None, False, None
            return (
                True,
                evidence.values[ref],
                evidence.labels.get(ref),
                ref in evidence.percent_format,
                {"kind": "file", "pointer": ref, "path": e.path, "version": e.version[:12]},
            )
        if kind == "note":
            choice = (user_choices or {}).get(ref)
            if choice is None:
                return False, None, None, False, None
            return (
                True,
                choice["chosen"],
                None,
                False,
                {
                    "kind": "user_choice",
                    "note": ref,
                    "subject": choice["subject"],
                    "chosen": choice["chosen"],
                    "chosen_source": choice["chosen_source"],
                },
            )
        if kind == "assume":
            stated = (assumptions or {}).get(ref)
            if stated is None:
                return False, None, None, False, None
            return True, stated["value"], stated["unit"], False, {"kind": ASSUMPTION, "id": ref, **stated}
        # a turn passes its own records; a bare set of ids is looked up in the registry's window of recent calls
        rec = (
            call_ids.get(ref) if isinstance(call_ids, Mapping) else registry.calls.get(ref) if ref in call_ids else None
        )
        if rec is None or (kind == "own") != (rec.formula == OWN):  # own working is never shown as a formula's result
            return False, None, None, False, None
        if kind == "own":
            own = {"kind": OWN_WORKING, "call": ref, "expression": rec.expression, "inputs": rec.inputs}
            own |= {"output": rec.output, "unit": rec.unit, "rests_on": rec.rests_on}
            return True, rec.output, rec.unit, False, own
        return (
            True,
            rec.output,
            rec.unit,
            False,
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
        if fig.start in markers and fig.decimals == 0 and not fig.percent and not fig.scale and not fig.unverifiable:
            continue
        t = tag_after(fig.end)
        if t is None:
            if in_question(fig, question_figures):
                continue
            removals.append((fig.start, fig.end, fig.text, "no source"))
            continue
        ok, value, unit, shown_pct, src = tag_ok(t)
        if not ok or src is None:
            removals.append((fig.start, t.end(), fig.text, "source not verified"))
            continue
        if fig.unverifiable:
            removals.append((fig.start, t.end(), fig.text, f"cannot be verified: {fig.unverifiable}"))
            continue
        if not figure_matches(fig, value, unit, shown_pct):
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
        key = str(src.get("pointer") or src.get("call") or src.get("note") or src.get("id"))
        if key not in numbering:
            numbering[key] = len(numbering) + 1
            sources.append({"n": numbering[key], **src})
        return f"[{numbering[key]}]" + LABELS.get(src["kind"], "")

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
                    ok, _, _, _, src2 = tag_ok(m)
                    src = src2 if ok else None
            if src:
                out.append(cite(src))
        pos = end
    out.append(answer[pos:])
    return CheckedAnswer(text="".join(out), sources=sources, removed=removed, passed=not removed)
