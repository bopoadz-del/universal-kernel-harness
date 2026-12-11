"""Kernel store: domain, enterprise and user kernels as plain data with versions and approval hashes."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import asdict, dataclass, field

from .formulas import FormulaError, FormulaRegistry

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

    def content_hash(self) -> str:
        body = {"name": self.name, "purpose": self.purpose, "when_to_use": self.when_to_use, "steps": self.steps,
                "examples": [asdict(e) for e in self.examples], "layer": self.layer, "version": self.version}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    @property
    def approved(self) -> bool:
        return self.status == "approved" and self.approval_hash == self.content_hash()

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Kernel":
        d = dict(d)
        d["examples"] = [KernelExample(**e) for e in d["examples"]]
        return Kernel(**d)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


class KernelStore:
    def __init__(self, registry: FormulaRegistry):
        self.registry = registry
        self._kernels: dict[tuple[str, str | None, str], Kernel] = {}

    def _key(self, k: Kernel) -> tuple[str, str | None, str]:
        return (k.layer, k.owner if k.layer == "user" else None, k.name)

    def visible(self, user_id: str) -> list[Kernel]:
        """Kernels a user can see: domain + enterprise + their own. Filtered in code, before any model sees them."""
        out = [k for k in self._kernels.values()
               if k.approved and (k.layer != "user" or k.owner == user_id)]
        return sorted(out, key=lambda k: (-LAYER_RANK[k.layer], k.name))

    def index(self, user_id: str) -> list[dict]:
        return [{"name": k.name, "layer": k.layer, "purpose": k.purpose} for k in self.visible(user_id)]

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
                got = self.registry.evaluate(f, {n: (v["value"] if isinstance(v, dict) else v) for n, v in e.inputs.items()})
                if not math.isclose(got, e.expected, rel_tol=1e-9, abs_tol=e.tolerance):
                    failures.append(f"{e.formula} {e.inputs}: expected {e.expected}, got {got}")
            except FormulaError as exc:
                failures.append(f"{e.formula}: {exc}")
        return failures

    def propose(self, k: Kernel) -> Kernel:
        if k.layer not in LAYERS:
            raise KernelError(f"layer must be one of {LAYERS}")
        if k.layer == "user" and not k.owner:
            raise KernelError("a user kernel needs an owner")
        failures = self.verify_examples(k)
        if failures:
            raise KernelError("worked example did not reproduce: " + "; ".join(failures))
        existing = self._kernels.get(self._key(k))
        if existing:
            k.version = existing.version + 1
            k.uses = existing.uses
        k.status = "draft"
        k.approval_hash = ""
        self._kernels[self._key(k)] = k
        return k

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
        k.status = "approved"
        return k

    def reverify_all(self) -> list[Kernel]:
        """Run on any model, domain or enterprise version change. Failing kernels are flagged to their owner."""
        flagged = []
        for k in self._kernels.values():
            if k.status != "approved":
                continue
            failures = self.verify_examples(k)
            if failures:
                k.status = "flagged"
                k.flag_note = "; ".join(failures)
                flagged.append(k)
        return flagged

    def retirement_candidates(self, user_id: str, unused_days: float) -> list[Kernel]:
        cutoff = time.time() - unused_days * 86400
        return [k for k in self._kernels.values() if k.layer == "user" and k.owner == user_id
                and k.status == "approved" and max(k.last_used, k.created) < cutoff]

    def merge_candidates(self, user_id: str, threshold: float = 0.6) -> list[tuple[str, str, float]]:
        mine = [k for k in self._kernels.values() if k.layer == "user" and k.owner == user_id and k.status == "approved"]
        pairs = []
        for i, a in enumerate(mine):
            wa = _words(a.purpose + " " + " ".join(a.steps))
            for b in mine[i + 1:]:
                wb = _words(b.purpose + " " + " ".join(b.steps))
                if wa and wb:
                    sim = len(wa & wb) / len(wa | wb)
                    if sim >= threshold:
                        pairs.append((a.name, b.name, round(sim, 3)))
        return pairs

    def retire(self, name: str, owner: str) -> Kernel:
        k = self._kernels.get(("user", owner, name))
        if not k:
            raise KernelError(f"no user kernel named {name!r}")
        k.status = "retired"
        return k

    def all(self) -> list[Kernel]:
        return list(self._kernels.values())

    def dump(self) -> list[dict]:
        return [k.to_dict() for k in self._kernels.values()]

    def restore(self, items: list[dict]) -> None:
        for d in items:
            k = Kernel.from_dict(d)
            self._kernels[self._key(k)] = k
