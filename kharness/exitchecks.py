"""Exit checks: every figure in an answer must carry a verified source pointer or formula call record."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .catalogue import Catalogue
from .formulas import FormulaRegistry
from .sandbox import Evidence

TAG = re.compile(r"\[\[(src|calc):([^\]]+)\]\]")
NUMBER = re.compile(r"(?<![\w.])-?\d[\d,]*(?:\.\d+)?%?")
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
GAP = 16  # characters allowed between a figure and its tag (a unit, a currency code)


@dataclass
class CheckedAnswer:
    text: str
    sources: list[dict] = field(default_factory=list)
    removed: list[dict] = field(default_factory=list)
    passed: bool = True


def _to_float(token: str) -> tuple[float, int, bool]:
    pct = token.endswith("%")
    t = token.rstrip("%").replace(",", "")
    decimals = len(t.split(".")[1]) if "." in t else 0
    return float(t), decimals, pct


def _matches(token: str, value: object) -> bool:
    num, decimals, pct = _to_float(token)
    if isinstance(value, str):
        v = value.replace(",", "")
        if token.replace(",", "") in v or token in value:
            return True
        try:
            value = float(v.strip().rstrip("%"))
        except ValueError:
            return False
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    candidates = [float(value)]
    if pct:
        candidates.append(float(value) * 100)
    tol = 0.5 * 10 ** (-decimals) + 1e-9
    return any(math.isclose(c, num, abs_tol=tol) or abs(c - num) <= tol for c in candidates)


def check_answer(answer: str, question: str, evidence: Evidence, registry: FormulaRegistry, call_ids: set[str],
                 catalogue: Catalogue, user_id: str, groups: set[str]) -> CheckedAnswer:
    allowed_numbers = {m.group(0) for m in NUMBER.finditer(question)}
    tags = list(TAG.finditer(answer))
    tag_spans = [(m.start(), m.end()) for m in tags]
    date_spans = [(m.start(), m.end()) for m in DATE.finditer(answer)]

    def inside(pos, spans):
        return any(a <= pos < b for a, b in spans)

    def tag_after(pos: int):
        for m in tags:
            if m.start() >= pos:
                between = answer[pos:m.start()]
                if len(between) <= GAP and not NUMBER.search(between):
                    return m
                return None
        return None

    def tag_ok(m) -> tuple[bool, object, dict | None]:
        kind, ref = m.group(1), m.group(2).strip()
        if kind == "src":
            if ref not in evidence.values:
                return False, None, None
            fid = ref.split("@", 1)[0]
            if not catalogue.can_read(fid, user_id, groups):
                return False, None, None
            e = catalogue.entries[fid]
            return True, evidence.values[ref], {"kind": "file", "pointer": ref, "path": e.path, "version": e.version[:12]}
        if ref not in call_ids or ref not in registry.calls:
            return False, None, None
        rec = registry.calls[ref]
        return True, rec.output, {"kind": "formula", "call": ref, "formula": rec.formula, "version": rec.version,
                                  "inputs": rec.inputs, "output": rec.output, "unit": rec.unit}

    removals: list[tuple[int, int, str, str]] = []  # (start, end, token, reason)
    used_tags: dict[int, dict] = {}
    for m in NUMBER.finditer(answer):
        tok = m.group(0)
        if inside(m.start(), tag_spans) or inside(m.start(), date_spans):
            continue
        line_start = answer.rfind("\n", 0, m.start()) + 1
        if re.fullmatch(r"\s*", answer[line_start:m.start()]) and answer[m.end():m.end() + 1] == "." and "." not in tok:
            continue  # a numbered-list marker, not a figure
        t = tag_after(m.end())
        if t is None:
            if tok in allowed_numbers:
                continue
            removals.append((m.start(), m.end(), tok, "no source"))
            continue
        ok, value, src = tag_ok(t)
        if not ok:
            removals.append((m.start(), t.end(), tok, "source not verified"))
            continue
        if not _matches(tok, value):
            removals.append((m.start(), t.end(), tok, f"does not match its source value {value!r}"))
            continue
        used_tags[t.start()] = src

    # rebuild text: removed figures marked, verified tags become numbered references
    out, pos, removed = [], 0, []
    numbering: dict[str, int] = {}
    sources: list[dict] = []
    events = sorted([(s, e, "remove", tok, why) for s, e, tok, why in removals] +
                    [(m.start(), m.end(), "tag", None, None) for m in tags])
    for start, end, kind, tok, why in events:
        if start < pos:
            continue
        out.append(answer[pos:start])
        if kind == "remove":
            out.append("[figure removed]")
            removed.append({"figure": tok, "reason": why})
        else:
            src = used_tags.get(start)
            if src:
                key = src.get("pointer") or src.get("call")
                if key not in numbering:
                    numbering[key] = len(numbering) + 1
                    sources.append({"n": numbering[key], **src})
                out.append(f"[{numbering[key]}]")
            else:
                ok, _, src2 = tag_ok(TAG.match(answer, start))
                if ok and src2:
                    key = src2.get("pointer") or src2.get("call")
                    if key not in numbering:
                        numbering[key] = len(numbering) + 1
                        sources.append({"n": numbering[key], **src2})
                    out.append(f"[{numbering[key]}]")
        pos = end
    out.append(answer[pos:])
    return CheckedAnswer(text="".join(out), sources=sources, removed=removed, passed=not removed)
