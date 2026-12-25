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
        ("plan", False, False, "550b7ff246305bd94f4ed31b8111420e1f507c6884756f2ab4f24328b0847b0a"),
        ("plan", False, True, "409c619464e14936dd8f1662e3bc48a9e65fd3ae01da2d0a2506cc521bf1fd61"),
        ("plan", True, False, "de1abd7d7a9260ac1316102d708c00280a1c1b5f61290ec9a893b3cddc0196c3"),
        ("plan", True, True, "1ee9daf4a29eca1d1ebb717c8ccb532ad8cc4b5fa8d1b140a56baba1701d32c3"),
        ("report", False, False, "550b7ff246305bd94f4ed31b8111420e1f507c6884756f2ab4f24328b0847b0a"),
        ("report", False, True, "409c619464e14936dd8f1662e3bc48a9e65fd3ae01da2d0a2506cc521bf1fd61"),
        ("report", True, False, "de1abd7d7a9260ac1316102d708c00280a1c1b5f61290ec9a893b3cddc0196c3"),
        ("report", True, True, "1ee9daf4a29eca1d1ebb717c8ccb532ad8cc4b5fa8d1b140a56baba1701d32c3"),
        ("plan_destroy", False, False, "8f4bbf88a8eb6982bb8a24217426266cef842459a16da3944f6e21e30e34f985"),
        ("plan_destroy", False, True, "3595e936a97681d1f07c80912c2227306989b9c0f62c58b475b94f997c04a352"),
        ("plan_destroy", True, False, "8f4bbf88a8eb6982bb8a24217426266cef842459a16da3944f6e21e30e34f985"),
        ("plan_destroy", True, True, "3595e936a97681d1f07c80912c2227306989b9c0f62c58b475b94f997c04a352"),
        ("drift", False, False, "01d2a417ba4db74e0e7e25ea7faddce9eef382ad62438e47dd8fe35be7c0a961"),
        ("drift", True, False, "01d2a417ba4db74e0e7e25ea7faddce9eef382ad62438e47dd8fe35be7c0a961"),
        ("apply", False, False, "a54ddaa8f2023b1572fdb5fd652b16b36890fc7f97b50a5e76aa5bccb479bf11"),
        ("apply", True, False, "a54ddaa8f2023b1572fdb5fd652b16b36890fc7f97b50a5e76aa5bccb479bf11"),
        ("destroy", False, False, "44001b2d8fe1af08c3da0f61183e9267ed01f93b08b45f6100887800885ec054"),
        ("destroy", True, False, "44001b2d8fe1af08c3da0f61183e9267ed01f93b08b45f6100887800885ec054"),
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
