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
        ("plan", False, False, "92c217cbb3e8fb47db499ecb4dbc6f7184f2fd6cf39d3d944c54541ccd030812"),
        ("plan", False, True, "dbba572af8ff560d4b589c5acbfd753eb7c4556ec95dbcb1063bcea10d6c1135"),
        ("plan", True, False, "8b4abe6e1f1cf4e0095a71891ea8c2f88332f3b2ee5a5550a9b3a9b20fe65828"),
        ("plan", True, True, "40170aeb509f3569ce56b7b53255f292596e3227a00220c05e8ffcecb9fd5c35"),
        ("report", False, False, "92c217cbb3e8fb47db499ecb4dbc6f7184f2fd6cf39d3d944c54541ccd030812"),
        ("report", False, True, "dbba572af8ff560d4b589c5acbfd753eb7c4556ec95dbcb1063bcea10d6c1135"),
        ("report", True, False, "8b4abe6e1f1cf4e0095a71891ea8c2f88332f3b2ee5a5550a9b3a9b20fe65828"),
        ("report", True, True, "40170aeb509f3569ce56b7b53255f292596e3227a00220c05e8ffcecb9fd5c35"),
        ("plan_destroy", False, False, "7974c54df2a2c2a5343c19d9db60b6c675c8651a6ca77667421f402776bba8ec"),
        ("plan_destroy", False, True, "7252bb5a0b2994c387e5266f0470e9f1b2adf92f3339323062683305e8075343"),
        ("plan_destroy", True, False, "7974c54df2a2c2a5343c19d9db60b6c675c8651a6ca77667421f402776bba8ec"),
        ("plan_destroy", True, True, "7252bb5a0b2994c387e5266f0470e9f1b2adf92f3339323062683305e8075343"),
        ("drift", False, False, "1afbf9a1703363cde1b96bc283b8faf7b1e67cbff75fbc0f5faea84225628431"),
        ("drift", True, False, "1afbf9a1703363cde1b96bc283b8faf7b1e67cbff75fbc0f5faea84225628431"),
        ("apply", False, False, "451b1a76c724a060b80bfc9ee6f36cdbdb0036275bacd7efa0357e47ac02a662"),
        ("apply", True, False, "451b1a76c724a060b80bfc9ee6f36cdbdb0036275bacd7efa0357e47ac02a662"),
        ("destroy", False, False, "b0a104cb533914f4d3367cf6ab8dc86e105229cdca99055479382a3a92eb3ca4"),
        ("destroy", True, False, "b0a104cb533914f4d3367cf6ab8dc86e105229cdca99055479382a3a92eb3ca4"),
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
