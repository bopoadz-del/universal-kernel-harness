"""Formula registry: formulas are tested pure-arithmetic functions executed by code, never by the model."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import operator
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

ENTERPRISE = "enterprise"


class FormulaError(Exception):
    pass


@dataclass
class FormulaInput:
    name: str
    unit: str
    min: float | None = None
    max: float | None = None


@dataclass
class FormulaTest:
    inputs: dict[str, float]
    expected: float
    tolerance: float = 1e-9


@dataclass
class Formula:
    name: str  # local name, e.g. "net_margin"
    namespace: str  # "enterprise" or "user.<id>"
    quantity: str  # output quantity it defines, e.g. "net_margin"
    unit: str  # output unit
    inputs: list[FormulaInput]
    expression: str  # pure arithmetic over input names and other formulas' calls
    tests: list[FormulaTest]
    author: str
    version: int = 1
    status: str = "active"  # active | pending_review | suspended
    review_note: str = ""

    @property
    def qualified(self) -> str:
        return f"{self.namespace}.{self.name}"

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Formula":
        d = dict(d)
        d["inputs"] = [FormulaInput(**i) for i in d["inputs"]]
        d["tests"] = [FormulaTest(**t) for t in d["tests"]]
        return Formula(**d)


@dataclass
class CallRecord:
    id: str
    formula: str
    version: int
    inputs: dict[str, Any]
    output: float
    unit: str


_BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
           ast.Pow: operator.pow, ast.Mod: operator.mod, ast.FloorDiv: operator.floordiv}
_UNOPS = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_CMPOPS = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
           ast.Eq: operator.eq, ast.NotEq: operator.ne}
_FUNCS = {"min": min, "max": max, "abs": abs, "round": round, "sqrt": math.sqrt, "log": math.log, "exp": math.exp}
MAX_DEPTH = 16
TIME_LIMIT = 0.5  # seconds per top-level call


def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def validate_expression(expr: str) -> ast.Expression:
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise FormulaError(f"expression does not parse: {exc}") from exc
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load, ast.Call, ast.keyword,
               ast.Attribute, ast.IfExp, ast.Compare, ast.BoolOp, ast.And, ast.Or, *_BINOPS, *_UNOPS, *_CMPOPS)
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise FormulaError(f"{type(node).__name__} is not allowed in a formula")
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            raise FormulaError("only numeric constants are allowed")
        if isinstance(node, ast.Call):
            target = _dotted(node.func)
            if target is None:
                raise FormulaError("calls must name a function or formula")
            if "." not in target and target not in _FUNCS:
                raise FormulaError(f"unknown function {target!r}")
            if node.args and "." in target:
                raise FormulaError("formula calls take named inputs only")
    return tree


class FormulaRegistry:
    def __init__(self):
        self._formulas: dict[str, Formula] = {}
        self.calls: dict[str, CallRecord] = {}

    # ---- lookup ----
    def get(self, qualified: str) -> Formula:
        if qualified not in self._formulas:
            raise FormulaError(f"no formula named {qualified!r}")
        return self._formulas[qualified]

    def visible(self, user_id: str) -> list[Formula]:
        own = f"user.{user_id}"
        return [f for f in self._formulas.values() if f.namespace in (ENTERPRISE, own)]

    def all(self) -> list[Formula]:
        return list(self._formulas.values())

    def enterprise(self) -> list[Formula]:
        return [f for f in self._formulas.values() if f.namespace == ENTERPRISE]

    def index(self, user_id: str) -> list[dict]:
        return [{"name": f.qualified, "quantity": f.quantity, "unit": f.unit,
                 "inputs": [{"name": i.name, "unit": i.unit} for i in f.inputs], "status": f.status}
                for f in self.visible(user_id)]

    # ---- evaluation ----
    def _eval(self, node: ast.AST, env: dict[str, float], caller: Formula, depth: int, deadline: float) -> float:
        if time.monotonic() > deadline:
            raise FormulaError("formula exceeded its time limit")
        if isinstance(node, ast.Expression):
            return self._eval(node.body, env, caller, depth, deadline)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise FormulaError(f"{caller.qualified}: unknown name {node.id!r}")
            return env[node.id]
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left, env, caller, depth, deadline)
            right = self._eval(node.right, env, caller, depth, deadline)
            if isinstance(node.op, ast.Pow) and abs(right) > 64:
                raise FormulaError("exponent too large")
            try:
                return _BINOPS[type(node.op)](left, right)
            except ZeroDivisionError as exc:
                raise FormulaError(f"{caller.qualified}: division by zero") from exc
        if isinstance(node, ast.UnaryOp):
            return _UNOPS[type(node.op)](self._eval(node.operand, env, caller, depth, deadline))
        if isinstance(node, ast.Compare):
            left = self._eval(node.left, env, caller, depth, deadline)
            for op, comp in zip(node.ops, node.comparators):
                right = self._eval(comp, env, caller, depth, deadline)
                if not _CMPOPS[type(op)](left, right):
                    return 0
                left = right
            return 1
        if isinstance(node, ast.BoolOp):
            vals = [self._eval(v, env, caller, depth, deadline) for v in node.values]
            return 1 if (all(vals) if isinstance(node.op, ast.And) else any(vals)) else 0
        if isinstance(node, ast.IfExp):
            cond = self._eval(node.test, env, caller, depth, deadline)
            return self._eval(node.body if cond else node.orelse, env, caller, depth, deadline)
        if isinstance(node, ast.Call):
            target = _dotted(node.func)
            if target in _FUNCS:
                args = [self._eval(a, env, caller, depth, deadline) for a in node.args]
                return _FUNCS[target](*args)
            callee = self._resolve_callable(target, caller)
            kwargs = {k.arg: self._eval(k.value, env, caller, depth, deadline) for k in node.keywords}
            return self._run(callee, kwargs, depth + 1, deadline)
        raise FormulaError(f"unsupported expression {type(node).__name__}")

    def _resolve_callable(self, target: str, caller: Formula) -> Formula:
        f = self.get(target)
        if f.namespace != ENTERPRISE and f.namespace != caller.namespace:
            raise FormulaError(f"{caller.qualified} may not call {target}")
        if f.status != "active":
            raise FormulaError(f"{target} is {f.status}")
        return f

    def _check_inputs(self, f: Formula, values: dict[str, float]) -> dict[str, float]:
        names = {i.name for i in f.inputs}
        missing = names - set(values)
        extra = set(values) - names
        if missing:
            raise FormulaError(f"{f.qualified}: missing inputs {sorted(missing)}")
        if extra:
            raise FormulaError(f"{f.qualified}: unexpected inputs {sorted(extra)}")
        out = {}
        for i in f.inputs:
            v = values[i.name]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v):
                raise FormulaError(f"{f.qualified}: input {i.name} must be a number")
            if i.min is not None and v < i.min:
                raise FormulaError(f"{f.qualified}: input {i.name}={v} is below its allowed minimum {i.min}")
            if i.max is not None and v > i.max:
                raise FormulaError(f"{f.qualified}: input {i.name}={v} is above its allowed maximum {i.max}")
            out[i.name] = float(v)
        return out

    def _run(self, f: Formula, values: dict[str, float], depth: int, deadline: float) -> float:
        if depth > MAX_DEPTH:
            raise FormulaError("formula calls nest too deeply")
        env = self._check_inputs(f, values)
        result = self._eval(validate_expression(f.expression), env, f, depth, deadline)
        result = float(result)
        if math.isnan(result) or math.isinf(result):
            raise FormulaError(f"{f.qualified}: result is not a finite number")
        return result

    def evaluate(self, f: Formula, values: dict[str, float]) -> float:
        return self._run(f, values, 0, time.monotonic() + TIME_LIMIT)

    def call(self, qualified: str, inputs: dict[str, Any], user_id: str) -> CallRecord:
        """Answer-time call. Inputs are {name: {"value": x, "unit": u}}; a wrong unit or range is refused."""
        f = self.get(qualified)
        if f.namespace not in (ENTERPRISE, f"user.{user_id}"):
            raise FormulaError(f"{qualified} is not visible to this user")
        if f.status != "active":
            raise FormulaError(f"{qualified} is {f.status}")
        units = {i.name: i.unit for i in f.inputs}
        values: dict[str, float] = {}
        for name, raw in inputs.items():
            if not isinstance(raw, dict) or "value" not in raw or "unit" not in raw:
                raise FormulaError(f"{qualified}: input {name} must be given as {{value, unit}}")
            if name in units and raw["unit"] != units[name]:
                raise FormulaError(f"{qualified}: input {name} has unit {raw['unit']!r}, expected {units[name]!r}")
            values[name] = raw["value"]
        output = self.evaluate(f, values)
        rec = CallRecord(id="calc_" + uuid.uuid4().hex[:12], formula=f.qualified, version=f.version,
                         inputs=inputs, output=output, unit=f.unit)
        self.calls[rec.id] = rec
        return rec

    # ---- saving ----
    def _run_tests(self, f: Formula) -> None:
        if not f.tests:
            raise FormulaError(f"{f.qualified}: a formula with no test cases cannot be saved")
        for t in f.tests:
            got = self.evaluate(f, t.inputs)
            if not math.isclose(got, t.expected, rel_tol=1e-9, abs_tol=t.tolerance):
                raise FormulaError(f"{f.qualified}: test {t.inputs} expected {t.expected}, got {got}")

    def save(self, f: Formula) -> Formula:
        validate_expression(f.expression)
        if f.namespace != ENTERPRISE and not f.namespace.startswith("user."):
            raise FormulaError("namespace must be 'enterprise' or 'user.<id>'")
        existing = self._formulas.get(f.qualified)
        if existing:
            f.version = existing.version + 1
        if f.namespace != ENTERPRISE:
            self._collision_check(f)
        # register first so self-referencing tests resolve, then roll back on failure
        self._formulas[f.qualified] = f
        try:
            self._run_tests(f)
        except FormulaError:
            if existing:
                self._formulas[f.qualified] = existing
            else:
                del self._formulas[f.qualified]
            raise
        if f.namespace == ENTERPRISE:
            self._recheck_users_against(f)
        return f

    def _signature(self, f: Formula) -> tuple:
        return tuple(sorted((i.name, i.unit) for i in f.inputs))

    def _collision_check(self, f: Formula) -> None:
        for e in self.enterprise():
            if e.name == f.name:
                raise FormulaError(f"tier 1: {f.name!r} is an enterprise formula name")
            if e.quantity == f.quantity:
                raise FormulaError(f"tier 2: quantity {f.quantity!r} is already defined by {e.qualified}")
        for e in self.enterprise():
            if self._signature(e) == self._signature(f):
                diffs = []
                for t in e.tests:
                    try:
                        diffs.append({"inputs": t.inputs, "enterprise": t.expected, "user": self.evaluate(f, t.inputs)})
                    except FormulaError as exc:
                        diffs.append({"inputs": t.inputs, "enterprise": t.expected, "user_error": str(exc)})
                f.status = "pending_review"
                f.review_note = json.dumps({"near_duplicate_of": e.qualified, "comparison": diffs})
                return

    def clear_review(self, qualified: str, approved: bool, reviewer: str) -> Formula:
        f = self.get(qualified)
        if f.status != "pending_review":
            raise FormulaError(f"{qualified} is not pending review")
        f.status = "active" if approved else "suspended"
        f.review_note += f"\nreviewed by {reviewer}: {'cleared' if approved else 'rejected'}"
        return f

    def _recheck_users_against(self, e: Formula) -> None:
        for f in list(self._formulas.values()):
            if f.namespace == ENTERPRISE or f.status == "suspended":
                continue
            reason = None
            if f.name == e.name:
                reason = f"tier 1 collision with {e.qualified}"
            elif f.quantity == e.quantity:
                reason = f"tier 2 collision with {e.qualified}"
            if reason:
                f.status = "suspended"
                f.review_note = reason

    # ---- persistence ----
    def dump(self) -> list[dict]:
        return [f.to_dict() for f in self._formulas.values()]

    def load(self, items: list[dict]) -> None:
        enterprise = [Formula.from_dict(d) for d in items if d["namespace"] == ENTERPRISE]
        users = [Formula.from_dict(d) for d in items if d["namespace"] != ENTERPRISE]
        for f in enterprise + users:
            status, note, version = f.status, f.review_note, f.version
            self.save(f)
            if status != "active":
                f.status, f.review_note = status, note
            f.version = version


def formula_hash(f: Formula) -> str:
    return hashlib.sha256(json.dumps(f.to_dict(), sort_keys=True).encode()).hexdigest()
