import json
from pathlib import Path

import pytest

from kharness.harness import Harness, Settings, User, hash_token
from kharness.orchestrator import Budgets
from kharness.router import ModelProfile, ModelRouter
from kharness.types import ModelResponse, ToolCall, Usage

# the owners that deployment()'s permissions name, as config users: a config over that data must declare them
OWNER_USERS = [
    {"id": "cfo", "groups": ["finance"], "token_sha256": hash_token("cfo-token")},
    {"id": "hrd", "groups": ["hr"], "token_sha256": hash_token("hrd-token")},
]


class ScriptedAdapter:
    """Test double for a provider: replays scripted responses and records what it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.seen = []
        self.ready = True

    def available(self):
        return self.ready

    def complete(self, model, messages, tools=None, max_tokens=4096, timeout=None):
        self.seen.append(
            {
                "model": model,
                "messages": list(messages),
                "tools": [t.name for t in tools or []],
                "max_tokens": max_tokens,
                "timeout": timeout,
            }
        )
        step = self.script.pop(0)
        if callable(step):
            step = step(messages)
        if isinstance(step, ModelResponse):
            return step
        if isinstance(step, str):
            return ModelResponse(text=step, tool_calls=[], usage=Usage(10, 5), model=model, provider="scripted")
        calls = [ToolCall(id=f"c{i}", name=n, arguments=a) for i, (n, a) in enumerate(step)]
        return ModelResponse(text="", tool_calls=calls, usage=Usage(10, 5), model=model, provider="scripted")


SALES_CSV = "region,month,revenue,cost\nNorth,2026-10,1200000,900000\nSouth,2026-10,800000,500000\n"
HR_CSV = "employee,salary\nA,50000\n"

FORMULAS = [
    {
        "name": "net_margin",
        "namespace": "enterprise",
        "quantity": "net_margin",
        "unit": "ratio",
        "inputs": [{"name": "revenue", "unit": "USD", "min": 0}, {"name": "cost", "unit": "USD", "min": 0}],
        "expression": "(revenue - cost) / revenue",
        "tests": [{"inputs": {"revenue": 100, "cost": 75}, "expected": 0.25}],
        "author": "finance",
    }
]


@pytest.fixture
def deployment(tmp_path):
    d = tmp_path / "data"
    (d / "files" / "finance").mkdir(parents=True)
    (d / "files" / "hr").mkdir(parents=True)
    (d / "files" / "finance" / "sales.csv").write_text(SALES_CSV)
    (d / "files" / "hr" / "salaries.csv").write_text(HR_CSV)
    (d / "permissions.json").write_text(
        json.dumps(
            {
                "finance/*": {"owner": "cfo", "readers": ["group:finance"], "data_class": "internal"},
                "hr/*": {"owner": "hrd", "readers": ["group:hr"], "data_class": "restricted"},
            }
        )
    )
    (d / "formulas.json").write_text(json.dumps(FORMULAS))
    (d / "kernels" / "enterprise").mkdir(parents=True)
    (d / "kernels" / "enterprise" / "margin.json").write_text(
        json.dumps(
            {
                "name": "regional_margin",
                "purpose": "Net margin for a region and month",
                "when_to_use": "margin questions",
                "steps": ["read revenue and cost for the region", "call enterprise.net_margin"],
                "examples": [
                    {
                        "formula": "enterprise.net_margin",
                        "inputs": {"revenue": 1200000, "cost": 900000},
                        "expected": 0.25,
                    }
                ],
                "layer": "enterprise",
                "author": "finance",
            }
        )
    )
    return d


def make_harness(
    data_dir: Path,
    script,
    worker_script=None,
    cloud_classes=("public", "internal"),
    budgets=None,
    limits=None,
    allow_state_reset=False,
    enterprise="Enterprise",
):
    main = ScriptedAdapter(script)
    workers = ScriptedAdapter(worker_script or [])
    profiles = [
        ModelProfile("cloud-main", "cloud", "big-model", data_classes=set(cloud_classes)),
        ModelProfile("local-main", "local", "open-model", data_classes={"public", "internal", "restricted"}),
        ModelProfile("cloud-worker", "cloudw", "small-model", data_classes=set(cloud_classes)),
    ]
    router = ModelRouter(
        {"cloud": main, "local": main, "cloudw": workers},
        profiles,
        {"orchestrator": ["cloud-main", "local-main"], "worker": ["cloud-worker"]},
        {"cloud", "local", "cloudw"},
        sleep=lambda s: None,
    )
    users = {
        "sara": User("sara", "Sara", {"finance"}, hash_token("sara-token")),
        "omar": User("omar", "Omar", {"hr"}, hash_token("omar-token"), admin=True),
    }
    h = Harness(
        Settings(
            enterprise,
            "finance and operations work",
            data_dir,
            data_dir.parent / "state",
            users,
            allow_state_reset=allow_state_reset,
        ),
        router,
        # a script says what the model answers and the tests what is made of that answer; the second look is asked for
        # by the tests that are about it (test_correction.py)
        budgets or Budgets(max_rounds=6, correction_rounds=0),
        limits,
    )
    return h, main, workers


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Runtime state of every config-loaded harness goes to a temp dir, never the home dir or the source tree."""
    monkeypatch.setenv("KHARNESS_STATE_DIR", str(tmp_path / "runtime-state"))
    return tmp_path / "runtime-state"
