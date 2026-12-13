"""scripts/check_image.py's Dockerfile parser (instructions, heredocs, stages) and its data-staging check."""

from __future__ import annotations

from pathlib import Path

import pytest

from .test_dockerfile import ci

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = (ROOT / "Dockerfile").read_text()
PIN = "python@sha256:" + "a" * 64


def ins(keyword: str, args: str, line: int, heredocs: tuple[str, ...] = ()) -> object:
    return ci.Instruction(keyword, args, heredocs, line)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "# syntax\nFROM x AS b\n\nrun echo a \\\n# inside\n  && echo b\nUSER 1\n",
            [ins("FROM", "x AS b", 2), ins("RUN", "echo a  && echo b", 4), ins("USER", "1", 7)],
        ),
        (
            "FROM x\nRUN <<EOF\nUSER 0\nFROM y\nEOF\nCOPY <<-A <<B /d/\n\tone\n\tA\ntwo\nB\nUSER 2\n",
            [
                ins("FROM", "x", 1),
                ins("RUN", "<<EOF", 2, ("USER 0\nFROM y",)),
                ins("COPY", "<<-A <<B /d/", 6, ("one", "two")),
                ins("USER", "2", 11),
            ],
        ),
        (
            'FROM x\nRUN ["sh", "-c", "echo <<EOF"]\nHEALTHCHECK CMD curl /api/health \\\n\n',
            [
                ins("FROM", "x", 1),
                ins("RUN", '["sh", "-c", "echo <<EOF"]', 2),
                ins("HEALTHCHECK", "CMD curl /api/health", 3),
            ],
        ),
    ],
)
def test_parse_dockerfile_reads_instructions_lines_and_heredocs(text: str, expected: list[object]) -> None:
    assert ci.parse_dockerfile(text) == expected


def test_split_stages_names_each_stage_and_its_instructions() -> None:
    stages = ci.split_stages(
        ci.parse_dockerfile("ARG A=1\nFROM a AS Build\nRUN x\nFROM build\nUSER 1\nFROM --platform=p c\n")
    )
    assert [(s.image, s.alias, [i.keyword for i in s.instructions]) for s in stages] == [
        ("a", "build", ["RUN"]),
        ("build", None, ["USER"]),
        ("c", None, []),
    ]


def test_the_repository_dockerfile_keeps_example_data_out_by_default() -> None:
    stages = ci.split_stages(ci.parse_dockerfile(DOCKERFILE))
    assert ci.data_problems(stages) == []
    runtime = stages[-1].instructions
    assert not [i for i in runtime if i.keyword in ("COPY", "ADD") and "example" in i.args and "--from=" not in i.args]
    builder_args = [i.args for i in stages[0].instructions if i.keyword == "ARG"]
    assert "EXAMPLE_DATA=exclude" in builder_args


TAIL = "USER 10001\nHEALTHCHECK CMD curl http://l/api/health\n"


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (f"FROM {PIN}\nCOPY example ./example\n{TAIL}", "runtime stage copies data directory 'example'"),
        (f"FROM {PIN}\nCOPY ./example/data /app/data\n{TAIL}", "runtime stage copies data directory './example/data'"),
        (f"FROM {PIN} AS b\nCOPY example /e\nFROM {PIN}\n{TAIL}", "does not declare ARG EXAMPLE_DATA=exclude"),
        (f"FROM {PIN} AS b\nARG EXAMPLE_DATA=include\nCOPY example /e\nFROM {PIN}\n{TAIL}", "found ['include']"),
    ],
)
def test_the_check_refuses_data_baked_into_the_image(text: str, problem: str) -> None:
    found = ci.check_dockerfile(text)
    assert any(problem in p for p in found), found


@pytest.mark.parametrize(
    "text",
    [
        f"FROM {PIN} AS b\nARG EXAMPLE_DATA=exclude\nCOPY example /e\nFROM {PIN}\nCOPY --from=b /d/ /app/\n{TAIL}",
        f"FROM {PIN}\nCOPY deploy ./deploy\n{TAIL}",
    ],
)
def test_the_check_accepts_opt_in_staging_and_code_only_images(text: str) -> None:
    assert ci.check_dockerfile(text) == []


def test_check_image_is_type_checked() -> None:
    import tomllib

    files = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]["files"]
    assert "scripts/check_image.py" in files
