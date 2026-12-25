# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every Terraform root stays below the next major version of the AWS provider."""
from __future__ import annotations

import re
from pathlib import Path

_INFRA = Path(__file__).resolve().parents[2] / "infra"
_ROOTS = {
    "bootstrap",
    "console",
    "deploy",
    "foundation",
    "target-connect",
    "target-connect-poweruser",
}
_AWS_VERSION = re.compile(
    r'source\s*=\s*"hashicorp/aws"\s*\n\s*version\s*=\s*"([^"]+)"'
)


def test_every_root_caps_the_aws_provider():
    versions = {
        path.parent.name: _AWS_VERSION.findall(path.read_text())
        for path in _INFRA.glob("*/*.tf")
        if "required_providers" in path.read_text()
    }
    assert versions == {root: [">= 5.0, < 7.0"] for root in _ROOTS}

    lock = (_INFRA / "console/.terraform.lock.hcl").read_text()
    assert 'constraints = ">= 5.0.0, < 7.0.0"' in lock
