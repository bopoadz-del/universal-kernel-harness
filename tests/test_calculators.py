"""Checked calculators: a company's own function runs as a formula, in a child process, from a locked file only.

Every test runs on two sets of data: two files, functions, inputs and figures that have nothing in common.
"""

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kharness import calculators, cli
from kharness.api import create_app
from kharness.calculators import LOCK_NAME, CalculatorLockError, write_lock
from kharness.formulas import Calculator, Formula, FormulaError, FormulaInput, FormulaRegistry, FormulaTest
from kharness.harness import Limits, SeedError, hash_token
from kharness.state import StateError, to_v1

from .conftest import make_harness
from .test_end_to_end import SCOPE_OK, tool_results

OMAR = {"Authorization": "Bearer omar-token"}
SARA = {"Authorization": "Bearer sara-token"}

# two calculators: what each takes, the two results it gives, and one worked case
CASES = {
    "surface": {
        "file": "calculators/surface.py",
        "function": "measure",
        "code": "def measure(width, height):\n    return {'area': width * height, 'border': 2 * (width + height)}\n",
        "inputs": [{"name": "width", "unit": "m", "min": 0, "max": 500}, {"name": "height", "unit": "m", "min": 0}],
        "results": {"area": "m2", "border": "m"},
        "at": {"width": 3, "height": 4},
        "gives": {"area": 12, "border": 14},
        "other": ({"width": 2.5, "height": 8}, {"area": 20, "border": 21}),
        "too_big": "width",
    },
    "growth": {
        "file": "calculators/yearly/growth.py",
        "function": "project",
        "code": (
            "import math\n\n\ndef project(start, rate, periods):\n"
            "    end = start * math.pow(1 + rate, periods)\n    return {'end': end, 'gain': end - start}\n"
        ),
        "inputs": [
            {"name": "start", "unit": "units", "min": 0},
            {"name": "rate", "unit": "ratio", "min": -1, "max": 1},
            {"name": "periods", "unit": "count", "min": 0, "max": 40},
        ],
        "results": {"end": "units", "gain": "units"},
        "at": {"start": 200, "rate": 0.5, "periods": 2},
        "gives": {"end": 450, "gain": 250},
        "other": ({"start": 1000, "rate": 0.1, "periods": 1}, {"end": 1100, "gain": 100}),
        "too_big": "periods",
    },
}


@pytest.fixture(params=sorted(CASES))
def case(request):
    return CASES[request.param]


def formula(case, result, **more):
    """A calculator formula of a case, as a company writes it in a JSON file."""
    return {
        "name": result,
        "quantity": result,
        "unit": case["results"][result],
        "inputs": case["inputs"],
        "calculator": {"file": case["file"], "function": case["function"], "result": result},
        "tests": [{"inputs": case["at"], "expected": case["gives"][result], "tolerance": 0.005}],
        "source": "the company's own method",
    } | more


def company(tmp_path, files, formulas=(), lock=True):
    """A company's data folder with these calculator files, locked, and these formulas shipped."""
    d = tmp_path / "data"
    (d / "files").mkdir(parents=True, exist_ok=True)
    (d / "permissions.json").write_text("{}")
    for name, code in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(code)
    if lock:
        write_lock(d)
    (d / "formulas.json").write_text(json.dumps(list(formulas)))
    return d


def shipped(tmp_path, case):
    return company(tmp_path, {case["file"]: case["code"]}, [formula(case, r) for r in case["results"]])


def given(case, values):
    units = {i["name"]: i["unit"] for i in case["inputs"]}
    return {name: {"value": v, "unit": units[name]} for name, v in values.items()}


def turn(h, calls, answer="It could not be worked out."):
    """One question whose model makes these tool calls and then answers; returns the result and the tool results."""
    seen = []

    def last(msgs):
        seen.extend(tool_results(msgs, "call_formula"))
        return answer(seen) if callable(answer) else answer

    h.router.adapters["cloud"].script[:] = [SCOPE_OK, calls, last]
    return h.ask(h.settings.users["sara"], "What does the company's own method give?", "c1"), seen


# ---------- it loads and answers ----------
def test_a_calculator_loads_and_answers_like_any_formula(tmp_path, case):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    first, second = case["results"]
    values, expected = case["other"]
    index = {f["name"]: f for f in h.registry.index("sara")}
    assert {f["kind"] for f in index.values()} == {"calculator"} and len(index) == 2
    call = ("call_formula", {"name": f"enterprise.{first}", "inputs": given(case, values)})
    r, seen = turn(h, [call], lambda seen: f"It gives {expected[first]:g} [[calc:{seen[-1]['call_id']}]].")
    assert r.removed == [] and not r.declined and f"{expected[first]:g} [1]" in r.answer
    assert seen[-1]["call_id"].startswith("calc_") and seen[-1]["output"] == pytest.approx(expected[first])
    assert (seen[-1]["formula"], seen[-1]["unit"]) == (f"enterprise.{first}", case["results"][first])
    assert r.sources[0]["formula"] == f"enterprise.{first}"
    assert h.audit.tail(1)[0]["record"]["formula_calls"][0]["output"] == pytest.approx(expected[first])
    assert h.registry.call(f"enterprise.{second}", given(case, values), "sara").output == pytest.approx(
        expected[second]
    )


def test_it_is_still_there_after_a_restart_and_goes_out_in_the_export(tmp_path, case):
    d = shipped(tmp_path, case)
    h, _, _ = make_harness(d, [])
    c = TestClient(create_app(h))
    saved = json.loads((h.state_dir / "formulas.json").read_text())
    assert "calculator" in json.dumps(saved)
    out = c.get("/api/admin/knowledge/export", headers=OMAR).json()["formulas"]
    assert all(f["calculator"]["file"] == case["file"] and "expression" not in f for f in out)
    again, _, _ = make_harness(d, [])
    values, expected = case["other"]
    for result, figure in expected.items():
        assert again.registry.call(f"enterprise.{result}", given(case, values), "sara").output == pytest.approx(figure)
    files = [("files", ("back.json", json.dumps({"formulas": out}).encode()))]
    back = TestClient(create_app(again)).post(
        "/api/admin/knowledge", headers=OMAR, files=files, data={"publish": "true"}
    )
    assert {i["change"] for i in back.json()["items"]} == {"unchanged"}
    assert c.get("/api/admin/status", headers=OMAR).json()["calculators"]["files"] == [case["file"]]


def test_a_kernel_may_rest_its_worked_example_on_a_calculator(tmp_path, case):
    d = shipped(tmp_path, case)
    h, _, _ = make_harness(d, [])
    first = next(iter(case["results"]))
    values, expected = case["other"]
    method = {
        "name": "own_method",
        "purpose": "the company's own method",
        "when_to_use": "whenever it is asked for",
        "steps": [f"call enterprise.{first}"],
        "examples": [{"formula": f"enterprise.{first}", "inputs": values, "expected": expected[first]}],
    }
    wrong = method | {"name": "wrong_method", "examples": [method["examples"][0] | {"expected": expected[first] + 1}]}
    c = TestClient(create_app(h))

    def load(body):
        files = [("files", ("k.json", json.dumps(body).encode()))]
        return c.post("/api/admin/knowledge", headers=OMAR, files=files, data={"publish": "true"}).json()

    assert load(wrong)["published"] is False
    assert load(method)["published"] is True
    again, _, _ = make_harness(d, [])  # the worked example runs through the child again at the next start
    assert again.kernels.load("own_method", "sara").approved


def test_two_formulas_share_one_function_and_one_run(tmp_path, case, monkeypatch):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    runs, real = [], calculators._exchange
    monkeypatch.setattr(calculators, "_exchange", lambda *a: runs.append(a[0]) or real(*a))
    values, expected = case["other"]
    for result, figure in expected.items():
        assert h.registry.call(f"enterprise.{result}", given(case, values), "sara").output == pytest.approx(figure)
    assert len(runs) == 1 and runs[0][-2:] == [str(h.data_dir / case["file"]), case["function"]]
    assert runs[0][1:4] == ["-I", "-S", "-B"] and "calc_child.py" in runs[0][4]


# ---------- where the code may come from ----------
def test_a_changed_an_unlisted_or_a_missing_file_stops_the_start(tmp_path, case):
    d = shipped(tmp_path, case)
    make_harness(d, [])
    path = d / case["file"]
    path.write_text(case["code"] + "\n# changed after it was locked\n")
    with pytest.raises(CalculatorLockError, match=rf"{case['file']} has changed since it was locked"):
        make_harness(d, [])
    path.write_text(case["code"])
    extra = path.with_name("added.py")
    extra.write_text("def f(x):\n    return {'y': x}\n")
    with pytest.raises(CalculatorLockError, match=r"added\.py is not listed"):
        make_harness(d, [])
    extra.unlink()
    path.unlink()
    with pytest.raises(CalculatorLockError, match=rf"{case['file']} is listed .* not on disk"):
        make_harness(d, [])
    path.write_text(case["code"])
    (d / LOCK_NAME).write_text("{not json")
    with pytest.raises(CalculatorLockError, match="cannot be read"):
        make_harness(d, [])
    write_lock(d)
    assert make_harness(d, [])[0].registry.get(f"enterprise.{next(iter(case['results']))}").status == "active"


def test_a_file_that_was_never_locked_stops_the_start(tmp_path, case):
    d = company(tmp_path, {case["file"]: case["code"]}, lock=False)
    with pytest.raises(CalculatorLockError, match=rf"{case['file']} is not listed"):
        make_harness(d, [])
    target = tmp_path / "elsewhere.py"
    target.write_text(case["code"])
    (d / case["file"]).unlink()
    (d / case["file"]).symlink_to(target)
    with pytest.raises(CalculatorLockError, match="is a link"):
        write_lock(d)


def test_an_upload_can_only_name_a_file_that_is_locked_on_disk(tmp_path, case):
    other = CASES["growth" if case is CASES["surface"] else "surface"]
    d = company(tmp_path, {other["file"]: other["code"]})
    h, _, _ = make_harness(d, [])
    c = TestClient(create_app(h))
    first = next(iter(case["results"]))

    def load(body):
        files = [("files", ("f.json", json.dumps(body).encode()))]
        return c.post("/api/admin/knowledge", headers=OMAR, files=files, data={"publish": "true"}).json()

    # the file is not there at all; then it is put on disk while the server runs, without the lock command
    assert "not a locked file" in load(formula(case, first))["items"][0]["error"]
    (d / case["file"]).parent.mkdir(parents=True, exist_ok=True)
    (d / case["file"]).write_text(case["code"])
    refused = load(formula(case, first))
    assert refused["published"] is False and "not a locked file" in refused["items"][0]["error"]
    assert c.post("/api/admin/formulas", headers=OMAR, json=formula(case, first)).status_code == 400
    # code is never part of what an upload may hold, and a path may not leave the calculators folder
    with_code = formula(case, first)
    with_code["calculator"] = with_code["calculator"] | {"code": case["code"]}
    assert "Extra inputs are not permitted" in load(with_code)["items"][0]["error"]
    for path in ("calculators/../permissions.py", "/etc/passwd.py", "files/x.py", "calculators/.hidden.py"):
        outside = formula(case, first)
        outside["calculator"] = outside["calculator"] | {"file": path}
        assert "calculator.file" in load(outside)["items"][0]["error"]
    both = formula(case, first, expression="1 + 1")
    assert "never both" in load(both)["items"][0]["error"]
    assert h.registry.all() == []
    # locked by the command and started again, the same upload is published
    cfg = tmp_path / "harness.json"
    cfg.write_text(json.dumps(CONFIG | {"data_dir": str(d)}))
    cli.main(["lock-calculators", "--config", str(cfg)])
    h2, _, _ = make_harness(d, [])
    c = TestClient(create_app(h2))
    done = load(formula(case, first))
    assert done["published"] is True and done["items"][0]["change"] == "new"
    values, expected = case["other"]
    assert h2.registry.call(f"enterprise.{first}", given(case, values), "sara").output == pytest.approx(expected[first])
    assert c.post("/api/admin/knowledge", headers=SARA, files=[("files", ("f.json", b"[]"))]).status_code == 403


CONFIG = {
    "enterprise_name": "Enterprise",
    "scope": "work",
    "state_dir": "state",
    "providers": [{"name": "p", "kind": "openai_compat", "base_url": "http://127.0.0.1:1/v1"}],
    "allowed_providers": ["p"],
    "models": [{"name": "m", "provider": "p", "model": "m", "data_classes": ["public"]}],
    "roles": {"orchestrator": ["m"], "worker": ["m"]},
    "users": [{"id": "admin", "admin": True, "token_sha256": hash_token("t")}],
}


def test_the_lock_is_written_by_the_command_and_checked_by_check_config(tmp_path, case, capsys):
    d = company(tmp_path, {case["file"]: case["code"]}, lock=False)
    cfg = tmp_path / "harness.json"
    cfg.write_text(json.dumps(CONFIG | {"data_dir": str(d)}))
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(cfg)])
    assert e.value.code == 2 and "is not listed" in capsys.readouterr().out
    cli.main(["lock-calculators", "--config", str(cfg)])
    out = capsys.readouterr().out
    locked = json.loads((d / LOCK_NAME).read_text())["files"]
    assert list(locked) == [case["file"]] and f"{locked[case['file']]}  {case['file']}" in out
    with pytest.raises(SystemExit) as e:
        cli.main(["check-config", "--config", str(cfg)])
    assert e.value.code == 0


# ---------- tests are the gate ----------
def test_a_calculator_without_tests_or_with_a_failing_one_is_refused(tmp_path, case):
    first = next(iter(case["results"]))
    wrong = formula(case, first, tests=[{"inputs": case["at"], "expected": case["gives"][first] + 1}])
    with pytest.raises(SeedError, match=rf"enterprise\.{first}: test .* expected"):
        make_harness(company(tmp_path / "a", {case["file"]: case["code"]}, [wrong]), [])
    with pytest.raises(SeedError, match="tests"):
        make_harness(company(tmp_path / "b", {case["file"]: case["code"]}, [formula(case, first, tests=[])]), [])
    h, _, _ = make_harness(company(tmp_path / "c", {case["file"]: case["code"]}), [])
    bare = Formula(
        first,
        "enterprise",
        first,
        "n",
        [FormulaInput(i["name"], i["unit"]) for i in case["inputs"]],
        "",
        [],
        "admin",
        calculator=Calculator(case["file"], case["function"], first),
    )
    with pytest.raises(FormulaError, match="no test cases"):
        h.registry.save(bare)
    bare.tests = [FormulaTest(case["at"], case["gives"][first])]
    bare.calculator = Calculator(case["file"], case["function"], "absent")
    with pytest.raises(FormulaError, match="no result named 'absent'"):
        h.registry.save(bare)
    bare.calculator = Calculator(case["file"], "absent", first)
    with pytest.raises(FormulaError, match="no function 'absent'"):
        h.registry.save(bare)
    assert h.registry.all() == []


def test_only_the_company_has_calculators_and_an_expression_never_calls_one(tmp_path, case):
    h, _, _ = make_harness(shipped(tmp_path, case), [])
    first = next(iter(case["results"]))
    draft = formula(case, first, name="mine", quantity="mine")
    r, _ = turn(h, [("propose_formula", draft | {"expression": ""})])
    assert h.drafts == {} and not r.declined
    mine = Formula.from_dict(draft | {"namespace": "user.sara", "author": "sara", "expression": ""})
    with pytest.raises(FormulaError, match="only an admin loads"):
        h.registry.save(mine)
    args = ", ".join(f"{i['name']}={i['name']}" for i in case["inputs"])
    through = formula(case, first, name="through", quantity="through")
    del through["calculator"]
    through["expression"] = f"enterprise.{first}({args}) * 2"
    c = TestClient(create_app(h))
    got = c.post("/api/admin/formulas", headers=OMAR, json=through)
    assert got.status_code == 400 and "call it by itself" in got.text
    assert FormulaRegistry().find(f"enterprise.{first}") is None
    with pytest.raises(FormulaError, match="no locked calculators"):
        FormulaRegistry().save(Formula.from_dict(formula(case, first) | {"namespace": "enterprise", "author": "a"}))
    with pytest.raises(StateError, match="runs a calculator"):
        to_v1("formulas", h.registry.dump())


# ---------- what goes wrong comes back as an error, and the turn goes on ----------
def misbehaving(function, result, base):
    """A calculator that is right for small inputs and goes wrong in one way for each of the next whole numbers."""
    return f"""import os


def {function}(x):
    if x == {base}:
        while True:
            pass
    if x == {base + 1}:
        os._exit(7)
    if x == {base + 2}:
        return {{"{result}": "text"}}
    if x == {base + 3}:
        return {{"{result}": float("nan")}}
    if x == {base + 4}:
        return [x]
    if x == {base + 5}:
        raise ValueError("no answer for this input")
    if x == {base + 6}:
        return {{"{result}": bytearray(2 * 1024**3)[0]}}
    if x == {base + 7}:
        return {{"{result}": 1e300}}
    if x == {base + 8}:
        print("x" * 10_000_000)
    return {{"{result}": x * 2}}
"""


WRONG = [
    (0, "took longer than 1s"),
    (1, "stopped without a result (exit code 7)"),
    (2, "is not a number"),
    (3, "is not a finite number"),
    (4, "must return an object"),
    (5, "ValueError: no answer for this input"),
    (6, "more memory than the limit allows"),
    (7, "exceeds the allowed magnitude"),
]


@pytest.mark.parametrize(("function", "result", "base"), [("double", "twice", 50), ("scale", "scaled", 70)])
def test_whatever_goes_wrong_is_an_error_the_turn_survives(tmp_path, function, result, base):
    body = {
        "name": result,
        "quantity": result,
        "unit": "n",
        "inputs": [{"name": "x", "unit": "n", "min": 0, "max": 90}],
        "calculator": {"file": "calculators/odd.py", "function": function, "result": result},
        "tests": [{"inputs": {"x": 4}, "expected": 8}],
    }
    d = company(tmp_path, {"calculators/odd.py": misbehaving(function, result, base)}, [body])
    h, _, _ = make_harness(d, [], limits=Limits(calc_time_limit_seconds=1.0, calc_memory_mb=256))
    name = f"enterprise.{result}"

    def call(x, unit="n"):
        return ("call_formula", {"name": name, "inputs": {"x": {"value": x, "unit": unit}}})

    for offset, reason in WRONG:
        r, seen = turn(h, [call(base + offset)])
        assert reason in seen[-1]["error"] and seen[-1]["use"] == "work_out", (offset, seen[-1])
        assert name in seen[-1]["error"] and not r.declined and r.answer == "It could not be worked out."
    # an input outside its range or in another unit never reaches the child
    runs, real = [], calculators._exchange
    calculators._exchange = lambda *a: runs.append(a) or real(*a)
    try:
        for bad, reason in ((call(91), "above its allowed maximum"), (call(-1), "below"), (call(3, "km"), "unit")):
            r, seen = turn(h, [bad])
            assert reason in seen[-1]["error"] and not r.declined
        assert runs == []
        # what it prints goes nowhere, and after all of that it still answers
        r, seen = turn(h, [call(base + 8)], lambda seen: f"It is {(base + 8) * 2} [[calc:{seen[-1]['call_id']}]].")
        assert seen[-1]["output"] == (base + 8) * 2 and r.removed == [] and len(runs) == 1
    finally:
        calculators._exchange = real
    # a file changed while the server runs is not run: the child checks it is the one that was locked
    (d / "calculators" / "odd.py").write_text(misbehaving(function, result, base).replace("x * 2", "x * 3"))
    r, seen = turn(h, [call(9)])
    assert "not the one that was locked" in seen[-1]["error"] and not r.declined
    assert not list(Path(tempfile.gettempdir()).glob("kharness-calc-*"))


# ---------- what the child may see and touch ----------
def probe(function, outside):
    return f"""import os
import sys


def {function}(n):
    out = {{"env": len(os.environ), "args": len(sys.argv), "n": n}}
    for name, attempt in (("wrote", write), ("made", make), ("removed", remove), ("own", own), ("net", connect)):
        try:
            attempt()
            out[name] = 1
        except OSError:
            out[name] = 0
    out["inside"] = len(os.listdir("."))
    return out


def write():
    with open({str(outside / "written.txt")!r}, "w") as fh:
        fh.write("from the calculator")


def make():
    open({str(outside / "made.txt")!r}, "w").close()


def remove():
    os.remove({str(outside / "kept.txt")!r})


def own():
    open("scratch.txt", "w").close()


def connect():
    import socket

    with socket.socket() as s:
        s.settimeout(0.5)
        s.connect(("127.0.0.1", {{port}}))
"""


@pytest.mark.parametrize(("function", "n"), [("look", 3), ("inspect", 11)])
def test_the_child_sees_no_environment_and_writes_nothing_outside_its_empty_folder(tmp_path, monkeypatch, function, n):
    import socket

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept.txt").write_text("the server's own")
    monkeypatch.setenv("KHARNESS_SECRET_FOR_TEST", "s3cret")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        code = probe(function, outside).replace("{port}", str(listener.getsockname()[1]))
        d = company(tmp_path, {"calculators/probe.py": code})
        h, _, _ = make_harness(d, [])
        got = h.calculators._all_results(Calculator("calculators/probe.py", function, "n"), {"n": float(n)}, "probe")
    assert got["n"] == n and got["env"] == 0 and got["args"] == 3
    assert got["wrote"] == 0 and not (outside / "written.txt").exists()  # a file with anything in it: never
    assert got["own"] == 1 and got["inside"] == 1  # its own folder was empty, and is its to use
    assert list((tmp_path / "tmp").iterdir()) == []  # and is gone when the call ends
    assert h.calculators.status()["confined"] is h.calculators.confined
    if h.calculators.confined:  # where the kernel confines it: nothing made, nothing removed, no connection
        assert (got["made"], got["removed"], got["net"]) == (0, 0, 0)
        assert (outside / "kept.txt").read_text() == "the server's own" and not (outside / "made.txt").exists()


def test_the_child_is_a_stranger_to_the_server(tmp_path, case):
    """Started by hand as the server starts it, with a wrong hash: it reads nothing of the file's and says why."""
    d = shipped(tmp_path, case)
    child = Path(calculators.__file__).with_name("calc_child.py")
    request = {"inputs": case["at"], "sha256": "0" * 64, "root": str(d), "packages": [], "memory_bytes": 2**29}
    command = [sys.executable, "-I", "-S", "-B", str(child), str(d / case["file"]), case["function"]]
    done = subprocess.run(
        command, input=json.dumps(request | {"cpu_seconds": 5}), capture_output=True, text=True, env={}, cwd=tmp_path
    )
    assert (
        done.returncode == 0 and done.stderr == "" and "not the one that was locked" in json.loads(done.stdout)["error"]
    )
    imported = {n.names[0].name for n in ast.walk(ast.parse(child.read_text())) if isinstance(n, ast.Import)}
    assert imported <= set(sys.stdlib_module_names)  # it needs nothing of the server's to start
    assert os.environ  # the server's own environment is untouched
