# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""SHA-256 of the generated folder script. A new digest means the script changed."""

from __future__ import annotations

import hashlib

import pytest

from src.domain.cmd_builder.script_generator import ScriptParams, render

CHECKED = {
    "check_digests": (("0.rego", "a" * 64), ("checks.py", "b" * 64)),
    "rules_pin": ("c" * 40, "d" * 40),
    "rule_paths": (".openci_tf/rules/tags.rego",),
}


def _script(verb: str, *, focused: bool, checked: bool) -> str:
    return render(
        ScriptParams(
            verb=verb,
            execution_target="codebuild" if verb in {"apply", "destroy"} else "lambda",
            binary="tofu",
            binary_version="1.10.6",
            folder="infra/vpc",
            normalize_drift=verb == "drift",
            extra_flags=("-var-file=prod.tfvars",),
            pipeline_plan_focus=focused,
            execution_budget=900,
            **(CHECKED if checked else {}),
        )
    )


@pytest.mark.parametrize(
    ("verb", "focused", "checked", "digest"),
    [
        ("plan", False, False, "a5e7083fec87dd7675b5e7ccf4856c3390520d5ad5e5d1e12ce11b114da5dd21"),
        ("plan", False, True, "ea302b275ce9fe72da7001725ebc17c13ed34b1f4a4f79e3eaaf062913756753"),
        ("plan", True, False, "d97b2bed2edb87f5b896615de220dd23752c4923272c4803b7b04bcea42a117d"),
        ("plan", True, True, "77c2453eb1f3b8b817d8029a26c0aba2ffc9cc05ff069ac97fb5183d26f27af0"),
        ("report", False, False, "a5e7083fec87dd7675b5e7ccf4856c3390520d5ad5e5d1e12ce11b114da5dd21"),
        ("report", False, True, "ea302b275ce9fe72da7001725ebc17c13ed34b1f4a4f79e3eaaf062913756753"),
        ("report", True, False, "d97b2bed2edb87f5b896615de220dd23752c4923272c4803b7b04bcea42a117d"),
        ("report", True, True, "77c2453eb1f3b8b817d8029a26c0aba2ffc9cc05ff069ac97fb5183d26f27af0"),
        ("plan_destroy", False, False, "9e40d1789ea4b457d2355e582052b03a580f25685b32f85426097bb484b25e94"),
        ("plan_destroy", False, True, "6ca562cd51c01d2fe30061c269a7646e041f410f131952925cf7f06600efd835"),
        ("plan_destroy", True, False, "9e40d1789ea4b457d2355e582052b03a580f25685b32f85426097bb484b25e94"),
        ("plan_destroy", True, True, "6ca562cd51c01d2fe30061c269a7646e041f410f131952925cf7f06600efd835"),
        ("drift", False, False, "4c9cb4d31c4e1537fbc2621cff98550cae91571632a92e5d9ef4b6f642517ed7"),
        ("drift", True, False, "4c9cb4d31c4e1537fbc2621cff98550cae91571632a92e5d9ef4b6f642517ed7"),
        ("apply", False, False, "6d72a3c4956ba2961183f1559ff2a12b8066931ec5a89753edfedf1439738cee"),
        ("apply", True, False, "6d72a3c4956ba2961183f1559ff2a12b8066931ec5a89753edfedf1439738cee"),
        ("destroy", False, False, "5f14aefd34868f78c6abef9adbcd93912099873444d5a2fe8b9a106b8a618b7e"),
        ("destroy", True, False, "5f14aefd34868f78c6abef9adbcd93912099873444d5a2fe8b9a106b8a618b7e"),
    ],
)
def test_script_sha256_per_action(verb, focused, checked, digest):
    script = _script(verb, focused=focused, checked=checked)

    assert hashlib.sha256(script.encode()).hexdigest() == digest


@pytest.mark.parametrize("verb", ["drift", "apply", "destroy"])
@pytest.mark.parametrize("focused", [False, True])
def test_checked_script_without_a_saved_plan_is_refused(verb, focused):
    with pytest.raises(ValueError) as caught:
        _script(verb, focused=focused, checked=True)

    assert str(caught.value) == "checks require a saved plan"
