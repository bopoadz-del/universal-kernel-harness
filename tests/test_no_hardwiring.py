"""Two scans of the package's own source, on every build: nothing hardwired, and nothing that only pretends to work.

They read the syntax tree, not the wording, so they hold for whatever is added later.
"""

import ast
import re
from pathlib import Path

import pytest

import kharness
from kharness.providers import MESSAGING, SPREADSHEET

PACKAGE = Path(kharness.__file__).parent
SOURCES = sorted(PACKAGE.rglob("*.py"))
DOOR_MODULES = [
    PACKAGE / n
    for n in ("contract.py", "doors.py", "egress.py", "memory.py", "messaging.py", "scheduler.py", "sheets.py")
]
DOOR_MODULES += sorted((PACKAGE / "providers").glob("*.py"))
SERVICE_MODULES = {
    Path(c.__module__.replace(".", "/") + ".py").name for c in (*MESSAGING.values(), *SPREADSHEET.values())
}
# what only a service's own module may say
SERVICE_WORDS = re.compile(r"whats\s?app|google|graph api|spreadsheet_?id|phone_number|wamid|hub\.|valueinput", re.I)
ADDRESS = re.compile(r"[a-z0-9-]+\.(?:com|org|net|io|dev|app|ai|co|test)\b|https?://\w", re.I)
CONTACT = re.compile(r"[\w.]+@[\w-]+\.\w+|\+\d{7,}")
SECRET = re.compile(r"(?:sk|ghp|xox[bp]|AIza|EAA)[-_A-Za-z0-9]{16,}")
SMALL = {0, 1, 2, -1}


def tree(path):
    return ast.parse(path.read_text(encoding="utf-8"))


def docstrings(node):
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(n.body[0].value)
        for n in ast.walk(node)
        if isinstance(n, owners) and n.body and isinstance(n.body[0], ast.Expr)
    }


def strings(path):
    """Every string of the code itself: documentation is not something the code decides on."""
    t = tree(path)
    skip = docstrings(t)
    return [n for n in ast.walk(t) if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in skip]


def functions(path):
    return [n for n in ast.walk(tree(path)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


# ---------- nothing hardwired ----------
@pytest.mark.parametrize("path", DOOR_MODULES, ids=lambda p: p.name)
def test_no_address_number_or_secret_is_written_into_a_door(path):
    found = [(n.lineno, n.value) for n in strings(path) if any(p.search(n.value) for p in (ADDRESS, CONTACT, SECRET))]
    assert found == []


# where the model providers are named: their adapters, and the config `kharness init` writes
MODEL_SIDE = [p for p in SOURCES if p.parent.name == "adapters" or p.name == "company.py"]


@pytest.mark.parametrize(
    "path", [p for p in SOURCES if p.name not in SERVICE_MODULES and p not in MODEL_SIDE], ids=lambda p: p.name
)
def test_a_service_is_named_only_in_its_own_module(path):
    # the values of the two provider settings stand in the one registry of providers
    allowed = {*MESSAGING, *SPREADSHEET} if path.parent.name == "providers" else set()
    found = [(n.lineno, n.value) for n in strings(path) if SERVICE_WORDS.search(n.value) and n.value not in allowed]
    assert found == []


@pytest.mark.parametrize("path", DOOR_MODULES, ids=lambda p: p.name)
def test_a_limit_is_a_named_constant_or_a_setting_never_a_bare_number(path):
    found = [
        (n.lineno, n.value)
        for f in functions(path)
        for n in ast.walk(ast.Module(body=f.body, type_ignores=[]))
        if isinstance(n, ast.Constant) and type(n.value) in (int, float) and n.value not in SMALL
    ]
    assert found == []


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_code_decides_on_what_the_question_says(path):
    """The question goes to the model, to the exit check and to the records, and nothing else looks into it."""
    looks = []
    for f in functions(path):
        for n in ast.walk(f):
            inside = isinstance(n, ast.Compare) and any(isinstance(o, (ast.In, ast.NotIn, ast.Eq)) for o in n.ops)
            if inside and any(name(x) == "question" for x in (n.left, *n.comparators)):
                looks.append((n.lineno, ast.unparse(n)))
            if isinstance(n, ast.Call) and name(n.func) in ("search", "match", "fullmatch", "findall", "startswith"):
                on = [*n.args, getattr(n.func, "value", None)]
                looks += [(n.lineno, ast.unparse(n)) for x in on if name(x) == "question"]
    assert looks == []


def name(node):
    return getattr(node, "id", None) or getattr(node, "attr", None)


# ---------- nothing that only pretends ----------
def is_abstract(f):
    return any(name(d) == "abstractmethod" for d in f.decorator_list)


def empty(f):
    """A body that does nothing, or answers with a fixed value whatever it was given."""
    body = (
        f.body[1:]
        if f.body and isinstance(f.body[0], ast.Expr) and isinstance(f.body[0].value, ast.Constant)
        else f.body
    )
    if not body:
        return True
    if len(body) > 1:
        return False
    (only,) = body
    if isinstance(only, ast.Pass) or (isinstance(only, ast.Expr) and isinstance(only.value, ast.Constant)):
        return True
    if (
        isinstance(only, ast.Raise)
        and only.exc is not None
        and name(getattr(only.exc, "func", only.exc)) == "NotImplementedError"
    ):
        return True
    return isinstance(only, ast.Return) and (only.value is None or isinstance(only.value, ast.Constant))


# a function that rightly does nothing, with the reason
NOTHING_TO_DO = {
    ("scheduler.py", "recheck"): "a reminder leaves nothing outside to look at; its user and files are checked for all",
}


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_function_is_a_stub(path):
    t = tree(path)
    in_protocol = {
        f.lineno
        for c in ast.walk(t)
        if isinstance(c, ast.ClassDef) and any(name(b) == "Protocol" for b in c.bases)
        for f in c.body
        if isinstance(f, ast.FunctionDef)
    }
    stubs = [
        (f.lineno, f.name)
        for f in functions(path)
        if empty(f) and not is_abstract(f) and f.lineno not in in_protocol and (path.name, f.name) not in NOTHING_TO_DO
    ]
    assert stubs == []


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_error_is_swallowed_and_no_work_is_left_for_later(path):
    silent = [
        h.lineno
        for h in ast.walk(tree(path))
        if isinstance(h, ast.ExceptHandler)
        and (h.type is None or name(h.type) in ("Exception", "BaseException"))
        and all(isinstance(s, (ast.Pass, ast.Continue)) for s in h.body)
    ]
    assert silent == []
    words = re.compile(r"\b(?:TODO|FIXME|HACK|not implemented|coming soon|for now)\b")
    assert [n for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if words.search(line)] == []


def test_the_scans_find_what_they_look_for(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text(
        "def send(to):\n    return True\n\n"
        "def later():\n    raise NotImplementedError\n\n"
        "def url():\n    x = 'https://api.example.com'\n    return x\n\n"
        "def pick(question):\n    if 'sheet' in question:\n        return pick\n    return url\n\n"
        "def quiet():\n    try:\n        url()\n    except Exception:\n        pass\n"
    )
    assert [f.name for f in functions(bad) if empty(f)] == ["send", "later"]
    with pytest.raises(AssertionError):
        test_no_address_number_or_secret_is_written_into_a_door(bad)
    with pytest.raises(AssertionError):
        test_no_code_decides_on_what_the_question_says(bad)
    with pytest.raises(AssertionError):
        test_no_error_is_swallowed_and_no_work_is_left_for_later(bad)
    with pytest.raises(AssertionError):
        test_no_function_is_a_stub(bad)
