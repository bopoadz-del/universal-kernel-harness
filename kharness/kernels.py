"""Kernel store: domain, enterprise and user kernels as plain data with versions and approval hashes."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .formulas import Changes, FormulaError, FormulaRegistry, Number, known_fields, locked

LAYERS = ("domain", "enterprise", "user")
LAYER_RANK = {"user": 0, "enterprise": 1, "domain": 2}  # higher wins


class KernelError(Exception):
    pass


@dataclass
class KernelExample:
    """A worked example that code can re-run: a formula call with real inputs and the expected result."""

    formula: str
    inputs: dict
    expected: float
    tolerance: float = 1e-6


@dataclass
class Kernel:
    name: str
    purpose: str
    when_to_use: str
    steps: list[str]
    examples: list[KernelExample]
    layer: str
    author: str
    owner: str | None = None  # user id for user kernels
    version: int = 1
    approval_hash: str = ""
    status: str = "draft"  # draft | approved | flagged | retired
    flag_note: str = ""
    uses: int = 0
    last_used: float = 0.0
    created: float = field(default_factory=time.time)
    source: str = ""  # where the method and its worked examples come from

    def content_hash(self) -> str:
        body = {
            "name": self.name,
            "purpose": self.purpose,
            "when_to_use": self.when_to_use,
            "steps": self.steps,
            "examples": [asdict(e) for e in self.examples],
            "layer": self.layer,
            "version": self.version,
        }
        if self.source:  # only when set, so kernels approved before the field existed keep their hash
            body["source"] = self.source
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    @property
    def approved(self) -> bool:
        return self.status == "approved" and self.approval_hash == self.content_hash()

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> Kernel:
        """Load saved state tolerantly: unknown fields are ignored, missing required fields are an error."""
        d = known_fields(Kernel, d, "kernel")
        d["examples"] = [KernelExample(**known_fields(KernelExample, e, "kernel example")) for e in d["examples"]]
        return Kernel(**d)


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid")


Text = Annotated[str, Field(min_length=1, max_length=2000)]


class KernelExampleSpec(_Spec):
    formula: Annotated[str, Field(min_length=1, max_length=200)]
    inputs: dict[str, Number | dict[str, Number | str]]
    expected: Number
    tolerance: Annotated[float, Field(ge=0, le=1e6, allow_inf_nan=False)] = 1e-6


class KernelSpec(_Spec):
    name: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")]
    purpose: Text
    when_to_use: Text
    steps: Annotated[list[Text], Field(min_length=1, max_length=50)]
    examples: Annotated[list[KernelExampleSpec], Field(min_length=1, max_length=20)]
    source: Annotated[str, Field(max_length=500)] = ""


def kernel_from_draft(data: object, layer: str, author: str, owner: str | None) -> Kernel:
    """Validate an untrusted kernel draft; raise KernelError with a readable reason when it is malformed."""
    try:
        spec = KernelSpec.model_validate(data)
    except ValidationError as exc:
        reasons = "; ".join(f"{'.'.join(str(x) for x in e['loc']) or 'draft'}: {e['msg']}" for e in exc.errors())
        raise KernelError(f"malformed kernel draft: {reasons}") from None
    return Kernel(
        name=spec.name,
        purpose=spec.purpose,
        when_to_use=spec.when_to_use,
        steps=list(spec.steps),
        examples=[KernelExample(e.formula, dict(e.inputs), e.expected, e.tolerance) for e in spec.examples],
        layer=layer,
        author=author,
        owner=owner,
        source=spec.source.strip(),
    )


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def same_kernel(a: Kernel, b: Kernel) -> bool:
    """Whether two kernels of one name and layer hold the same method and examples."""
    parts = ("purpose", "when_to_use", "steps", "examples", "source")
    return all(getattr(a, p) == getattr(b, p) for p in parts)


class KernelStore:
    def __init__(self, registry: FormulaRegistry):
        self.registry = registry
        # the registry's own lock: a formula change re-verifies kernels, and a kernel's examples call formulas
        self.lock = registry.lock
        self._kernels: dict[tuple[str, str | None, str], Kernel] = {}
        # called with the kernels a re-verify flagged, and the formula change that caused it
        self.on_flagged: list[Callable[[list[Kernel], str], None]] = []
        registry.listeners.append(self._formulas_changed)

    def _formulas_changed(self, changes: Changes) -> None:
        """Any saved, reviewed or suspended formula re-verifies every approved kernel whose examples depend on it."""
        events = {f.qualified: f"{f.qualified} v{f.version} {event}" for f, event in changes}
        self.reverify(self.registry.dependents(events), "; ".join(events.values()), events)

    def key(self, k: Kernel) -> tuple[str, str | None, str]:
        return (k.layer, k.owner if k.layer == "user" else None, k.name)

    @locked
    def visible(self, user_id: str) -> list[Kernel]:
        """Kernels a user can see: domain + enterprise + their own. Filtered in code, before any model sees them."""
        out = [k for k in self._kernels.values() if k.approved and (k.layer != "user" or k.owner == user_id)]
        return sorted(out, key=lambda k: (-LAYER_RANK[k.layer], k.name))

    @locked
    def index(self, user_id: str) -> list[dict]:
        return [
            {"name": k.name, "layer": k.layer, "purpose": k.purpose, "source": k.source} for k in self.visible(user_id)
        ]

    @locked
    def load(self, name: str, user_id: str) -> Kernel:
        """Load the full kernel; a higher layer wins over a lower one with the same name."""
        matches = [k for k in self.visible(user_id) if k.name == name]
        if not matches:
            raise KernelError(f"no kernel named {name!r} is visible to this user")
        k = max(matches, key=lambda k: LAYER_RANK[k.layer])
        k.uses += 1
        k.last_used = time.time()
        return k

    def verify_examples(self, k: Kernel) -> list[str]:
        failures = []
        if not k.examples:
            failures.append("kernel has no worked example")
        for e in k.examples:
            try:
                f = self.registry.get(e.formula)
                if f.status != "active":
                    raise FormulaError(f"{e.formula} is {f.status}")
                got = self.registry.evaluate(
                    f, {n: (v["value"] if isinstance(v, dict) else v) for n, v in e.inputs.items()}
                )
                if not math.isclose(got, e.expected, rel_tol=1e-9, abs_tol=e.tolerance):
                    failures.append(f"{e.formula} {e.inputs}: expected {e.expected}, got {got}")
            except (FormulaError, KeyError, TypeError) as exc:
                failures.append(f"{e.formula}: {exc}")
        return failures

    @locked
    def propose(self, k: Kernel) -> Kernel:
        if k.layer not in LAYERS:
            raise KernelError(f"layer must be one of {LAYERS}")
        if k.layer == "user" and not k.owner:
            raise KernelError("a user kernel needs an owner")
        failures = self.verify_examples(k)
        if failures:
            raise KernelError("worked example did not reproduce: " + "; ".join(failures))
        existing = self._kernels.get(self.key(k))
        if existing:
            k.version = existing.version + 1
            k.uses = existing.uses
        k.status = "draft"
        k.approval_hash = ""
        self._kernels[self.key(k)] = k
        return k

    @locked
    def approve(self, layer: str, name: str, owner: str | None, approver: str) -> Kernel:
        k = self._kernels.get((layer, owner if layer == "user" else None, name))
        if not k:
            raise KernelError(f"no {layer} kernel named {name!r}")
        if layer == "user" and approver != owner:
            raise KernelError("only the owner can approve a user kernel")
        failures = self.verify_examples(k)
        if failures:
            raise KernelError("worked example did not reproduce: " + "; ".join(failures))
        k.approval_hash = k.content_hash()
        k.status, k.flag_note = "approved", ""
        return k

    @locked
    def reverify(
        self, formulas: set[str] | None = None, cause: str = "re-verify", events: Mapping[str, str] | None = None
    ) -> list[Kernel]:
        """Re-run the worked examples of approved kernels (only those using `formulas`, when given).

        `events` says what happened to each changed formula; a kernel's note names only the ones it needs.

        A kernel whose example no longer reproduces loses its approval (status "flagged", hidden from the model)
        until its owner fixes and re-approves it.
        """
        flagged = []
        for k in self._kernels.values():
            if k.status != "approved":
                continue
            if formulas is not None and not any(e.formula in formulas for e in k.examples):
                continue
            failures = self.verify_examples(k)
            if failures:
                k.status = "flagged"
                needed = self.registry.needs(e.formula for e in k.examples)
                why = ", ".join(event for name, event in (events or {}).items() if name in needed)
                k.flag_note = f"{why or cause}: " + "; ".join(failures)
                flagged.append(k)
        if flagged:
            for fn in list(self.on_flagged):
                fn(flagged, cause)
        return flagged

    def reverify_all(self, cause: str = "re-verify") -> list[Kernel]:
        """Run on boot and on any model, domain or enterprise version change."""
        return self.reverify(None, cause)

    @locked
    def find(self, key: tuple[str, str | None, str]) -> Kernel | None:
        return self._kernels.get(key)

    @locked
    def publish(self, k: Kernel, approver: str) -> Kernel:
        """Verify a domain or enterprise kernel and put it in use in one step, in place of the version there now."""
        if k.layer == "user":
            raise KernelError("a user kernel is approved by its owner")
        self.propose(k)
        return self.approve(k.layer, k.name, None, approver)

    @locked
    def withdraw(self, layer: str, name: str, admin: str) -> Kernel:
        """Take a domain or enterprise kernel out of use; publishing it again brings it back."""
        k = self._kernels.get((layer, None, name)) if layer != "user" else None
        if k is None or k.status == "retired":
            raise KernelError(f"no {layer} kernel named {name!r} is in use")
        k.status, k.flag_note = "retired", f"withdrawn by {admin}"
        return k

    # ---- a copy to try changes on, taken back whole ----
    @locked
    def copy(self, registry: FormulaRegistry) -> KernelStore:
        """A store with its own copy of every kernel, whose examples run on `registry`."""
        other = KernelStore(registry)
        other._kernels = {key: Kernel.from_dict(k.to_dict()) for key, k in self._kernels.items()}
        return other

    @locked
    def adopt(self, other: KernelStore) -> dict[tuple[str, str | None, str], Kernel]:
        """Take over the kernels of a changed copy, all at once; returns the ones replaced, for `put_back`."""
        before, self._kernels = self._kernels, other._kernels
        return before

    @locked
    def put_back(self, before: dict[tuple[str, str | None, str], Kernel]) -> None:
        self._kernels = before

    @locked
    def retirement_candidates(self, user_id: str, unused_days: float) -> list[Kernel]:
        cutoff = time.time() - unused_days * 86400
        return [
            k
            for k in self._kernels.values()
            if k.layer == "user"
            and k.owner == user_id
            and k.status == "approved"
            and max(k.last_used, k.created) < cutoff
        ]

    @locked
    def merge_candidates(self, user_id: str, threshold: float = 0.6) -> list[tuple[str, str, float]]:
        mine = [
            k for k in self._kernels.values() if k.layer == "user" and k.owner == user_id and k.status == "approved"
        ]
        pairs = []
        for i, a in enumerate(mine):
            wa = _words(a.purpose + " " + " ".join(a.steps))
            for b in mine[i + 1 :]:
                wb = _words(b.purpose + " " + " ".join(b.steps))
                if wa and wb:
                    sim = len(wa & wb) / len(wa | wb)
                    if sim >= threshold:
                        pairs.append((a.name, b.name, round(sim, 3)))
        return pairs

    @locked
    def retire(self, name: str, owner: str) -> Kernel:
        k = self._kernels.get(("user", owner, name))
        if not k:
            raise KernelError(f"no user kernel named {name!r}")
        k.status = "retired"
        return k

    @locked
    def all(self) -> list[Kernel]:
        return list(self._kernels.values())

    @locked
    def dump(self) -> list[dict]:
        return [k.to_dict() for k in self._kernels.values()]

    @locked
    def restore(self, items: list[dict]) -> None:
        if not isinstance(items, list):
            raise KernelError("kernel list expected")
        for d in items:
            k = Kernel.from_dict(d)
            self._kernels[self.key(k)] = k
