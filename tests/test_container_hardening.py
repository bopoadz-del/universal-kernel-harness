"""The deployed container runs with a read-only root filesystem and no Linux capability, in the CloudFormation task
definition and in CI's container run; the only writable paths are the mounted state and scratch directories."""

from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]


class _CfnLoader(yaml.SafeLoader):
    """Reads CloudFormation short-form tags (!Ref, !If, !Sub, ...) as plain values."""


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        return {suffix: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {suffix: loader.construct_sequence(node, deep=True)}
    return {suffix: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _tag)


def _task_definition(text: str) -> dict[str, Any]:
    doc = yaml.load(text, Loader=_CfnLoader)  # noqa: S506 - a SafeLoader subclass
    (td,) = [r for r in doc["Resources"].values() if r["Type"] == "AWS::ECS::TaskDefinition"]
    return td["Properties"]


def _problems(text: str) -> list[str]:
    props = _task_definition(text)
    volumes = {v["Name"] for v in props.get("Volumes", [])}
    out = []
    for c in props["ContainerDefinitions"]:
        if c.get("ReadonlyRootFilesystem") is not True:
            out.append(f"{c['Name']}: root filesystem is writable")
        if c.get("LinuxParameters", {}).get("Capabilities", {}).get("Drop") != ["ALL"]:
            out.append(f"{c['Name']}: Linux capabilities are not all dropped")
        if c.get("LinuxParameters", {}).get("Capabilities", {}).get("Add"):
            out.append(f"{c['Name']}: adds Linux capabilities")
        mounts = {m["ContainerPath"]: m["SourceVolume"] for m in c.get("MountPoints", [])}
        for path in ("/tmp", "/var/lib/kharness"):
            if mounts.get(path) not in volumes:
                out.append(f"{c['Name']}: {path} is not a mounted volume")
    return out


TEMPLATE = (ROOT / "deploy" / "cloudformation.yaml").read_text()


def test_the_task_definition_is_read_only_with_every_capability_dropped():
    assert _problems(TEMPLATE) == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (("          ReadonlyRootFilesystem: true\n", ""), "root filesystem is writable"),
        (("          ReadonlyRootFilesystem: true\n", "          ReadonlyRootFilesystem: false\n"), "writable"),
        (("              Drop: [ALL]\n", "              Drop: [NET_RAW]\n"), "not all dropped"),
        (("              Drop: [ALL]\n", "              Drop: [ALL]\n              Add: [NET_ADMIN]\n"), "adds"),
        (("              ContainerPath: /tmp\n", "              ContainerPath: /scratch\n"), "/tmp is not"),
    ],
)
def test_the_check_catches_a_weakened_definition(change, problem):
    old, new = change
    assert old in TEMPLATE
    found = _problems(TEMPLATE.replace(old, new, 1))
    assert any(problem in p for p in found), found


def test_ci_runs_the_image_read_only_without_capabilities():
    checks = (ROOT / ".github" / "workflows" / "checks.yml").read_text()
    (run,) = [line for line in checks.splitlines() if "docker run -d --name kh" in line]
    for flag in ("--read-only", "--cap-drop ALL", "--tmpfs /tmp", "--tmpfs /var/lib/kharness"):
        assert flag in run, flag


def test_docs_state_the_hardening():
    readme = (ROOT / "README.md").read_text()
    assert "ReadonlyRootFilesystem" in readme and "Drop: [ALL]" in readme
    assert "--read-only --cap-drop ALL" in readme
