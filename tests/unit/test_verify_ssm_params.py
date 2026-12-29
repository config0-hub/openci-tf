# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The SSM install parameter check of verify.sh, against a stub aws."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CHECK = "SSM install parameters"

# Parameter names live in a JSON file. As the real CLI does, get-parameters-by-path
# reads every page of ten. It applies --query to each page for text output, and once
# to the merged pages for json output. Only the selected console resource can also be present.
_STUB_AWS = """#!{python}
import json, os, pathlib, sys

args = sys.argv[1:]
state = pathlib.Path(__file__).with_name("parameters.json")

def option(name):
    return args[args.index(name) + 1]

def fail(error, operation):
    print(f"An error occurred ({{error}}) when calling the {{operation}} operation: stub", file=sys.stderr)
    sys.exit(254)

command = " ".join(args[:2])
if command == "ssm get-parameters-by-path":
    sys.path[:0] = {sys_path!r}
    import jmespath
    path = option("--path") + "/"
    found = [{{"Name": name}} for name in json.loads(state.read_text()) if name.startswith(path)]
    if option("--output") == "text":
        pages = [found[start:start + 10] for start in range(0, len(found), 10)] or [[]]
    else:
        pages = [found]
    for page in pages:
        print(jmespath.search(option("--query"), {{"Parameters": page}}))
elif command == "sts get-caller-identity":
    print("123456789012")
elif command in ("s3api list-buckets", "kms list-keys", "logs describe-log-groups"):
    pass
elif command == "s3api head-object":
    fail("404", "HeadObject")
elif "acme-console" in args and command == os.environ.get("CONSOLE_LEFTOVER"):
    pass
elif command == "iam get-role":
    fail("NoSuchEntity", "GetRole")
elif command == "iam get-policy":
    fail("NoSuchEntity", "GetPolicy")
else:
    fail("ResourceNotFoundException", command)
"""


def _verify(
    tmp_path: Path, mode: str, *, openci_tf: int, engine: int,
    project: str = "openci-tf", console: str = "",
) -> subprocess.CompletedProcess[str]:
    """Run verify.sh with this many install parameters under each namespace."""
    aws = tmp_path / "aws"
    aws.write_text(_STUB_AWS.format(python=sys.executable, sys_path=sys.path))
    aws.chmod(0o755)
    names = [
        f"/openci-tf/install/{namespace}/param-{number}"
        for namespace, count in ((project, openci_tf), ("engine", engine))
        for number in range(count)
    ]
    (tmp_path / "parameters.json").write_text(json.dumps(names))
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "OPENCI_TF_PROJECT": project,
        "CONSOLE_LEFTOVER": console,
        "OPENCI_TF_KEEP_STATE": "no",
    }
    return subprocess.run(
        [_REPO_ROOT / "scripts/verify.sh", mode],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _check_lines(completed: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in completed.stdout.splitlines() if _CHECK in line]


@pytest.mark.parametrize(("openci_tf", "engine"), [(13, 0), (0, 13), (13, 21)])
def test_more_than_ten_parameters_are_counted(
    tmp_path: Path, openci_tf: int, engine: int
) -> None:
    completed = _verify(tmp_path, "present", openci_tf=openci_tf, engine=engine)
    assert _check_lines(completed) == [f"OK   {_CHECK}"], completed.stderr


@pytest.mark.parametrize(("openci_tf", "engine"), [(13, 0), (0, 13), (13, 21)])
def test_verify_clean_fails_when_parameters_remain(
    tmp_path: Path, openci_tf: int, engine: int
) -> None:
    completed = _verify(tmp_path, "clean", openci_tf=openci_tf, engine=engine)
    assert _check_lines(completed) == [f"FAIL {_CHECK} (expected absent)"], completed.stderr
    assert completed.stdout.splitlines()[-1] == "verify clean: 1 failure(s)"
    assert completed.returncode == 1


@pytest.mark.parametrize(("openci_tf", "engine"), [(0, 0), (1, 0), (0, 1), (10, 10)])
def test_ten_or_fewer_parameters_print_the_same_line(
    tmp_path: Path, openci_tf: int, engine: int
) -> None:
    present = _verify(tmp_path, "present", openci_tf=openci_tf, engine=engine)
    clean = _verify(tmp_path, "clean", openci_tf=openci_tf, engine=engine)
    if openci_tf + engine:
        assert _check_lines(present) == [f"OK   {_CHECK}"]
        assert _check_lines(clean) == [f"FAIL {_CHECK} (expected absent)"]
        assert clean.stdout.splitlines()[-1] == "verify clean: 1 failure(s)"
        assert clean.returncode == 1
    else:
        assert _check_lines(present) == [f"FAIL {_CHECK} (expected present)"]
        assert _check_lines(clean) == [f"OK   {_CHECK}"]
        assert clean.stdout.splitlines()[-1] == "verify clean: all checks passed"
        assert clean.returncode == 0


@pytest.mark.parametrize("mode", ["present", "clean"])
def test_custom_project_install_parameters(tmp_path: Path, mode: str) -> None:
    result = _verify(tmp_path, mode, openci_tf=1, engine=0, project="acme")
    if mode == "present":
        assert _check_lines(result) == [f"OK   {_CHECK}"]
    else:
        assert _check_lines(result) == [f"FAIL {_CHECK} (expected absent)"]
        assert result.returncode == 1


@pytest.mark.parametrize("command", ["lambda get-function", "iam get-role"])
def test_clean_detects_console_without_logs(tmp_path: Path, command: str) -> None:
    result = _verify(tmp_path, "clean", openci_tf=0, engine=0, project="acme", console=command)
    assert result.returncode == 1
    assert "acme-console (expected absent)" in result.stdout
    assert result.stdout.splitlines()[-1] == "verify clean: 1 failure(s)"
