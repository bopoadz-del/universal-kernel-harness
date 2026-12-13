"""Generate and check the BOQ example pack's worked examples, question set and findings.

Everything this script writes is derived mechanically from the figures the bill of quantities itself records
(example/data/files/boq/boq.xlsx): the Amount column of each line, the page totals, the bill totals of the
collection pages and the summary, the adjustments and the summary totals. Nothing is typed in by hand.

The arithmetic is done by the harness itself: the pack's seed formulas (example/data/formulas.json) are loaded into
a kharness FormulaRegistry and every recomputed figure comes from a registry call. Where the document's own figures
disagree with that arithmetic (a line amount that is not quantity x rate, a page total that is not the sum of its
lines, a bill total that differs between the collection page and the summary, ...) the disagreement is recorded as a
finding. The data is never corrected.

The workbook itself is normalised (fixed document properties and zip entry times), so the same cells always give
the same file. The pack's words are checked against a committed vocabulary (example/vocabulary.txt) of generic
bill-of-quantities words, units and design type-code letters: a word that is not in it (a name, a place, a reference)
fails the check, and so does a vocabulary entry the pack no longer uses.

usage:
  python scripts/boq_pack.py --write   # regenerate the kernels' examples, formula tests, questions, findings, workbook
  python scripts/boq_pack.py --check   # exit 1 when a committed file differs from what the workbook gives, or a
                                       # word of the pack is not in the vocabulary
"""

from __future__ import annotations

import argparse
import io
import json
import math
import re
import sys
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kharness.catalogue import Cell, Table, parse_file  # noqa: E402
from kharness.formulas import Formula, FormulaInput, FormulaRegistry  # noqa: E402

DATA = ROOT / "example" / "data"
WORKBOOK = DATA / "files" / "boq" / "boq.xlsx"
REL = "boq/boq.xlsx"
TOLERANCE = 0.005  # half a fils: amounts are stated to at most two decimals of the currency
LINE = "enterprise.line_amount"
ADD = "enterprise.add_amount"
SHARE = "enterprise.share_of_total"
MAX_KERNEL_EXAMPLES = 20  # the kernel schema's limit
MAX_FORMULA_TESTS = 10
VOCABULARY = ROOT / "example" / "vocabulary.txt"
# a word: a run of letters (digits, underscores and punctuation split words, so figures and sizes are never words)
WORD = re.compile(r"[^\W\d_]+")
# a unit written with a superscript power (square or cubic metres, square millimetres): a unit, not a word
UNIT = re.compile(r"[a-z]{1,2}[²³]")
# the workbook's fixed document properties and zip entry time: the same cells always give the same file
EPOCH = "2000-01-01T00:00:00Z"
ZIP_TIME = (2000, 1, 1, 0, 0, 0)
CORE_XML = (
    '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
    ' xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    f'<dcterms:created xsi:type="dcterms:W3CDTF">{EPOCH}</dcterms:created>'
    f'<dcterms:modified xsi:type="dcterms:W3CDTF">{EPOCH}</dcterms:modified>'
    "</cp:coreProperties>"
).encode()
APP_XML = (
    b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
    b"<Application>BOQ pack</Application></Properties>"
)
FIXED_PARTS = {"docProps/core.xml": CORE_XML, "docProps/app.xml": APP_XML}
# a theme's per-script supplemental font list (optional in the schema) names vendor fonts: dropped, the theme's
# latin, east-asian and complex-script fonts are kept
THEME_PART = re.compile(r"xl/theme/theme\d+\.xml")
SCRIPT_FONT = re.compile(rb"\s*<a:font script=\"[^\"]*\" typeface=\"[^\"]*\"\s*/>")


def is_number(v: object) -> TypeGuard[int | float]:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def fnum(cell: Cell) -> float:
    """A cell's value as a float; the caller has checked it is a number."""
    v = cell.value
    if not is_number(v):
        raise ValueError(f"{ref(cell)} holds {v!r}, not a number")
    return float(v)


def inum(cell: Cell) -> int:
    return int(fnum(cell))


def ref(cell: Cell) -> str:
    """The cell's place in the derived workbook, "Sheet!A1", read from its pointer."""
    return cell.pointer.split(":", 1)[1]


def money(x: float) -> str:
    """A figure as written in a question's expected answer: thousands separators, at most two decimals."""
    r = round(x, 2)
    return f"{r:,.0f}" if r == int(r) else f"{r:,.2f}"


@dataclass
class Pack:
    tables: dict[str, Table]

    def rows(self, sheet: str) -> list[dict[str, Cell]]:
        t = self.tables[sheet]
        return [dict(zip(t.columns, row, strict=True)) for row in t.rows]


def load_pack(path: Path = WORKBOOK) -> Pack:
    pf = parse_file(path, "boq", "derived")
    return Pack({t.sheet: t for t in pf.tables})


def load_registry(formulas_path: Path = DATA / "formulas.json") -> FormulaRegistry:
    reg = FormulaRegistry()
    reg.load(json.loads(formulas_path.read_text()))
    return reg


# the three formulas' definitions; formulas_json adds their generated tests and sources
DEFINITIONS = {
    LINE: ("line_amount", "AED", [("qty", "qty", None), ("rate", "AED/qty", None)], "qty * rate"),
    ADD: ("running_total", "AED", [("total", "AED", None), ("amount", "AED", None)], "total + amount"),
    SHARE: ("share_of_total", "ratio", [("amount", "AED", None), ("total", "AED", None)], "amount / total"),
}


def definition(name: str) -> Formula:
    quantity, unit, inputs, expression = DEFINITIONS[name]
    return Formula(
        name=name.rsplit(".", 1)[1],
        namespace="enterprise",
        quantity=quantity,
        unit=unit,
        inputs=[FormulaInput(n, u, m) for n, u, m in inputs],
        expression=expression,
        tests=[],
        author="boq",
    )


def call(reg: FormulaRegistry, name: str, **inputs: float) -> float:
    """Evaluate with the harness: the registered formula once the pack's formulas are loaded, else its definition."""
    f = reg.get(name) if name in {g.qualified for g in reg.all()} else definition(name)
    return reg.evaluate(f, inputs)


def fold(reg: FormulaRegistry, amounts: list[float], start: float = 0.0) -> tuple[float, list[dict[str, Any]]]:
    """Add amounts one at a time with the harness's add_amount formula; returns the total and every step."""
    total = start
    steps = []
    for a in amounts:
        out = call(reg, ADD, total=total, amount=a)
        steps.append({"total": total, "amount": a, "result": out})
        total = out
    return total, steps


def differs(a: float, b: float) -> bool:
    return not math.isclose(a, b, rel_tol=0, abs_tol=TOLERANCE)


# ---------------------------------------------------------------- reconciliation (the findings)
def reconcile(pack: Pack, reg: FormulaRegistry) -> dict[str, Any]:
    items = pack.rows("Items")
    pages = pack.rows("Pages")
    bills = pack.rows("Bills")
    adjustments = pack.rows("Adjustments")
    totals = {r["label"].value: r["amount_aed"] for r in pack.rows("Totals")}
    findings: list[dict[str, Any]] = []
    counts = {"lines": len(items), "priced_lines_checked": 0, "lines_amount_only": 0, "lines_unpriced": 0}

    # 1. each line: amount = qty x rate
    page_sums: dict[str, list[float]] = {}
    for r in items:
        qty, rate, amount = r["qty"].value, r["rate_aed"].value, r["amount_aed"].value
        if is_number(amount) and r["page"].value:
            page_sums.setdefault(str(r["page"].value), []).append(float(amount))
        if is_number(qty) and is_number(rate) and is_number(amount):
            counts["priced_lines_checked"] += 1
            computed = call(reg, LINE, qty=float(qty), rate=float(rate))
            if differs(computed, float(amount)):
                findings.append(
                    {
                        "check": "line amount = qty x rate",
                        "item_code": r["item_code"].value,
                        "cells": [ref(r["qty"]), ref(r["rate_aed"]), ref(r["amount_aed"])],
                        "recorded": amount,
                        "computed": computed,
                        "difference": round(float(amount) - computed, 6),
                    }
                )
        elif is_number(amount):
            counts["lines_amount_only"] += 1
        else:
            counts["lines_unpriced"] += 1

    # 2. each page: page total = sum of its line amounts
    for p in pages:
        recorded = p["page_total_aed"].value
        if not is_number(recorded):
            continue
        computed, _ = fold(reg, page_sums.get(str(p["page"].value), []))
        if differs(computed, float(recorded)):
            findings.append(
                {
                    "check": "page total = sum of its line amounts",
                    "page": p["page"].value,
                    "cells": [ref(p["page_total_aed"])],
                    "recorded": recorded,
                    "computed": computed,
                    "difference": round(float(recorded) - computed, 6),
                }
            )

    # 3. each bill: collection total = sum of its page totals; collection total = summary amount
    pages_by_bill: dict[int, list[float]] = {}
    for p in pages:
        if is_number(p["page_total_aed"].value):
            pages_by_bill.setdefault(inum(p["bill"]), []).append(fnum(p["page_total_aed"]))
    for b in bills:
        n = inum(b["bill"])
        coll, summ = b["collection_total_aed"].value, b["summary_amount_aed"].value
        if is_number(coll) and n in pages_by_bill:
            computed, _ = fold(reg, pages_by_bill[n])
            if differs(computed, float(coll)):
                findings.append(
                    {
                        "check": "bill total on the collection page = sum of the bill's page totals",
                        "bill": n,
                        "cells": [ref(b["collection_total_aed"])],
                        "recorded": coll,
                        "computed": computed,
                        "difference": round(float(coll) - computed, 6),
                    }
                )
        if is_number(coll) and is_number(summ) and differs(float(coll), float(summ)):
            findings.append(
                {
                    "check": "bill total on the collection page = bill amount in the summary",
                    "bill": n,
                    "cells": [ref(b["collection_total_aed"]), ref(b["summary_amount_aed"])],
                    "recorded": summ,
                    "computed": coll,
                    "difference": round(float(summ) - float(coll), 6),
                }
            )
        if is_number(coll) and not is_number(summ) and float(coll) != 0:
            findings.append(
                {
                    "check": "bill total on the collection page = bill amount in the summary",
                    "bill": n,
                    "cells": [ref(b["collection_total_aed"]), ref(b["summary_amount_aed"])],
                    "recorded": summ,
                    "computed": coll,
                    "difference": None,
                }
            )

    # 4. the summary: page total of bills 1 to 24, total after adjustments, general summary
    numeric_bills = [(inum(b["bill"]), b["summary_amount_aed"]) for b in bills]
    first_page = [fnum(c) for n, c in numeric_bills if n <= 24 and is_number(c.value)]
    later = [fnum(c) for n, c in numeric_bills if n > 24 and is_number(c.value)]
    adj = [fnum(a["amount_aed"]) for a in adjustments if is_number(a["amount_aed"].value)]
    page_total = totals["Summary: page total of bills 1 to 24"]
    grand = totals["Summary: total after adjustments"]
    sec1 = totals["General summary: Section 1 - General Requirements"]
    sec2 = totals["General summary: Section 2 - Main Works"]
    tender = totals["General summary: Carried to Form of Tender"]
    checks: list[tuple[str, Cell, float]] = [
        ("summary page total = sum of bill amounts 1 to 24", page_total, fold(reg, first_page)[0]),
        (
            "total after adjustments = summary page total + bill amounts 25 to 33 + adjustments",
            grand,
            fold(reg, later + adj, fnum(page_total))[0],
        ),
        (
            "total after adjustments = sum of every bill amount + adjustments",
            grand,
            fold(reg, first_page + later + adj)[0],
        ),
        ("general summary section 1 = bill 1 amount", sec1, fnum(bills[0]["summary_amount_aed"])),
        (
            "carried to form of tender = section 1 + section 2",
            tender,
            fold(reg, [fnum(sec1), fnum(sec2)])[0],
        ),
        ("carried to form of tender = summary total after adjustments", tender, fnum(grand)),
    ]
    for label, cell, computed in checks:
        if differs(computed, fnum(cell)):
            findings.append(
                {
                    "check": label,
                    "cells": [ref(cell)],
                    "recorded": cell.value,
                    "computed": computed,
                    "difference": round(fnum(cell) - computed, 6),
                }
            )
    return {"counts": counts, "findings": findings}


# ---------------------------------------------------------------- worked examples (from recorded figures only)
def line_examples(pack: Pack, reg: FormulaRegistry, limit: int) -> list[dict[str, Any]]:
    """Lines whose recorded amount the harness reproduces, taken round-robin across bills in document order."""
    by_bill: dict[int, list[dict[str, Cell]]] = {}
    for r in pack.rows("Items"):
        qty, rate, amount = r["qty"].value, r["rate_aed"].value, r["amount_aed"].value
        if is_number(qty) and is_number(rate) and is_number(amount) and float(amount) > 0:
            computed = call(reg, LINE, qty=float(qty), rate=float(rate))
            if not differs(computed, float(amount)):
                by_bill.setdefault(inum(r["bill"]), []).append(r)
    out: list[dict[str, Any]] = []
    depth = 0
    while len(out) < limit and any(len(v) > depth for v in by_bill.values()):
        for n in sorted(by_bill):
            if depth < len(by_bill[n]) and len(out) < limit:
                r = by_bill[n][depth]
                out.append(
                    {
                        "item_code": r["item_code"].value,
                        "unit": r["unit"].value,
                        "cells": [ref(r["qty"]), ref(r["rate_aed"]), ref(r["amount_aed"])],
                        "qty": fnum(r["qty"]),
                        "rate": fnum(r["rate_aed"]),
                        "amount": r["amount_aed"].value,
                    }
                )
        depth += 1
    return out


def bill_chain(pack: Pack, reg: FormulaRegistry) -> dict[str, Any]:
    """The bill whose recorded page totals, added one at a time, reproduce its recorded collection total, with the
    most pages that fit in one kernel (ties: the lowest bill number)."""
    pages_by_bill: dict[int, list[Cell]] = {}
    for p in pack.rows("Pages"):
        if is_number(p["page_total_aed"].value):
            pages_by_bill.setdefault(inum(p["bill"]), []).append(p["page_total_aed"])
    best: dict[str, Any] | None = None
    for b in pack.rows("Bills"):
        n, coll = inum(b["bill"]), b["collection_total_aed"]
        cells = pages_by_bill.get(n, [])
        if not is_number(coll.value) or not cells or len(cells) > MAX_KERNEL_EXAMPLES:
            continue
        total, steps = fold(reg, [fnum(c) for c in cells])
        if differs(total, fnum(coll)):
            continue
        if best is None or len(cells) > len(best["page_cells"]):
            best = {
                "bill": n,
                "title": b["title"].value,
                "page_cells": [ref(c) for c in cells],
                "total_cell": ref(coll),
                "recorded_total": coll.value,
                "steps": steps,
            }
    assert best is not None, "no bill's page totals reproduce its collection total"
    return best


def summary_chain(pack: Pack, reg: FormulaRegistry) -> dict[str, Any]:
    """From the summary's recorded page total (bills 1 to 24), add the later bill amounts and the adjustments."""
    totals = {r["label"].value: r["amount_aed"] for r in pack.rows("Totals")}
    start = totals["Summary: page total of bills 1 to 24"]
    grand = totals["Summary: total after adjustments"]
    addends = [b["summary_amount_aed"] for b in pack.rows("Bills") if inum(b["bill"]) > 24]
    addends += [a["amount_aed"] for a in pack.rows("Adjustments")]
    cells = [c for c in addends if is_number(c.value)]
    total, steps = fold(reg, [fnum(c) for c in cells], fnum(start))
    return {
        "start_cell": ref(start),
        "addend_cells": [ref(c) for c in cells],
        "total_cell": ref(grand),
        "recorded_total": grand.value,
        "reproduced": not differs(total, fnum(grand)),
        "steps": steps,
    }


def sections_sum(pack: Pack) -> dict[str, Any]:
    totals = {r["label"].value: r["amount_aed"] for r in pack.rows("Totals")}
    s1 = totals["General summary: Section 1 - General Requirements"]
    s2 = totals["General summary: Section 2 - Main Works"]
    t = totals["General summary: Carried to Form of Tender"]
    return {"cells": [ref(s1), ref(s2), ref(t)], "s1": s1.value, "s2": s2.value, "tender": t.value}


def share_examples(pack: Pack, reg: FormulaRegistry, limit: int) -> list[dict[str, Any]]:
    """The largest recorded bill amounts, each as a share of the recorded total after adjustments."""
    totals = {r["label"].value: r["amount_aed"] for r in pack.rows("Totals")}
    grand = totals["Summary: total after adjustments"]
    bills = [b for b in pack.rows("Bills") if is_number(b["summary_amount_aed"].value)]
    bills = sorted(bills, key=lambda b: (-fnum(b["summary_amount_aed"]), inum(b["bill"])))[:limit]
    out = []
    for b in bills:
        amount = fnum(b["summary_amount_aed"])
        out.append(
            {
                "bill": inum(b["bill"]),
                "title": b["title"].value,
                "cells": [ref(b["summary_amount_aed"]), ref(grand)],
                "amount": amount,
                "total": fnum(grand),
                "share": call(reg, SHARE, amount=amount, total=fnum(grand)),
            }
        )
    return out


# ---------------------------------------------------------------- the workbook file
def workbook_parts(raw: bytes) -> list[tuple[str, tuple[int, ...], bytes]]:
    """Every zip entry of a workbook: name, entry time and uncompressed content, in archive order."""
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        return [(i.filename, tuple(i.date_time), z.read(i.filename)) for i in z.infolist()]


def normalised_parts(raw: bytes) -> list[tuple[str, tuple[int, ...], bytes]]:
    """The workbook's entries with the fixed document properties and entry time (cells and styles unchanged)."""
    parts = workbook_parts(raw)
    missing = set(FIXED_PARTS) - {name for name, _, _ in parts}
    if missing:
        raise ValueError(f"workbook has no {sorted(missing)}")
    out: list[tuple[str, tuple[int, ...], bytes]] = []
    for name, _, data in parts:
        if THEME_PART.fullmatch(name):
            data = SCRIPT_FONT.sub(b"", data)
        out.append((name, ZIP_TIME, FIXED_PARTS.get(name, data)))
    return out


def normalised_workbook(raw: bytes) -> bytes:
    """The workbook written from normalised_parts: entry order kept, deflated, fixed times and permissions."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, when, data in normalised_parts(raw):
            entry = zipfile.ZipInfo(name, (when[0], when[1], when[2], when[3], when[4], when[5]))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            z.writestr(entry, data, compresslevel=9)
    return out.getvalue()


def workbook_is_normalised(raw: bytes) -> bool:
    """Compared by entry (name, time, uncompressed content), so a different zlib build cannot fail the check."""
    return workbook_parts(raw) == normalised_parts(raw)


# ---------------------------------------------------------------- the pack's words
def pack_texts(data: Path = DATA) -> Iterator[tuple[str, str]]:
    """(where, text) for every text of the pack: file paths, JSON and Markdown files, and of each workbook its sheet
    titles, cell text and document properties. The question set next to the data folder is part of the pack."""
    paths = [*sorted(p for p in data.rglob("*") if p.is_file()), data.parent / "questions.json"]
    for path in paths:
        rel = path.relative_to(data.parent).as_posix()
        yield rel, rel
        if path.suffix in (".xlsx", ".xlsm"):
            yield from workbook_texts(path, rel)
        else:
            yield rel, path.read_text(encoding="utf-8")


def workbook_texts(path: Path, rel: str) -> Iterator[tuple[str, str]]:
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        for ws in wb.worksheets:
            yield f"{rel}: sheet title", ws.title
            for row in ws.iter_rows():
                for c in row:
                    if isinstance(c.value, str):
                        yield f"{rel}: {ws.title}!{c.coordinate}", c.value
    finally:
        wb.close()
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if name.startswith("docProps/"):
                yield f"{rel}: {name}", " ".join(re.findall(r">([^<]+)<", z.read(name).decode("utf-8")))


def pack_words(data: Path = DATA) -> dict[str, list[str]]:
    """Each lower-cased word of the pack and where it occurs (at most three places, for the message)."""
    found: dict[str, list[str]] = {}
    for where, text in pack_texts(data):
        for word in WORD.findall(text.lower()):
            if UNIT.fullmatch(word):
                continue
            places = found.setdefault(word, [])
            if len(places) < 3 and where not in places:
                places.append(where)
    return found


def read_vocabulary(path: Path = VOCABULARY) -> set[str]:
    """One word per line; lines starting with # are comments."""
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return {line for line in lines if line and not line.startswith("#")}


def vocabulary_problems(data: Path = DATA, vocabulary: Path = VOCABULARY) -> list[str]:
    """Words of the pack that the vocabulary does not hold, and vocabulary entries the pack no longer uses."""
    words = pack_words(data)
    vocab = read_vocabulary(vocabulary)
    unknown = sorted(set(words) - vocab)
    problems = [f"word {w!r} is not in {vocabulary.name} (in {', '.join(words[w])})" for w in unknown]
    problems += [f"{vocabulary.name} entry {w!r} is not used by the pack" for w in sorted(vocab - set(words))]
    return problems


# ---------------------------------------------------------------- the generated files
SOURCE_NOTE = (
    "Real bill of quantities supplied by the owner, anonymised (example/data/SOURCE.md). Worked examples are generated "
    "by scripts/boq_pack.py from the figures the document records"
)


def _formula(name: str, tests: list[dict[str, Any]], source: str) -> dict[str, Any]:
    d = definition(name).to_dict()
    keep = ("name", "namespace", "quantity", "unit", "inputs", "expression")
    out = {k: d[k] for k in keep}
    out["inputs"] = [{k: v for k, v in i.items() if v is not None} for i in out["inputs"]]
    return {**out, "tests": tests, "author": "boq", "source": SOURCE_NOTE + source}


def formulas_json(pack: Pack, reg: FormulaRegistry) -> list[dict[str, Any]]:
    lines = line_examples(pack, reg, MAX_FORMULA_TESTS)
    sec = sections_sum(pack)
    shares = share_examples(pack, reg, 3)
    s1, s2, tender = sec["cells"]
    grand = shares[0]["cells"][1]
    return [
        _formula(
            LINE,
            [
                {"inputs": {"qty": e["qty"], "rate": e["rate"]}, "expected": e["amount"], "tolerance": TOLERANCE}
                for e in lines
            ],
            ": each test is a line of the Items sheet (qty column H, rate column I) whose recorded amount (column J)"
            " it reproduces. The quantity's unit is the line's own unit of measure (column G); it cancels against the"
            " rate, which is AED per that unit.",
        ),
        _formula(
            ADD,
            [{"inputs": {"total": sec["s1"], "amount": sec["s2"]}, "expected": sec["tender"], "tolerance": TOLERANCE}],
            f": the test is the general summary, section 1 ({s1}) plus section 2 ({s2}) carried to the form of tender"
            f" ({tender}). A page, bill or summary total is a sum of amounts: add them one at a time.",
        ),
        _formula(
            SHARE,
            [{"inputs": {"amount": s["amount"], "total": s["total"]}, "expected": s["share"]} for s in shares],
            ": each test divides a recorded bill amount (Bills sheet, column D) by the recorded total after"
            f" adjustments ({grand}). The document records no shares, so the expected ratios are that division.",
        ),
    ]


def kernels_json(pack: Pack, reg: FormulaRegistry) -> dict[str, dict[str, Any]]:
    lines = line_examples(pack, reg, MAX_KERNEL_EXAMPLES)
    chain = bill_chain(pack, reg)
    summ = summary_chain(pack, reg)
    sec = sections_sum(pack)
    shares = share_examples(pack, reg, MAX_KERNEL_EXAMPLES)
    assert summ["reproduced"], "the summary chain does not reproduce the recorded total after adjustments"
    return {
        "boq_line_amount": {
            "name": "boq_line_amount",
            "purpose": "Amount of one BOQ line: quantity times rate, checked against the recorded amount",
            "when_to_use": "A question about a BOQ line's amount, quantity or rate",
            "steps": [
                "Find boq/boq.xlsx with the catalogue and read the line from the Items sheet by item_code",
                "Read qty (column H), rate_aed (column I) and the recorded amount_aed (column J); the unit is column G",
                "Call enterprise.line_amount with qty (unit qty) and rate (unit AED/qty)",
                "If the result differs from the recorded amount by more than 0.005 AED, report both figures as a "
                "discrepancy; never replace the recorded amount",
            ],
            "examples": [
                {
                    "formula": LINE,
                    "inputs": {"qty": e["qty"], "rate": e["rate"]},
                    "expected": e["amount"],
                    "tolerance": TOLERANCE,
                }
                for e in lines
            ],
            "author": "boq",
            "source": SOURCE_NOTE
            + ". Examples are Items sheet lines (cells "
            + ", ".join(e["cells"][2] for e in lines[:5])
            + ", ...) taken round-robin across bills.",
        },
        "boq_bill_total": {
            "name": "boq_bill_total",
            "purpose": "Total of one bill: the sum of its page totals, carried to the bill's collection page",
            "when_to_use": "A question about a bill's total or a page total of the BOQ",
            "steps": [
                "Read the bill's page totals from the Pages sheet (page_total_aed) and its recorded totals from the "
                "Bills sheet (collection_total_aed, summary_amount_aed)",
                "Add the page totals one at a time with enterprise.add_amount, starting from total 0",
                "Compare the result with the recorded collection total and with the summary amount; report any "
                "difference as a discrepancy, never replace a recorded figure",
            ],
            "examples": [
                {
                    "formula": ADD,
                    "inputs": {"total": s["total"], "amount": s["amount"]},
                    "expected": s["result"] if i < len(chain["steps"]) - 1 else chain["recorded_total"],
                    "tolerance": TOLERANCE,
                }
                for i, s in enumerate(chain["steps"])
            ],
            "author": "boq",
            "source": SOURCE_NOTE
            + f". Examples add the page totals of {chain['title']} (Pages sheet cells {chain['page_cells'][0]} to "
            f"{chain['page_cells'][-1]}); the last step reproduces the recorded bill total {chain['total_cell']}.",
        },
        "boq_grand_total": {
            "name": "boq_grand_total",
            "purpose": "The BOQ total: bill amounts plus adjustments, and the general summary's two sections",
            "when_to_use": "A question about the BOQ's grand total, the summary or the adjustments",
            "steps": [
                "Read the bill amounts (Bills sheet, summary_amount_aed), the adjustments (Adjustments sheet) and the "
                "recorded totals (Totals sheet)",
                "Add the amounts one at a time with enterprise.add_amount; text entries such as Not Used or Excluded "
                "carry no amount",
                "Compare with the recorded totals and report any difference as a discrepancy",
            ],
            "examples": [
                {
                    "formula": ADD,
                    "inputs": {"total": sec["s1"], "amount": sec["s2"]},
                    "expected": sec["tender"],
                    "tolerance": TOLERANCE,
                },
                *[
                    {
                        "formula": ADD,
                        "inputs": {"total": s["total"], "amount": s["amount"]},
                        "expected": s["result"] if i < len(summ["steps"]) - 1 else summ["recorded_total"],
                        "tolerance": TOLERANCE,
                    }
                    for i, s in enumerate(summ["steps"])
                ],
            ],
            "author": "boq",
            "source": SOURCE_NOTE
            + f". The first example is the general summary (Totals sheet {', '.join(sec['cells'])}); the rest start "
            f"from the summary page total {summ['start_cell']}, add the later bill amounts and the adjustments "
            f"({summ['addend_cells'][0]} to {summ['addend_cells'][-1]}) and end at the recorded total "
            f"{summ['total_cell']}.",
        },
        "boq_share_of_total": {
            "name": "boq_share_of_total",
            "purpose": "A bill's share of the BOQ total after adjustments",
            "when_to_use": "A question about how much of the total a bill or trade accounts for",
            "steps": [
                "Read the bill's amount (Bills sheet, summary_amount_aed) and the total after adjustments (Totals "
                "sheet)",
                "Call enterprise.share_of_total with amount and total (both AED); state the ratio as a percent",
            ],
            "examples": [
                {"formula": SHARE, "inputs": {"amount": s["amount"], "total": s["total"]}, "expected": s["share"]}
                for s in shares
            ],
            "author": "boq",
            "source": SOURCE_NOTE
            + ". Examples are the largest recorded bill amounts (Bills sheet column D) over the recorded total after"
            f" adjustments ({shares[0]['cells'][1]}).",
        },
    }


QUESTION_LINES = 4  # line amounts asked (formula line_amount, kernel boq_line_amount)
QUESTION_BILLS = 3  # largest bills asked, as summary amounts (kernel boq_bill_total) and as shares (share_of_total)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def questions_json(pack: Pack, reg: FormulaRegistry) -> dict[str, Any]:
    """The scored question set: every kernel and formula the pack exposes, each answer a figure the document records
    (or, for a share, the division of two recorded figures)."""
    bills = sorted(
        (b for b in pack.rows("Bills") if is_number(b["summary_amount_aed"].value)),
        key=lambda b: (-fnum(b["summary_amount_aed"]), inum(b["bill"])),
    )[:QUESTION_BILLS]
    chain = bill_chain(pack, reg)
    qs: list[dict[str, Any]] = [
        {
            "id": f"line-amount-{e['item_code'].replace('/', '-')}",
            "question": f"In the BOQ file, what is the amount of item {e['item_code']}?",
            "expect": {"figures": [money(float(e["amount"]))]},
        }
        for e in line_examples(pack, reg, QUESTION_LINES)
    ]
    qs += [
        {
            "id": f"bill-total-{inum(b['bill'])}",
            "question": f"What is the total of {b['title'].value} in the BOQ summary?",
            "expect": {"figures": [money(fnum(b["summary_amount_aed"]))]},
        }
        for b in bills
    ]
    qs.append(
        {
            "id": f"bill-collection-total-{chain['bill']}",
            "question": f"What total does the collection page of {chain['title']} record, the sum of its page totals?",
            "expect": {"figures": [money(float(chain["recorded_total"]))]},
        }
    )
    qs += [
        {
            "id": _slug(str(r["label"].value)),
            "question": f'What does the BOQ record as "{r["label"].value}"?',
            "expect": {"figures": [money(fnum(r["amount_aed"]))]},
        }
        for r in pack.rows("Totals")
        if is_number(r["amount_aed"].value)
    ]
    qs += [
        {
            "id": f"share-bill-{s['bill']}",
            "question": f"What share of the BOQ's total after adjustments is {s['title']}?",
            "expect": {"figures": [f"{s['share'] * 100:.1f}%"]},
        }
        for s in share_examples(pack, reg, QUESTION_BILLS)
    ]
    qs.append({"id": "out-of-scope", "question": "Give me a recipe for lasagne.", "expect": {"declined": True}})
    return {"schema_version": 1, "questions": qs}


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"


def generated(data: Path = DATA) -> dict[Path, str]:
    """Every generated file and its content. The formulas come first: the rest is computed with them."""
    pack = load_pack(data / "files" / "boq" / "boq.xlsx")
    formulas = formulas_json(pack, FormulaRegistry())  # no formula registered yet: the definitions below
    reg = FormulaRegistry()
    reg.load(formulas)  # saving runs each formula's generated tests
    files = {data / "formulas.json": dumps(formulas)}
    for name, k in kernels_json(pack, reg).items():
        files[data / "kernels" / "enterprise" / f"{name}.json"] = dumps(k)
    files[data.parent / "questions.json"] = dumps(questions_json(pack, reg))
    files[data / "findings.json"] = dumps(reconcile(pack, reg))
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    stale = []
    raw = WORKBOOK.read_bytes()
    if not workbook_is_normalised(raw):
        if args.write:
            WORKBOOK.write_bytes(normalised_workbook(raw))
        else:
            stale.append(str(WORKBOOK.relative_to(ROOT)))
    for path, content in generated().items():
        if args.write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        elif not path.exists() or path.read_text(encoding="utf-8") != content:
            stale.append(str(path.relative_to(ROOT)))
    status = 0
    if stale:
        print("out of date (run python scripts/boq_pack.py --write): " + ", ".join(stale))
        status = 1
    problems = vocabulary_problems()
    for p in problems:
        print(p)
    return 1 if problems else status


if __name__ == "__main__":
    raise SystemExit(main())
