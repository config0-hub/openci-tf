# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Read bindings must be unambiguous at registration, resolution and submission."""

import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from src.core.errors import ConfigValidationError
from src.domain.accounts import aliases
from src.domain.accounts.binding import account_binding_from_alias
from src.services.run_folder import prepare_and_submit as prepare
from tests.helpers.frozen_account import frozen_account_fields
from tests.unit.iam_policy_evaluator import (
    evaluate_legacy_remote_poweruser_effective_policy,
    render_legacy_remote_inline_policy,
)

_UNSAFE_BINDINGS = [
    ("openci-tf-executor-local", None),
    ("tenant-executor-REMOTE", "tenant-executor-poweruser"),
    ("tenant-executor-poweruser", "tenant-executor-readonly"),
    ("custom-role", "Custom-Role"),
]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("reader,writer", _UNSAFE_BINDINGS)
def test_alias_rejects_unsafe_reader(monkeypatch, reader, writer, enabled):
    fields = frozen_account_fields()
    row = dict(
        account_id=fields["account_id"],
        role_name=reader,
        poweruser_role_name=writer,
        enable_apply=enabled,
        external_id=fields["account_binding"]["external_id"],
    )
    monkeypatch.setattr(aliases, "get_account_alias", lambda _: row)
    with pytest.raises(ConfigValidationError, match="role_name"):
        aliases.load_account_alias("prod")


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("reader,writer", _UNSAFE_BINDINGS)
def test_frozen_unsafe_reader_stops_before_sts(monkeypatch, reader, writer, compact):
    event = frozen_account_fields(readonly_role_name=reader, poweruser_role_name=writer)
    if compact:
        event["account_binding"] = prepare._account_binding(event).to_compact()
    event.update(
        action="plan",
        run_id="run",
        folder="infra/app",
        budget=900,
        deadline_at="2099-01-01T00:00:00Z",
        attempt=0,
        folder_config={"account_alias": "prod"},
    )
    monkeypatch.setenv("LANE_MODE", "read")
    for name in ("PACKAGE_BUCKET_NAME", "DONE_BUCKET_NAME", "TMP_BUCKET_NAME"):
        monkeypatch.setenv(name, "bucket")
    session = Mock()
    session.return_value.get_credentials.return_value = None
    monkeypatch.setattr(prepare.boto3, "Session", session)
    sts = Mock()
    monkeypatch.setattr(prepare, "sts", sts)
    with pytest.raises(ValueError, match="role_name"):
        prepare.handler(event, None)
    assert not sts.mock_calls


def test_missing_role_cannot_select_power_enabled_legacy_executor(monkeypatch):
    assert evaluate_legacy_remote_poweruser_effective_policy(
        render_legacy_remote_inline_policy(), action="ec2:RunInstances", resource="*"
    )
    fields = frozen_account_fields(account_id="222222222222")
    row = dict(
        account_id=fields["account_id"],
        external_id=fields["account_binding"]["external_id"],
        enable_apply=False,
    )
    monkeypatch.setattr(aliases, "get_account_alias", lambda _: row)
    with pytest.raises(ConfigValidationError, match="role_name"):
        aliases.load_account_alias("prod")


@pytest.mark.parametrize(
    "reader,writer",
    [
        ("openci-tf-executor-readonly", "openci-tf-executor-poweruser"),
        ("tenant-executor-readonly", "tenant-executor-poweruser"),
        ("custom-reader", "custom-writer"),
        ("custom-reader", None),
    ],
)
def test_explicit_roles_survive_freezing(monkeypatch, reader, writer):
    fields = frozen_account_fields()
    row = dict(
        account_id=fields["account_id"],
        role_name=reader,
        poweruser_role_name=writer,
        enable_apply=True,
        external_id=fields["account_binding"]["external_id"],
    )
    monkeypatch.setattr(aliases, "get_account_alias", lambda _: row)
    frozen = account_binding_from_alias(aliases.load_account_alias("prod"))
    fields["account_binding"] = frozen.to_compact()
    binding = prepare._account_binding(fields)
    base = f"arn:aws:iam::{binding.account_id}:role/"
    assert prepare._role_arn_for_lane(binding, lane_mode="read") == base + reader
    for lane in ("apply", "destroy"):
        if writer:
            assert prepare._role_arn_for_lane(binding, lane_mode=lane) == base + writer
        else:
            with pytest.raises(ValueError, match="poweruser"):
                prepare._role_arn_for_lane(binding, lane_mode=lane)


@pytest.mark.parametrize("reader,writer", [*_UNSAFE_BINDINGS, (None, None)])
def test_registration_refuses_unsafe_roles_and_records_split_defaults(
    tmp_path, reader, writer
):
    aws = tmp_path / "aws"
    aws.write_text(
        '#!/bin/bash\ncase "$1" in\n'
        "sts) echo 111111111111 ;;\n"
        'dynamodb) echo "${!#}" > "$ROW" ;;\n'
        "*) exit 99 ;;\nesac\n"
    )
    aws.chmod(0o755)
    row = tmp_path / "row"
    args = [
        "scripts/register_account.sh",
        "--alias",
        "test",
        "--account-id",
        "222222222222",
    ]
    if reader:
        args.extend(["--role-name", reader])
    if writer:
        args.extend(["--poweruser-role-name", writer])
    result = subprocess.run(
        args,
        text=True,
        capture_output=True,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "ROW": str(row)},
    )
    if reader:
        assert result.returncode != 0
        assert "role" in result.stderr
        assert not row.exists()
    else:
        assert result.returncode == 0, result.stderr
        item = json.loads(row.read_text())
        assert item["role_name"]["S"] == "openci-tf-executor-readonly"
        assert item["poweruser_role_name"]["S"] == "openci-tf-executor-poweruser"
        assert item["enable_apply"]["BOOL"] is False
