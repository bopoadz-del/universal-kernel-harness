"""The Dockerfile keeps its three guarantees (scripts/check_image.py; CI also runs it on the built image)."""

from __future__ import annotations

import importlib.util
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_image", ROOT / "scripts" / "check_image.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_image"] = mod  # a dataclass resolves its module while the module loads
    spec.loader.exec_module(mod)
    return mod


ci = _load()
PINNED_X = "x@sha256:" + "0" * 64
PINNED_Y = "y@sha256:" + "1" * 64


def test_shipped_dockerfile_passes() -> None:
    assert ci.check_dockerfile(DOCKERFILE) == []


def test_final_stage_user_is_numeric_non_root() -> None:
    final: list[str] = []
    for word, args in ci.instructions(DOCKERFILE):
        final = [] if word == "FROM" else final + [args] * (word == "USER")
    assert final, "the final stage sets no USER"
    uid = final[-1].split(":")[0]
    assert uid.isdigit() and uid != "0"


def test_every_pip_install_requires_hashes() -> None:
    installs = [a for w, a in ci.instructions(DOCKERFILE) if w == "RUN" and "pip install" in a]
    assert len(installs) >= 2
    assert all("--require-hashes" in a for a in installs)


UNHASHED_SPELLINGS = [
    "pip install x",
    "pip --no-cache-dir install x",
    "pip --cache-dir /tmp/c install x",
    "pip -q --disable-pip-version-check install x",
    "pip3 install x",
    "pip3.12 install x",
    "/usr/local/bin/pip install x",
    "/usr/local/bin/pip3.12 --no-cache-dir install x",
    "python -m pip install x",
    "python3.12 -m pip --no-cache-dir install x",
    "python -mpip install x",
    "apt-get update && pip --isolated install x",
    "echo y | pip install x",
    'sh -c "pip --no-cache-dir install x"',
    '["pip", "install", "x"]',
    '["/usr/local/bin/pip3", "--no-cache-dir", "install", "x"]',
    '["python3.12", "-m", "pip", "-q", "install", "x"]',
    '["sh", "-c", "apt-get update && pip3 install x"]',
    '--mount=type=cache,target=/root/.cache ["pip", "install", "x"]',
    "--mount=type=cache,target=/root/.cache pip --no-cache-dir install x",
    # shells given a command string: c among combined flags, or separate, before or after other options
    'sh -e -c "pip install x"',
    'sh -ec "pip install x"',
    'sh -ce "pip install x"',
    'bash -lc "pip install x"',
    'bash -l -c "apt-get update && pip install x"',
    'bash -euo pipefail -c "pip install x"',
    'bash -o pipefail -ec "pip install x"',
    'bash --noprofile --norc -c "pip install x"',
    '/bin/sh -e -c "pip install x"',
    '/usr/bin/dash -ec "pip install x"',
    'ash -c "pip install x"',
    'env DEBIAN_FRONTEND=noninteractive /bin/bash -xc "pip3 install x"',
    "sh -c 'bash -lc \"pip install x\"'",
    '["sh", "-e", "-c", "pip install x"]',
    '["/bin/sh", "-ec", "pip install x"]',
    '["bash", "-lc", "pip install x"]',
    '["/usr/bin/bash", "-o", "pipefail", "-c", "apt-get update && pip install x"]',
    '["dash", "-c", "pip install x"]',
    # `--` (or `-`) ends the shell's options: the command string follows it
    'sh -c -- "pip install x"',
    '["sh", "-c", "--", "pip install x"]',
    'bash -ec - "pip install x"',
    # bash's --rcfile/--init-file take the next word as their value; the -c after it still counts
    'bash --rcfile /etc/kh.rc -c "pip install x"',
    'bash --init-file /etc/kh.rc --noprofile -lc "pip install x"',
    '["bash", "--rcfile", "/etc/kh.rc", "-c", "pip install x"]',
    # eval runs its arguments as a script
    'eval "pip install x"',
    'PIP_NO_CACHE_DIR=1 eval "apt-get update && pip install x"',
    # text echo/printf pipe into a shell that reads its script from stdin
    'echo "pip install x" | sh',
    "echo 'set -e; pip3 install x' | bash -e",
    'printf "set -e\\npip install x\\n" | /bin/sh',
    'echo "pip install x" | sh -s 2>&1',
    'apt-get update && echo -n "pip install x" |& bash',
    # a here-string is the script on the shell's stdin
    'bash <<< "pip install x"',
    "sh <<<'apt-get update && pip install x'",
]


@pytest.mark.parametrize("run", UNHASHED_SPELLINGS)
def test_every_spelling_of_an_unhashed_pip_install_is_caught(run: str) -> None:
    assert ci.unhashed_pip_installs(run), run
    hashed = run.replace("install x", "install --require-hashes -r r.lock").replace(
        '"install", "x"]', '"install", "--require-hashes", "-r", "r.lock"]'
    )
    assert ci.unhashed_pip_installs(hashed) == [], hashed
    df = f"FROM {PINNED_X}\nUSER 1\nRUN {run}\nHEALTHCHECK CMD curl http://l/api/health\n"
    assert any("without --require-hashes" in p for p in ci.check_dockerfile(df)), run


@pytest.mark.parametrize(
    "run",
    [
        "pip wheel --no-deps --wheel-dir /d .",
        "python -m pip uninstall --yes pip setuptools wheel && rm -rf /usr/local/bin/pip*",
        "apt-get install -y python3-pip",
        "pip --log /tmp/l install --require-hashes -r r",
        '["pip", "install", "--require-hashes", "-r", "r"]',
        # after `--` (or `-`) the shell takes no more options: `-c` is then the name of a script file, not a flag
        'sh -- -c "pip install x"',
        'bash - -c "pip install x"',
        # piped text is a script only for a shell that reads its script from stdin, not one that runs a file
        'echo "pip install x" | bash script.sh',
        'echo "pip install x" | tee /tmp/log',
        'echo "pip install x" > /tmp/notes',
        "bash -c 'true' <<< 'pip install x'",
    ],
)
def test_commands_that_are_not_unhashed_installs_pass(run: str) -> None:
    assert ci.unhashed_pip_installs(run) == [], run


HEREDOC_RUNS = [
    "RUN <<EOF\nset -e\npip install x\nEOF",
    "RUN <<-EOF\n\tset -e\n\tpip --no-cache-dir install x\n\tEOF",
    "RUN bash <<'EOF'\nset -euo pipefail\npip3 install x\nEOF",
    'RUN sh <<"SCRIPT"\npython -m pip install x\nSCRIPT',
    "RUN --mount=type=cache,target=/root/.cache <<EOF\napt-get update\npip install \\\n  x\nEOF",
    "RUN <<EOF\nsh -ec 'pip install x'\nEOF",
    "RUN <<FIRST <<SECOND\necho first\nFIRST\npip install x\nSECOND",
    "RUN <<FIRST bash && <<SECOND sh\npip install --require-hashes -r r.lock\nFIRST\npip install x\nSECOND",
    # every spelling of the delimiter: a backslash quotes it, a space may follow <<, quotes around it
    "RUN <<\\EOF\nset -e\npip install x\nEOF",
    "RUN <<-\\EOF\n\tpip install x\n\tEOF",
    "RUN bash <<\\EOF\npip install x\nEOF",
    "RUN << EOF\npip install x\nEOF",
    "RUN <<- EOF\n\tpip install x\n\tEOF",
    "RUN << 'EOF'\npip install x\nEOF",
    'RUN <<-"EOF"\n\tpip install x\n\tEOF',
    "RUN <<\tEOF\npip install x\nEOF",
]


@pytest.mark.parametrize("run", HEREDOC_RUNS)
def test_an_unhashed_pip_install_in_a_heredoc_is_caught(run: str) -> None:
    head = f"FROM {PINNED_X}\n"
    tail = "\nUSER 1\nHEALTHCHECK CMD curl http://l/api/health\n"
    problems = ci.check_dockerfile(head + run + tail)
    assert [p for p in problems if "without --require-hashes" in p], (run, problems)
    hashed = run.replace("install x", "install --require-hashes -r r.lock").replace(
        "install \\\n  x", "install --require-hashes \\\n  -r r.lock"
    )
    assert ci.check_dockerfile(head + hashed + tail) == [], hashed
    # the body lines are not instructions of their own: the USER and HEALTHCHECK after the heredoc still count
    assert [w for w, _ in ci.instructions(head + run + tail)] == ["FROM", "RUN", "USER", "HEALTHCHECK"]


def test_heredoc_bodies_are_not_read_as_instructions() -> None:
    df = f"FROM {PINNED_X}\nUSER 1\nRUN <<EOF\nUSER 0\nFROM evil\nEOF\nHEALTHCHECK CMD curl http://l/api/health\n"
    assert ci.check_dockerfile(df) == []
    # an unterminated heredoc swallows the rest: the final stage then has no USER (fail closed)
    open_ended = f"FROM {PINNED_X}\nRUN <<EOF\necho hi\nUSER 1\nHEALTHCHECK CMD curl http://l/api/health\n"
    assert any("no USER" in p for p in ci.check_dockerfile(open_ended))
    # quoted << opens no heredoc; exec form opens none either
    assert ci.heredoc_markers("echo \"a<<b\" 'c<<d'") == []
    assert ci.heredoc_markers('["sh", "-c", "cat <<EOF"]') == []
    assert ci.heredoc_markers("<<A cat && <<-'B' sh") == [("A", False), ("B", True)]
    assert ci.heredoc_markers("cat <<<word") == []


@pytest.mark.parametrize("opener", ["<<\\EOF", "<<-\\EOF", "<< EOF", "<<- EOF", "<<'EOF'", '<< "EOF"', "bash <<\\EOF"])
def test_a_heredoc_body_never_counts_as_instructions(opener: str) -> None:
    """A body line that looks like USER (or FROM, HEALTHCHECK) is script text: it must not make a root stage pass."""
    body = "echo hi\nUSER 10001:10001\nFROM evil\nHEALTHCHECK CMD curl http://l/api/health"
    root_final = f"FROM {PINNED_X}\nRUN {opener}\n{body}\nEOF\nHEALTHCHECK CMD curl http://l/api/health\n"
    if "-" in opener.split("EOF")[0]:
        root_final = root_final.replace("\nEOF\n", "\n\tEOF\n")
    problems = ci.check_dockerfile(root_final)
    assert "Dockerfile final stage: no USER, so the container runs as root" in problems, (opener, problems)
    assert [w for w, _ in ci.instructions(root_final)] == ["FROM", "RUN", "HEALTHCHECK"]
    # with a real USER after the heredoc the same Dockerfile passes
    fixed = root_final.replace(
        "\nHEALTHCHECK CMD curl http://l/api/health\n", "\nUSER 10001\nHEALTHCHECK CMD curl http://l/api/health\n"
    )
    assert ci.check_dockerfile(fixed) == [], fixed


@pytest.mark.parametrize(
    ("line", "markers"),
    [
        ("<<\\EOF", [("EOF", False)]),
        ("<<-\\EOF", [("EOF", True)]),
        ("<< EOF", [("EOF", False)]),
        ("<<- 'END'", [("END", True)]),
        ('bash <<"S" && sh <<\\T', [("S", False), ("T", False)]),
        ("cat <<< EOF", []),
    ],
)
def test_heredoc_markers_read_every_delimiter_spelling(line: str, markers: list[tuple[str, bool]]) -> None:
    assert ci.heredoc_markers(line) == markers


@pytest.mark.parametrize("instruction", ["COPY", "ADD", "COPY --chmod=755", "ADD --chown=1:1"])
def test_copy_and_add_heredoc_bodies_are_kept_out_of_the_instruction_stream(instruction: str) -> None:
    """A file written by COPY/ADD <<EOF holds lines that look like instructions; none of them is one."""
    df = (
        f"FROM {PINNED_X}\n{instruction} <<EOF /app/notes.txt\nUSER 10001\nRUN pip install x\nENV PIP_REQUIRE_HASHES=0\n"
        "FROM evil\nEOF\nHEALTHCHECK CMD curl http://l/api/health\n"
    )
    assert [w for w, _ in ci.instructions(df)] == ["FROM", instruction.split()[0], "HEALTHCHECK"]
    # the USER in the file does not make the root stage pass; the pip line and the ENV line are file text, not run
    assert ci.check_dockerfile(df) == ["Dockerfile final stage: no USER, so the container runs as root"]
    # <<- strips the tabs before the terminator of a COPY heredoc too
    tabbed = df.replace(f"{instruction} <<EOF", f"{instruction} <<-EOF").replace("\nEOF\n", "\n\tEOF\n")
    assert [w for w, _ in ci.instructions(tabbed)] == ["FROM", instruction.split()[0], "HEALTHCHECK"]


@pytest.mark.parametrize(
    "gap",
    ["\n", "\n\n", "\n   \n", "\n\t \n", "\n# a comment inside the continuation\n", "\n  \n# c\n\n"],
)
def test_a_line_continuation_joins_across_blank_and_comment_lines(gap: str) -> None:
    """Docker keeps joining a continued RUN across empty, whitespace-only and comment lines; so does the checker."""
    df = f"FROM {PINNED_X}\nUSER 1\nRUN apt-get update && \\{gap}    pip install x\nHEALTHCHECK CMD curl /api/health\n"
    assert [w for w, _ in ci.instructions(df)] == ["FROM", "USER", "RUN", "HEALTHCHECK"], gap
    assert ci.check_dockerfile(df) == ["pip install without --require-hashes: pip install x"], gap
    # a trailing space after the backslash still continues the line
    spaced = df.replace("&& \\\n", "&& \\  \n")
    assert ci.check_dockerfile(spaced) == ["pip install without --require-hashes: pip install x"], gap
    hashed = df.replace("install x", "install --require-hashes -r r.lock")
    assert ci.check_dockerfile(hashed) == [], gap


@pytest.mark.parametrize(
    ("env", "off"),
    [
        ("ENV PIP_REQUIRE_HASHES 0", True),
        ("ENV PIP_REQUIRE_HASHES off", True),
        ("ENV PIP_REQUIRE_HASHES False", True),
        ('ENV PIP_REQUIRE_HASHES "0"', True),
        ("ENV PIP_REQUIRE_HASHES=no", True),
        ('ENV A=1 PIP_REQUIRE_HASHES="false"', True),
        ("ARG PIP_REQUIRE_HASHES=0", True),
        ("RUN PIP_REQUIRE_HASHES=off pip install --require-hashes -r r", True),
        ("ENV PIP_REQUIRE_HASHES 1", False),
        ("ENV PIP_REQUIRE_HASHES=1", False),
        ("ENV OTHER 0", False),
        ("ENV NOTE PIP_REQUIRE_HASHES 0", False),
    ],
)
def test_env_that_turns_hash_checking_off_is_caught_in_both_forms(env: str, off: bool) -> None:
    df = f"FROM {PINNED_X}\nUSER 1\n{env}\nHEALTHCHECK CMD curl http://l/api/health\n"
    flagged = [p for p in ci.check_dockerfile(df) if "turns pip hash checking off" in p]
    assert bool(flagged) == off, (env, flagged)


def test_heredoc_that_turns_hash_checking_off_is_caught() -> None:
    df = f"FROM {PINNED_X}\nRUN <<EOF\nexport PIP_REQUIRE_HASHES=0\nEOF\nUSER 1\nHEALTHCHECK CMD curl /api/health\n"
    assert any("turns pip hash checking off" in p for p in ci.check_dockerfile(df))


@pytest.mark.parametrize(
    ("argv", "found"),
    [
        (["sh", "-c", "pip install x"], ["pip install x"]),
        (["/bin/sh", "-c", "apt-get update && pip install x && pip install --require-hashes -r r"], ["pip install x"]),
        (["sh", "-c", "pip install --require-hashes -r r"], []),
        (["sh", "-c", "pip wheel -w d . && pip install x"], ["pip install x"]),
        (["sh", "-c", "pip install x; pip3 install y"], ["pip install x", "pip3 install y"]),
    ],
)
def test_exec_form_shell_command_string_is_read_as_a_script(argv: list[str], found: list[str]) -> None:
    """The exec-form branch: the JSON array is the command's words, and the shell's -c string is its script.

    Read as shell-form text instead, the array would hide the script in one quoted word; skipping the -c script
    would hide the install. Either way these findings change, so the branch cannot be removed with tests green.
    """
    run = json.dumps(argv)
    assert ci.unhashed_pip_installs(run) == found
    assert ci.unhashed_pip_installs("--network=none " + run) == found
    df = f"FROM {PINNED_X}\nUSER 1\nRUN {run}\nHEALTHCHECK CMD curl http://l/api/health\n"
    flagged = [p for p in ci.check_dockerfile(df) if "without --require-hashes" in p]
    assert flagged == [f"pip install without --require-hashes: {f}" for f in found]
    # the same words written as shell form (each word quoted) give the same findings
    shell_form = " ".join(shlex.quote(a) for a in argv)
    assert ci.unhashed_pip_installs(shell_form) == found


def test_exec_form_array_is_not_read_as_shell_text() -> None:
    # as shell text these JSON words would fuse into "[pip," / "x]" and hide the install; as exec form they are words
    assert ci.unhashed_pip_installs('["pip","install","x"]') == ["pip install x"]
    # a shell-form line that only looks like an array (not JSON) is still split as shell
    assert ci.unhashed_pip_installs("[ -f r ] && pip install x") == ["pip install x"]
    # an exec-form array is checked with the shell's -c script as its script, and nothing else is a script
    assert ci.unhashed_pip_installs('["python", "-c", "pip install x"]') == []
    assert ci.unhashed_pip_installs('["sh", "script.sh", "pip install x"]') == []
    assert ci.unhashed_pip_installs('["sh", "-e", "-c", "pip install x"]') == ["pip install x"]


@pytest.mark.parametrize(
    "extra",
    [
        "RUN pip --no-cache-dir install requests",
        'RUN ["pip", "install", "requests"]',
        "RUN /usr/local/bin/pip3.12 install requests",
        "RUN python -m pip --no-cache-dir install requests",
        'RUN ["sh", "-ec", "pip install requests"]',
        'RUN bash -lc "pip install requests"',
        "RUN <<EOF\nset -e\npip install requests\nEOF",
        "RUN <<-EOF\n\tpip install requests\n\tEOF",
        "RUN bash <<'EOF'\npip install requests\nEOF",
        "RUN <<ONE <<TWO\necho one\nONE\npip install requests\nTWO",
    ],
)
def test_an_extra_builder_step_with_an_unhashed_install_fails_the_check(extra: str, tmp_path: Path) -> None:
    anchor = "COPY requirements.lock ./"
    assert anchor in DOCKERFILE
    patched = DOCKERFILE.replace(anchor, f"{extra}\n{anchor}", 1)
    problems = ci.check_dockerfile(patched)
    assert any("without --require-hashes" in p for p in problems), problems
    bad = tmp_path / "Dockerfile"
    bad.write_text(patched)
    script = ROOT / "scripts" / "check_image.py"
    r = subprocess.run(
        [sys.executable, str(script), "--dockerfile", str(bad)], capture_output=True, text=True, check=False
    )
    assert r.returncode == 1 and "without --require-hashes" in r.stdout


def test_healthcheck_targets_the_real_liveness_route(deployment: Path) -> None:
    (hc,) = [a for w, a in ci.instructions(DOCKERFILE) if w == "HEALTHCHECK"]
    assert ci.LIVENESS_PATH in hc
    # that path is the API's liveness route: registered, unauthenticated, and 200 even when no model is usable
    # (readiness, /api/ready, is 503 then, so probing it would restart a healthy but unconfigured container)
    from kharness.api import create_app
    from tests.conftest import make_harness

    h, _, _ = make_harness(deployment, [])
    app = create_app(h)
    assert ci.LIVENESS_PATH in {getattr(r, "path", None) for r in app.routes}
    c = TestClient(app, raise_server_exceptions=False)
    assert c.get(ci.LIVENESS_PATH).status_code == 200


@pytest.mark.parametrize(
    ("dockerfile", "message"),
    [
        ("FROM {X}\nUSER 10001\nHEALTHCHECK CMD curl -f http://l/api/health\n", None),
        ("FROM {X}\nHEALTHCHECK CMD curl -f http://l/api/health\n", "no USER"),
        ("FROM {X}\nUSER root\nHEALTHCHECK CMD curl http://l/api/health\n", "runs as root"),
        ("FROM {X}\nUSER 0:0\nHEALTHCHECK CMD curl http://l/api/health\n", "runs as root"),
        ("FROM {X}\nUSER app\nHEALTHCHECK CMD curl http://l/api/health\n", "not a numeric uid"),
        # a later stage starts as root again even if an earlier one set USER
        ("FROM {X} AS b\nUSER 10001\nFROM {Y}\nHEALTHCHECK CMD curl http://l/api/health\n", "no USER"),
        (
            "FROM {X}\nUSER 1\nRUN pip install -r r.txt\nHEALTHCHECK CMD curl http://l/api/health\n",
            "without --require-hashes",
        ),
        (
            "FROM {X}\nUSER 1\nRUN apt-get update && \\\n  python -m pip install foo\nHEALTHCHECK CMD curl http://l/api/health\n",
            "without --require-hashes",
        ),
        ("FROM {X}\nUSER 1\nENV PIP_REQUIRE_HASHES=0\nHEALTHCHECK CMD curl http://l/api/health\n", "hash checking off"),
        (
            "FROM {X}\nUSER 1\nRUN pip install --require-hashes --no-require-hashes -r r\nHEALTHCHECK CMD x /api/health\n",
            "hash checking off",
        ),
        ("FROM {X}\nUSER 1\nHEALTHCHECK CMD curl http://l/api/ready\n", "expected the liveness route"),
        ("FROM {X}\nUSER 1\nHEALTHCHECK CMD curl http://l/\n", "expected the liveness route"),
        ("FROM {X}\nUSER 1\n", "no HEALTHCHECK"),
    ],
)
def test_checker_catches_each_fault(dockerfile: str, message: str | None) -> None:
    problems = ci.check_dockerfile(dockerfile.replace("{X}", PINNED_X).replace("{Y}", PINNED_Y))
    if message is None:
        assert problems == []
    else:
        assert any(message in p for p in problems), problems


ROOT_SPELLINGS = ["0", "00", "000", "0:0", "00:00", "0:10001", "root", "root:root", '"0"']


@pytest.mark.parametrize("user", ROOT_SPELLINGS)
def test_every_spelling_of_root_is_refused_in_the_dockerfile(user: str, tmp_path: Path) -> None:
    """A fixture Dockerfile whose final stage runs as uid 0, spelled any way, fails the check (and the CLI)."""
    dockerfile = f"FROM {PINNED_X}\nUSER {user}\nHEALTHCHECK CMD curl http://l/api/health\n"
    problems = ci.check_dockerfile(dockerfile)
    assert any("runs as root" in p for p in problems), (user, problems)
    path = tmp_path / "Dockerfile"
    path.write_text(dockerfile)
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_image.py"), "--dockerfile", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 1 and "runs as root" in r.stdout, r.stdout


@pytest.mark.parametrize("user", [*ROOT_SPELLINGS, "", "   "])
def test_every_spelling_of_root_is_refused_in_the_image_config(user: str) -> None:
    good = {"User": "10001:10001", "Healthcheck": {"Test": ["CMD", "python", "-c", "urlopen('http://x/api/health')"]}}
    problems = ci.check_image_config({**good, "User": user})
    assert problems and ("runs as root" in problems[0] or "no USER" in problems[0]), (user, problems)


@pytest.mark.parametrize(
    ("user", "uid"),
    [("10001", 10001), ("10001:10001", 10001), ("010001", 10001), ("1", 1), ("app", None), ("", 0), (None, 0)],
)
def test_user_uid_reads_the_user_numerically(user: str | None, uid: int | None) -> None:
    assert ci.user_uid(user) == uid


def test_image_config_checks() -> None:
    good = {"User": "10001:10001", "Healthcheck": {"Test": ["CMD", "python", "-c", "urlopen('http://x/api/health')"]}}
    assert ci.check_image_config(good) == []
    assert ci.check_image_config({**good, "User": ""})
    assert ci.check_image_config({**good, "User": "0"})
    assert ci.check_image_config({**good, "Healthcheck": None})
    assert ci.check_image_config({**good, "Healthcheck": {"Test": ["CMD", "curl", "http://x/api/ready"]}})


def test_cli_exit_codes(tmp_path: Path) -> None:
    script = ROOT / "scripts" / "check_image.py"
    ok = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, check=False)
    assert ok.returncode == 0, ok.stdout
    bad = tmp_path / "Dockerfile"
    bad.write_text("FROM x\nRUN pip install foo\n")
    r = subprocess.run(
        [sys.executable, str(script), "--dockerfile", str(bad)], capture_output=True, text=True, check=False
    )
    assert r.returncode == 1
    assert r.stdout.count("FAIL:") == 4  # unpinned FROM, unhashed pip install, no USER, no HEALTHCHECK


@pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker")
def test_built_image_if_present() -> None:
    """When a built image is around (CI's image job, or a local build), inspect its real config."""
    out = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .Config}}", "kharness:repro1"],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        pytest.skip("no kharness:repro1 image built here")
    assert ci.check_image_config(json.loads(out.stdout)) == []


DIGEST = "@sha256:" + "a" * 64
TAIL = "USER 10001\nHEALTHCHECK CMD curl http://l/api/health\n"


@pytest.mark.parametrize(
    ("dockerfile", "ok"),
    [
        (f"FROM python:3.12-slim{DIGEST}\n", True),
        (f"FROM python{DIGEST} AS base\n", True),
        (f"FROM --platform=linux/amd64 python:3.12{DIGEST}\n", True),
        (f"ARG IMG=python:3.12-slim{DIGEST}\nFROM ${{IMG}} AS b\nFROM ${{IMG}}\n", True),
        (f"ARG IMG=python:3.12-slim{DIGEST}\nFROM $IMG\n", True),
        (f"FROM python{DIGEST} AS builder\nFROM builder\n", True),  # an earlier stage, not an image
        ("FROM scratch\n", True),
        ("FROM python:3.12-slim\n", False),  # a tag only
        ("FROM python\n", False),
        ("FROM python@sha256:abc\n", False),  # not a full digest
        (f"FROM python:3.12{DIGEST.upper()}\n", False),
        ("ARG IMG=python:3.12-slim\nFROM ${IMG}\n", False),  # the ARG default is a tag
        ("FROM ${IMG}\n", False),  # no default: nothing pinned
        (f"FROM python{DIGEST} AS b\nFROM node:20\n", False),  # every FROM, not just the first
        (f"FROM python{DIGEST}\nARG IMG=x{DIGEST}\nFROM ${{IMG}}\n", False),  # an ARG after FROM is not global
    ],
)
def test_every_from_must_be_pinned_by_digest(dockerfile: str, ok: bool) -> None:
    problems = [p for p in ci.check_dockerfile(dockerfile + TAIL) if "pinned by @sha256" in p]
    assert (problems == []) is ok, problems


def test_shipped_dockerfile_pins_every_from() -> None:
    assert ci.from_problems(DOCKERFILE) == []
    unpinned = DOCKERFILE.replace("@sha256:", "#sha256-removed:")
    assert ci.from_problems(unpinned), "removing the digest must fail the check"


def test_probe_report_checks() -> None:
    clean = {"site": ["/usr/local/lib/python3.12/site-packages"], "found": [], "on_path": []}
    assert ci.probe_problems(clean) == []
    pip_left = dict(clean, found=["/usr/local/lib/python3.12/site-packages/pip"])
    assert any("pip" in p for p in ci.probe_problems(pip_left))
    st = dict(clean, found=["/usr/local/lib/python3.12/site-packages/setuptools-70.0.0.dist-info"])
    assert any("setuptools" in p for p in ci.probe_problems(st))
    assert ci.probe_problems(dict(clean, on_path=["/usr/local/bin/pip3"]))
    assert ci.probe_problems({"site": [], "found": [], "on_path": []})  # nothing inspected is not a pass


def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


def _build(tmp_path: Path, dockerfile: str, tag: str) -> bool:
    (tmp_path / "Dockerfile").write_text(dockerfile)
    r = subprocess.run(["docker", "build", "-q", "-t", tag, str(tmp_path)], capture_output=True, text=True, check=False)
    return r.returncode == 0


@pytest.mark.skipif(not _docker_ok(), reason="needs a docker daemon")
def test_image_contents_probe_on_real_images(tmp_path: Path) -> None:
    """The probe runs in the image: a base python image (pip inside) fails, the same image with pip removed passes."""
    base = next(a for w, a in ci.instructions(DOCKERFILE) if w == "ARG" and a.startswith("PYTHON_IMAGE=")).split(
        "=", 1
    )[1]
    if subprocess.run(["docker", "image", "inspect", base], capture_output=True, check=False).returncode != 0:
        pytest.skip("base image not present locally (no registry pull in tests)")
    with_pip = "kharness-checker-test:with-pip"
    without = "kharness-checker-test:without-pip"
    try:
        assert _build(tmp_path, f"FROM {base}\n", with_pip)
        problems = ci.check_image_contents(with_pip)
        assert any("site-packages" in p and "pip" in p for p in problems), problems
        cleaned = f"FROM {base}\nRUN python -m pip uninstall --yes pip setuptools wheel; rm -f /usr/local/bin/pip*\n"
        assert _build(tmp_path, cleaned, without)
        assert ci.check_image_contents(without) == []
    finally:
        subprocess.run(["docker", "rmi", "-f", with_pip, without], capture_output=True, check=False)


@pytest.mark.skipif(not _docker_ok(), reason="needs a docker daemon")
def test_built_image_holds_no_packaging_tool() -> None:
    """When CI's image (kharness:repro1) is around, it passes the full --image check, contents included."""
    if subprocess.run(["docker", "image", "inspect", "kharness:repro1"], capture_output=True, check=False).returncode:
        pytest.skip("no kharness:repro1 image built here")
    assert ci.check_image_contents("kharness:repro1") == []
