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
        ("plan", False, False, "a01cf681812eee760fb569a4226362b65ef45c792d3be07752f5c31235166e00"),
        ("plan", False, True, "2ca0571f5a1f0ec833616262cbb0cafe44f1347f7dbd9f04c648be22bbb75c9d"),
        ("plan", True, False, "90e86d6e99b9d323105e5af0c6efc5952f70bd0cdd3316555463376bad24b320"),
        ("plan", True, True, "9706f015cde81314408cfd9b74b837545ba5a66bcf9a7319ce0f7f11dc1d6339"),
        ("report", False, False, "a01cf681812eee760fb569a4226362b65ef45c792d3be07752f5c31235166e00"),
        ("report", False, True, "2ca0571f5a1f0ec833616262cbb0cafe44f1347f7dbd9f04c648be22bbb75c9d"),
        ("report", True, False, "90e86d6e99b9d323105e5af0c6efc5952f70bd0cdd3316555463376bad24b320"),
        ("report", True, True, "9706f015cde81314408cfd9b74b837545ba5a66bcf9a7319ce0f7f11dc1d6339"),
        ("plan_destroy", False, False, "8ffec3a1a19ea1861e86aebe39ef58ab72475ee3cf0967d13e4355e56d12fa8b"),
        ("plan_destroy", False, True, "5901c40ee49341460c471d242eab92ee6688fd67ec973d7b14eec758e599ff58"),
        ("plan_destroy", True, False, "8ffec3a1a19ea1861e86aebe39ef58ab72475ee3cf0967d13e4355e56d12fa8b"),
        ("plan_destroy", True, True, "5901c40ee49341460c471d242eab92ee6688fd67ec973d7b14eec758e599ff58"),
        ("drift", False, False, "553f550202f94faaee930aa347ce6a13d76a7e614f785d95163ed7eb60e02276"),
        ("drift", True, False, "553f550202f94faaee930aa347ce6a13d76a7e614f785d95163ed7eb60e02276"),
        ("apply", False, False, "b93d337edf70375b5f12b4730080d4db19be55f391eef6795ff1eb26d5e96a59"),
        ("apply", True, False, "b93d337edf70375b5f12b4730080d4db19be55f391eef6795ff1eb26d5e96a59"),
        ("destroy", False, False, "c31ad305286761adb9bfba6205b409e08d7a6f59b35b0d1ea2633ed675c6ace1"),
        ("destroy", True, False, "c31ad305286761adb9bfba6205b409e08d7a6f59b35b0d1ea2633ed675c6ace1"),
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
