"""Loading a company's own formulas and kernels at run time, from the JSON files an admin gives.

A file holds a list of formulas and kernels, one of them, or ``{"formulas": [...], "kernels": [...]}`` (what the
export gives). The formats are those of the shipped seed files. Everything in one load is tried on a copy first, so a
load is published whole or not at all, and every problem in it is reported at once.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

from pydantic import ValidationError

from .formulas import (
    ENTERPRISE,
    Formula,
    FormulaError,
    FormulaRegistry,
    FormulaSpec,
    by_dependency,
    same_formula,
    validate_working,
)
from .kernels import Kernel, KernelError, KernelStore, kernel_from_draft, same_kernel

KERNEL_LAYERS = ("domain", ENTERPRISE)  # the layers a company's admin publishes; the third one is each user's own
# what a saved or shipped file may carry beside the definition itself: the harness sets these on publishing
FORMULA_META = frozenset({"namespace", "author", "version", "status", "review_note", "cleared"})
KERNEL_META = frozenset({"layer", "author", "owner", "version", "status", "approval_hash", "flag_note", "uses"})
MAX_ITEMS = 2000  # formulas and kernels in one load


@dataclass
class Item:
    """One formula or kernel of a load: what publishing it does, or why it cannot be published."""

    kind: str  # formula | kernel | file
    name: str
    file: str = ""
    layer: str = ""
    change: str = ""  # new | changed | unchanged; empty when there is an error
    version: int = 0
    error: str = ""


@dataclass
class Load:
    formulas: list[tuple[str, Formula]]
    kernels: list[tuple[str, Kernel]]
    items: list[Item]  # what could not even be read


@dataclass
class Outcome:
    items: list[Item]
    effects: dict[str, Any]  # see `effects`
    registry: FormulaRegistry
    kernels: KernelStore

    @property
    def errors(self) -> list[Item]:
        return [i for i in self.items if i.error]

    def view(self, published: bool) -> dict[str, Any]:
        return {
            "published": published,
            "errors": len(self.errors),
            "items": [asdict(i) for i in self.items],
            **self.effects,
        }


def reasons(exc: ValidationError) -> str:
    return "; ".join(f"field {'.'.join(str(x) for x in e['loc']) or '(top level)'}: {e['msg']}" for e in exc.errors())


def _entries(data: Any) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and data.keys() & {"formulas", "kernels"}:
        extra = sorted(data.keys() - {"formulas", "kernels"})
        if extra:
            raise ValueError(f"unknown keys {extra} beside formulas and kernels")
        both = [data.get("formulas", []), data.get("kernels", [])]
        if not all(isinstance(part, list) for part in both):
            raise ValueError("formulas and kernels must be lists")
        return [*both[0], *both[1]]
    if isinstance(data, dict):
        return [data]
    raise ValueError("expected a list of formulas and kernels, or one of them")


def _formula(d: dict, author: str) -> Formula:
    if d.get("namespace", ENTERPRISE) != ENTERPRISE:
        raise FormulaError("only enterprise formulas can be loaded here; each user approves their own")
    try:
        spec = FormulaSpec.model_validate({k: v for k, v in d.items() if k not in FORMULA_META})
    except ValidationError as exc:
        raise FormulaError(reasons(exc)) from None
    f = spec.build(ENTERPRISE, author)
    validate_working(f)
    return f


def _kernel(d: dict, author: str) -> Kernel:
    layer = d.get("layer", ENTERPRISE)
    if layer not in KERNEL_LAYERS:
        raise KernelError(f"layer must be one of {list(KERNEL_LAYERS)}")
    return kernel_from_draft({k: v for k, v in d.items() if k not in KERNEL_META}, layer, author, None)


def read(files: Iterable[tuple[str, bytes]], author: str) -> Load:
    """Read the files of one load. A formula has an expression or a calculator, and a kernel has steps."""
    load = Load([], [], [])
    count = 0
    for file, data in files:
        try:
            entries = _entries(json.loads(data.decode("utf-8-sig")))
            json.dumps(entries, ensure_ascii=False).encode()  # half a character (\ud800) could not be saved or shown
        except UnicodeError:
            load.items.append(Item("file", file, file, error="the file is not UTF-8 text"))
            continue
        except (ValueError, RecursionError) as exc:
            load.items.append(Item("file", file, file, error=f"not a JSON file of formulas and kernels: {exc}"))
            continue
        count += len(entries)
        if count > MAX_ITEMS:
            load.items.append(Item("file", file, file, error=f"more than {MAX_ITEMS} formulas and kernels in one load"))
            break
        if not entries:
            load.items.append(Item("file", file, file, error="the file holds no formula and no kernel"))
        for n, d in enumerate(entries, start=1):
            is_formula = isinstance(d, dict) and bool(d.keys() & {"expression", "calculator"})
            is_kernel = isinstance(d, dict) and "steps" in d
            name = str(d["name"]) if isinstance(d, dict) and d.get("name") else f"entry {n}"
            if is_formula == is_kernel:
                has = "both" if is_formula else "neither"
                why = f"a formula has an expression or a calculator and a kernel has steps: this has {has}"
                load.items.append(Item("file", name, file, error=why))
                continue
            try:
                if is_formula:
                    load.formulas.append((file, _formula(d, author)))
                else:
                    load.kernels.append((file, _kernel(d, author)))
            except (FormulaError, KernelError) as exc:
                load.items.append(Item("formula" if is_formula else "kernel", name, file, error=str(exc)))
    return load


def plan(load: Load, registry: FormulaRegistry, kernels: KernelStore, approver: str) -> Outcome:
    """Publish a load on copies of the live registry and kernels, and say what it does. The live ones never change."""
    trial = registry.copy()
    store = kernels.copy(trial)
    items = list(load.items)

    given: dict[str, tuple[str, Formula]] = {}
    for file, f in load.formulas:
        if f.qualified in given:
            twice = f"given twice in this load (also in {given[f.qualified][0]})"
            items.append(Item("formula", f.name, file, error=twice))
        else:
            given[f.qualified] = (file, f)
    with trial.together():
        for f in by_dependency([f for _, f in given.values()]):
            item = Item("formula", f.name, given[f.qualified][0], ENTERPRISE)
            items.append(item)
            old = trial.find(f.qualified)
            if old is not None and old.status == "active" and same_formula(old, f):
                item.change, item.version = "unchanged", old.version
                continue
            try:
                item.version = trial.save(f).version
            except FormulaError as exc:
                item.error = str(exc)
                continue
            item.change = "changed" if old is not None else "new"
    # what is saved must load again at the next start: not a formula whose test cases another one's change breaks, and
    # not formulas that call one another in a circle
    restarted = FormulaRegistry(calculators=trial.calculators)
    restarted.load(trial.dump(), rehearsal=True)
    for f in trial.enterprise():
        again = restarted.get(f.qualified)
        if f.status == "active" and again.status != "active":
            error = f"it would stop working, so load a corrected version of it with this: {again.review_note}"
            items.append(Item("formula", f.name, layer=ENTERPRISE, error=error))

    seen: dict[tuple[str, str | None, str], str] = {}
    for file, k in load.kernels:
        item = Item("kernel", k.name, file, k.layer)
        items.append(item)
        key = store.key(k)
        if key in seen:
            item.error = f"given twice in this load (also in {seen[key]})"
            continue
        seen[key] = file
        old_kernel = store.find(key)
        if old_kernel is not None and old_kernel.approved and same_kernel(old_kernel, k):
            item.change, item.version = "unchanged", old_kernel.version
            continue
        try:
            item.version = store.publish(k, approver).version
        except KernelError as exc:
            item.error = str(exc)
            continue
        item.change = "changed" if old_kernel is not None else "new"
    return Outcome(items, effects(registry, kernels, trial, store), trial, store)


def effects(
    registry: FormulaRegistry, kernels: KernelStore, trial: FormulaRegistry, store: KernelStore
) -> dict[str, Any]:
    """What a change stops: kernels whose worked examples no longer reproduce, and users' formulas."""
    flagged = {kernels.key(k) for k in kernels.all() if k.status == "flagged"}
    active = {f.qualified for f in registry.all() if f.status == "active"}
    return {
        "kernels_flagged": [
            {"name": k.name, "layer": k.layer, "owner": k.owner, "note": k.flag_note}
            for k in store.all()
            if k.status == "flagged" and store.key(k) not in flagged
        ],
        "user_formulas_stopped": [
            f.qualified
            for f in trial.all()
            if f.status != "active" and f.namespace != ENTERPRISE and f.qualified in active
        ],
    }


def _as_loaded(i: dict) -> dict:
    """An input as a file gives it: only what is set, a list's fields the same way."""
    out = {k: v for k, v in i.items() if v is not None and not (k == "unit" and not v)}
    if "list_of" in out:
        out["list_of"] = [_as_loaded(f) for f in out["list_of"]]
    return out


def export(registry: FormulaRegistry, kernels: KernelStore) -> dict[str, Any]:
    """Every published formula and kernel, in the format `read` takes: a copy to edit, keep, or load elsewhere."""
    formulas = []
    for f in registry.enterprise():
        if f.status == "active":
            d = {k: v for k, v in f.to_dict().items() if k not in FORMULA_META}
            d["inputs"] = [_as_loaded(i) for i in d["inputs"]]
            del d["calculator" if f.calculator is None else "expression"]  # it has the one or the other
            formulas.append(d)
    published = []
    for k in kernels.all():
        if k.layer in KERNEL_LAYERS and k.approved:
            d = k.to_dict()
            published.append(
                {key: d[key] for key in ("name", "layer", "purpose", "when_to_use", "steps", "examples", "source")}
            )
    return {"formulas": formulas, "kernels": published}
