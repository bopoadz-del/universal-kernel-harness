#!/usr/bin/env python3
"""Check the Dockerfile (and, with --image, the built image) for faults no other gate catches:

1. the service must run as a non-root user: the final stage's USER, and the built image's Config.User, must be a
   numeric uid that is not 0 read as a number ("0", "00", "000", "0:0", "00:00" and "root" are all root; an empty
   or missing user is root; any other name could map to root and is refused),
2. every `pip install` must check hashes (--require-hashes; nothing may turn hash checking off: --no-require-hashes,
   or PIP_REQUIRE_HASHES set to 0/false/no/off in RUN, ARG or ENV, the legacy `ENV PIP_REQUIRE_HASHES 0` too), in
   every stage and every spelling: pip found by its executable's base name (pip, pip3, pip3.12, /usr/local/bin/pip)
   or as `python -m pip`, with any options before the `install` subcommand (`pip --no-cache-dir install`), in
   shell-form RUN, exec-form RUN (a JSON array), heredoc RUN bodies (`RUN <<EOF`, `<<-EOF`, `<< EOF`, `<<'EOF'`,
   `<<\\EOF`, `RUN bash <<'EOF'`, several heredocs; read as scripts); inside a script it follows the command string
   of any shell (sh, bash, dash, ash, ..., full paths too) whose options include c, combined or separate (`sh -c`,
   `sh -e -c`, `sh -ec`, `bash -lc`, `bash --rcfile F -c`, `sh -c -- 'script'`), a here-string fed to a shell
   (`bash <<< 'script'`), `eval "script"`, and the text echo/printf pipe into a shell reading its script from stdin
   (`echo '...' | sh`). The Dockerfile is read as Docker reads it: a line continuation joins across blank and
   comment lines, and no heredoc body line (RUN, COPY or ADD) is ever an instruction,
3. the HEALTHCHECK must probe the real liveness route (the path of the API's liveness endpoint, /api/health),
4. every FROM must name its image by digest (image@sha256:<64 hex>), after ARG defaults are substituted;
   a FROM that names an earlier build stage is not an image and needs none,
5. data stays out of the runtime image by default: the final stage may not COPY or ADD a data directory (DATA_DIRS)
   from the build context, and a stage that stages one must declare ARG EXAMPLE_DATA with the default "exclude"
   (the image gets the data only from a build that passes --build-arg EXAMPLE_DATA=include),
6. (--image) the built image must hold no packaging tool: pip, setuptools and wheel are absent from every
   site-packages directory of the runtime interpreter (checked by running the image's own python, as root,
   with `docker run --entrypoint python`), and no pip executable is on its PATH.

Usage: python scripts/check_image.py [--dockerfile Dockerfile] [--image NAME]
Exits 1 and prints one line per problem when a check fails. Standard library only, so CI can run it anywhere.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LIVENESS_PATH = "/api/health"  # tests/test_dockerfile.py checks this is the API's real liveness route
ROOT_USERS = {"root"}  # user names that are uid 0; numeric uids are read as numbers
DIGEST_REF = re.compile(r"@sha256:[0-9a-f]{64}$")
# build-context directories that hold data, not code: in the runtime image only behind the opt-in build argument
DATA_DIRS = ("example",)
DATA_ARG = "EXAMPLE_DATA"
DATA_ARG_DEFAULT = "exclude"
PACKAGING_TOOLS = ("pip", "setuptools", "wheel")  # setuptools also ships pkg_resources and _distutils_hack
_ARG_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?[-+][^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_HASH_OFF = re.compile(r"--no-require-hashes|PIP_REQUIRE_HASHES\s*=\s*[\"']?(0|false|no|off)\b", re.IGNORECASE)
# the legacy ENV form `ENV PIP_REQUIRE_HASHES 0` (one key, the rest of the line is its value)
_ENV_LEGACY_HASH_OFF = re.compile(r"^PIP_REQUIRE_HASHES\s+[\"']?(0|false|no|off)\b", re.IGNORECASE)


# a heredoc marker: `<<EOF`, `<<-EOF`, `<< EOF`, `<<'EOF'`, `<<"EOF"`, `<<\EOF` (a backslash quotes the word too)
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(?:\\([A-Za-z_][A-Za-z0-9_.-]*)|([\"']?)([A-Za-z_][A-Za-z0-9_.-]*)\3)")
_HEREDOC_INSTRUCTIONS = frozenset({"RUN", "COPY", "ADD"})


def heredoc_markers(line: str) -> list[tuple[str, bool]]:
    """(terminator word, tabs stripped) for each heredoc an instruction line opens (`<<EOF`, `<<-EOF`, `<<'EOF'`).

    Only markers outside quotes count (`echo "a<<b"` opens none), and an exec-form (JSON array) line opens none.
    """
    rest = _strip_run_flags(line)
    if rest.startswith("[") and _exec_argv(rest) is not None:
        return []
    found: list[tuple[str, bool]] = []
    quote = ""
    i = 0
    while i < len(line):
        c = line[i]
        if quote:
            if c == "\\" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
        elif c == "\\":
            i += 2
        elif c in "'\"":
            quote = c
            i += 1
        elif (m := _HEREDOC.match(line, i)) is not None and (i == 0 or line[i - 1] != "<"):
            found.append((m.group(2) or m.group(4), m.group(1) == "-"))
            i = m.end()
        else:
            i += 1
    return found


@dataclass(frozen=True)
class Instruction:
    """One Dockerfile instruction as Docker reads it: the keyword (upper case), its arguments with line continuations
    joined, the bodies of the heredocs it opens (RUN, COPY, ADD), and the line it starts on (1-based)."""

    keyword: str
    args: str
    heredocs: tuple[str, ...] = ()
    line: int = 0


@dataclass(frozen=True)
class Stage:
    """A build stage: its FROM arguments' image, its alias (lower case, if it has one) and its instructions."""

    image: str
    alias: str | None
    instructions: tuple[Instruction, ...]


def parse_dockerfile(text: str) -> list[Instruction]:
    """The instructions of a Dockerfile, read the way Docker reads it.

    Blank and comment lines are skipped, also inside a line continuation (Docker keeps joining across them). A RUN,
    COPY or ADD line that opens heredocs (`RUN <<EOF`, `RUN <<-EOF`, `RUN bash <<'EOF'`, several on one line) takes
    the following lines, up to each terminator in turn, as the bodies of those heredocs, in order: they are never
    instructions of their own.
    """
    lines = text.splitlines()
    out: list[Instruction] = []
    i = 0
    while i < len(lines):
        first = i
        joined = ""
        while i < len(lines):
            line = lines[i].strip()
            i += 1
            if not line or line.startswith("#"):
                if joined:
                    continue
                first = i
                continue
            if line.endswith("\\"):
                joined += line[:-1] + " "
                continue
            joined += line
            break
        if not joined.strip():
            break
        word, *tail = re.split(r"[ \t]+", joined.strip(), maxsplit=1)
        keyword, rest = word.upper(), (tail[0] if tail else "").strip()
        bodies: list[str] = []
        if keyword in _HEREDOC_INSTRUCTIONS:
            for name, strip_tabs in heredoc_markers(rest):
                body: list[str] = []
                while i < len(lines):
                    seen = lines[i].lstrip("\t") if strip_tabs else lines[i]
                    i += 1
                    if seen.rstrip() == name:
                        break
                    body.append(seen)
                bodies.append("\n".join(body))
        out.append(Instruction(keyword, rest, tuple(bodies), first + 1))
    return out


def split_stages(parsed: Sequence[Instruction]) -> list[Stage]:
    """The build stages, in order: each FROM starts one (instructions before the first FROM belong to none)."""
    stages: list[Stage] = []
    current: list[Instruction] = []
    image, alias = "", None
    for ins in parsed:
        if ins.keyword == "FROM":
            if stages or current or image:
                stages.append(Stage(image, alias, tuple(current)))
            tokens = [t for t in ins.args.split() if not t.startswith("--")]
            image = tokens[0] if tokens else ""
            alias = tokens[2].lower() if len(tokens) >= 3 and tokens[1].lower() == "as" else None
            current = []
        elif image:
            current.append(ins)
    if image:
        stages.append(Stage(image, alias, tuple(current)))
    return stages


def instructions(text: str) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) pairs, with line continuations joined, comments and heredoc bodies dropped."""
    return [(ins.keyword, ins.args) for ins in parse_dockerfile(text)]


def user_uid(user: str | None) -> int | None:
    """The uid a USER value (Dockerfile USER, or an image's Config.User) runs as; None when it cannot be told.

    Empty (no USER) is root, uid 0. The user part is read numerically: "0", "00", "000", "0:0" and "00:00" are all
    uid 0. A name is resolved only when it is root (uid 0); any other name could map to any uid, so it is None.
    """
    if user is None or not user.strip():
        return 0
    name = user.strip().strip("\"'").split(":", 1)[0].strip()
    if name.isascii() and name.isdigit():
        return int(name)
    if name in ROOT_USERS:
        return 0
    return None


def _user_problem(user: str | None, where: str) -> str | None:
    if user is None or not user.strip():
        return f"{where}: no USER, so the container runs as root"
    uid = user_uid(user)
    if uid == 0:
        return f"{where}: USER {user} runs as root (uid 0)"
    if uid is None:
        return f"{where}: USER {user} is not a numeric uid (a name can map to root)"
    return None


def _health_paths(cmd: str) -> list[str]:
    return re.findall(r"/api/[A-Za-z0-9_/-]+", cmd)


def _expand(value: str, args: dict[str, str]) -> str:
    """Substitute ${NAME}, ${NAME:-default} and $NAME from ARG defaults (an unknown name expands to "")."""

    def sub(m: re.Match[str]) -> str:
        name = m.group(1) or m.group(2)
        if name in args:
            return args[name]
        default = re.match(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}", m.group(0))
        return default.group(1) if default else ""

    return _ARG_REF.sub(sub, value)


def from_problems(text: str) -> list[str]:
    """Every FROM must pin its image by @sha256 digest (ARG defaults declared before the first FROM substituted)."""
    problems: list[str] = []
    global_args: dict[str, str] = {}
    stages: set[str] = set()
    seen_from = False
    for word, args in instructions(text):
        if word == "ARG" and not seen_from:
            for decl in shlex.split(args):
                name, sep, default = decl.partition("=")
                global_args[name] = default if sep else global_args.get(name, "")
        elif word == "FROM":
            seen_from = True
            tokens = [t for t in args.split() if not t.startswith("--")]
            if not tokens:
                problems.append("FROM names no image")
                continue
            image = _expand(tokens[0], global_args)
            alias = tokens[2].lower() if len(tokens) >= 3 and tokens[1].lower() == "as" else None
            if image.lower() in stages or image == "scratch":
                pass  # an earlier stage of this build, or the empty image: nothing to pin
            elif not DIGEST_REF.search(image):
                problems.append(f"FROM {tokens[0]} (= {image or 'nothing'}) is not pinned by @sha256 digest")
            if alias:
                stages.add(alias)
    return problems


_PIP_EXE = re.compile(r"^pip(?:\d+(?:\.\d+)*)?$")  # pip, pip3, pip3.12 (by base name: /usr/local/bin/pip too)
_SHELLS = re.compile(r"^(?:sh|bash|dash|ash|zsh|ksh|mksh|posh|yash)$")
# pip's general options that take a value as the next word (`pip --cache-dir /x install ...`); `--opt=value` and
# flags need no entry. An unknown option before the subcommand is skipped as a flag.
_PIP_VALUE_OPTIONS = frozenset(
    {
        "--python",
        "--log",
        "--log-file",
        "--proxy",
        "--retries",
        "--timeout",
        "--exists-action",
        "--trusted-host",
        "--cert",
        "--client-cert",
        "--cache-dir",
        "--use-feature",
        "--use-deprecated",
        "--keyring-provider",
        "--resume-retries",
    }
)
_SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")", ";;", "\n"})


def _base(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _shell_segments(script: str) -> list[tuple[list[str], str]]:
    """The simple commands of a shell script, each with the operator that follows it ("" at the end): the words
    split at ;, &&, ||, |, |&, & and newlines."""
    script = re.sub(r"\\\r?\n", " ", script)  # a backslash-newline continues the line
    lex = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        words = list(lex)
    except ValueError:  # an unbalanced quote: fall back to plain words, still split at the operators
        words = re.sub(r"(&&|\|\||\|&|;|\||&)", r" \1 ", script.replace("\n", " ; ")).split()
    segments: list[tuple[list[str], str]] = []
    current: list[str] = []
    for w in words:
        if w in _SHELL_OPERATORS or set(w) <= set("&|;()"):
            if current:
                segments.append((current, w))
            current = []
        else:
            current.append(w)
    if current:
        segments.append((current, ""))
    return segments


def _shell_commands(script: str) -> list[list[str]]:
    """The simple commands of a shell script, as word lists split at ;, &&, ||, |, & and newlines."""
    return [cmd for cmd, _ in _shell_segments(script)]


def _pip_subcommand(args: list[str]) -> tuple[str | None, list[str]]:
    """pip's subcommand and the words after it, skipping the general options written before it."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            i += 1
            break
        if a.startswith("-"):
            i += 2 if (a in _PIP_VALUE_OPTIONS and "=" not in a) else 1
            continue
        return a, args[i + 1 :]
    return None, []


def _pip_calls(argv: list[str]) -> list[tuple[str | None, list[str]]]:
    """Every pip invocation in one command's words: (subcommand, all pip arguments)."""
    calls: list[tuple[str | None, list[str]]] = []
    for i, w in enumerate(argv):
        pip_args: list[str] | None = None
        if _PIP_EXE.match(_base(w)) and not (i > 0 and argv[i - 1] == "-m"):
            pip_args = argv[i + 1 :]
        elif w == "-m" and i + 1 < len(argv) and _PIP_EXE.match(argv[i + 1]):
            pip_args = argv[i + 2 :]
        elif re.fullmatch(r"-m(pip(?:\d+(?:\.\d+)*)?)", w):
            pip_args = argv[i + 1 :]
        if pip_args is not None:
            sub, _ = _pip_subcommand(pip_args)
            calls.append((sub, pip_args))
    return calls


# shell options that take the next word as their value: -o/+o option names, bash's -O/+O shopt names, and bash's
# long options --rcfile/--init-file
_SHELL_VALUE_LONG = frozenset({"--rcfile", "--init-file"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_REDIRECT_OP = re.compile(r"&?[<>][<>&|]*")  # a redirection operator: <, >, >>, >&, &>, <<<, >|, ...
_MAX_DEPTH = 5  # how deep scripts inside scripts are followed


def _shell_options(argv: list[str], i: int) -> tuple[bool, bool, int]:
    """For the shell at argv[i]: (options include c, options include s, index of the first operand).

    Options come in any order before the first operand: `-c`, `-ec`, `-lc`, `-e -c`, `+x -c`, `-o pipefail`,
    `--rcfile FILE`; `--` or `-` ends them.
    """
    has_c = has_s = False
    j = i + 1
    while j < len(argv):
        w = argv[j]
        if w in ("--", "-"):
            j += 1
            break
        if w.startswith("--"):
            j += 2 if w in _SHELL_VALUE_LONG else 1
            continue
        if len(w) > 1 and w[0] in "-+" and w[1:].isalpha():
            letters = w[1:]
            has_c = has_c or (w[0] == "-" and "c" in letters)
            has_s = has_s or (w[0] == "-" and "s" in letters)
            j += 1 + letters.count("o") + letters.count("O")  # each o/O takes the next word as its value
            continue
        break
    return has_c, has_s, j


def _shell_script(argv: list[str], i: int) -> str | None:
    """The command string of the shell at argv[i] when its options include c (`-c`, `-ec`, `-lc`, `-e -c`, `+x -c`),
    in any order before the first operand; None when the shell is not given one (it runs a file or reads stdin)."""
    has_c, _, j = _shell_options(argv, i)
    if has_c and j < len(argv):
        return argv[j]
    return None


def _without_redirections(argv: list[str]) -> list[str]:
    """The words of a command with its redirections (`2>&1`, `> log`, `&> log`, `< in`, `<<< text`) and their targets
    dropped. The lexer splits an operator from its fd number and its target (`2>&1` is `2`, `>&`, `1`)."""
    out: list[str] = []
    k = 0
    while k < len(argv):
        w = argv[k]
        if w.isdigit() and k + 1 < len(argv) and _REDIRECT_OP.fullmatch(argv[k + 1]):
            k += 1  # the fd number of `2>...`
        elif _REDIRECT_OP.fullmatch(w):
            k += 2  # the operator and its target
        elif _REDIRECT_OP.match(w):
            k += 1  # an operator written together with its target (`>log`, in exec-form words)
        else:
            out.append(w)
            k += 1
    return out


def _command_word(argv: list[str]) -> int | None:
    """Index of the command a simple command runs, past leading VAR=value assignments; None when there is none."""
    for k, w in enumerate(argv):
        if not _ASSIGNMENT.match(w):
            return k
    return None


def _reads_script_from_stdin(argv: list[str]) -> bool:
    """True when the command is a shell that reads its script from standard input (`sh`, `bash -e`, `sh -s`)."""
    words = _without_redirections(argv)
    for i, w in enumerate(words):
        if _SHELLS.match(_base(w)):
            has_c, has_s, j = _shell_options(words, i)
            return not has_c and (has_s or j >= len(words))
    return False


def _printed_text(argv: list[str]) -> str | None:
    """What `echo ...` or `printf ...` writes to its standard output (escapes such as \\n read as newlines), or
    None for any other command."""
    k = _command_word(argv)
    if k is None:
        return None
    name = _base(argv[k])
    args = _without_redirections(argv[k + 1 :])
    if name == "echo":
        while args and re.fullmatch(r"-[neE]+", args[0]):
            args = args[1:]
    elif name == "printf":
        if args and args[0] == "--":
            args = args[1:]
    else:
        return None
    return " ".join(args).replace("\\n", "\n").replace("\\t", "\t")


def _script_installs(script: str, depth: int = 0) -> list[tuple[str, bool]]:
    """(command shown, hash-checked) for every `pip install` a shell script runs, also text it pipes into a shell
    (`echo "pip install x" | sh`)."""
    out: list[tuple[str, bool]] = []
    segments = _shell_segments(script)
    for k, (cmd, op) in enumerate(segments):
        out += _command_installs(cmd, depth)
        if op in ("|", "|&") and k + 1 < len(segments) and depth < _MAX_DEPTH:
            piped = _printed_text(cmd)
            if piped is not None and _reads_script_from_stdin(segments[k + 1][0]):
                out += _script_installs(piped, depth + 1)
    return out


def _command_installs(argv: list[str], depth: int = 0) -> list[tuple[str, bool]]:
    """(command shown, hash-checked) for every `pip install` in one command, following into the script of every
    shell given a command string (`sh -c "script"`, `bash -lc "script"`, `/bin/sh -e -c "script"`) or a here-string
    (`bash <<< "script"`), and of `eval "script"`."""
    out: list[tuple[str, bool]] = []
    if depth < _MAX_DEPTH:
        k = _command_word(argv)
        if k is not None and argv[k] == "eval":
            return _script_installs(" ".join(argv[k + 1 :]), depth + 1)
        for i, w in enumerate(argv):
            if _SHELLS.match(_base(w)):
                script = _shell_script(argv, i)
                if script is None and "<<<" in argv[i + 1 : -1]:
                    script = argv[argv.index("<<<", i + 1) + 1]  # a here-string is the script on stdin
                if script is not None:
                    return _script_installs(script, depth + 1)
    for sub, pip_args in _pip_calls(argv):
        if sub == "install":
            out.append((" ".join(argv), "--require-hashes" in pip_args))
    return out


def unhashed_pip_installs(run_args: str, heredocs: Sequence[str] = ()) -> list[str]:
    """Every `pip install` in a RUN instruction's arguments (and its heredoc bodies) without --require-hashes.

    Shell form is read as a script: split into its commands, with every shell started with a command string
    (`sh -c`, `sh -ec`, `bash -lc`, `/bin/sh -e -c`, `sh -c -- 'script'`, ...) or a here-string (`bash <<< 'script'`)
    and every `eval "script"` followed into that script, and the text `echo`/`printf` pipe into a shell reading its
    stdin (`echo "pip install x" | sh`) read as a script too; heredoc bodies are read as scripts; exec form (a JSON
    array, after any RUN flags such as --mount) is read as the command's own words. pip is matched by the base name
    of the executable (pip, pip3, pip3.12, a full path) or as `python -m pip`, and options written before the
    subcommand are skipped.
    """
    rest = _strip_run_flags(run_args)
    argv = _exec_argv(rest) if rest.startswith("[") else None
    # exec form: the array is the command's own words; anything else (also text that is not a JSON array of
    # strings) Docker runs with the shell
    found_all = _command_installs(argv) if argv is not None else _script_installs(rest)
    # a heredoc's body is a script: the default shell runs it (`RUN <<EOF`), or the command it is fed to reads it
    # (`RUN bash <<'EOF'`); either way every pip install in it is checked
    for body in heredocs:
        found_all += _script_installs(body)
    return [shown for shown, hashed in found_all if not hashed]


def _strip_run_flags(run_args: str) -> str:
    rest = run_args.strip()
    while rest.startswith("--"):  # RUN flags: --mount=..., --network=..., --security=...
        _, _, rest = rest.partition(" ")
        rest = rest.strip()
    return rest


def _exec_argv(rest: str) -> list[str] | None:
    """The words of an exec-form RUN (a JSON array of strings), or None when it is not one."""
    try:
        argv = json.loads(rest)
    except ValueError:
        return None
    if isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv):
        return argv
    return None


def check_dockerfile(text: str) -> list[str]:
    problems: list[str] = from_problems(text)
    final_user: str | None = None
    healthchecks: list[str] = []
    parsed = parse_dockerfile(text)
    for ins in parsed:
        word, args, heredocs = ins.keyword, ins.args, ins.heredocs
        if word == "FROM":
            final_user = None  # a new stage starts as root again
            healthchecks = []
        elif word == "USER":
            final_user = args
        elif word == "HEALTHCHECK":
            healthchecks.append(args)
        elif word in ("RUN", "ENV", "ARG") and (
            (off := _HASH_OFF.search("\n".join([args, *heredocs])))
            or (word == "ENV" and (off := _ENV_LEGACY_HASH_OFF.match(args)))
        ):
            problems.append(f"{word} turns pip hash checking off: {off.group(0)} in {args[:80]}")
        if word == "RUN":
            problems += [
                f"pip install without --require-hashes: {cmd[:100]}" for cmd in unhashed_pip_installs(args, heredocs)
            ]
    if (p := _user_problem(final_user, "Dockerfile final stage")) is not None:
        problems.append(p)
    if not healthchecks:
        problems.append("Dockerfile final stage has no HEALTHCHECK")
    problems += data_problems(split_stages(parsed))
    for hc in healthchecks:
        paths = _health_paths(hc)
        if paths != [LIVENESS_PATH]:
            problems.append(
                f"HEALTHCHECK probes {paths or 'no API route'}, expected the liveness route {LIVENESS_PATH}"
            )
    return problems


def _copy_sources(ins: Instruction) -> list[str] | None:
    """The build-context sources of a COPY or ADD (None when it copies from a stage or image with --from)."""
    words = shlex.split(ins.args)
    if any(w.startswith("--from=") for w in words):
        return None
    paths = [w for w in words if not w.startswith("--")]
    if paths[:1] and paths[0].startswith("["):
        paths = json.loads(ins.args[ins.args.index("[") :])
    return paths[:-1]


def _data_sources(ins: Instruction) -> list[str]:
    """The data directories (DATA_DIRS) a COPY or ADD takes from the build context."""
    if ins.keyword not in ("COPY", "ADD"):
        return []
    sources = _copy_sources(ins) or []
    return [src for src in sources if src.strip("./").split("/", 1)[0] in DATA_DIRS]


def data_problems(stages: Sequence[Stage]) -> list[str]:
    """Data directories (DATA_DIRS) reach the runtime image only through the opt-in build argument.

    The final stage may not COPY or ADD a data directory from the build context. A stage that does (to stage the data
    for the runtime image) must declare ARG DATA_ARG whose default (DATA_ARG_DEFAULT) stages nothing.
    """
    problems: list[str] = []
    for n, stage in enumerate(stages):
        copied = [(ins, src) for ins in stage.instructions for src in _data_sources(ins)]
        if not copied:
            continue
        if n == len(stages) - 1:
            problems += [
                f"line {ins.line}: the runtime stage copies data directory {src!r} from the build context; "
                f"stage it behind ARG {DATA_ARG} (default {DATA_ARG_DEFAULT}) instead"
                for ins, src in copied
            ]
            continue
        defaults = [
            default if sep else ""
            for ins in stage.instructions
            if ins.keyword == "ARG"
            for name, sep, default in (d.partition("=") for d in shlex.split(ins.args))
            if name == DATA_ARG
        ]
        if defaults != [DATA_ARG_DEFAULT]:
            problems.append(
                f"line {copied[0][0].line}: stage {stage.alias or n} copies data directory {copied[0][1]!r} but does "
                f"not declare ARG {DATA_ARG}={DATA_ARG_DEFAULT} once (found {defaults})"
            )
    return problems


def check_image_config(config: dict[str, Any]) -> list[str]:
    """Checks on `docker image inspect` output (the image's .Config)."""
    problems = []
    if (p := _user_problem(str(config.get("User") or ""), "image")) is not None:
        problems.append(p)
    test = (config.get("Healthcheck") or {}).get("Test") or []
    paths = _health_paths(" ".join(test))
    if paths != [LIVENESS_PATH]:
        problems.append(f"image HEALTHCHECK probes {paths or 'nothing'}, expected {LIVENESS_PATH}")
    return problems


# Run inside the image by its own interpreter: prints JSON {"site": [...], "found": [...], "on_path": [...]}.
_PROBE = """
import json, os, shutil, site, sys, sysconfig
dirs = set(site.getsitepackages() if hasattr(site, "getsitepackages") else [])
dirs.update(p for p in (sysconfig.get_paths().get("purelib"), sysconfig.get_paths().get("platlib")) if p)
dirs.update(p for p in sys.path if p.endswith(("site-packages", "dist-packages")))
found = []
for d in sorted(dirs):
    try:
        names = os.listdir(d)
    except OSError:
        continue
    for n in names:
        base = n.split("-")[0].split(".")[0].lower()
        if base in TOOLS or base in ("pkg_resources", "_distutils_hack", "distutils"):
            found.append(os.path.join(d, n))
on_path = [shutil.which(t) for t in ("pip", "pip3", "wheel") if shutil.which(t)]
print(json.dumps({"site": sorted(dirs), "found": sorted(found), "on_path": on_path}))
"""


def probe_problems(report: dict[str, Any]) -> list[str]:
    """Problems in the probe's report: any packaging tool left in site-packages or on PATH."""
    problems = []
    if not report.get("site"):
        problems.append("image probe found no site-packages directory to inspect")
    for path in report.get("found") or []:
        problems.append(f"image holds a packaging tool in its runtime site-packages: {path}")
    for path in report.get("on_path") or []:
        problems.append(f"image has a packaging tool on PATH: {path}")
    return problems


def check_image_contents(image: str) -> list[str]:
    """Run the image's own python (as root, so nothing is hidden by permissions) and list its packaging tools."""
    code = f"TOOLS = {PACKAGING_TOOLS!r}\n" + _PROBE
    out = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "python", image, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        return [f"could not inspect the contents of {image}: {out.stderr.strip()[:300]}"]
    try:
        report = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [f"image probe printed no report: {out.stdout[:200]!r}"]
    return probe_problems(report)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dockerfile", default=str(Path(__file__).resolve().parents[1] / "Dockerfile"))
    ap.add_argument("--image", help="also inspect this built image")
    args = ap.parse_args(argv)
    problems = check_dockerfile(Path(args.dockerfile).read_text(encoding="utf-8"))
    if args.image:
        out = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config}}", args.image],
            capture_output=True,
            text=True,
            check=False,
        )
        if out.returncode != 0:
            problems.append(f"docker image inspect {args.image} failed: {out.stderr.strip()}")
        else:
            problems += check_image_config(json.loads(out.stdout))
            problems += check_image_contents(args.image)
    for p in problems:
        print("FAIL:", p)
    if not problems:
        print(
            "OK: digest-pinned base images, non-root user, hash-checked pip installs, liveness healthcheck,"
            " data only behind the opt-in build argument"
            + (" (image too: config, and no pip/setuptools/wheel inside)" if args.image else "")
        )
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
