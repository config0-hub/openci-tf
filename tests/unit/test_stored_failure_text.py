# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The API hides secrets in text that was stored before the present rules."""
from __future__ import annotations

import copy
import json

import pytest

from src.services.api import handler as api
from tests.unit.test_api_artifact_routes import _call, world  # noqa: F401
from tests.unit.test_failure_text_redaction import _SECRETS, _VALUE, _check_hidden, _each_secret
from tests.unit.test_plan_summary import _api_row


@_each_secret
def test_an_old_row_is_hidden_when_the_api_reads_it(monkeypatch, secret):
    cut = f"failed with {secret}"
    cut = cut[:cut.index(_VALUE[:4]) + 10] + "..."
    for text in (f"failed on main.tf line 3 with {secret}", cut):
        row = {
            "folder": "infra/a", "status": "failed", "step_index": 1, "notification_error": text,
            "outcome": {"succeeded": False, "error": text, "credential_expired": True},
            "failure_details": {"stage": "apply", "summary": text, "file": "main.tf", "line": 3, "error_count": 2},
        }
        monkeypatch.setattr(api, "list_folder_records", lambda _run, row=row: [row])
        shown = _api_row(monkeypatch)
        _check_hidden(shown)
        assert (shown["status"], shown["outcome"]["succeeded"], shown["outcome"]["credential_expired"]) == (
            "failed", False, True,
        )
        assert (shown["failure_details"]["file"], shown["failure_details"]["line"]) == ("main.tf", 3)
        run = api._run_response_record({"run_id": "r", "status": "failed", "failure": {"stage": "resolve", "summary": text}})
        assert run["status"] == "failed" and run["failure"]["stage"] == "resolve"
        _check_hidden(run)


def test_an_old_manifest_reason_is_hidden_and_the_rest_is_kept(monkeypatch, world):  # noqa: F811
    world.manifest["failure_reason"] = f"failed on main.tf line 3 with {_SECRETS['uri']}"
    world.manifest["entries"] = [world.entry("init.out")]
    world.sign()
    status, body = _call(world, monkeypatch, "manifest")
    _check_hidden(body)
    assert status == 200
    assert body.pop("failure_reason") == "failed on main.tf line 3 with postgres://***@db.internal/app"
    assert body == {key: value for key, value in world.manifest.items() if key != "failure_reason"}


_CANARY = "Synthetic" + "Only87645"
_TOKEN = "_".join(("github", "pat", "FAKE" + _CANARY, _CANARY * 2))


def _old_row(title: str, addresses: list[str]) -> dict:
    return {
        "folder": "infra/a", "status": "succeeded", "step_index": 1,
        "plan_counts": {"add": 7, "change": 0, "destroy": 2},
        "resource_changes": [{"address": address, "action": "create"} for address in addresses],
        "resource_changes_truncated": True,
        "unmerged_apply": {
            "pr_number": 12, "applied_at": 1, "pr_state": "open", "checked_at": 2, "title": title, "author": "sample-author",
        },
    }


def _read(monkeypatch, row: dict, classes: tuple[str, ...]) -> dict:
    """Read a stored row through the API and check that the read left the row as it was."""
    before = copy.deepcopy(row)
    monkeypatch.setattr(api, "list_folder_records", lambda _run: [row])
    shown = _api_row(monkeypatch, classes=classes)
    assert row == before
    return shown


@pytest.mark.parametrize("classes", [("manifest",), ("manifest", "text")], ids=["no-text", "text"])
@pytest.mark.parametrize("secret", [_TOKEN, f"DB_PASS={_CANARY}", f"API_TOKEN={_CANARY}"], ids=["token", "pass", "named-token"])
def test_an_old_pull_request_title_is_masked_for_every_reader(monkeypatch, secret, classes):
    row = _old_row(f"Rotate {secret} now", ["a_b.c"])
    shown = _read(monkeypatch, row, classes)
    assert _CANARY not in json.dumps(shown)
    title = shown["unmerged_apply"].pop("title")
    assert title.startswith("Rotate ") and "***" in title and title.endswith(" now")
    assert shown["unmerged_apply"] == {key: value for key, value in row["unmerged_apply"].items() if key != "title"}
    assert shown["plan_counts"] == row["plan_counts"]


@pytest.mark.parametrize("name", [_TOKEN, f"DB_PASS={_CANARY}", f'DB_PASS="{_CANARY} x{_CANARY}"'], ids=["token", "named", "quoted"])
def test_an_old_title_shows_no_start_of_a_secret_at_its_cut(monkeypatch, name):
    prefix = name[:name.index(_CANARY)]
    for shown_chars in range(1, len(name)):
        title = ("t" * (119 - shown_chars) + " " + name)[:120] + "\u2026"
        text = _read(monkeypatch, _old_row(title, []), ("manifest",))["unmerged_apply"]["title"]
        assert text.startswith("t" * (119 - shown_chars)) and text.endswith("\u2026")
        if shown_chars > len(prefix):
            assert _CANARY[0] not in text.replace("DB_PASS", "") and "FAKE" not in text, shown_chars


@pytest.mark.parametrize(
    "address",
    [
        f'aws_x.y["{_TOKEN}"]',
        f'module.a["{_TOKEN}"].aws_x.y["plain"]',
        f'module.a["plain"].aws_x.y["DB_PASS={_CANARY}"]',
        f'aws_x.y["{_TOKEN[:22]}...',
    ],
    ids=["resource-key", "module-key", "named", "cut"],
)
def test_an_old_address_loses_its_secret_key_and_keeps_its_row(monkeypatch, address):
    plain = [
        "aws_sqs_queue.jobs[0]", 'module.net["eu-west-1"].aws_subnet.a["public/1"]',
        'random_password.db["main"]', "aws_secretsmanager_secret.api_token", 'a_b.c["***"]',
    ]
    row = _old_row("Add job queue", [plain[0], address, *plain[1:]])
    shown = _read(monkeypatch, row, ("manifest", "text"))
    found = [change["address"] for change in shown["resource_changes"]]
    assert found[:1] + found[2:] == plain
    assert found[1].startswith(address.split("[")[0]) and "***" in found[1]
    assert _CANARY[:4] not in found[1] and "FAKE" not in found[1]
    assert {change["action"] for change in shown["resource_changes"]} == {"create"}
    assert shown["resource_changes_truncated"] is True and shown["plan_counts"] == row["plan_counts"]
    assert shown["unmerged_apply"] == row["unmerged_apply"]
    limited = _read(monkeypatch, row, ("manifest",))
    assert not {"resource_changes", "resource_changes_truncated"} & limited.keys()
    assert limited["plan_counts"] == row["plan_counts"]


@pytest.mark.parametrize("title", [
    "Add job queue | 50% faster", "\u65b0\u3057\u3044" * 40 + "\u2026", "Work in progress\u2026", "***", "Set DB_PASS=*** now",
])
def test_a_safe_stored_title_is_unchanged(monkeypatch, title):
    row = _old_row(title, [])
    assert _read(monkeypatch, row, ("manifest",))["unmerged_apply"] == row["unmerged_apply"]
