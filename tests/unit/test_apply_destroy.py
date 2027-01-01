# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Apply/destroy grammar, intent gates, and script generation tests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from botocore.exceptions import ClientError, EndpointConnectionError

from src.core.models import FolderConfig, MutationVerbConfig, RepoSettings
from src.core.errors import ConfigValidationError
from src.domain.cmd_builder.cmd_resolver import resolve_commands
from src.domain.cmd_builder.script_generator import ScriptParams, render
from src.domain.command.grammar import parse_command
from src.domain.config.folder_config import (
    compact_folder_config_for_outer_state,
    parse_folder_config,
)
from src.domain.config.pipeline import Pipeline, Step
from src.domain.intent.plan_lookup import PlanLookupResult
from src.domain.intent.gates import evaluate_confirm_gates, evaluate_intent_gates
from src.domain.intent.models import FolderPlanPin, IntentGateFailure, IntentRecord
from src.domain.formatters.command_audit import append_audit_row, parse_audit_rows
from src.domain.intent.token import mint_token
from src.services.intent.confirm import confirm_intent
from src.services.intent.create import IntentCreationError, create_intent
from src.services.intent import handler as intent_handler
from src.services.intent.handler import confirm_handler, create_handler
from src.services.intent.registry import (
    delete_unused_intent,
    mark_intent_used,
    put_intent,
    get_intent,
)
from src.platform.aws.run_registry import RunRegistryError
from src.platform.github.client import GitHubClient, PullRequestState
from src.services.render.handler import _pipeline_mutation_footer
from tests.helpers.fake_locks_table import FakeLocksTable


@pytest.mark.parametrize(
    "text,action,folders,destroy,token",
    [
        ("tf plan --destroy infra/vpc", "plan", ["infra/vpc"], True, None),
        (
            "tf apply infra/vpc,infra/rds",
            "apply",
            ["infra/vpc", "infra/rds"],
            False,
            None,
        ),
        ("tf apply confirm abc123", "apply", [], False, "abc123"),
        ("tf destroy infra/vpc", "destroy", ["infra/vpc"], False, None),
        ("tf destroy confirm deadbeef", "destroy", [], False, "deadbeef"),
    ],
)
def test_apply_destroy_grammar(text, action, folders, destroy, token):
    cmd = parse_command(text)
    assert cmd.action == action
    assert cmd.folders == folders
    assert cmd.destroy_flag is destroy
    assert cmd.confirm_token == token


def test_folder_config_apply_destroy_default_false():
    config = parse_folder_config("account_alias: target\n")
    assert config.apply.allow is False
    assert config.destroy.allow is False


def test_folder_config_apply_destroy_explicit_true_rejected():
    with pytest.raises(ConfigValidationError, match="mapping with allow/grace_seconds"):
        parse_folder_config("account_alias: target\napply: true\ndestroy: true\n")


def test_folder_config_block_syntax_with_grace():
    config = parse_folder_config(
        "account_alias: target\n"
        "apply:\n  allow: true\n  grace_seconds: 30\n"
        "destroy:\n  allow: true\n"
    )
    assert config.apply.allow is True
    assert config.apply.grace_seconds == 30
    assert config.destroy.allow is True
    assert config.destroy.grace_seconds == 60


def test_compact_enabled_mutation_blocks_retain_default_grace_seconds():
    config = compact_folder_config_for_outer_state(
        {
            "account_alias": "target",
            "apply": {"allow": True, "grace_seconds": 15},
            "destroy": {"allow": True, "grace_seconds": 60},
        }
    )

    assert config["apply"] == {"allow": True, "grace_seconds": 15}
    assert config["destroy"] == {"allow": True, "grace_seconds": 60}
    assert FolderConfig(**config).resolved_grace_seconds("destroy") == 60


def test_apply_and_destroy_scripts_verify_sha256_and_apply_plan():
    for verb, artifact in (
        ("apply", "plan.tfplan"),
        ("destroy", "destroy.plan.tfplan"),
    ):
        script = render(ScriptParams(verb=verb, execution_target="lambda"))
        assert "download_and_verify_pinned_plan" in script
        assert "OPENCI_TF_PINNED_PLAN_SHA256" in script
        assert f'"{artifact}"' in script
        assert "tofu show" in script
        assert script.index("tofu show") < script.index("tofu apply")
        assert "tofu apply -no-color" in script


def test_plan_destroy_script_writes_destroy_plan_artifacts():
    script = render(ScriptParams(verb="plan_destroy", execution_target="lambda"))
    assert "destroy.plan.tfplan" in script
    assert "upload_destroy_plan_binary_artifact" in script
    assert "-destroy -out=" in script


def test_collect_accepts_destroy_plan_metadata_key_for_plan_destroy():
    from src.domain.engine.artifact_paths import build_folder_artifact_keys
    from src.services.run_folder.collect import _expected_plan_metadata_key

    keys = build_folder_artifact_keys(
        repo_name="org/repo", run_id="run-1", folder_path="infra/a"
    )

    assert _expected_plan_metadata_key("plan", keys) == keys.plan_metadata
    assert _expected_plan_metadata_key("report", keys) == keys.plan_metadata
    assert (
        _expected_plan_metadata_key("plan_destroy", keys) == keys.destroy_plan_metadata
    )


def test_cross_application_refusal_in_pinned_plan_helper():
    script = render(ScriptParams(verb="apply", execution_target="lambda"))
    assert "plan.tfplan" in script
    assert "destroy.plan.tfplan" in script
    assert "unsupported pinned plan artifact" in script


def test_intent_gate_apply_disabled_for_account(monkeypatch):
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda _: SimpleNamespace(account_id="123456789012", enable_apply=False),
    )
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="target", apply=MutationVerbConfig(allow=True)
            )
        },
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert (
        result.failures[0].message
        == "apply/destroy not enabled for account target (123456789012)"
    )


def test_intent_gate_apply_enabled_account_passes_folder_gate(monkeypatch):
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda alias: SimpleNamespace(
            account_id="123456789012" if alias == "target" else "210987654321",
            role_name="openci-tf-executor-readonly",
            poweruser_role_name="openci-tf-executor-poweruser",
            external_id="openci-tf-0123456789abcdef",
            max_ttl=3600,
            enable_apply=True,
        ),
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run",
        lambda **_kwargs: PlanLookupResult(
            match={
                "run_id": "plan-run",
                "plan_sha256": "b" * 64,
                "plan_artifact_name": "plan.tfplan",
                "tf_runtime": "tofu:1.10.6",
                "created_at": 1_700_000_000_000,
            }
        ),
    )
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="target", apply=MutationVerbConfig(allow=True)
            )
        },
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is True


def test_intent_gate_mixed_accounts_collects_all_enable_apply_failures(monkeypatch):
    def _load(alias: str):
        accounts = {
            "prod": SimpleNamespace(account_id="123456789012", enable_apply=False),
            "staging": SimpleNamespace(account_id="210987654321", enable_apply=False),
        }
        return accounts[alias]

    monkeypatch.setattr("src.domain.intent.gates.load_account_alias", _load)
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc", "infra/rds"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="prod", apply=MutationVerbConfig(allow=True)
            ),
            "infra/rds": FolderConfig(
                account_alias="staging", apply=MutationVerbConfig(allow=True)
            ),
        },
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert len(result.failures) == 2
    messages = {failure.message for failure in result.failures}
    assert messages == {
        "apply/destroy not enabled for account prod (123456789012)",
        "apply/destroy not enabled for account staging (210987654321)",
    }


def test_intent_gate_names_every_folder_on_an_unregistered_alias(monkeypatch):
    def _load(alias: str):
        raise ConfigValidationError(f"unknown account alias: {alias}")

    monkeypatch.setattr("src.domain.intent.gates.load_account_alias", _load)
    config = FolderConfig(account_alias="target", apply=MutationVerbConfig(allow=True))
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc", "infra/rds"],
        folder_configs={"infra/vpc": config, "infra/rds": config},
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    message = "account alias 'target' is invalid or not registered: unknown account alias: target"
    assert [(failure.folder, failure.message) for failure in result.failures] == [
        ("infra/vpc", message),
        ("infra/rds", message),
    ]


def test_intent_gate_folder_not_enabled(monkeypatch):
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda _: SimpleNamespace(account_id="123456789012", enable_apply=True, poweruser_role_name="writer"),
    )
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc"],
        folder_configs={"infra/vpc": FolderConfig(account_alias="target")},
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert "apply.allow: true" in result.failures[0].message


def test_intent_gate_refuses_stale_apply_plan_after_successful_mutation(monkeypatch):
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda _: SimpleNamespace(account_id="123456789012", enable_apply=True, poweruser_role_name="writer"),
    )

    def fake_lookup(**_kwargs):
        return PlanLookupResult(match=None, stale=True)

    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run", fake_lookup
    )
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="target", apply=MutationVerbConfig(allow=True)
            )
        },
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert result.failures[0].message == "stale plan — re-run tf plan infra/vpc"


def test_intent_gate_refuses_stale_destroy_plan_after_successful_mutation(monkeypatch):
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda _: SimpleNamespace(account_id="123456789012", enable_apply=True, poweruser_role_name="writer"),
    )

    def fake_lookup(**_kwargs):
        return PlanLookupResult(match=None, stale=True)

    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run", fake_lookup
    )
    result = evaluate_intent_gates(
        action="destroy",
        folders=["infra/vpc"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="target", destroy=MutationVerbConfig(allow=True)
            )
        },
        settings=RepoSettings(
            trigger_id="t", repo_name="o/r", git_url="https://github.com/o/r"
        ),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert (
        result.failures[0].message == "stale plan — re-run tf plan --destroy infra/vpc"
    )


def test_plan_lookup_marks_plan_stale_when_newer_mutation_succeeded(monkeypatch):
    from src.domain.intent.plan_lookup import find_newest_fresh_plan_run

    monkeypatch.setattr(
        "src.domain.intent.plan_lookup._plan_run_from_pointer", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        "src.domain.intent.plan_lookup._folder_plan_sha256",
        lambda *_args, **_kwargs: "c" * 64,
    )
    monkeypatch.setattr(
        "src.domain.intent.plan_lookup.list_runs_for_repo",
        lambda *_args, **_kwargs: (
            [
                {
                    "status": "succeeded",
                    "action": "plan_destroy",
                    "commit_hash": "a" * 40,
                    "notification_target": {"type": "github_pr", "pr_number": 1},
                    "run_id": "1700000000000.aaaaaaaa",
                },
                {
                    "status": "succeeded",
                    "action": "destroy",
                    "commit_hash": "a" * 40,
                    "notification_target": {"type": "github_pr", "pr_number": 1},
                    "run_id": "1700000001000.bbbbbbbb",
                },
            ],
            None,
        ),
    )

    def folder_record(run_id: str, folder: str):
        if run_id == "1700000001000.bbbbbbbb" and folder == "infra/vpc":
            return {"status": "succeeded"}
        if run_id == "1700000000000.aaaaaaaa":
            return {"status": "succeeded", "manifest_sha256": "d" * 64}
        return None

    monkeypatch.setattr(
        "src.domain.intent.plan_lookup.get_folder_record", folder_record
    )
    monkeypatch.setattr(
        "src.domain.intent.plan_lookup.get_run",
        lambda run_id: {"created_at": 1_700_000_000_000}
        if run_id == "1700000000000.aaaaaaaa"
        else None,
    )

    result = find_newest_fresh_plan_run(
        trigger_id="trigger",
        repo_name="o/r",
        pr_number=1,
        folder="infra/vpc",
        mutation_action="destroy",
        commit_hash="a" * 40,
        account_id="123456789012",
        expected_tf_runtime="tofu:1.10.6",
    )
    assert result.match is None
    assert result.stale is True


@pytest.fixture(autouse=True)
def _no_repository_rules(monkeypatch):
    monkeypatch.setattr("src.services.intent.create.resolve_rules", lambda *_, **__: (None, None))


def _github(_token_path: str) -> tuple[str, GitHubClient]:
    return "token", GitHubClient("token")


def _intent_gate_settings() -> RepoSettings:
    return RepoSettings(
        trigger_id="t",
        repo_name="o/r",
        git_url="https://github.com/o/r",
        ssm_openci_tf_github_token="/openci-tf/clone-token/test",
    )


def test_execution_history_is_paginated_and_never_truncated(monkeypatch):
    from src.platform.aws import s3

    client = Mock()
    monkeypatch.setattr(s3, "s3_client", lambda: client)
    pages = [
        {"CommonPrefixes": [{"Prefix": "pr/9.aaaaaaaa/"}], "IsTruncated": True, "NextContinuationToken": "next"},
        {"CommonPrefixes": [{"Prefix": "pr/10.bbbbbbbb/"}], "IsTruncated": False},
    ]
    client.list_objects_v2.side_effect = pages
    assert s3.list_execution_prefixes("tmp", "pr/", max_scan=2) == ("9.aaaaaaaa", "10.bbbbbbbb")
    assert client.list_objects_v2.call_args.kwargs["ContinuationToken"] == "next"
    client.list_objects_v2.side_effect = pages
    with pytest.raises(ValueError, match="budget"):
        s3.list_execution_prefixes("tmp", "pr/", max_scan=1)


def _plan_for_intent(monkeypatch, mutation, *, pointer=True, checked=False):
    """Collect a real manifest, then exercise creation and confirmation with in-memory stores."""
    from src.domain.engine import checks, run_artifact_layout
    from src.domain.engine.artifact_paths import build_folder_artifact_keys_for_run, serialize_execution_pointer
    from src.domain.intent import plan_lookup
    from src.platform.aws import s3
    from src.services.run_folder import collect
    from tests.unit.manifest_fixtures import complete_plan_object_mocks

    repo, folder, account = "o/r", "infra/vpc", "998038917735"
    action = "plan" if mutation == "apply" else "plan_destroy"
    kind = "plan" if mutation == "apply" else "destroy"
    head = "a" * 40
    old, newer = "9.aaaaaaaa", "10.bbbbbbbb"
    trusted = {"rules_commit": "b" * 40, "rules_tree": "c" * 40}
    if not checked:
        trusted = {"rules_commit": None, "rules_tree": None}
    current = dict(trusted)
    runs, folders, objects, manifests = {}, {}, {}, {}
    for name, value in (("TMP_BUCKET_NAME", "tmp"), ("DONE_BUCKET_NAME", "done"),
                        ("PACKAGE_BUCKET_NAME", "pkg"), ("RUN_REGISTRY_TABLE_NAME", "registry")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(run_artifact_layout, "get_run", runs.get)
    monkeypatch.setattr(collect, "publish_execution_pointer", lambda **kw: None)
    monkeypatch.setattr(collect, "put_json_create_only", lambda _, key, manifest: manifests.update({key: manifest}))
    def save_folder(**kw):
        if kw["checks"] is None:
            del kw["checks"]  # The registry omits checks for an unchecked plan.
        folders[kw["run_id"]] = kw
    monkeypatch.setattr(collect, "put_folder_attempt", save_folder)
    monkeypatch.setattr(plan_lookup, "get_folder_record", lambda run, _: folders.get(run))
    monkeypatch.setattr(plan_lookup, "get_run", runs.get)
    monkeypatch.setattr(plan_lookup, "get_bounded_json", lambda _, key, limit: manifests.get(key))
    monkeypatch.setattr(plan_lookup, "list_runs_for_repo", lambda *_, **kw: ([runs[old]], None))
    monkeypatch.setattr(plan_lookup, "list_execution_prefixes", lambda *_, **kw: tuple(runs))
    def read(bucket, key, max_bytes):
        if key.endswith(".env"):
            return serialize_execution_pointer(history.pointer_run) if pointer else None
        return objects.get(key)
    def info(bucket, key):
        body = objects[key]
        content_type = "application/json" if key.endswith("json") else "application/octet-stream"
        return {"content_length": len(body), "content_type": "text/plain" if key.endswith(".out") else content_type,
                "last_modified": datetime.now(timezone.utc), "checksum_sha256": hashlib.sha256(body).hexdigest()}
    for module in (s3, plan_lookup):
        monkeypatch.setattr(module, "get_object_bytes", read)
    monkeypatch.setattr(s3, "head_object", info)
    def commit(run, decision):
        runs[run] = dict(trigger_id="t", repo_name=repo, action=action, run_id=run, commit_hash=head,
                         status="failed" if decision == "deny" else "succeeded", created_at=100,
                         notification_target={"type": "github_pr", "pr_number": 1})
        dims = dict(repo_name=repo, run_id=run, commit_hash=head, account_id=account, folder=folder, attempt=0)
        keys = build_folder_artifact_keys_for_run(repo_name=repo, run_id=run, folder_path=folder, pr_number=1, pointer_type=kind)
        meta, default_head, default_read = complete_plan_object_mocks(
            **dims, execution_id=run, last_modified=datetime.now(timezone.utc), pr_number=1, pointer_type=kind,
        )
        meta.update(action=action, created_at="2099-08-10T00:00:00Z", expires_at="2099-08-11T00:00:00Z")
        if mutation == "destroy":
            meta.update(plan_s3_uri=f"s3://tmp/{keys.destroy_plan_tfplan}", sha256_s3_uri=f"s3://tmp/{keys.destroy_plan_sha256}",
                        metadata_s3_uri=f"s3://tmp/{keys.destroy_plan_metadata}")
        objects[meta["metadata_s3_uri"].removeprefix("s3://tmp/")] = json.dumps(meta).encode()
        objects[meta["plan_s3_uri"].removeprefix("s3://tmp/")] = b"x"
        output = keys.plan_out if mutation == "apply" else keys.destroy_plan_out
        objects[output] = (b"  # terraform_data.example must be replaced\n"
                           b"Plan: 1 to add, 0 to change, 2 to destroy.\n" if mutation == "apply"
                           else b"Plan: 0 to add, 0 to change, 2 to destroy.\n")
        findings = [{"name": "owner", "message": "Set the Owner tag.", "status": decision}]
        raw = json.dumps({"result": [{"expressions": [{"value": findings}]}]}).encode()
        if trusted["rules_tree"] is not None:
            objects[keys.checks_json] = checks.build_plan_checks(raw, metadata=meta, **trusted)
        monkeypatch.setattr(collect, "get_bounded_json", lambda *_: meta)
        monkeypatch.setattr(s3, "get_bounded_json", lambda *_: meta)
        monkeypatch.setattr(collect, "head_object", lambda bucket, key: info(bucket, key) if key in objects else default_head(bucket, key))
        monkeypatch.setattr(collect, "get_object_bytes", default_read)
        return collect.handler(dict(**dims, **trusted, action=action, succeeded=True, exec_id=run,
                                    pipeline_plan_focus=True, pointers={"plan_metadata": meta["metadata_s3_uri"]}), None)

    assert commit(old, "warn")["succeeded"]
    def resolve(url, *, repo_name, token):
        assert (url, repo_name, token) == ("https://github.com/o/r", repo, "token")
        return current["rules_commit"], current["rules_tree"]
    for service in ("create", "confirm"):
        monkeypatch.setattr(f"src.services.intent.{service}.resolve_rules", resolve)
    settings = _intent_gate_settings()
    monkeypatch.setattr("src.services.intent.create.get_repo_settings", lambda *_, **kw: settings)
    reviews = [{"state": "APPROVED", "user": {"id": 1}, "submitted_at": "2026-01-01T00:00:01Z",
                "commit_id": head}]
    def review_pages(self, url):
        assert settings.require_approval and url.endswith("/reviews")
        return [[review] for review in reviews]
    monkeypatch.setattr(GitHubClient, "_pages", review_pages)
    config = FolderConfig(account_alias="target", apply=MutationVerbConfig(allow=True),
                          destroy=MutationVerbConfig(allow=mutation == "destroy"),
                          state_bucket="shared-state", state_key="team/vpc.tfstate")
    monkeypatch.setattr("src.services.intent.create._folder_configs_for_intent", lambda **kw: {folder: config})
    alias = SimpleNamespace(
        account_id=account, role_name="openci-tf-executor-readonly", poweruser_role_name="openci-tf-executor-poweruser",
        external_id="openci-tf-0123456789abcdef", max_ttl=3600, enable_apply=True,
    )
    monkeypatch.setattr("src.domain.intent.gates.load_account_alias", lambda _: alias)
    intents = []
    monkeypatch.setattr("src.services.intent.create.put_intent", intents.append)
    args = dict(action=mutation, trigger_id="t", commit_hash=head, pr_number=1)
    def request():
        return create_intent(**args, folders=[folder], requested_comment_id=1, requested_comment_body=f"tf {mutation} {folder}",
                             github=_github)
    def publish():
        assert request()[0] is None
        history.record = replace(intents[-1], intent_comment_id=2)

    monkeypatch.setattr("src.services.intent.confirm.get_intent", lambda _: history.record)
    def consume(*_, **kw):
        history.record = replace(history.record, used=True)
        return history.record
    used = Mock(side_effect=consume)
    monkeypatch.setattr("src.services.intent.confirm.mark_intent_used", used)
    def confirm():
        return confirm_intent(**args, token=history.record.token, repo_name=repo,
                              settings={"git_url": "https://github.com/o/r", "ssm_openci_tf_github_token": "/token"},
                              github=_github)

    history = SimpleNamespace(
        pointer_run=old,
        args=args, folder=folder, old=old, newer=newer, trusted=trusted, current=current,
        runs=runs, folders=folders, objects=objects, manifests=manifests, commit=commit,
        settings=settings, alias=alias, reviews=reviews, intents=intents, request=request,
        publish=publish, confirm=confirm, used=used,
    )
    return history


@pytest.mark.parametrize("mutation", ["apply", "destroy"])
@pytest.mark.parametrize("intervening", ["apply", "destroy"])
@pytest.mark.parametrize("folder_status", ["succeeded", "failed", None])
def test_failed_outer_mutation_uses_the_selected_folder_result(
    monkeypatch, mutation, intervening, folder_status
):
    from src.domain.intent import plan_lookup

    plan = _plan_for_intent(monkeypatch, mutation)
    plan.publish()
    prior = plan.runs[plan.old]
    later = {**prior, "run_id": plan.newer, "action": intervening, "status": "failed"}
    monkeypatch.setattr(plan_lookup, "list_runs_for_repo", lambda *a, **kw: ([later, prior], None))
    if folder_status:
        plan.folders[plan.newer] = {"status": folder_status}

    failures, confirmed = plan.confirm()
    failure, issued = plan.request()
    if folder_status == "succeeded":
        assert confirmed is None and failures[0].folder == plan.folder
        plan.used.assert_not_called()
        assert issued is None and "stale plan" in failure.message
    else:
        assert not failures and confirmed["source_plan_run_id"] == plan.old
        plan.used.assert_called_once()
        assert failure is None and issued["source_run_id"] == plan.old


@pytest.mark.parametrize("mutation", ["apply", "destroy"])
@pytest.mark.parametrize("stage", ["issue", "confirm"])
def test_missing_writer_blocks_even_a_matching_legacy_pin(monkeypatch, mutation, stage):
    plan = _plan_for_intent(monkeypatch, mutation)
    if stage == "confirm":
        plan.publish()
        # An intent issued before this gate could freeze the missing writer.
        pin, = plan.record.folder_pins
        binding = {**pin.account_binding, "poweruser_role_name": None}
        plan.record = replace(plan.record, folder_pins=(replace(pin, account_binding=binding),))
    plan.alias.poweruser_role_name = None
    if stage == "issue":
        failure, issued = plan.request()
        assert issued is None and not plan.intents
    else:
        failures, confirmed = plan.confirm()
        assert confirmed is None
        plan.used.assert_not_called()
        failure, = failures
    assert failure.folder == plan.folder and "poweruser_role_name" in failure.message


@pytest.mark.parametrize("mutation", ["apply", "destroy"])
@pytest.mark.parametrize("intact", [True, False], ids=["prompt", "unknown_counts"])
def test_prompt_shows_verified_plan_and_exact_token_block(monkeypatch, mutation, intact):
    plan = _plan_for_intent(monkeypatch, mutation)
    head, repo, folder = plan.args["commit_hash"], plan.settings.repo_name, plan.folder
    if not intact:
        output = next(k for k in plan.objects if k.endswith("plan.out"))
        plan.objects[output] = b"Plan: 0 to add, 0 to change, 0 to destroy."
    posted = []
    monkeypatch.setattr(intent_handler, "_current_pr_head_sha", lambda *a, **kw: head)
    monkeypatch.setattr(intent_handler, "_post_comment", lambda pr, body: posted.append(body) or 2)
    monkeypatch.setattr(intent_handler, "store_intent_comment_metadata", lambda *a, **kw: None)
    monkeypatch.setattr(intent_handler, "_terminalize_intent_create_run", lambda *a: None)
    monkeypatch.setattr(intent_handler, "get_github_token", lambda path: "token")
    result = create_handler(dict(action=mutation, folders=[folder], settings={"ssm_openci_tf_github_token": "/token"},
                                 webhook_info=dict(**plan.args, repo_name=repo, comment_id=1,
                                                   comment_body=f"tf {mutation} {folder}")), None)
    assert result["intent_created"]
    [body], [intent] = posted, plan.intents
    assert head in body and plan.old in body and plan.alias.account_id in body and "shared-state/team/vpc.tfstate" in body
    assert plan.alias.external_id not in body
    if intact:
        assert "2 to destroy" in body and "Warning" in body
        if mutation == "apply":
            assert "replacement" in body.lower()
    else:
        assert "unknown" in body.lower() and "0 to destroy" not in body
    assert f"tf {mutation} confirm {intent.token}" in body
    assert body.endswith("```json\n" + json.dumps({
        "intent_id": intent.intent_id, "confirm_token": intent.token, "expires_at": intent.expires_at,
        "pipeline": None, "step": None,
    }) + "\n```")


@pytest.mark.parametrize("mutation", ["apply", "destroy"])
def test_review_must_match_head_and_survives_comment(monkeypatch, mutation):
    plan = _plan_for_intent(monkeypatch, mutation)
    plan.settings.require_approval = True
    review = plan.reviews[0]
    review["commit_id"] = "b" * 40
    assert plan.request()[0] and not plan.intents
    review["commit_id"] = plan.args["commit_hash"]
    plan.reviews.append({**review, "state": "COMMENTED", "submitted_at": "2026-01-01T00:00:02Z"})
    plan.publish()
    assert plan.confirm()[1] and plan.used.call_count == 1


@pytest.mark.parametrize("mutation", ["apply", "destroy"])
@pytest.mark.parametrize("scenario", [
    "missing_manifest", "missing_metadata", "expired", "binary_changed", "mutation", "disabled",
    "changed_binding", "withdrawn", "changes_requested", "newly_required", "missing_folder",
])
def test_confirmation_rechecks_the_original_plan_and_authorization(monkeypatch, mutation, scenario):
    from src.domain.intent import plan_lookup

    plan = _plan_for_intent(monkeypatch, mutation)
    plan.settings.require_approval = scenario in {"withdrawn", "changes_requested"}
    plan.publish()
    if scenario == "missing_manifest":
        plan.manifests.clear()
    elif scenario == "missing_metadata":
        del plan.objects[next(k for k in plan.objects if k.endswith("plan-metadata.json"))]
    elif scenario == "expired":
        monkeypatch.setattr(plan_lookup, "_metadata_expired", lambda expiry: True)
    elif scenario == "binary_changed":
        plan.objects[next(k for k in plan.objects if k.endswith(".tfplan"))] = b"y"
    elif scenario == "mutation":
        prior = plan.runs[plan.old]
        intervening = {**prior, "run_id": plan.newer, "action": mutation}
        plan.folders[plan.newer] = {"status": "succeeded"}
        monkeypatch.setattr(plan_lookup, "list_runs_for_repo", lambda *_, **kw: ([intervening, prior], None))
    elif scenario == "disabled":
        plan.alias.enable_apply = False
    elif scenario == "changed_binding":
        plan.alias.poweruser_role_name = "other-executor-poweruser"
    elif scenario == "withdrawn":
        plan.reviews[0]["state"] = "DISMISSED"
    elif scenario == "changes_requested":
        plan.reviews.append({**plan.reviews[0], "state": "CHANGES_REQUESTED", "submitted_at": "2026-01-01T00:00:02Z"})
    elif scenario == "newly_required":
        plan.settings.require_approval = True
        plan.reviews.clear()
    elif scenario == "missing_folder":
        plan.folders.clear()
    failures, confirmed = plan.confirm()
    assert failures and confirmed is None
    plan.used.assert_not_called()


@pytest.mark.parametrize(("mutation", "pointer", "scenario"), [
    ("apply", True, "newer_denial"), ("apply", False, "newer_denial"), ("destroy", True, "newer_denial"),
    ("apply", True, "unchecked_replan"), ("apply", True, "checked_replan"), ("destroy", True, "unchecked_replan"),
])
def test_intent_and_confirmation_after_same_head_plan(monkeypatch, mutation, pointer, scenario):
    from src.domain.intent import plan_lookup

    plan = _plan_for_intent(monkeypatch, mutation, pointer=pointer, checked=scenario != "unchecked_replan")
    plan.publish()
    old, newer, folder = plan.old, plan.newer, plan.folder
    current, trusted, runs, folders, objects = plan.current, plan.trusted, plan.runs, plan.folders, plan.objects
    request, confirm, commit, used, intents = plan.request, plan.confirm, plan.commit, plan.used, plan.intents
    if scenario in {"unchecked_replan", "checked_replan"}:
        assert commit(newer, "warn")["succeeded"]
        plan.pointer_run = newer
        failures, confirmed = confirm()
        if scenario == "unchecked_replan":
            assert not failures and confirmed["folder_pins"][folder]["source_run_id"] == old
            used.assert_called_once()
        else:
            assert failures and confirmed is None
            used.assert_not_called()
        assert request()[1]["source_run_id"] == newer
        return

    current["rules_commit"] = "d" * 40  # unrelated default-branch commit
    assert confirm()[1]["source_plan_run_id"] == old
    assert confirm()[1] is None and used.call_count == 1
    assert request()[0] is None
    plan.record = replace(intents[-1], intent_comment_id=3)
    current["rules_tree"] = "e" * 40
    assert request()[1] is None and confirm()[1] is None
    current.update(rules_commit=None, rules_tree=None)
    assert request()[1] is None and confirm()[1] is None
    current.update(trusted)
    runs[old]["status"] = "failed"  # a later folder blocked the same plan run
    assert request()[1] is None and confirm()[1] is None
    runs[old]["status"] = "succeeded"
    key = next(k for k in objects if k.endswith("checks.json"))
    saved = objects[key]
    objects[key] = saved + b" "
    assert request()[1] is None and confirm()[1] is None
    objects[key] = saved
    binary = next(k for k in objects if k.endswith(".tfplan"))
    objects[binary] = b"y"
    assert request()[1] is None and confirm()[1] is None
    objects[binary] = b"x"
    plan.record = replace(plan.record, folder_pins=(replace(plan.record.folder_pins[0], plan_sha256="f" * 64),))
    assert confirm()[1] is None
    plan.record = replace(intents[-1], intent_comment_id=3)
    # A newer incomplete decision visible only in the registry must also stop both routes.
    pending = {**runs[old], "run_id": newer, "status": "running"}
    monkeypatch.setattr(plan_lookup, "list_runs_for_repo", lambda *_, **kw: ([pending, runs[old]], None))
    assert request()[1] is None and confirm()[1] is None
    monkeypatch.setattr(plan_lookup, "list_runs_for_repo", lambda *_, **kw: ([runs[old]], None))
    assert not commit(newer, "deny")["succeeded"]
    assert folders.pop(newer)["checks"][0]["status"] == "deny"  # before the folder transaction becomes visible
    assert request()[1] is None and confirm()[1] is None
    assert used.call_count == 1 and len(intents) == 2


def _phase4_pipeline() -> Pipeline:
    return Pipeline(
        name="data/primary",
        steps=(
            Step(("infra/vpc",)),
            Step(("infra/rds", "infra/ec2")),
            Step(("infra/db",)),
        ),
    )


def _phase4_configs() -> dict[str, FolderConfig]:
    return {
        folder: FolderConfig(
            account_alias="target", apply=MutationVerbConfig(allow=True)
        )
        for folder in ["infra/vpc", "infra/rds", "infra/ec2", "infra/db"]
    }


def _phase4_record(folders: list[str]) -> IntentRecord:
    return IntentRecord(
        token="abc123",
        trigger_id="t",
        pr_number=1,
        action="apply",
        source_run_id="plan-run",
        folders=tuple(folders),
        commit_hash="a" * 40,
        folder_pins=(),
        expires_at=9999999999,
    )


def test_apply_pipeline_intent_checks_all_pipeline_folders_before_step(monkeypatch):
    calls: list[list[str]] = []

    def _fake_gates(**kwargs):
        folders = list(kwargs["folders"])
        calls.append(folders)
        if "infra/db" in folders:
            return SimpleNamespace(
                ok=False,
                failures=[IntentGateFailure("db blocks apply", folder="infra/db")],
                record=None,
            )
        return SimpleNamespace(ok=True, failures=[], record=_phase4_record(folders))

    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "h" * 64),
    )
    monkeypatch.setattr("src.services.intent.create.evaluate_intent_gates", _fake_gates)
    monkeypatch.setattr(
        "src.services.intent.create.put_intent",
        lambda _record: pytest.fail("blocked pipeline must not store an intent"),
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=1,
        github=_github,
    )

    assert record is None
    assert failure == IntentGateFailure("db blocks apply", folder="infra/db")
    assert calls == [["infra/vpc", "infra/rds", "infra/ec2", "infra/db"]]


def test_apply_pipeline_intent_scopes_record_to_requested_step(monkeypatch):
    stored: list[IntentRecord] = []

    def _fake_gates(**kwargs):
        folders = list(kwargs["folders"])
        return SimpleNamespace(ok=True, failures=[], record=_phase4_record(folders))

    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "c" * 64),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: {
            "pipeline_sha256": "c" * 64,
            "run_id": "prior.apply",
            "pipeline_checkpoint_completed_at": 1_700_000_000,
        },
    )
    monkeypatch.setattr("src.services.intent.create.evaluate_intent_gates", _fake_gates)
    monkeypatch.setattr(
        "src.services.intent.create.put_intent", lambda record: stored.append(record)
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=2,
        github=_github,
    )

    assert failure is None
    assert record is not None
    assert record["folders"] == ["infra/rds"]
    assert record["pipeline"] == "data/primary"
    assert record["step_index"] == 2
    assert record["step_count"] == 4
    assert record["pipeline_sha256"] == "c" * 64
    assert stored[0].folders == ("infra/rds",)


def _us08_two_step_pipeline() -> Pipeline:
    return Pipeline(
        name="primary-msg",
        steps=(
            Step(("terraform/primary/ap-northeast-1/03-sqs",)),
            Step(("terraform/primary/ap-northeast-1/06-sns-topic",)),
        ),
    )


def _us08_two_step_configs() -> dict[str, FolderConfig]:
    return {
        folder: FolderConfig(
            account_alias="target", apply=MutationVerbConfig(allow=True)
        )
        for folder in [
            "terraform/primary/ap-northeast-1/03-sqs",
            "terraform/primary/ap-northeast-1/06-sns-topic",
        ]
    }


def test_pipeline_apply_step_2_rejects_plan_before_prior_checkpoint(monkeypatch):
    step2 = "terraform/primary/ap-northeast-1/06-sns-topic"
    plan_run_id = "1787688123671.7e34ddd6"

    def fake_lookup(**kwargs):
        if kwargs["folder"] == step2:
            return PlanLookupResult(
                match={
                    "run_id": plan_run_id,
                    "folder": step2,
                    "plan_sha256": "a" * 64,
                    "plan_artifact_name": "plan.tfplan",
                    "tf_runtime": "terraform",
                    "created_at": 1_787_688_123_671,
                }
            )
        return PlanLookupResult(match=None)

    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (
            _us08_two_step_pipeline(),
            _us08_two_step_configs(),
            "p" * 64,
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: {
            "pipeline_sha256": "p" * 64,
            "run_id": "1788002834366.faf33c46",
            "pipeline_checkpoint_completed_at": 1_788_002_834_366,
        },
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda alias: SimpleNamespace(
            account_id="123456789012",
            role_name="openci-tf-executor-readonly",
            poweruser_role_name="openci-tf-executor-poweruser",
            external_id="openci-tf-0123456789abcdef",
            max_ttl=3600,
            enable_apply=True,
        ),
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run", fake_lookup
    )
    monkeypatch.setattr(
        "src.services.intent.create.put_intent",
        lambda _record: pytest.fail("stale pipeline plan must not store an intent"),
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="primary-msg",
        pipeline_step=2,
        github=_github,
    )

    assert record is None
    assert failure is not None
    assert "fresh plan" in failure.message


def test_pipeline_apply_step_2_accepts_fresh_plan_after_prior_checkpoint(monkeypatch):
    step2 = "terraform/primary/ap-northeast-1/06-sns-topic"
    plan_run_id = "1788002924418.7e34ddd6"
    stored: list[IntentRecord] = []

    def fake_lookup(**kwargs):
        if kwargs["folder"] == step2:
            return PlanLookupResult(
                match={
                    "run_id": plan_run_id,
                    "folder": step2,
                    "plan_sha256": "a" * 64,
                    "plan_artifact_name": "plan.tfplan",
                    "tf_runtime": "terraform",
                    "created_at": 1_788_002_924_418,
                }
            )
        return PlanLookupResult(match=None)

    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (
            _us08_two_step_pipeline(),
            _us08_two_step_configs(),
            "p" * 64,
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: {
            "pipeline_sha256": "p" * 64,
            "run_id": "1788002834366.faf33c46",
            "pipeline_checkpoint_completed_at": 1_788_002_834_366,
        },
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.load_account_alias",
        lambda alias: SimpleNamespace(
            account_id="123456789012",
            role_name="openci-tf-executor-readonly",
            poweruser_role_name="openci-tf-executor-poweruser",
            external_id="openci-tf-0123456789abcdef",
            max_ttl=3600,
            enable_apply=True,
        ),
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run", fake_lookup
    )
    monkeypatch.setattr(
        "src.services.intent.create.put_intent", lambda record: stored.append(record)
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="primary-msg",
        pipeline_step=2,
        github=_github,
    )

    assert failure is None
    assert record is not None
    assert record["folders"] == [step2]
    assert record["source_run_id"] == plan_run_id
    assert stored[0].folders == (step2,)


def test_pipeline_apply_step_2_refused_when_step_1_not_applied(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (
            _us08_two_step_pipeline(),
            _us08_two_step_configs(),
            "p" * 64,
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run",
        lambda **_kwargs: pytest.fail(
            "missing step 1 anchor must reject before plan lookup"
        ),
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="primary-msg",
        pipeline_step=2,
        github=_github,
    )

    assert record is None
    assert failure is not None
    assert (
        failure.message
        == "pipeline primary-msg step 2 requires a completed apply of step 1 first"
    )


def test_apply_pipeline_intent_rejects_pipeline_hash_mismatch(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "new"),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: {
            "pipeline_sha256": "old",
            "run_id": "prior.apply",
            "pipeline_checkpoint_completed_at": 1_700_000_000,
        },
    )
    monkeypatch.setattr(
        "src.services.intent.create.evaluate_intent_gates",
        lambda **_kwargs: pytest.fail("hash mismatch must reject before gates"),
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=2,
        github=_github,
    )

    assert record is None
    assert failure is not None
    assert (
        failure.message
        == "pipeline data/primary changed since step 1 was applied; restart from step 1"
    )


def test_apply_pipeline_intent_rejects_missing_prior_step_anchor(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "h" * 64),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.create.evaluate_intent_gates",
        lambda **_kwargs: pytest.fail("missing anchor must reject before gates"),
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=3,
        github=_github,
    )

    assert record is None
    assert failure is not None
    assert (
        failure.message
        == "pipeline data/primary step 3 requires a completed apply of step 2 first"
    )


def test_apply_pipeline_intent_propagates_prior_step_registry_errors(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "h" * 64),
    )

    def _fail_registry(**_kwargs):
        raise RunRegistryError("registry query failed")

    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        _fail_registry,
    )

    with pytest.raises(IntentCreationError, match="registry query failed"):
        create_intent(
            action="apply",
            folders=[],
            trigger_id="t",
            pr_number=1,
            commit_hash="a" * 40,
            pipeline="data/primary",
            pipeline_step=2,
            github=_github,
        )


def test_apply_pipeline_intent_accepts_same_hash_prior_step_from_previous_day(
    monkeypatch,
):
    stored: list[IntentRecord] = []

    def _fake_gates(**kwargs):
        folders = list(kwargs["folders"])
        return SimpleNamespace(ok=True, failures=[], record=_phase4_record(folders))

    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "w" * 64),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: {
            "pipeline_sha256": "w" * 64,
            "pipeline_checkpoint_completed_at": 1_700_000_000 - 86_400,
            "run_id": "prior.apply",
        },
    )
    monkeypatch.setattr("src.services.intent.create.evaluate_intent_gates", _fake_gates)
    monkeypatch.setattr(
        "src.services.intent.create.put_intent", lambda record: stored.append(record)
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=2,
        github=_github,
    )

    assert failure is None
    assert record is not None
    assert stored[0].step_index == 2


def test_apply_pipeline_intent_accepts_whitespace_only_pipeline_change(monkeypatch):
    stored: list[IntentRecord] = []

    def _fake_gates(**kwargs):
        folders = list(kwargs["folders"])
        return SimpleNamespace(ok=True, failures=[], record=_phase4_record(folders))

    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "canonical"),
    )
    monkeypatch.setattr(
        "src.services.intent.create.find_latest_successful_pipeline_checkpoint",
        lambda **_kwargs: {
            "pipeline_sha256": "canonical",
            "run_id": "prior.apply",
            "pipeline_checkpoint_completed_at": 1_700_000_000,
        },
    )
    monkeypatch.setattr("src.services.intent.create.evaluate_intent_gates", _fake_gates)
    monkeypatch.setattr(
        "src.services.intent.create.put_intent", lambda record: stored.append(record)
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=2,
        github=_github,
    )

    assert failure is None
    assert record is not None
    assert stored[0].pipeline_sha256 == "canonical"


def test_apply_pipeline_intent_rejects_step_out_of_range(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.create._pipeline_for_intent",
        lambda **_kwargs: (_phase4_pipeline(), _phase4_configs(), "h" * 64),
    )

    failure, record = create_intent(
        action="apply",
        folders=[],
        trigger_id="t",
        pr_number=1,
        commit_hash="a" * 40,
        pipeline="data/primary",
        pipeline_step=5,
        github=_github,
    )

    assert record is None
    assert failure is not None
    assert "step_count=4" in failure.message


def test_pipeline_apply_footer_renders_next_step_and_completion():
    event = {
        "webhook_info": {
            "pipeline": "data/primary",
            "pipeline_step_index": 1,
            "pipeline_step_count": 2,
        }
    }
    outcomes = [{"folder": "infra/vpc", "status": "succeeded", "succeeded": True}]

    assert (
        _pipeline_mutation_footer(event, "apply", outcomes, [])
        == "> [!NOTE]\n> Replan with `tf plan pipeline data/primary`.\n"
        "> After reviewing the result, post `tf apply pipeline data/primary step 2`."
    )

    complete_event = {
        "webhook_info": {
            "pipeline": "data/primary",
            "pipeline_step_index": 2,
            "pipeline_step_count": 2,
        }
    }
    assert (
        _pipeline_mutation_footer(complete_event, "apply", outcomes, [])
        == "> [!NOTE]\n> Every step of pipeline `data/primary` has a confirmed success (2 folders applied)."
    )
    assert _pipeline_mutation_footer(event, "apply", [{"status": "failed"}], []) is None


def test_pipeline_apply_footer_destroy_renders_next_step():
    event = {
        "webhook_info": {
            "pipeline": "data/primary",
            "pipeline_step_index": 1,
            "pipeline_step_count": 2,
        }
    }
    outcomes = [{"folder": "infra/vpc", "status": "succeeded", "succeeded": True}]
    assert (
        _pipeline_mutation_footer(event, "destroy", outcomes, [])
        == "> [!NOTE]\n> Replan with `tf plan --destroy pipeline data/primary`.\n"
        "> After reviewing the result, post `tf destroy pipeline data/primary step 2`."
    )


@patch("src.domain.accounts.aliases.get_account_alias")
def test_intent_gate_unknown_account_alias_refusal(get_account_alias):
    get_account_alias.side_effect = ValueError("Unknown account alias: 'missing'")
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="missing", apply=MutationVerbConfig(allow=True)
            )
        },
        settings=_intent_gate_settings(),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert len(result.failures) == 1
    assert result.failures[0].folder == "infra/vpc"
    assert result.failures[0].message == (
        "account alias 'missing' is invalid or not registered: Unknown account alias: 'missing'"
    )


@patch("src.domain.accounts.aliases.get_account_alias")
def test_intent_gate_malformed_account_alias_refusal(get_account_alias):
    get_account_alias.return_value = {"account_id": "invalid", "role_name": "bad role!"}
    result = evaluate_intent_gates(
        action="apply",
        folders=["infra/vpc"],
        folder_configs={
            "infra/vpc": FolderConfig(
                account_alias="broken", apply=MutationVerbConfig(allow=True)
            )
        },
        settings=_intent_gate_settings(),
        pr_number=1,
        commit_hash="a" * 40,
    )
    assert result.ok is False
    assert result.failures[0].message == (
        "account alias 'broken' is invalid or not registered: account alias has invalid account_id"
    )


@patch("src.domain.accounts.aliases.get_account_alias")
def test_create_handler_unknown_account_alias_returns_intent_failed(
    get_account_alias, monkeypatch
):
    get_account_alias.side_effect = ValueError("Unknown account alias: 'missing'")
    monkeypatch.setattr(
        "src.services.intent.create._folder_configs_for_intent",
        lambda **_kwargs: {
            "infra/vpc": FolderConfig(
                account_alias="missing", apply=MutationVerbConfig(allow=True)
            )
        },
    )
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_github_token",
        lambda _path: "github-token",
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )

    event = {
        "action": "apply",
        "run_id": "intent-run-unknown-alias",
        "folders": ["infra/vpc"],
        "webhook_info": {"pr_number": 1, "trigger_id": "t", "repo_name": "o/r"},
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }
    result = create_handler(event, None)
    assert result["intent_failed"] is True
    assert result["intent_failures"] == [
        "account alias 'missing' is invalid or not registered: Unknown account alias: 'missing'"
    ]


@patch("src.domain.accounts.aliases.get_account_alias")
def test_create_handler_malformed_account_alias_returns_intent_failed(
    get_account_alias, monkeypatch
):
    get_account_alias.return_value = {"account_id": "invalid", "role_name": "bad role!"}
    monkeypatch.setattr(
        "src.services.intent.create._folder_configs_for_intent",
        lambda **_kwargs: {
            "infra/vpc": FolderConfig(
                account_alias="broken", apply=MutationVerbConfig(allow=True)
            )
        },
    )
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_github_token",
        lambda _path: "github-token",
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )

    event = {
        "action": "apply",
        "run_id": "intent-run-malformed-alias",
        "folders": ["infra/vpc"],
        "webhook_info": {"pr_number": 1, "trigger_id": "t", "repo_name": "o/r"},
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }
    result = create_handler(event, None)
    assert result["intent_failed"] is True
    assert result["intent_failures"] == [
        "account alias 'broken' is invalid or not registered: account alias has invalid account_id"
    ]


@patch("src.domain.accounts.aliases.get_account_alias")
def test_create_handler_failure_posts_context_before_deleting_command(
    get_account_alias, monkeypatch
):
    get_account_alias.side_effect = ValueError("Unknown account alias: 'missing'")
    monkeypatch.setattr(
        "src.services.intent.create._folder_configs_for_intent",
        lambda **_kwargs: {
            "infra/vpc": FolderConfig(
                account_alias="missing", apply=MutationVerbConfig(allow=True)
            )
        },
    )
    monkeypatch.setattr(
        "src.services.intent.create.get_repo_settings",
        lambda *_args, **_kwargs: _intent_gate_settings(),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_github_token",
        lambda _path: "github-token",
    )
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    posted: list[str] = []
    deleted: list[int | None] = []
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda _pull_request, body: posted.append(body) or 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_triggering_comment_after_replacement",
        lambda _pull_request, comment_id: deleted.append(comment_id),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )

    event = {
        "action": "apply",
        "run_id": "intent-run-failure-context",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
            "commit_hash": "a" * 40,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = create_handler(event, None)

    assert result["intent_failed"] is True
    assert deleted == [44]
    assert len(posted) == 1
    assert "### openci-tf command" in posted[0]
    assert "- command: `tf apply infra/vpc`" in posted[0]
    assert "- triggering comment id: `44` (removed after acknowledgement)" in posted[0]
    assert "## tf apply refused" in posted[0]


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_moved_head_before_issuance_refuses_without_creating_token(monkeypatch, action):
    issue = Mock(return_value=(None, None))
    monkeypatch.setattr(intent_handler, "create_intent", issue)
    monkeypatch.setattr(intent_handler, "_current_pr_head_sha", lambda *a, **kw: "b" * 40)
    monkeypatch.setattr(intent_handler, "_post_comment", lambda pr, body: 2)
    monkeypatch.setattr(intent_handler, "_delete_triggering_comment_after_replacement", lambda *a: None)
    monkeypatch.setattr(intent_handler, "_terminalize_intent_create_run", lambda *a: None)
    result = create_handler({
        "action": action, "settings": {}, "folders": ["infra/vpc"],
        "webhook_info": {"pr_number": 1, "trigger_id": "t", "repo_name": "o/r",
                         "comment_id": 1, "commit_hash": "a" * 40},
    }, None)
    issue.assert_not_called()
    assert result["intent_failed"] and "moved" in result["intent_failures"][0]


def test_create_handler_success_keeps_requested_command_until_terminal_render(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    create_kwargs: dict[str, object] = {}

    def fake_create_intent(**kwargs):
        create_kwargs.update(kwargs)
        return (
            None,
            {
                "token": "abc123",
                "intent_id": "intent-0011223344556677",
                "trigger_id": "t",
                "pr_number": 1,
                "action": "apply",
                "source_run_id": "plan-run",
                "folders": ["infra/vpc"],
                "commit_hash": "a" * 40,
                "expires_at": 9999999999,
                "requested_comment_id": kwargs["requested_comment_id"],
                "requested_comment_body": kwargs["requested_comment_body"],
            },
        )

    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        fake_create_intent,
    )
    metadata_updates: list[dict[str, object]] = []
    monkeypatch.setattr(
        "src.services.intent.handler.store_intent_comment_metadata",
        lambda _token, **kwargs: metadata_updates.append(kwargs),
    )
    deleted: list[int | None] = []
    posted: list[str] = []
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda _pull_request, body: posted.append(body) or 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_triggering_comment_after_replacement",
        lambda _pull_request, comment_id: deleted.append(comment_id),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )

    event = {
        "action": "apply",
        "run_id": "intent-run-success",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = create_handler(event, None)

    assert result["intent_created"] is True
    assert "intent_token" not in result
    assert "abc123" not in json.dumps(result)
    assert create_kwargs["requested_comment_id"] == 44
    assert create_kwargs["requested_comment_body"] == "tf apply infra/vpc"
    assert metadata_updates == [{"intent_comment_id": 9001}]
    assert deleted == []
    assert (
        "- triggering comment: [44](https://github.com/o/r/pull/1#issuecomment-44)"
        in posted[0]
    )
    assert "cleanup deferred to terminal comment" in posted[0]
    assert "removed after acknowledgement" not in posted[0]
    assert f"Pinned commit `{'a' * 40}`" in posted[0]
    assert "- commit: `aaaaaaa" in posted[0]


def test_create_handler_success_terminalizes_run_after_comment_metadata(monkeypatch):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        lambda **_kwargs: (
            None,
            {
                "token": "abc123",
                "intent_id": "intent-0011223344556677",
                "trigger_id": "t",
                "pr_number": 1,
                "action": "apply",
                "source_run_id": "plan-run",
                "folders": ["infra/vpc"],
                "commit_hash": "a" * 40,
                "expires_at": 9999999999,
            },
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.store_intent_comment_metadata",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    terminalized: list[tuple[dict[str, object], str]] = []
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda event, status: terminalized.append((event, status)),
    )

    event = {
        "run_id": "intent-run-1",
        "action": "apply",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = create_handler(event, None)

    assert result["intent_created"] is True
    assert terminalized == [(event, "succeeded")]


def test_create_handler_pipeline_success_terminalizes_run_after_comment_metadata(
    monkeypatch,
):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        lambda **_kwargs: (
            None,
            {
                "token": "abc123",
                "intent_id": "intent-0011223344556677",
                "trigger_id": "t",
                "pr_number": 1,
                "action": "apply",
                "source_run_id": "plan-run",
                "folders": ["infra/rds", "infra/ec2"],
                "commit_hash": "a" * 40,
                "expires_at": 9999999999,
                "pipeline": "data/primary",
                "step_index": 2,
                "step_count": 3,
                "pipeline_sha256": "c" * 64,
            },
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.store_intent_comment_metadata",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    terminalized: list[str] = []
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda _event, status: terminalized.append(status),
    )

    event = {
        "run_id": "intent-run-pipeline",
        "action": "apply",
        "folders": [],
        "pipeline": "data/primary",
        "pipeline_step": 2,
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply data/primary:2",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = create_handler(event, None)

    assert result["intent_created"] is True
    assert terminalized == ["succeeded"]


@patch("src.services.intent.handler.update_run_status")
def test_terminalize_intent_create_run_does_not_index_pipeline_apply_step(
    mock_update_run_status, monkeypatch
):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    from src.services.intent.handler import _terminalize_intent_create_run

    _terminalize_intent_create_run({"run_id": "intent-run-1"}, "succeeded")

    mock_update_run_status.assert_called_once_with("intent-run-1", "succeeded")


def test_create_handler_gate_refusal_terminalizes_run_failed(monkeypatch):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        lambda **_kwargs: (
            IntentGateFailure("apply not allowed", folder="infra/vpc"),
            None,
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_triggering_comment_after_replacement",
        lambda *_args, **_kwargs: None,
    )
    terminalized: list[str] = []
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda _event, status: terminalized.append(status),
    )

    event = {
        "run_id": "intent-run-failed",
        "action": "apply",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = create_handler(event, None)

    assert result["intent_failed"] is True
    assert terminalized == ["failed"]


def test_create_handler_metadata_failure_does_not_terminalize_succeeded(monkeypatch):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        lambda **_kwargs: (
            None,
            {
                "token": "abc123",
                "intent_id": "intent-0011223344556677",
                "trigger_id": "t",
                "pr_number": 1,
                "action": "apply",
                "source_run_id": "plan-run",
                "folders": ["infra/vpc"],
                "commit_hash": "a" * 40,
                "expires_at": 9999999999,
            },
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.store_intent_comment_metadata",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            EndpointConnectionError(endpoint_url="https://dynamodb.example.test")
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.delete_unused_intent",
        lambda _token: None,
    )
    terminalized: list[str] = []
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda _event, status: terminalized.append(status),
    )

    event = {
        "run_id": "intent-run-1",
        "action": "apply",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    with pytest.raises(EndpointConnectionError):
        create_handler(event, None)

    assert terminalized == []


def test_confirm_handler_does_not_terminalize_intent_create_run(monkeypatch):
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: (
            [],
            {
                "action": "apply",
                "folders": ["infra/vpc"],
                "folder_pins": {"infra/vpc": {"source_run_id": "plan-run"}},
                "source_plan_run_id": "plan-run",
            },
        ),
    )
    terminalized: list[str] = []
    monkeypatch.setattr(
        "src.services.intent.handler._terminalize_intent_create_run",
        lambda _event, status: terminalized.append(status),
    )

    event = {
        "run_id": "mutation-run-1",
        "action": "apply",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf apply confirm abc123",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_confirmed"] is True
    assert terminalized == []


def test_create_handler_closed_pr_posts_ignore_without_creating_intent(monkeypatch):
    comments = {
        100: append_audit_row(
            None,
            command_text="tf apply infra/vpc",
            status="accepted",
            repo_name="o/r",
            pr_number=1,
            delivery_id="delivery-1",
        )
    }
    order: list[str] = []
    posted: list[str] = []
    deleted: list[int] = []
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(intent_handler, "locks_table", FakeLocksTable)
    monkeypatch.setattr(
        intent_handler,
        "create_intent",
        lambda **_kwargs: pytest.fail("closed PR intent must not create a token"),
    )

    class Client:
        def __init__(self, _token):
            pass

        def get_pr_state(self, _repo, _pr):
            return PullRequestState(head_sha="a" * 40, state="closed", merged=False)

        def token_login(self):
            return "openci-bot"

        def find_comments_by_body_substring(self, _repo, _pr, needle):
            return [
                (cid, "openci-bot") for cid, body in comments.items() if needle in body
            ]

        def get_comment_body(self, _repo, comment_id):
            return comments.get(comment_id)

        def update_comment(self, _repo, comment_id, body):
            order.append("audit-update")
            comments[comment_id] = body

        def create_comment(self, _repo, _pr, body):
            order.append("post")
            posted.append(body)
            comments[9001] = body
            return 9001

        def delete_comment(self, _repo, comment_id):
            order.append("delete")
            deleted.append(comment_id)

    monkeypatch.setattr(intent_handler, "GitHubClient", Client)
    monkeypatch.setattr(
        intent_handler,
        "_terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )

    event = {
        "action": "apply",
        "run_id": "intent-run-closed-pr",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
            "delivery_id": "delivery-1",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = create_handler(event, None)

    assert result["intent_failed"] is True
    assert result["intent_failures"] == ["pull request is not open; intent ignored"]
    assert "intent_created" not in result
    assert order[:2] == ["audit-update", "post"]
    assert posted[0].startswith("openci-tf ignored the command")
    assert "confirm" not in posted[0]
    assert deleted == [44]
    rows = parse_audit_rows(comments[100])
    assert [(row[1], row[2], row[3]) for row in rows] == [
        ("tf apply infra/vpc", "not supported", "delivery-1")
    ]


def test_intent_post_comment_bounds_large_command_context(monkeypatch):
    captured: list[str] = []

    class Client:
        def __init__(self, _token):
            pass

        def create_comment(self, _repo, _pr, body):
            captured.append(body)
            return 9001

    monkeypatch.setattr(intent_handler, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(intent_handler, "GitHubClient", Client)
    huge_command = "tf " + (" " * 65_520) + "apply a"
    body = intent_handler._with_intent_command_context(
        {
            "repo_name": "o/r",
            "pr_number": 1,
            "comment_id": 44,
            "comment_body": huge_command,
        },
        "apply",
        "## confirm",
    )

    comment_id = intent_handler._post_comment(
        intent_handler._PullRequest("o/r", 1, {"ssm_openci_tf_github_token": "/token"}),
        body,
    )

    assert comment_id == 9001
    assert len(captured[0]) <= 65_536
    assert "tf apply a" in captured[0]


def test_create_handler_metadata_endpoint_failure_deletes_intent_comment_and_invalidates_token(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    live_tokens = {"abc123"}
    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        lambda **_kwargs: (
            None,
            {
                "token": "abc123",
                "intent_id": "intent-0011223344556677",
                "trigger_id": "t",
                "pr_number": 1,
                "action": "apply",
                "source_run_id": "plan-run",
                "folders": ["infra/vpc"],
                "commit_hash": "a" * 40,
                "expires_at": 9999999999,
            },
        ),
    )

    def fail_metadata(*_args, **_kwargs):
        raise EndpointConnectionError(endpoint_url="https://dynamodb.example.test")

    deleted_batches: list[list[int | None]] = []
    monkeypatch.setattr(
        "src.services.intent.handler.store_intent_comment_metadata",
        fail_metadata,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda _pull_request, comment_ids: deleted_batches.append(
            list(comment_ids)
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.delete_unused_intent",
        lambda token: live_tokens.discard(token) is None,
    )

    event = {
        "action": "apply",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    with pytest.raises(EndpointConnectionError):
        create_handler(event, None)

    assert deleted_batches == [[9001]]
    assert "abc123" not in live_tokens


def test_create_handler_ambiguous_post_sweeps_bot_token_comment_and_invalidates_token(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    live_tokens = {"abc123"}
    comments = [
        {"id": 101, "body": "human says tf apply confirm abc123", "login": "alice"},
    ]
    deleted: list[int] = []
    monkeypatch.setattr(
        "src.services.intent.handler.create_intent",
        lambda **_kwargs: (
            None,
            {
                "token": "abc123",
                "intent_id": "intent-0011223344556677",
                "trigger_id": "t",
                "pr_number": 1,
                "action": "apply",
                "source_run_id": "plan-run",
                "folders": ["infra/vpc"],
                "commit_hash": "a" * 40,
                "expires_at": 9999999999,
            },
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.store_intent_comment_metadata",
        lambda *_args, **_kwargs: pytest.fail(
            "metadata must not run after ambiguous post"
        ),
    )
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _path: "token")

    class Client:
        def __init__(self, _token):
            pass

        def create_comment(self, _repo, _pr, body):
            comments.append({"id": 9001, "body": body, "login": "openci-bot"})
            raise requests.ConnectionError("post result unknown")

        def token_login(self):
            return "openci-bot"

        def find_comments_by_body_substring(self, _repo, _pr, needle):
            return [
                (comment["id"], comment["login"])
                for comment in comments
                if needle in comment["body"]
            ]

        def find_comment_details_by_body_substring(self, _repo, _pr, needle):
            return [
                {
                    "id": comment["id"],
                    "author_login": comment["login"],
                    "body": comment["body"],
                    "created_at": "2026-01-01T00:00:00Z",
                }
                for comment in comments
                if needle in comment["body"]
            ]

        def delete_comment(self, _repo, comment_id):
            deleted.append(comment_id)

    monkeypatch.setattr(intent_handler, "GitHubClient", Client)
    monkeypatch.setattr(
        "src.services.intent.handler.delete_unused_intent",
        lambda token: live_tokens.discard(token) is None,
    )

    event = {
        "action": "apply",
        "folders": ["infra/vpc"],
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 44,
            "comment_body": "tf apply infra/vpc",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    with pytest.raises(requests.ConnectionError, match="post result unknown"):
        create_handler(event, None)

    assert deleted == [9001]
    assert "abc123" not in live_tokens


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_confirm_handler_closed_pr_between_webhook_and_confirm_ignores_without_consuming(
    monkeypatch,
    action,
):
    comments = {
        100: append_audit_row(
            None,
            command_text=f"tf {action} confirm abc123",
            status="accepted",
            repo_name="o/r",
            pr_number=1,
            delivery_id="delivery-1",
        )
    }
    order: list[str] = []
    posted: list[str] = []
    deleted: list[int] = []
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(intent_handler, "locks_table", FakeLocksTable)
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: pytest.fail("closed PR confirmation must not consume token"),
    )

    class Client:
        def __init__(self, _token):
            pass

        def get_pr_state(self, _repo, _pr):
            return PullRequestState(head_sha="a" * 40, state="closed", merged=False)

        def token_login(self):
            return "openci-bot"

        def find_comments_by_body_substring(self, _repo, _pr, needle):
            return [
                (cid, "openci-bot") for cid, body in comments.items() if needle in body
            ]

        def get_comment_body(self, _repo, comment_id):
            return comments.get(comment_id)

        def update_comment(self, _repo, comment_id, body):
            order.append("audit-update")
            comments[comment_id] = body

        def create_comment(self, _repo, _pr, body):
            order.append("post")
            posted.append(body)
            comments[9001] = body
            return 9001

        def delete_comment(self, _repo, comment_id):
            order.append("delete")
            deleted.append(comment_id)

    monkeypatch.setattr(intent_handler, "GitHubClient", Client)
    monkeypatch.setattr(
        intent_handler,
        "_terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )
    event = {
        "action": action,
        "run_id": f"intent-run-closed-confirm-{action}",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": f"tf {action} confirm abc123",
            "delivery_id": "delivery-1",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_failed"] is True
    assert result["confirm_token"] is None
    assert result["intent_failures"] == [
        "pull request is not open; confirmation ignored"
    ]
    assert "intent_confirmed" not in result
    assert len(posted) == 1
    assert order[:2] == ["audit-update", "post"]
    assert posted[0].startswith("openci-tf ignored the command")
    assert "abc123" not in posted[0]
    assert deleted == [55]
    rows = parse_audit_rows(comments[100])
    assert [(row[2], row[3]) for row in rows] == [("not supported", "delivery-1")]


def test_confirm_handler_unreadable_pr_ignores_without_consuming_token(monkeypatch):
    posted: list[str] = []
    deleted: list[int] = []
    comments = {
        100: append_audit_row(
            None,
            command_text="tf apply confirm abc123",
            status="accepted",
            repo_name="o/r",
            pr_number=1,
            delivery_id="delivery-1",
        )
    }
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _path: "token")
    monkeypatch.setattr(intent_handler, "locks_table", FakeLocksTable)
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: pytest.fail(
            "unreadable PR confirmation must not consume token"
        ),
    )

    class Client:
        def __init__(self, _token):
            pass

        def get_pr_state(self, _repo, _pr):
            raise requests.ConnectionError("github down")

        def token_login(self):
            return "openci-bot"

        def find_comments_by_body_substring(self, _repo, _pr, needle):
            return [
                (cid, "openci-bot") for cid, body in comments.items() if needle in body
            ]

        def get_comment_body(self, _repo, comment_id):
            return comments.get(comment_id)

        def update_comment(self, _repo, comment_id, body):
            comments[comment_id] = body

        def create_comment(self, _repo, _pr, body):
            posted.append(body)
            return 9001

        def delete_comment(self, _repo, comment_id):
            deleted.append(comment_id)

    monkeypatch.setattr(intent_handler, "GitHubClient", Client)
    monkeypatch.setattr(
        intent_handler,
        "_terminalize_intent_create_run",
        lambda *_args, **_kwargs: None,
    )
    event = {
        "action": "apply",
        "run_id": "intent-run-unreadable-pr",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf apply confirm abc123",
            "delivery_id": "delivery-1",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_failed"] is True
    assert result["confirm_token"] is None
    assert result["intent_failures"] == [
        "GitHub could not be read; confirmation ignored"
    ]
    assert "intent_confirmed" not in result
    assert len(posted) == 1
    assert "could not read this pull request from GitHub" in posted[0]
    assert "abc123" not in posted[0]
    assert deleted == [55]
    assert [(row[2], row[3]) for row in parse_audit_rows(comments[100])] == [
        ("not supported", "delivery-1")
    ]


@pytest.mark.parametrize(("owned", "deleted"), [(True, [55, 11, 10]), (False, [55, None, 10])])
def test_confirm_handler_failure_deletes_confirmation_intent_and_requested_comments(
    monkeypatch, owned, deleted,
):
    monkeypatch.setattr(
        "src.services.intent.handler._PullRequest.client",
        SimpleNamespace(owns_comment=lambda _repo, comment_id: owned and comment_id == 11),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: ([IntentGateFailure("token already used")], None),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_intent",
        lambda _token: IntentRecord(
            token="abc123",
            trigger_id="t",
            pr_number=1,
            action="apply",
            source_run_id="run1",
            folders=("infra/vpc",),
            commit_hash="a" * 40,
            folder_pins=(),
            expires_at=9999999999,
            requested_comment_id=10,
            intent_comment_id=11,
        ),
    )
    deleted_batches: list[list[int | None]] = []
    stale_tokens: list[str | None] = []
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda _pull_request, comment_ids: deleted_batches.append(
            list(comment_ids)
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda _pull_request, token, **kwargs: stale_tokens.append(token),
    )

    event = {
        "action": "apply",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf apply confirm abc123",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_failed"] is True
    assert result["confirm_token"] is None
    assert deleted_batches == [deleted]
    assert stale_tokens == ["abc123"]


def test_confirm_handler_foreign_pr_token_deletes_only_current_confirmation(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: (
            [IntentGateFailure("confirmation token does not match this pull request")],
            None,
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_intent",
        lambda _token: IntentRecord(
            token="abc123",
            trigger_id="t",
            pr_number=1,
            action="apply",
            source_run_id="run1",
            folders=("infra/vpc",),
            commit_hash="a" * 40,
            folder_pins=(),
            expires_at=9999999999,
            requested_comment_id=10,
            intent_comment_id=11,
        ),
    )
    deleted_batches: list[list[int | None]] = []
    stale_tokens: list[str | None] = []
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda _pull_request, comment_ids: deleted_batches.append(
            list(comment_ids)
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda _pull_request, token, **kwargs: stale_tokens.append(token),
    )

    event = {
        "action": "apply",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 2,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf apply confirm abc123",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_failed"] is True
    assert deleted_batches == [[55]]
    assert stale_tokens == []


def test_confirm_handler_action_mismatch_deletes_only_current_confirmation(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: (
            [IntentGateFailure("token is for tf apply, not tf destroy")],
            None,
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_intent",
        lambda _token: IntentRecord(
            token="abc123",
            trigger_id="t",
            pr_number=1,
            action="apply",
            source_run_id="run1",
            folders=("infra/vpc",),
            commit_hash="a" * 40,
            folder_pins=(),
            expires_at=9999999999,
            requested_comment_id=10,
            intent_comment_id=11,
        ),
    )
    deleted_batches: list[list[int | None]] = []
    stale_tokens: list[str | None] = []
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda _pull_request, comment_ids: deleted_batches.append(
            list(comment_ids)
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda _pull_request, token, **kwargs: stale_tokens.append(token),
    )

    event = {
        "action": "destroy",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf destroy confirm abc123",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_failed"] is True
    assert deleted_batches == [[55]]
    assert stale_tokens == []


def test_confirm_handler_metadata_gap_deletes_only_confirmation_and_keeps_intent_live(
    monkeypatch,
):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    record = IntentRecord(
        token="abc123",
        trigger_id="t",
        pr_number=1,
        action="apply",
        source_run_id="run1",
        folders=("infra/vpc",),
        commit_hash="a" * 40,
        folder_pins=(),
        expires_at=9999999999,
        requested_comment_id=10,
        requested_comment_body="tf apply infra/vpc",
        intent_comment_id=None,
    )
    monkeypatch.setattr("src.services.intent.confirm.get_intent", lambda _token: record)
    monkeypatch.setattr(
        "src.services.intent.confirm.mark_intent_used",
        lambda *_args, **_kwargs: pytest.fail("not ready intent must not be consumed"),
    )
    monkeypatch.setattr(
        "src.services.intent.handler.get_intent",
        lambda _token: pytest.fail(
            "not ready cleanup must not read or delete the live intent"
        ),
    )
    deleted_batches: list[list[int | None]] = []
    stale_tokens: list[str | None] = []
    monkeypatch.setattr(
        "src.services.intent.handler._post_comment",
        lambda *_args, **_kwargs: 9001,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda _pull_request, comment_ids: deleted_batches.append(
            list(comment_ids)
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda _pull_request, token, **kwargs: stale_tokens.append(token),
    )

    event = {
        "action": "apply",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf apply confirm abc123",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_failed"] is True
    assert result["confirm_token"] is None
    assert result["intent_failures"] == [
        "intent not ready; comment metadata is still publishing"
    ]
    assert deleted_batches == [[55]]
    assert stale_tokens == []


def test_confirm_handler_success_leaves_comments_for_terminal_render(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha",
        lambda *_args, **_kwargs: "a" * 40,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: (
            [],
            {
                "action": "apply",
                "folders": ["infra/vpc"],
                "folder_pins": {"infra/vpc": {"source_run_id": "plan-run"}},
                "source_plan_run_id": "plan-run",
                "requested_comment_id": 10,
                "requested_comment_body": "tf apply infra/vpc",
                "intent_comment_id": 11,
                "intent_token": "abc123",
            },
        ),
    )
    deleted_batches: list[list[int | None]] = []
    stale_tokens: list[str | None] = []
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda _pull_request, comment_ids: deleted_batches.append(
            list(comment_ids)
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda _pull_request, token, **kwargs: stale_tokens.append(token),
    )

    event = {
        "action": "apply",
        "confirm_token": "abc123",
        "webhook_info": {
            "pr_number": 1,
            "trigger_id": "t",
            "repo_name": "o/r",
            "comment_id": 55,
            "comment_body": "tf apply confirm abc123",
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["intent_confirmed"] is True
    assert result["consumed_confirm_token"] == "abc123"
    # Nothing is deleted on success: the terminal render removes the request,
    # intent, and confirmation comments after the apply/destroy comment exists.
    assert deleted_batches == []
    assert stale_tokens == []
    assert result["requested_comment_id"] == 10
    assert result["intent_comment_id"] == 11


def test_intent_record_comment_metadata_round_trips_through_registry(monkeypatch):
    stored: dict[str, object] = {}

    def _put(record: dict[str, object]) -> None:
        stored.update(record)

    def _get(token: str) -> dict[str, object] | None:
        if token != "abc123":
            return None
        return dict(stored)

    monkeypatch.setattr("src.services.intent.registry.put_intent_record", _put)
    monkeypatch.setattr("src.services.intent.registry.get_intent_record", _get)

    original = IntentRecord(
        token="abc123",
        trigger_id="t",
        pr_number=1,
        action="apply",
        source_run_id="run1",
        folders=("infra/vpc",),
        commit_hash="a" * 40,
        folder_pins=(),
        expires_at=9999999999,
        requested_comment_id=10,
        requested_comment_body="tf apply infra/vpc",
        intent_comment_id=11,
    )
    put_intent(original)
    loaded = get_intent("abc123")

    assert loaded is not None
    assert loaded.requested_comment_id == 10
    assert loaded.requested_comment_body == "tf apply infra/vpc"
    assert loaded.intent_comment_id == 11
    assert "requested_comment_id" in original.to_dict()
    assert "requested_comment_body" in original.to_dict()
    assert "intent_comment_id" in original.to_dict()


def test_confirm_handler_forces_pinned_intent_folder_selection(monkeypatch):
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha", lambda *_args: "a" * 40
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: (
            [],
            {
                "action": "apply",
                "folders": ["infra/vpc"],
                "folder_pins": {"infra/vpc": {"source_run_id": "plan-run"}},
                "source_plan_run_id": "plan-run",
                "pipeline": "data/primary",
                "step_index": 1,
                "step_count": 2,
                "pipeline_sha256": "c" * 64,
            },
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda *_args, **_kwargs: None,
    )
    event = {
        "action": "apply",
        "folders": [],
        "all_flag": False,
        "affected_flag": True,
        "confirm_token": "abc123",
        "webhook_info": {"pr_number": 1, "trigger_id": "t", "repo_name": "o/r"},
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert result["folders"] == ["infra/vpc"]
    assert result["affected_flag"] is False
    assert result["all_flag"] is False
    assert result["folder_pins"] == {"infra/vpc": {"source_run_id": "plan-run"}}
    assert result["webhook_info"]["pipeline"] == "data/primary"
    assert result["webhook_info"]["pipeline_step_index"] == 1
    assert result["webhook_info"]["pipeline_step_count"] == 2


def test_confirm_handler_records_pipeline_metadata_when_registry_enabled(monkeypatch):
    recorded: list[tuple[str, str, int]] = []
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(
        "src.services.intent.handler._current_pr_head_sha", lambda *_args: "a" * 40
    )
    monkeypatch.setattr(
        "src.services.intent.handler.confirm_intent",
        lambda **_kwargs: (
            [],
            {
                "action": "apply",
                "folders": ["infra/rds"],
                "folder_pins": {"infra/rds": {"source_run_id": "plan-run"}},
                "source_plan_run_id": "plan-run",
                "pipeline": "data/primary",
                "step_index": 2,
                "step_count": 3,
                "pipeline_sha256": "c" * 64,
            },
        ),
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_comments_after_replacement",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.handler._delete_stale_confirm_token_comments_after_replacement",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "src.services.intent.handler.set_run_pipeline_metadata",
        lambda run_id, *, pipeline, step_count: recorded.append(
            (run_id, pipeline, step_count)
        ),
    )
    event = {
        "action": "apply",
        "folders": [],
        "all_flag": False,
        "affected_flag": True,
        "confirm_token": "abc123",
        "run_id": "run-1",
        "webhook_info": {"pr_number": 1, "trigger_id": "t", "repo_name": "o/r"},
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }

    result = confirm_handler(event, None)

    assert recorded == [("run-1", "data/primary", 3)]
    assert result["webhook_info"]["pipeline"] == "data/primary"
    assert result["webhook_info"]["pipeline_step_index"] == 2
    assert result["webhook_info"]["pipeline_step_count"] == 3


def test_confirm_intent_carries_the_intents_frozen_account_binding(monkeypatch):
    monkeypatch.setattr("src.services.intent.confirm.resolve_rules", lambda *_, **__: (None, None))
    monkeypatch.setattr("src.services.intent.create.get_repo_settings", lambda *a, **kw: _intent_gate_settings())
    monkeypatch.setattr("src.services.intent.create._folder_configs_for_intent", lambda **kw: _phase4_configs())
    monkeypatch.setattr("src.domain.accounts.aliases.get_account_alias", lambda alias: {
        "account_id": "123456789012", "role_name": "openci-tf-executor-readonly",
        "poweruser_role_name": "openci-tf-executor-poweruser",
        "external_id": "openci-tf-0123456789abcdef", "enable_apply": True,
    })
    monkeypatch.setattr("src.domain.intent.gates.find_pinned_plan_run", lambda **kw: PlanLookupResult({
        "run_id": "9.aaaaaaaa", "created_at": 100, "plan_sha256": "b" * 64,
        "plan_artifact_name": "plan.tfplan", "tf_runtime": "tofu:1.10.6",
    }))
    frozen_binding = {
        "account_id": "123456789012",
        "readonly_role_name": "openci-tf-executor-readonly",
        "poweruser_role_name": "openci-tf-executor-poweruser",
        "external_id": "openci-tf-0123456789abcdef",
        "max_ttl": 3600,
    }
    record = IntentRecord(
        token="abc123",
        trigger_id="t",
        pr_number=1,
        action="apply",
        source_run_id="9.aaaaaaaa",
        folders=("infra/vpc",),
        commit_hash="a" * 40,
        folder_pins=(
            FolderPlanPin(
                "infra/vpc",
                "9.aaaaaaaa",
                "b" * 64,
                "plan.tfplan",
                "123456789012",
                "tofu:1.10.6",
                frozen_binding,
            ),
        ),
        expires_at=9999999999,
        requested_comment_id=10,
        requested_comment_body="tf apply infra/vpc",
        intent_comment_id=11,
    )
    monkeypatch.setattr("src.services.intent.confirm.get_intent", lambda _: record)
    monkeypatch.setattr(
        "src.services.intent.confirm.mark_intent_used", lambda *_args, **_kwargs: record
    )

    failures, confirmed = confirm_intent(
        settings={"git_url": "https://github.com/o/r", "ssm_openci_tf_github_token": "/token"},
        token="abc123",
        action="apply",
        commit_hash="a" * 40,
        trigger_id="t",
        pr_number=1,
        repo_name="o/r",
        github=_github,
    )

    assert failures == []
    assert confirmed is not None
    assert confirmed["folder_pins"]["infra/vpc"]["account_id"] == "123456789012"
    assert confirmed["folder_pins"]["infra/vpc"]["account_binding"] == frozen_binding


def test_token_single_use_race(monkeypatch):
    table = Mock()
    monkeypatch.setattr("src.platform.aws.intent_registry._table", lambda: table)
    record = IntentRecord(
        token="abc123",
        trigger_id="t",
        pr_number=1,
        action="apply",
        source_run_id="run1",
        folders=("infra/vpc",),
        commit_hash="a" * 40,
        folder_pins=(
            FolderPlanPin(
                "infra/vpc",
                "run1",
                "b" * 64,
                "plan.tfplan",
                "123456789012",
                "tofu:1.10.6",
                {
                    "account_id": "123456789012",
                    "readonly_role_name": "openci-tf-executor-readonly",
                    "poweruser_role_name": "openci-tf-executor-poweruser",
                    "external_id": "openci-tf-0123456789abcdef",
                    "max_ttl": 3600,
                },
            ),
        ),
        expires_at=9999999999,
    )
    table.update_item.return_value = {
        "Attributes": {
            "token": record.token,
            "trigger_id": record.trigger_id,
            "pr_number": record.pr_number,
            "action": record.action,
            "source_run_id": record.source_run_id,
            "folders": list(record.folders),
            "commit_hash": record.commit_hash,
            "folder_pins": [
                {
                    "folder": pin.folder,
                    "source_run_id": pin.source_run_id,
                    "plan_sha256": pin.plan_sha256,
                    "plan_artifact_name": pin.plan_artifact_name,
                    "account_id": pin.account_id,
                    "tf_runtime": pin.tf_runtime,
                    "account_binding": pin.account_binding,
                }
                for pin in record.folder_pins
            ],
            "expires_at": record.expires_at,
            "used": True,
            "requested_comment_id": 10,
            "requested_comment_body": "tf apply infra/vpc",
            "intent_comment_id": 11,
        }
    }
    confirmed = mark_intent_used("abc123", trigger_id="t", pr_number=1, now=1)
    assert confirmed.used is True
    table.update_item.assert_called_once()
    assert (
        "attribute_exists(intent_comment_id)"
        in table.update_item.call_args.kwargs["ConditionExpression"]
    )


def test_delete_unused_intent_does_not_delete_already_used_record(monkeypatch):
    table = Mock()
    table.delete_item.side_effect = ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException"}},
        "DeleteItem",
    )
    monkeypatch.setattr("src.platform.aws.intent_registry._table", lambda: table)

    assert delete_unused_intent("abc123") is False
    kwargs = table.delete_item.call_args.kwargs
    assert kwargs["ConditionExpression"] == "attribute_exists(pk) AND used = :false"


def test_confirm_gate_commit_mismatch():
    record = IntentRecord(
        token="abc123",
        trigger_id="t",
        pr_number=1,
        action="apply",
        source_run_id="run1",
        folders=("infra/vpc",),
        commit_hash="a" * 40,
        folder_pins=(),
        expires_at=9999999999,
    )
    failures = evaluate_confirm_gates(
        record=record,
        commit_hash="b" * 40,
        trigger_id="t",
        pr_number=1,
        repo_name="o/r",
        now=1,
    )
    assert any("PR moved" in failure.message for failure in failures)


def test_mutation_actions_resolve():
    config = FolderConfig(
        account_alias="target",
        apply=MutationVerbConfig(allow=True),
        destroy=MutationVerbConfig(allow=True, grace_seconds=60),
    )
    assert resolve_commands("apply", config).verb == "apply"
    assert resolve_commands("destroy", config).verb == "destroy"
    assert resolve_commands("plan_destroy", config).verb == "plan_destroy"


def test_token_format():
    token = mint_token()
    assert 6 <= len(token) <= 8
    assert all(ch in "0123456789abcdef" for ch in token)
