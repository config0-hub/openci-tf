# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Plan totals and resource actions from the saved plan text to the API and the PR.

The fixtures are unedited output of Terraform 1.12.2 and OpenTofu 1.13.11.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from src.domain.engine.artifact_limits import MAX_RESOURCE_CHANGES_BYTES
from src.domain.engine.plan_summary import parse_plan_summary
from src.domain.formatters.artifacts import folder_comment, pipeline_plan_preview_comment, summary
from src.platform.aws import run_registry
from src.services.api import handler as api
from src.services.render import registry_update
from src.services.run_folder import collect

_FIXTURES = Path("tests/fixtures/plan_text")
_ACCOUNT = "123456789012"
_ROLE = f"arn:aws:iam::{_ACCOUNT}:role/reader"
_MIXED = [
    ("data.terraform_remote_state.x", "read"),
    ("terraform_data.cbd", "replace"),
    ('terraform_data.each["a"]', "update"),
    ('terraform_data.each["b@x.com"]', "delete"),
    ('terraform_data.each["c d"]', "create"),
    ("terraform_data.keep", "update"),
    ("terraform_data.rep", "replace"),
]


def _text(name: str) -> str:
    return (_FIXTURES / f"{name}.txt").read_text()


def _pairs(changes):
    return None if changes is None else [(item["address"], item["action"]) for item in changes]


def _plan(totals: str, *headings: str) -> str:
    body = "\n\n".join(f"  # {heading}" for heading in headings)
    return f"Terraform will perform the following actions:\n\n{body}\n\nPlan: {totals}.\n"


@pytest.mark.parametrize("tool", ["terraform", "tofu"])
@pytest.mark.parametrize(("name", "counts", "changes"), [
    # The attribute and output values in this plan repeat totals, headings and "No changes."
    ("mixed", (3, 2, 3), _MIXED),
    ("no-changes", (0, 0, 0), []),
    ("destroy", (0, 0, 5), [
        ("terraform_data.cbd", "delete"), ('terraform_data.each["a"]', "delete"),
        ('terraform_data.each["b@x.com"]', "delete"), ("terraform_data.keep", "delete"),
        ("terraform_data.rep", "delete"),
    ]),
    ("tainted", (1, 0, 1), [("data.terraform_remote_state.x", "read"), ("terraform_data.keep", "replace")]),
    ("import", (1, 0, 0), [("terraform_data.rep2", "create")]),
    # Neither plan is empty, and its totals cannot say so.
    ("forget-and-move", None, None),
    ("outputs-only", None, None),
])
def test_real_plan_text(tool, name, counts, changes):
    result = parse_plan_summary(_text(f"{tool}-{name}"))
    assert (result.counts, _pairs(result.resource_changes), result.truncated) == (counts, changes, False)


@pytest.mark.parametrize("text", [
    "",
    "Error: Invalid provider configuration",
    "Plan: 1 to add",
    "    Plan: 0 to add, 0 to change, 0 to destroy.",
    "    No changes.",
    "No changes.\nPlan: 1 to add, 0 to change, 0 to destroy.",
    "Plan: 1 to import, 0 to add, 0 to change, 0 to destroy.",
    "Plan: 0 to add, 0 to change, 0 to destroy, 1 to forget.",
    "Plan: 0 to add, 0 to change, 0 to destroy. Actions: 1 to invoke.",
])
def test_unreadable_or_incomplete_totals_are_unknown_not_zero(text):
    assert parse_plan_summary(text).registry_fields() == {}


def test_changes_made_outside_terraform_are_not_planned_actions():
    text = (
        "Note: Objects have changed outside of Terraform\n\n"
        "  # aws_instance.gone has been deleted\n\n"
        "  # aws_instance.fake will be created\n\n"
        + _plan("1 to add, 0 to change, 0 to destroy", "aws_instance.web will be created")
    )
    assert _pairs(parse_plan_summary(text).resource_changes) == [("aws_instance.web", "create")]


def test_replacement_and_deposed_wording():
    text = _plan(
        "2 to add, 0 to change, 3 to destroy",
        "aws_instance.a will be replaced, as requested",
        "aws_instance.b will be replaced due to changes in replace_triggered_by",
        "aws_instance.c (deposed object 1a2b3c4d) will be destroyed",
    )
    result = parse_plan_summary(text)
    assert _pairs(result.resource_changes) == [
        ("aws_instance.a", "replace"), ("aws_instance.b", "replace"), ("aws_instance.c", "delete"),
    ]
    assert result.truncated is False


def test_unknown_wording_is_reported_as_an_incomplete_list():
    text = _plan("1 to add, 1 to change, 0 to destroy", "aws_instance.a will be created", "aws_instance.b will be mutated")
    result = parse_plan_summary(text)
    assert _pairs(result.resource_changes) == [("aws_instance.a", "create")]
    assert result.registry_fields()["resource_changes_truncated"] is True


def test_a_list_that_contradicts_the_totals_is_not_published():
    text = _plan("1 to add, 0 to change, 0 to destroy", "a.a will be created", "a.b will be created")
    assert parse_plan_summary(text).registry_fields() == {"plan_counts": {"add": 1, "change": 0, "destroy": 0}}


def test_long_lists_keep_exact_totals_and_a_bounded_prefix():
    headings = [f'aws_instance.web["{index}"] will be created' for index in range(500)]
    fields = parse_plan_summary(_plan("500 to add, 0 to change, 0 to destroy", *headings)).registry_fields()
    assert fields["plan_counts"] == {"add": 500, "change": 0, "destroy": 0}
    assert fields["resource_changes_truncated"] is True
    size = len(json.dumps(fields["resource_changes"], separators=(",", ":")))
    assert MAX_RESOURCE_CHANGES_BYTES - 100 < size <= MAX_RESOURCE_CHANGES_BYTES


@pytest.mark.parametrize(("wording", "action", "totals"), [
    ("will be destroyed", "delete", (700, 0, 1)), ("must be replaced", "replace", (701, 0, 1)),
])
def test_a_late_deletion_or_replacement_survives_the_cut(wording, action, totals):
    creates = [f"aws_instance.web[{index}] will be created" for index in range(700)]
    printed = "{} to add, {} to change, {} to destroy".format(*totals)
    result = parse_plan_summary(_plan(printed, *creates[:350], f"aws_db_instance.last {wording}", *creates[350:]))
    assert (result.counts, result.truncated) == (totals, True)
    pairs = _pairs(result.resource_changes)
    assert pairs[-1] == ("aws_db_instance.last", action)  # the rest keep the order of the plan
    assert pairs[:-1] == [(f"aws_instance.web[{index}]", "create") for index in range(len(pairs) - 1)]
    assert len(json.dumps(result.resource_changes, separators=(",", ":"))) <= MAX_RESOURCE_CHANGES_BYTES


def test_more_deletions_than_fit_are_reported_as_an_incomplete_list():
    headings = [f"aws_instance.old[{index}] will be destroyed" for index in range(500)]
    result = parse_plan_summary(_plan("1 to add, 0 to change, 500 to destroy", "a.a will be created", *headings))
    assert (result.counts, result.truncated) == ((1, 0, 500), True)
    assert {action for _, action in _pairs(result.resource_changes)} == {"delete"}


def test_credentials_in_instance_keys_are_hidden():
    key = "AKIA" + "A" * 16
    text = _plan("1 to add, 0 to change, 0 to destroy", f'module.m["x"].aws_instance.web["{key}"] will be created')
    fields = parse_plan_summary(text).registry_fields()
    assert _pairs(fields["resource_changes"]) == [('module.m["***"].aws_instance.web["***"]', "create")]
    assert key not in json.dumps(fields)


class _Registry:
    """Apply the real writes. A repeated attempt cancels the transaction, as DynamoDB does."""

    name = "registry"

    def __init__(self):
        self.items = {}

    def transact_write_items(self, *, TransactItems):
        load = TypeDeserializer().deserialize
        put, update = TransactItems[0]["Put"], TransactItems[1]["Update"]
        item = {key: load(value) for key, value in put["Item"].items()}
        if (item["pk"], item["sk"]) in self.items:
            raise ClientError({"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems")
        self.items[item["pk"], item["sk"]] = item
        key = tuple(load(update["Key"][name]) for name in ("pk", "sk"))
        row = self.items.setdefault(key, {"pk": key[0], "sk": key[1]})
        names = update["ExpressionAttributeNames"]
        values = {name: load(value) for name, value in update["ExpressionAttributeValues"].items()}
        assignments, _, removals = update["UpdateExpression"].removeprefix("SET ").partition(" REMOVE ")
        for name, value in re.findall(r"(#?\w+) = (:\w+)", assignments):
            row[names.get(name, name)] = values[value]
        for name in filter(None, removals.split(", ")):
            row.pop(names.get(name, name), None)

    def get_item(self, *, Key, **_):
        return {"Item": self.items.get((Key["pk"], Key["sk"]))}

    def put_item(self, *, Item):
        self.items[Item["pk"], Item["sk"]] = Item

    def query(self, **_):
        return {"Items": [item for (_, sk), item in self.items.items() if sk.startswith("folder#")]}


@pytest.fixture
def registry(monkeypatch):
    table = _Registry()
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(run_registry._shared, "_table", lambda: table)
    monkeypatch.setattr("src.platform.aws.dynamo_transactions.dynamo_client", lambda: table)
    return table


def _manifest(body: bytes, name: str = "tf/plan.out") -> dict:
    key = "openci-tf/org/repo/run-1/infra/a/" + name
    return {
        "folder": "infra/a", "manifest_s3_uri": "s3://tmp/m", "manifest_sha256": "a" * 64,
        "entries": [{"name": name, "s3_uri": f"s3://tmp/{key}", "checksum": hashlib.sha256(body).hexdigest()}],
    }


def _persist(monkeypatch, body: bytes | None, *, action="plan", attempt=0, manifest=None, **kwargs):
    name = "destroy.plan.out" if action == "plan_destroy" else "tf/plan.out"
    manifest = manifest or _manifest(body or b"", name)
    monkeypatch.setattr(collect, "get_object_bytes", lambda *_: body)
    collect._persist_manifest_registry(
        run_id="run-1", folder="infra/a", account_id=_ACCOUNT, exec_id=f"exec-{attempt}", attempt=attempt,
        succeeded=True, manifest=manifest, error=None, credential_expired=False,
        plan_summary=collect._plan_summary(manifest, action=action, tmp_bucket="tmp"), **kwargs,
    )


def _api_row(monkeypatch, *, classes=("manifest", "text"), action="plan") -> dict:
    monkeypatch.setenv("API_CALLER_POLICY_JSON", json.dumps({_ROLE: {
        "trigger_ids": ["trigger-1"], "actions": ["plan", "drift", "report"],
        "artifact_classes": list(classes), "binary_plan": False,
    }}))
    monkeypatch.setattr(api, "get_run", lambda _: {"trigger_id": "trigger-1", "action": action})
    monkeypatch.setattr(api, "get_object_bytes", lambda *_: pytest.fail("a list read opened an artifact"), raising=False)
    response = api.handler({
        "routeKey": "GET /runs/{run_id}/folders", "pathParameters": {"run_id": "run-1"},
        "requestContext": {"authorizer": {"iam": {"userArn": _ROLE}}},
    }, None)
    assert response["statusCode"] == 200, response["body"]
    return json.loads(response["body"])["folders"][0]


@pytest.mark.parametrize("action", ["plan", "report", "plan_destroy"])
def test_the_api_and_the_pr_show_the_same_verified_totals(action, registry, monkeypatch):
    text = _text("tofu-mixed")
    _persist(monkeypatch, text.encode(), action=action)
    row = _api_row(monkeypatch)
    assert row["plan_counts"] == {"add": 3, "change": 2, "destroy": 3}
    assert _pairs(row["resource_changes"]) == _MIXED
    assert "resource_changes_truncated" not in row
    assert "drift_detected" not in row

    outcome = {"folder": "infra/a", "account_id": _ACCOUNT, "status": "succeeded", "succeeded": True}
    artifacts = {"destroy.plan.out" if action == "plan_destroy" else "tf/plan.out": text}
    table = summary([outcome], {"infra/a": artifacts}, action=action)
    comment = folder_comment("infra/a", outcome, artifacts, action=action)
    words = "1 to delete, 2 to replace, 1 to create, 2 to update"
    assert f"- ⚠️ `infra/a`: {words}" in table
    assert f" for `infra/a`: {words}\n" in comment
    assert "The plan prints this as 3 to add, 2 to change, 3 to destroy." in comment
    assert "drift" not in (table + comment).lower()


def test_drift_status_stands_apart_from_the_totals(registry, monkeypatch):
    _persist(monkeypatch, _text("terraform-outputs-only").encode(), action="drift", drift_detected=True)
    row = _api_row(monkeypatch, action="drift")
    assert row["drift_detected"] is True
    assert "plan_counts" not in row and "resource_changes" not in row


def test_render_does_not_drop_the_fields_collect_stored(registry, monkeypatch):
    _persist(monkeypatch, _text("tofu-mixed").encode())
    monkeypatch.setattr("src.platform.aws.run_registry.update_run_status", lambda *_, **__: None)
    registry_update._update_run_registry({"run_id": "run-1"}, [{
        "folder": "infra/a", "account_id": _ACCOUNT, "execution_id": "exec-0", "attempt": 0,
        "status": "succeeded", "succeeded": True, "manifest_s3_uri": "s3://tmp/m", "manifest_sha256": "a" * 64,
    }], "plan")
    assert _api_row(monkeypatch)["plan_counts"] == {"add": 3, "change": 2, "destroy": 3}


def test_a_new_attempt_never_shows_the_previous_plan(registry, monkeypatch):
    _persist(monkeypatch, _text("tofu-mixed").encode())
    _persist(monkeypatch, None, attempt=1)
    row = _api_row(monkeypatch)
    assert row["attempt"] == 1
    assert not {"plan_counts", "resource_changes", "resource_changes_truncated"} & row.keys()


def test_replay_accepts_a_row_written_before_the_fields_existed(registry, monkeypatch):
    _persist(monkeypatch, None)
    _persist(monkeypatch, _text("tofu-mixed").encode(), manifest=_manifest(_text("tofu-mixed").encode()))


def test_a_caller_without_plan_text_access_gets_totals_but_no_addresses(registry, monkeypatch):
    _persist(monkeypatch, _text("tofu-mixed").encode())
    row = _api_row(monkeypatch, classes=("manifest",))
    assert row["plan_counts"] == {"add": 3, "change": 2, "destroy": 3}
    assert not {"resource_changes", "resource_changes_truncated"} & row.keys()


def test_a_caller_without_plan_text_access_gets_the_place_of_an_error_but_not_its_text(registry, monkeypatch):
    place = {"stage": "validate", "file": "main.tf", "line": 3, "error_count": 2}
    details = {**place, "summary": "Cycle: aws_x.private_a, aws_x.private_b", "detail": "private_c", "address": "private_d"}
    _persist(monkeypatch, None, outcome_evidence={"failure_details": details})
    assert _api_row(monkeypatch)["failure_details"] == details
    limited = _api_row(monkeypatch, classes=("manifest",))
    assert limited["failure_details"] == place
    assert "private_" not in json.dumps(limited)


@pytest.mark.parametrize("stored", [None, b"No changes.", b"\xff"])
def test_expired_replaced_or_undecodable_text_gives_no_summary(stored, monkeypatch):
    manifest = _manifest(b"\xff" if stored == b"\xff" else _text("tofu-mixed").encode())
    monkeypatch.setattr(collect, "get_object_bytes", lambda *_: stored)
    assert collect._plan_summary(manifest, action="plan", tmp_bucket="tmp") is None


def test_no_plan_entry_and_mutations_give_no_summary(monkeypatch):
    monkeypatch.setattr(collect, "get_object_bytes", lambda *_: pytest.fail("nothing to read"))
    assert collect._plan_summary({"folder": "a", "entries": []}, action="plan", tmp_bucket="tmp") is None
    assert collect._plan_summary(_manifest(b""), action="apply", tmp_bucket="tmp") is None
    assert collect._plan_summary(_manifest(b""), action="plan", tmp_bucket="other") is None


@pytest.mark.parametrize(("totals", "title"), [
    ("0 to add, 3 to change, 2 to destroy", "2 to destroy, replacements included, 3 to change"),
    ("1 to add, 0 to change, 2 to destroy", "2 to destroy, replacements included, 1 to add"),
    ("0 to add, 0 to change, 0 to destroy", "no resource changes"),
])
def test_pipeline_step_title_names_every_kind_of_change(totals, title):
    outcomes = [{"folder": name, "account_id": _ACCOUNT, "succeeded": True} for name in ("a", "b")]
    rendered = pipeline_plan_preview_comment(
        outcomes, {"a": {"tf/plan.out": f"Plan: {totals}."}}, steps=[["a"], ["b"]]
    )
    assert f"<summary>Step 1/2 · <code>a</code> · {title}</summary>" in rendered
    assert "- Step 2/2 · ❔ `b`: change totals unknown" in rendered
    assert ": 1 folder without a result. Others: " in rendered
