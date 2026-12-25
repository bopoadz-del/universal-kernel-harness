"""Formula registry: formulas are tested pure-arithmetic functions executed by code, never by the model."""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import logging
import math
import operator
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields
from typing import TYPE_CHECKING, Annotated, Any, TypeVar, cast

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    StrictInt,
    ValidationError,
    model_validator,
)

if TYPE_CHECKING:
    from .calculators import Calculators

ENTERPRISE = "enterprise"
OWN = "own_working"  # the formula name on the record of a calculation the model wrote itself: no registered name
MAX_MAGNITUDE = 1e18  # every input, constant and intermediate result must stay within +/- this bound
MAX_EXPONENT = 64
MAX_EXPRESSION_CHARS = 2000  # longest expression accepted, in characters
log = logging.getLogger("kharness.formulas")


class FormulaError(Exception):
    pass


def known_fields(cls: type, d: dict, what: str) -> dict:
    """Keep the fields a dataclass knows; log (never fail on) fields a newer release may have added."""
    names = {f.name for f in fields(cls)}
    extra = sorted(set(d) - names)
    if extra:
        log.warning("ignoring unknown fields in saved state", extra={"record_type": what, "fields": extra})
    return {k: v for k, v in d.items() if k in names}


@dataclass
class FormulaInput:
    """What a formula takes: a number in a unit, or, for a calculator only, one of a list of choices or a list of
    items that each hold the same fields."""

    name: str
    unit: str  # of a number; empty for a choice and for a list
    min: float | None = None
    max: float | None = None
    choices: list[str] | None = None  # set: the value is one of these texts
    list_of: list[FormulaInput] | None = None  # set: the value is a list of items with these fields

    @property
    def kind(self) -> str:
        return "choice" if self.choices is not None else "list" if self.list_of is not None else "number"

    @staticmethod
    def from_dict(d: dict) -> FormulaInput:
        d = known_fields(FormulaInput, d, "formula input")
        if d.get("list_of") is not None:
            d["list_of"] = [FormulaInput.from_dict(i) for i in d["list_of"]]
        return FormulaInput(**d)

    def shown(self) -> dict:
        """As the formula index shows it: its name and what it takes."""
        if self.choices is not None:
            return {"name": self.name, "choices": self.choices}
        if self.list_of is not None:
            return {"name": self.name, "list_of": [i.shown() for i in self.list_of]}
        return {"name": self.name, "unit": self.unit}


@dataclass
class FormulaTest:
    inputs: dict[str, Any]
    expected: float
    tolerance: float = 1e-9


@dataclass
class Calculator:
    """Where the working of a checked calculator is: a locked file of the company's data folder (see calculators.py)."""

    file: str  # from the data folder, e.g. "calculators/peak.py"
    function: str  # the function in it that is called with the formula's inputs
    result: str  # which of the function's results this formula gives


@dataclass
class Formula:
    name: str  # local name, e.g. "net_margin"
    namespace: str  # "enterprise" or "user.<id>"
    quantity: str  # output quantity it defines, e.g. "net_margin"
    unit: str  # output unit
    inputs: list[FormulaInput]
    expression: str  # pure arithmetic over input names and other formulas' calls; empty when a calculator works it
    tests: list[FormulaTest]
    author: str
    version: int = 1
    status: str = "active"  # active | pending_review | suspended
    review_note: str = ""
    source: str = ""  # where the definition comes from (a standard, a publisher's definition, a policy)
    # the enterprise formulas an admin has compared this one with and cleared it against (see clear_review)
    cleared: list[str] = field(default_factory=list)
    calculator: Calculator | None = None  # set: the working is this function, and `expression` is empty

    @property
    def kind(self) -> str:
        return "expression" if self.calculator is None else "calculator"

    @property
    def qualified(self) -> str:
        return f"{self.namespace}.{self.name}"

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> Formula:
        """Load saved state tolerantly: unknown fields are ignored, missing required fields are an error."""
        d = known_fields(Formula, d, "formula")
        d["inputs"] = [FormulaInput.from_dict(i) for i in d["inputs"]]
        d["tests"] = [FormulaTest(**known_fields(FormulaTest, t, "formula test")) for t in d["tests"]]
        if d.get("calculator") is not None:
            d["calculator"] = Calculator(**known_fields(Calculator, d["calculator"], "formula calculator"))
            d.setdefault("expression", "")
        return Formula(**d)


def _bounded(value: float) -> float:
    if not abs(value) <= MAX_MAGNITUDE:  # also true of NaN and the infinities, which JSON files can carry
        raise ValueError(f"must be a finite number within +/- {MAX_MAGNITUDE:g}")
    return value


Number = Annotated[StrictInt | StrictFloat, AfterValidator(_bounded)]
Identifier = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


MAX_CHOICES = 100  # choices one input may offer
MAX_LIST_FIELDS = 16  # fields one item of a list input holds
MAX_LIST_ITEMS = 1000  # items one list input may be given
Choice = Annotated[str, Field(min_length=1, max_length=64)]


class ListFieldSpec(_Spec):
    """One field of an item of a list input: a number in a unit, or a choice."""

    name: Identifier
    unit: Annotated[str, Field(max_length=40)] = ""
    min: Number | None = None
    max: Number | None = None
    choices: Annotated[list[Choice], Field(min_length=1, max_length=MAX_CHOICES)] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> ListFieldSpec:
        _check_kind(self.name, self.unit, self.min, self.max, self.choices, None)
        return self

    def build(self) -> FormulaInput:
        return FormulaInput(self.name, self.unit, self.min, self.max, self.choices)


class FormulaInputSpec(ListFieldSpec):
    list_of: Annotated[list[ListFieldSpec], Field(min_length=1, max_length=MAX_LIST_FIELDS)] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> FormulaInputSpec:
        _check_kind(self.name, self.unit, self.min, self.max, self.choices, self.list_of)
        return self

    def build(self) -> FormulaInput:
        fields = [f.build() for f in self.list_of] if self.list_of is not None else None
        return FormulaInput(self.name, self.unit, self.min, self.max, self.choices, fields)


def _check_kind(
    name: str,
    unit: str,
    low: float | None,
    high: float | None,
    choices: list[str] | None,
    fields: list[ListFieldSpec] | None,
) -> None:
    """An input is one thing: a number in a unit (with its range), a choice, or a list."""
    kinds = [bool(unit), choices is not None, fields is not None]
    if sum(kinds) != 1:
        raise ValueError(f"input {name}: give a unit, or choices, or list_of, and only one of them")
    if not unit and (low is not None or high is not None):
        raise ValueError(f"input {name}: only a number has a min and a max")
    if low is not None and high is not None and low > high:
        raise ValueError(f"input {name}: min is above max")
    if choices is not None and len(set(choices)) != len(choices):
        raise ValueError(f"input {name}: a choice is given twice")
    if fields is not None and len({f.name for f in fields}) != len(fields):
        raise ValueError(f"input {name}: a field of its items is named twice")


TestValue = Number | Choice | Annotated[list[dict[str, Number | Choice]], Field(max_length=MAX_LIST_ITEMS)]


class FormulaTestSpec(_Spec):
    inputs: dict[str, TestValue]
    expected: Number
    tolerance: Annotated[float, Field(ge=0, le=1e6, allow_inf_nan=False)] = 1e-9


class CalculatorSpec(_Spec):
    """The locked file, the function in it and the one result a calculator formula gives."""

    file: Annotated[
        str,
        Field(
            max_length=200, pattern=r"^calculators/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.py$"
        ),
    ]
    function: Annotated[str, Field(max_length=64, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")]
    result: Identifier


class FormulaSpec(_Spec):
    """A formula as submitted by a model, an admin or a seed file. Validated before it reaches the registry."""

    name: Identifier
    quantity: Identifier
    unit: Annotated[str, Field(min_length=1, max_length=40)]
    inputs: Annotated[list[FormulaInputSpec], Field(max_length=32)]
    expression: str = ""
    calculator: CalculatorSpec | None = None
    tests: Annotated[list[FormulaTestSpec], Field(min_length=1, max_length=50)]
    source: Annotated[str, Field(max_length=500)] = ""

    @model_validator(mode="after")
    def _unique_inputs(self) -> FormulaSpec:
        names = [i.name for i in self.inputs]
        if len(set(names)) != len(names):
            raise ValueError("input names must be unique")
        if bool(self.expression) == (self.calculator is not None):
            both = "it has both" if self.expression else "it has neither"
            raise ValueError(f"a formula has an expression or a calculator, never both: {both}")
        if len(self.expression) > MAX_EXPRESSION_CHARS:
            raise ValueError(too_long(self.expression))
        other = [i.name for i in self.inputs if not i.unit]
        if other and self.calculator is None:
            raise ValueError(f"an expression takes numbers only: {other} is for a calculator")
        for n, t in enumerate(self.tests, start=1):
            for i in self.inputs:
                v = t.inputs.get(i.name)
                wanted = str if i.choices is not None else list if i.list_of is not None else (int, float)
                if v is not None and not isinstance(v, wanted):
                    kind = "a choice" if wanted is str else "a list" if wanted is list else "a number"
                    raise ValueError(f"test {n}: input {i.name} is {kind}")
        return self

    def build(self, namespace: str, author: str) -> Formula:
        return Formula(
            name=self.name,
            namespace=namespace,
            quantity=self.quantity,
            unit=self.unit,
            inputs=[i.build() for i in self.inputs],
            expression=self.expression,
            tests=[FormulaTest(dict(t.inputs), t.expected, t.tolerance) for t in self.tests],
            author=author,
            source=self.source.strip(),
            calculator=Calculator(**self.calculator.model_dump()) if self.calculator else None,
        )


def formula_from_draft(data: object, namespace: str, author: str) -> Formula:
    """Validate an untrusted formula draft; raise FormulaError with a readable reason when it is malformed."""
    try:
        spec = FormulaSpec.model_validate(data)
    except ValidationError as exc:
        reasons = "; ".join(f"{'.'.join(str(x) for x in e['loc']) or 'draft'}: {e['msg']}" for e in exc.errors())
        raise FormulaError(f"malformed formula draft: {reasons}") from None
    f = spec.build(namespace, author)
    validate_working(f)
    return f


def validate_working(f: Formula) -> None:
    """The working of a formula is an expression that parses, or a calculator of the company's and nothing else."""
    if f.calculator is None:
        validate_expression(f.expression)
        other = [i.name for i in f.inputs if i.kind != "number"]
        if other:
            raise FormulaError(f"{f.qualified}: an expression takes numbers only: {other} is for a calculator")
    elif f.expression:
        raise FormulaError(f"{f.qualified}: a formula has an expression or a calculator, never both")
    elif f.namespace != ENTERPRISE:
        raise FormulaError(f"{f.qualified}: a calculator is the company's own code; only an admin loads its formula")


@dataclass
class CallRecord:
    id: str
    formula: str
    version: int
    inputs: dict[str, Any]
    output: float
    unit: str
    expression: str = ""  # of the model's own working: what it worked out
    rests_on: str = ""  # of the model's own working: the weakest source among its inputs


_BINOPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
}
_UNOPS: dict[type, Callable[[Any], Any]] = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_CMPOPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}
MAX_ROUND_DIGITS = 18  # round(x, n) needs |n| <= this: a huge n makes Python build a 10**n integer and hang


def _round(*args: Any) -> Any:
    """round(x) or round(x, n) with n a whole number within +/- MAX_ROUND_DIGITS."""
    if len(args) not in (1, 2):
        raise ValueError(f"round() takes 1 or 2 arguments ({len(args)} given)")
    if len(args) == 1:
        return round(args[0])
    x, n = args
    if isinstance(n, float):
        if not n.is_integer():
            raise ValueError("round() digits must be a whole number")
        n = int(n)
    if abs(n) > MAX_ROUND_DIGITS:
        raise ValueError(f"round() digits must be between -{MAX_ROUND_DIGITS} and {MAX_ROUND_DIGITS}")
    return round(x, n)


_FUNCS: dict[str, Callable[..., Any]] = {
    "min": min,
    "max": max,
    "abs": abs,
    "round": _round,
    "sqrt": math.sqrt,
    "log": math.log,
    "exp": math.exp,
}
MAX_DEPTH = 16
MAX_EXPRESSION_DEPTH = 100  # nesting depth of one expression's syntax tree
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


def _tree_depth(tree: ast.AST) -> int:
    """Nesting depth of a syntax tree, measured without recursion."""
    deepest = 0
    stack = [(tree, 1)]
    while stack:
        node, depth = stack.pop()
        deepest = max(deepest, depth)
        stack.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    return deepest


def _nesting(expr: str) -> int:
    """A cheap bound on how deeply an expression nests, read from the text before it is parsed."""
    deepest = depth = 0
    for ch in expr:
        if ch in "([":
            depth += 1
            deepest = max(deepest, depth)
        elif ch in ")]":
            depth -= 1
    return deepest


AS_A_CALCULATOR = "a formula past the limit is written as a calculator"


def too_long(expr: str) -> str:
    """Which limit an expression passed, and by how much."""
    over = len(expr) - MAX_EXPRESSION_CHARS
    return (
        f"expression is longer than {MAX_EXPRESSION_CHARS} characters: it has {len(expr)}, {over} over the limit; "
        f"{AS_A_CALCULATOR}"
    )


def too_deep(levels: int) -> str:
    over = levels - MAX_EXPRESSION_DEPTH
    return (
        f"expression nests deeper than {MAX_EXPRESSION_DEPTH} levels: it has {levels}, {over} over the limit; "
        f"{AS_A_CALCULATOR}"
    )


def validate_expression(expr: str) -> ast.Expression:
    if not isinstance(expr, str) or not expr.strip():
        raise FormulaError("expression must be a non-empty string")
    if len(expr) > MAX_EXPRESSION_CHARS:
        raise FormulaError(too_long(expr))
    if _nesting(expr) > MAX_EXPRESSION_DEPTH:
        raise FormulaError(too_deep(_nesting(expr)))
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise FormulaError(f"expression does not parse: {exc}") from exc
    except (RecursionError, MemoryError, ValueError) as exc:
        raise FormulaError(f"expression is too complex to parse: {type(exc).__name__}") from None
    if _tree_depth(tree) > MAX_EXPRESSION_DEPTH:
        raise FormulaError(too_deep(_tree_depth(tree)))
    allowed = (
        ast.Expression,
        ast.BinOp,
        ast.UnaryOp,
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.Call,
        ast.keyword,
        ast.Attribute,
        ast.IfExp,
        ast.Compare,
        ast.BoolOp,
        ast.And,
        ast.Or,
        *_BINOPS,
        *_UNOPS,
        *_CMPOPS,
    )
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise FormulaError(f"{type(node).__name__} is not allowed in a formula")
        if isinstance(node, ast.Constant) and (
            isinstance(node.value, bool) or not isinstance(node.value, (int, float))
        ):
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


MAX_CALL_RECORDS = 10_000
Changes = list[tuple[Formula, str]]  # formulas that changed, each with what happened to it


F = TypeVar("F", bound=Callable[..., Any])


def locked(fn: F) -> F:
    """Run a method under its object's `lock` (re-entrant: methods call one another)."""

    @functools.wraps(fn)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        with self.lock:
            return fn(self, *args, **kwargs)

    return cast(F, wrapper)


class RecentCalls:
    """The newest call records, oldest dropped first: a long-running server never keeps every call it served.

    A turn keeps its own records (orchestrator.Session.call_records) for its exit check and audit entry; this
    window only serves lookups of recent calls by id.
    """

    def __init__(self, limit: int = MAX_CALL_RECORDS) -> None:
        self.limit = limit
        self._items: OrderedDict[str, CallRecord] = OrderedDict()
        self._lock = threading.Lock()

    def add(self, rec: CallRecord) -> None:
        with self._lock:
            self._items[rec.id] = rec
            while len(self._items) > self.limit:
                self._items.popitem(last=False)

    def get(self, call_id: str) -> CallRecord | None:
        with self._lock:
            return self._items.get(call_id)

    def __contains__(self, call_id: object) -> bool:
        with self._lock:
            return call_id in self._items

    def __getitem__(self, call_id: str) -> CallRecord:
        with self._lock:
            return self._items[call_id]

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def same_formula(a: Formula, b: Formula) -> bool:
    """Whether two formulas of one name hold the same definition."""
    parts = ("quantity", "unit", "inputs", "expression", "calculator", "tests", "source")
    return all(getattr(a, p) == getattr(b, p) for p in parts)


@functools.lru_cache(maxsize=10_000)
def _called(expression: str) -> frozenset[str]:
    """The formulas an expression calls, by qualified name; none when it is not a valid expression."""
    try:
        tree = validate_expression(expression)
    except FormulaError:
        return frozenset()
    targets = (_dotted(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call))
    return frozenset(t for t in targets if t and "." in t)


def by_dependency(formulas: list[Formula]) -> list[Formula]:
    """The formulas with each one after those it calls, else in the order given (as are any that call in a circle)."""
    left, out = list(formulas), []
    while left:
        waiting = {f.qualified for f in left}
        ready = [f for f in left if not (_called(f.expression) - {f.qualified}) & waiting] or left
        out += ready
        placed = {f.qualified for f in ready}
        left = [f for f in left if f.qualified not in placed]
    return out


class FormulaRegistry:
    def __init__(self, max_calls: int = MAX_CALL_RECORDS, calculators: Calculators | None = None) -> None:
        self._formulas: dict[str, Formula] = {}
        self.calculators = calculators  # the company's locked calculator files; None: this registry runs none
        self.calls = RecentCalls(max_calls)
        # saving, reviewing and loading formulas change several entries at once; answers read them concurrently
        self.lock = threading.RLock()
        # called with the (formula, event) pairs of a change: formulas saved, reviewed, held for review or suspended
        self.listeners: list[Callable[[Changes], None]] = []
        self._together: Changes | None = None  # what changed so far, inside `together`

    def _notify(self, f: Formula, event: str) -> None:
        if self._together is None:
            self._tell([(f, event)])
        else:
            self._together.append((f, event))

    def _tell(self, changes: Changes) -> None:
        for fn in list(self.listeners):
            fn(changes)

    @contextmanager
    def together(self) -> Iterator[None]:
        """Formulas saved inside count as one change: what depends on them is checked once, against the end result.

        Checked after each one, a kernel would lose its approval to a state that never was in use, and a large load
        would compare every user's formula as many times as it has formulas.
        """
        with self.lock:
            changes: Changes = []
            self._together = changes
            try:
                yield
                self._recheck_users_against([f for f, _ in changes if f.namespace == ENTERPRISE])
                self.suspend_broken_callers()
            finally:
                self._together = None
            if changes:
                self._tell(changes)

    @locked
    def dependents(self, qualified: Iterable[str]) -> set[str]:
        """These formulas and every formula that calls one of them, directly or through other formulas."""
        out = set(qualified)
        changed = True
        while changed:
            changed = False
            for f in self._formulas.values():
                if f.qualified in out:
                    continue
                if _called(f.expression) & out:
                    out.add(f.qualified)
                    changed = True
        return out

    @locked
    def needs(self, qualified: Iterable[str]) -> set[str]:
        """These formulas and every formula they call, directly or through other formulas."""
        out: set[str] = set()
        left = set(qualified)
        while left:
            name = left.pop()
            out.add(name)
            f = self._formulas.get(name)
            left |= (_called(f.expression) if f else frozenset()) - out
        return out

    # ---- lookup ----
    @locked
    def find(self, qualified: str) -> Formula | None:
        return self._formulas.get(qualified)

    @locked
    def get(self, qualified: str) -> Formula:
        if qualified not in self._formulas:
            raise FormulaError(f"no formula named {qualified!r}")
        return self._formulas[qualified]

    @locked
    def visible(self, user_id: str) -> list[Formula]:
        with self.lock:
            return self._visible(user_id)

    def _visible(self, user_id: str) -> list[Formula]:
        own = f"user.{user_id}"
        return [f for f in self._formulas.values() if f.namespace in (ENTERPRISE, own)]

    @locked
    def all(self) -> list[Formula]:
        return list(self._formulas.values())

    @locked
    def enterprise(self) -> list[Formula]:
        return [f for f in self._formulas.values() if f.namespace == ENTERPRISE]

    @locked
    def index(self, user_id: str) -> list[dict]:
        return [
            {
                "name": f.qualified,
                "quantity": f.quantity,
                "unit": f.unit,
                "inputs": [i.shown() for i in f.inputs],
                "status": f.status,
                "source": f.source,
                "kind": f.kind,
            }
            for f in self.visible(user_id)
        ]

    # ---- evaluation ----
    def _eval(self, node: ast.AST, env: dict[str, float], caller: Formula, depth: int, deadline: float) -> float:
        value = self._eval_node(node, env, caller, depth, deadline)
        if isinstance(value, bool):
            value = int(value)
        if not isinstance(value, (int, float)) or isinstance(value, complex):
            raise FormulaError(f"{caller.qualified}: result is not a real number")
        if isinstance(value, float) and math.isnan(value):
            raise FormulaError(f"{caller.qualified}: result is not a number")
        if abs(value) > MAX_MAGNITUDE:
            raise FormulaError(f"{caller.qualified}: a value exceeds the allowed magnitude {MAX_MAGNITUDE:g}")
        return value

    def _eval_node(self, node: ast.AST, env: dict[str, float], caller: Formula, depth: int, deadline: float) -> float:
        if time.monotonic() > deadline:
            raise FormulaError("formula exceeded its time limit")
        if isinstance(node, ast.Expression):
            return self._eval(node.body, env, caller, depth, deadline)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise FormulaError("only numeric constants are allowed")
            return node.value
        if isinstance(node, ast.Name):
            if node.id not in env:
                raise FormulaError(f"{caller.qualified}: unknown name {node.id!r}")
            return env[node.id]
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left, env, caller, depth, deadline)
            right = self._eval(node.right, env, caller, depth, deadline)
            if isinstance(node.op, ast.Pow) and abs(right) > MAX_EXPONENT:
                raise FormulaError(f"{caller.qualified}: exponent too large (limit {MAX_EXPONENT})")
            try:
                return _BINOPS[type(node.op)](left, right)
            except ZeroDivisionError as exc:
                raise FormulaError(f"{caller.qualified}: division by zero") from exc
            except OverflowError as exc:
                raise FormulaError(f"{caller.qualified}: arithmetic overflow") from exc
        if isinstance(node, ast.UnaryOp):
            return _UNOPS[type(node.op)](self._eval(node.operand, env, caller, depth, deadline))
        if isinstance(node, ast.Compare):
            left = self._eval(node.left, env, caller, depth, deadline)
            for op, comp in zip(node.ops, node.comparators, strict=True):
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
            if target is None:
                raise FormulaError("calls must name a function or formula")
            if target in _FUNCS:
                if node.keywords:
                    raise FormulaError(f"{target}() takes positional arguments only")
                args = [self._eval(a, env, caller, depth, deadline) for a in node.args]
                try:
                    return _FUNCS[target](*args)
                except (ValueError, TypeError, OverflowError) as exc:
                    raise FormulaError(f"{caller.qualified}: {target}() failed: {exc}") from exc
            callee = self._resolve_callable(target, caller)
            kwargs: dict[str, float] = {}
            for k in node.keywords:
                if k.arg is None:
                    raise FormulaError("**kwargs is not allowed in a formula")
                kwargs[k.arg] = self._eval(k.value, env, caller, depth, deadline)
            return self._run(callee, kwargs, depth + 1, deadline)
        raise FormulaError(f"unsupported expression {type(node).__name__}")

    def _resolve_callable(self, target: str, caller: Formula) -> Formula:
        f = self.get(target)
        if f.namespace != ENTERPRISE and f.namespace != caller.namespace:
            raise FormulaError(f"{caller.qualified} may not call {target}")
        if f.status != "active":
            raise FormulaError(f"{target} is {f.status}")
        if f.calculator is not None:  # it runs in a process of its own, under its own limits
            raise FormulaError(f"{target} runs a calculator: call it by itself, never from an expression")
        return f

    def _check_inputs(self, f: Formula, values: dict[str, Any]) -> dict[str, Any]:
        """Every input the formula declares and no other, each of its kind and inside its range."""
        self._same_names(f.qualified, "inputs", {i.name for i in f.inputs}, values)
        return {i.name: self._check_value(f.qualified, i, i.name, values[i.name]) for i in f.inputs}

    @staticmethod
    def _same_names(qualified: str, what: str, wanted: set[str], given: Any) -> None:
        if not isinstance(given, dict):
            raise FormulaError(f"{qualified}: {what} must be an object")
        missing, extra = wanted - set(given), set(given) - wanted
        if missing:
            raise FormulaError(f"{qualified}: missing {what} {sorted(missing)}")
        if extra:
            raise FormulaError(f"{qualified}: unexpected {what} {sorted(extra)}")

    def _check_value(self, qualified: str, i: FormulaInput, where: str, v: Any) -> Any:
        """One value of an input, or of a field of a list item; `where` names it in an error."""
        if i.choices is not None:
            if not isinstance(v, str) or v not in i.choices:
                raise FormulaError(f"{qualified}: input {where}={v!r} is not one of its choices {i.choices}")
            return v
        if i.list_of is not None:
            if not isinstance(v, list):
                raise FormulaError(f"{qualified}: input {where} must be a list")
            if len(v) > MAX_LIST_ITEMS:
                raise FormulaError(f"{qualified}: input {where} has {len(v)} items; the limit is {MAX_LIST_ITEMS}")
            items = []
            for n, item in enumerate(v, start=1):
                self._same_names(qualified, f"fields of {where}[{n}]", {f.name for f in i.list_of}, item)
                items.append(
                    {f.name: self._check_value(qualified, f, f"{where}[{n}].{f.name}", item[f.name]) for f in i.list_of}
                )
            return items
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise FormulaError(f"{qualified}: input {where} must be a number")
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            raise FormulaError(f"{qualified}: input {where} must be a finite number")
        if abs(v) > MAX_MAGNITUDE:
            raise FormulaError(f"{qualified}: input {where} exceeds the allowed magnitude {MAX_MAGNITUDE:g}")
        if i.min is not None and v < i.min:
            raise FormulaError(f"{qualified}: input {where}={v} is below its allowed minimum {i.min}")
        if i.max is not None and v > i.max:
            raise FormulaError(f"{qualified}: input {where}={v} is above its allowed maximum {i.max}")
        return float(v)

    def _given(self, qualified: str, i: FormulaInput | None, where: str, raw: Any) -> Any:
        """The value of an input as a call gives it: {value, unit} for a number, {value} for a choice or a list, whose
        items give each field the same way. A unit other than the declared one is refused here."""
        if i is not None and i.kind != "number":
            if not isinstance(raw, dict) or set(raw) != {"value"}:
                raise FormulaError(f"{qualified}: input {where} must be given as {{value}}: it is a {i.kind}")
            value = raw["value"]
            if i.list_of is None or not isinstance(value, list):
                return value
            fields = {f.name: f for f in i.list_of}
            return [
                {k: self._given(qualified, fields.get(k), f"{where}[{n}].{k}", v) for k, v in item.items()}
                if isinstance(item, dict)
                else item
                for n, item in enumerate(value, start=1)
            ]
        if not isinstance(raw, dict) or "value" not in raw or "unit" not in raw:
            raise FormulaError(f"{qualified}: input {where} must be given as {{value, unit}}")
        if i is not None and raw["unit"] != i.unit:
            raise FormulaError(f"{qualified}: input {where} has unit {raw['unit']!r}, expected {i.unit!r}")
        return raw["value"]

    def _run(self, f: Formula, values: dict[str, Any], depth: int, deadline: float) -> float:
        if depth > MAX_DEPTH:
            raise FormulaError("formula calls nest too deeply")
        env = self._check_inputs(f, values)
        result = self._eval(validate_expression(f.expression), env, f, depth, deadline)
        result = float(result)
        if math.isnan(result) or math.isinf(result):
            raise FormulaError(f"{f.qualified}: result is not a finite number")
        return result

    def _calculate(self, f: Formula, values: dict[str, Any]) -> float:
        """Run a calculator formula: inputs checked as for an expression, then the child process."""
        env = self._check_inputs(f, values)
        if f.calculator is None or self.calculators is None:
            raise FormulaError(f"{f.qualified}: no locked calculators are loaded here")
        return self.calculators.run(f.calculator, env, f.qualified)

    @locked
    def evaluate(self, f: Formula, values: dict[str, Any]) -> float:
        if f.calculator is not None:
            return self._calculate(f, values)
        try:
            return self._run(f, values, 0, time.monotonic() + TIME_LIMIT)
        except RecursionError:
            raise FormulaError(f"{f.qualified}: formula nests too deeply to evaluate") from None

    def call(self, qualified: str, inputs: dict[str, Any], user_id: str) -> CallRecord:
        """Answer-time call. Inputs are {name: {"value": x, "unit": u}}; a wrong unit or range is refused."""
        with self.lock:
            f = self.get(qualified)
            if f.namespace not in (ENTERPRISE, f"user.{user_id}"):
                raise FormulaError(f"{qualified} is not visible to this user")
            if f.status != "active":
                raise FormulaError(f"{qualified} is {f.status}")
            if not isinstance(inputs, dict):
                raise FormulaError(f"{qualified}: inputs must be an object of {{name: {{value, unit}}}}")
            declared = {i.name: i for i in f.inputs}
            values = {name: self._given(qualified, declared.get(name), name, raw) for name, raw in inputs.items()}
            output = self.evaluate(f, values) if f.calculator is None else None
            version = f.version
        if output is None:  # a calculator may take seconds: it runs without holding the registry
            output = self._calculate(f, values)
        rec = CallRecord(
            id="calc_" + uuid.uuid4().hex[:12],
            formula=f.qualified,
            version=version,
            inputs=inputs,
            output=output,
            unit=f.unit,
        )
        self.calls.add(rec)
        return rec

    @locked
    def work_out(
        self, expression: str, inputs: dict[str, dict[str, Any]], unit: str, user_id: str, rests_on: str = ""
    ) -> CallRecord:
        """The model's own arithmetic, under every limit of a formula: it is run and recorded, and never saved.

        Something it was given must be in it, or any figure could be written as an expression and come back as worked
        out.
        """
        named = {node.id for node in ast.walk(validate_expression(expression)) if isinstance(node, ast.Name)}
        if not named & set(inputs):
            raise FormulaError("the expression uses none of its inputs: give each figure it works on as an input")
        f = Formula(
            name=OWN,
            namespace=f"user.{user_id}",
            quantity=OWN,
            unit=unit,
            inputs=[FormulaInput(name, raw["unit"]) for name, raw in inputs.items()],
            expression=expression,
            tests=[],
            author=user_id,
        )
        rec = CallRecord(
            id="own_" + uuid.uuid4().hex[:12],
            formula=OWN,
            version=0,
            inputs=inputs,
            output=self.evaluate(f, {name: raw["value"] for name, raw in inputs.items()}),
            unit=unit,
            expression=expression,
            rests_on=rests_on,
        )
        self.calls.add(rec)
        return rec

    # ---- saving ----
    def _run_tests(self, f: Formula) -> None:
        if not f.tests:
            raise FormulaError(f"{f.qualified}: a formula with no test cases cannot be saved")
        for t in f.tests:
            if not isinstance(t.inputs, dict):
                raise FormulaError(f"{f.qualified}: test inputs must be an object")
            if isinstance(t.expected, bool) or not isinstance(t.expected, (int, float)):
                raise FormulaError(f"{f.qualified}: test expected value must be a number")
            got = self.evaluate(f, t.inputs)
            if not math.isclose(got, t.expected, rel_tol=1e-9, abs_tol=t.tolerance):
                raise FormulaError(f"{f.qualified}: test {t.inputs} expected {t.expected}, got {got}")

    @locked
    def save(self, f: Formula) -> Formula:
        self._save(f)
        if f.namespace != ENTERPRISE:  # its new version may be held, or give another result: only its owner calls it
            self.suspend_broken_callers(f.namespace)
        return f

    def _save(self, f: Formula) -> None:
        validate_working(f)
        if f.calculator is not None:
            if self.calculators is None:
                raise FormulaError(f"{f.qualified}: no locked calculators are loaded here")
            self.calculators.check(f.calculator, f.qualified)
        if f.namespace != ENTERPRISE and not f.namespace.startswith("user."):
            raise FormulaError("namespace must be 'enterprise' or 'user.<id>'")
        existing = self._formulas.get(f.qualified)
        if existing:
            f.version = existing.version + 1
        if f.namespace != ENTERPRISE:
            if f.qualified in self.needs(_called(f.expression) - {f.qualified}):
                raise FormulaError(f"{f.qualified} calls a formula that calls it back")  # could not load at a restart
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
        if f.namespace == ENTERPRISE and self._together is None:
            self._recheck_users_against([f])
        self._notify(f, "saved")

    @locked
    def suspend_broken_callers(self, namespace: str | None = None) -> None:
        """Suspend every user's formula (or one user's, by `namespace`) that calls another one and now fails its test
        cases, as the next start would: one of those it calls has changed or is no longer active. Then the ones that
        call it, and so on."""
        stopped = True
        while stopped:
            stopped = False
            for f in list(self._formulas.values()):
                if f.namespace == ENTERPRISE or namespace not in (None, f.namespace):
                    continue
                if f.status != "active" or not _called(f.expression):
                    continue
                try:
                    self._run_tests(f)
                except FormulaError as exc:
                    f.status, f.review_note = "suspended", f"its test cases no longer hold: {exc}"
                    self._notify(f, "suspended")
                    stopped = True

    @locked
    def withdraw(self, qualified: str, admin: str) -> Formula:
        """Take an enterprise formula out of use. Refused while another enterprise formula calls it."""
        f = self.get(qualified)
        if f.namespace != ENTERPRISE or f.status != "active":
            raise FormulaError(f"{qualified} is not an active enterprise formula")
        callers = [
            g.qualified
            for g in self.enterprise()
            if g is not f and g.status == "active" and qualified in _called(g.expression)
        ]
        if callers:
            raise FormulaError(f"{qualified} is used by {', '.join(callers)}: change or withdraw those first")
        f.status, f.review_note = "suspended", f"withdrawn by {admin}"
        self._notify(f, "suspended")
        self.suspend_broken_callers()
        return f

    # ---- a copy to try changes on, taken back whole ----
    @locked
    def copy(self) -> FormulaRegistry:
        """A registry with its own copy of every formula, and no listeners."""
        other = FormulaRegistry(calculators=self.calculators)
        other._formulas = {q: Formula.from_dict(f.to_dict()) for q, f in self._formulas.items()}
        return other

    @locked
    def adopt(self, other: FormulaRegistry) -> dict[str, Formula]:
        """Take over the formulas of a changed copy, all at once; returns the ones replaced, for `put_back`."""
        before, self._formulas = self._formulas, other._formulas
        return before

    @locked
    def put_back(self, before: dict[str, Formula]) -> None:
        self._formulas = before

    def _signature(self, f: Formula) -> tuple:
        return tuple(sorted((i.name, i.unit) for i in f.inputs))

    def _collision_check(self, f: Formula) -> None:
        current = [e for e in self.enterprise() if e.status == "active"]  # a withdrawn one holds no name or quantity
        for e in current:
            if e.name == f.name:
                raise FormulaError(f"tier 1: {f.name!r} is an enterprise formula name")
            if e.quantity == f.quantity:
                raise FormulaError(f"tier 2: quantity {f.quantity!r} is already defined by {e.qualified}")
        self._hold_if_near(f)

    def _hold_if_near(self, f: Formula) -> bool:
        """Tier 3: a user's formula that takes what enterprise ones take waits until an admin has compared them.

        Every such formula not cleared before is in the note, so one review settles them all. True when that is news.
        """
        near = [
            {"near_duplicate_of": e.qualified, "comparison": self._compare(f, e)}
            for e in self.enterprise()
            if e.status == "active" and self._signature(e) == self._signature(f) and e.qualified not in f.cleared
        ]
        note = json.dumps({"near_duplicates": near})
        if not near or (f.status == "pending_review" and f.review_note == note):
            return False
        f.status, f.review_note = "pending_review", note
        return True

    def _compare(self, f: Formula, e: Formula) -> list[dict]:
        """What a user's formula gives for the test cases of an enterprise one."""
        diffs = []
        for t in e.tests:
            try:
                diffs.append({"inputs": t.inputs, "enterprise": t.expected, "user": self.evaluate(f, t.inputs)})
            except FormulaError as exc:
                diffs.append({"inputs": t.inputs, "enterprise": t.expected, "user_error": str(exc)})
        return diffs

    @locked
    def clear_review(self, qualified: str, approved: bool, reviewer: str) -> Formula:
        f = self.get(qualified)
        if f.status != "pending_review":
            raise FormulaError(f"{qualified} is not pending review")
        note = json.loads(f.review_note.split("\n")[0])
        # a note saved by an earlier release names one formula, not a list
        compared = [n["near_duplicate_of"] for n in note.get("near_duplicates", [note])]
        f.status = "active" if approved else "suspended"
        f.review_note += f"\nreviewed by {reviewer}: {'cleared' if approved else 'rejected'}"
        if approved:  # remembered, so that neither a restart nor the next version of the enterprise ones asks again
            f.cleared = list(dict.fromkeys([*f.cleared, *compared]))
            self._hold_if_near(f)  # one the admin was not shown (a note of an earlier release) still waits
        self._notify(f, "reviewed")
        self.suspend_broken_callers()
        return f

    def _recheck_users_against(self, saved: list[Formula]) -> None:
        """Stop each user's formula that now has the name or quantity of an enterprise one just saved, and hold each
        that takes the same inputs."""
        if not saved:
            return
        names, quantities = {e.name: e for e in saved}, {e.quantity: e for e in saved}
        for f in list(self._formulas.values()):
            if f.namespace == ENTERPRISE or f.status == "suspended":
                continue
            reason = None
            if f.name in names:
                reason = f"tier 1 collision with {names[f.name].qualified}"
            elif f.quantity in quantities:
                reason = f"tier 2 collision with {quantities[f.quantity].qualified}"
            if reason:
                f.status = "suspended"
                f.review_note = reason
                self._notify(f, "suspended")
            elif self._hold_if_near(f):
                self._notify(f, "held for review")

    # ---- persistence ----
    @locked
    def dump(self) -> list[dict]:
        with self.lock:
            return [f.to_dict() for f in self._formulas.values()]

    @locked
    def load(self, items: list[dict], seed: bool = False, rehearsal: bool = False) -> None:
        """Load saved or seed formulas.

        A saved formula that no longer passes its re-check is suspended, never fatal: the service starts, and the
        admin sees it. A shipped seed that fails is a mistake in the deployment, and is raised. A rehearsal is the same
        load done to see what would happen, so it logs nothing.
        """
        if not isinstance(items, list):
            raise FormulaError("formula list expected")
        parsed = [Formula.from_dict(d) for d in items]
        enterprise = by_dependency([f for f in parsed if f.namespace == ENTERPRISE])
        users = by_dependency([f for f in parsed if f.namespace != ENTERPRISE])
        for f in enterprise + users:
            version = f.version
            if f.status != "active":
                validate_working(f)  # suspended or pending: restored as is, never run unchecked
                self._formulas[f.qualified] = f
                continue
            try:
                self._save(f)
            except FormulaError as exc:
                if seed and f.namespace == ENTERPRISE:
                    raise
                if not rehearsal:
                    why = {"formula": f.qualified, "reason": str(exc)}
                    log.error("saved formula failed its re-check; suspended", extra=why)
                f.status, f.review_note = "suspended", f"failed re-check on load: {exc}"
                self._formulas[f.qualified] = f
                continue
            f.version = version


def formula_hash(f: Formula) -> str:
    return hashlib.sha256(json.dumps(f.to_dict(), sort_keys=True).encode()).hexdigest()
