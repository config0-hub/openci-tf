# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Log groups in the operator cleanup and in verify.sh clean, against a stub aws."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LISTED = "/aws/lambda/openci-tf-api"
_UNLISTED = "/aws/lambda/openci-tf-api-reports"

# Log groups live in a JSON file. As the real CLI does, describe-log-groups reads
# every page unless the call sets a limit, and applies --query to each page.
# Every other resource is absent.
_STUB_AWS = """#!{python}
import json, os, pathlib, sys
sys.path[:0] = {sys_path!r}
import jmespath

args = sys.argv[1:]
state = pathlib.Path(__file__).with_name("log-groups.json")

def option(name, default=None):
    return args[args.index(name) + 1] if name in args else default

def fail(error, operation):
    print(f"An error occurred ({{error}}) when calling the {{operation}} operation: stub", file=sys.stderr)
    sys.exit(254)

command = " ".join(args[:2])
if command.startswith("logs ") and os.environ.get("STUB_DENY_LOGS"):
    fail("AccessDeniedException", command)
if command == "logs describe-log-groups":
    prefix = option("--log-group-name-prefix")
    names = [name for name in sorted(json.loads(state.read_text())) if name.startswith(prefix)]
    size = int(option("--limit", 2))
    pages = [names[start:start + size] for start in range(0, len(names), size)]
    for page in pages[:1] if "--limit" in args else pages:
        found = jmespath.search(option("--query"), {{"logGroups": [{{"logGroupName": n}} for n in page]}})
        print("\\t".join(found))
elif command == "logs delete-log-group":
    names = json.loads(state.read_text())
    if option("--log-group-name") not in names:
        fail("ResourceNotFoundException", "DeleteLogGroup")
    names.remove(option("--log-group-name"))
    state.write_text(json.dumps(names))
elif command == "sts get-caller-identity":
    print("123456789012")
elif command in ("s3api list-buckets", "kms list-keys"):
    pass
elif command == "s3api head-object":
    fail("404", "HeadObject")
elif command == "iam get-role":
    fail("NoSuchEntity", "GetRole")
elif command == "iam get-policy":
    fail("NoSuchEntity", "GetPolicy")
else:
    fail("ResourceNotFoundException", command)
"""


def _run(
    tmp_path: Path, script: str, *args: str, log_groups: list[str], deny_logs: bool = False
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run a script and return its result and the log groups that are left."""
    aws = tmp_path / "aws"
    aws.write_text(_STUB_AWS.format(python=sys.executable, sys_path=sys.path))
    aws.chmod(0o755)
    state = tmp_path / "log-groups.json"
    state.write_text(json.dumps(log_groups))
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "OPENCI_TF_PROJECT": "openci-tf",
        "STUB_DENY_LOGS": "1" if deny_logs else "",
    }
    completed = subprocess.run(
        [_REPO_ROOT / "scripts" / script, *args],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed, json.loads(state.read_text())


def _fixed_names() -> list[str]:
    completed = subprocess.run(
        ["bash", "-c", "source scripts/product_log_groups.sh; product_log_group_names openci-tf"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.splitlines()


def test_only_listed_groups_are_deleted(tmp_path: Path) -> None:
    completed, left = _run(
        tmp_path, "cleanup_operator_footprint.sh", log_groups=[_LISTED, _UNLISTED]
    )
    assert completed.returncode == 0, completed.stderr
    assert left == [_UNLISTED]
    assert completed.stdout.splitlines() == [
        f"deleted log group {_LISTED}",
        "operator footprint cleanup complete",
    ]


def test_failing_list_call_exits_non_zero(tmp_path: Path) -> None:
    completed, left = _run(
        tmp_path, "cleanup_operator_footprint.sh", log_groups=[_LISTED], deny_logs=True
    )
    assert completed.returncode != 0
    assert "AccessDeniedException" in completed.stderr
    assert "operator footprint cleanup complete" not in completed.stdout
    assert left == [_LISTED]


def test_every_page_of_groups_is_read(tmp_path: Path) -> None:
    fixed = _fixed_names()
    completed, left = _run(
        tmp_path, "cleanup_operator_footprint.sh", log_groups=[*fixed, _UNLISTED]
    )
    assert completed.returncode == 0, completed.stderr
    assert left == [_UNLISTED]


def test_verify_clean_prints_one_line_per_fixed_name(tmp_path: Path) -> None:
    completed, _ = _run(tmp_path, "verify.sh", "clean", log_groups=[_LISTED, _UNLISTED])
    assert completed.returncode == 1
    lines = [line for line in completed.stdout.splitlines() if "log group" in line]
    assert lines == [
        f"FAIL log group {name} (expected absent)" if name == _LISTED else f"OK   log group {name}"
        for name in _fixed_names()
    ]
    assert completed.stdout.splitlines()[-1] == "verify clean: 1 failure(s)"


def test_verify_clean_fails_when_log_groups_cannot_be_listed(tmp_path: Path) -> None:
    completed, _ = _run(tmp_path, "verify.sh", "clean", log_groups=[], deny_logs=True)
    fixed = _fixed_names()
    assert completed.returncode == 1
    assert "AccessDeniedException" in completed.stderr
    lines = [line for line in completed.stdout.splitlines() if " log group " in line]
    assert lines == [
        f"FAIL log group {name} (indeterminate — probe error, not a not-found):" for name in fixed
    ]
    assert completed.stdout.splitlines()[-1] == f"verify clean: {len(fixed)} failure(s)"
