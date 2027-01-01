# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""How often one request looks up a plan, an account alias, the clone and the run list.

The settings and registry tables, S3 and GitHub are fakes. They answer from stored
rows and objects and note what is read, so the code in between is the real code.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
import pytest
import requests
from botocore.exceptions import ClientError

from src.core.errors import ConfigResolutionError
from src.domain.command.grammar import command_for, parse_command
from src.domain.engine.artifact_limits import MAX_BINARY_PLAN_BYTES, MAX_PLAN_METADATA_BYTES
from src.domain.engine.artifact_paths import (
    build_folder_artifact_keys_for_run,
    expected_plan_artifact_uris,
    manifest_key,
    pr_pointer_key,
    serialize_execution_pointer,
)
from src.domain.engine.manifest import (
    BucketSet,
    ManifestBinding,
    _canonical_manifest_digest,
    build_manifest,
)
from src.domain.intent.plan_lookup import (
    PlanLookupResult,
    _plan_superseded,
    find_newest_fresh_plan_run,
)
from src.platform.aws.run_registry.keys import folder_summary_sk
from src.platform.aws.s3 import get_object_bytes, head_object
from src.platform.github.client import GitHubClient
from src.services.intent import confirm, create
from src.services.resolve import validate_and_resolve

_REPO = "org/repo"
_PR = 7
_COMMIT = "a" * 40
_ACCOUNT = "123456789012"
_ALIAS = "target"
_FOLDERS = ["infra/a", "infra/b", "infra/c", "infra/d"]
_UPSTREAM_URLS = {
    "tofu": "https://downloads.example/tofu",
    "tfsec": "https://downloads.example/tfsec",
    "infracost": "https://downloads.example/infracost",
}
# Far enough ahead that nothing here expires while the test exists.
_PLAN_TIME = datetime(2099, 1, 1, tzinfo=timezone.utc)
_PLAN_CREATED_AT = int(_PLAN_TIME.timestamp())
_FAR = _PLAN_CREATED_AT + 90 * 86_400
_PLAN_BODY = b"binary plan"


def _run_id(created_at: int, suffix: int) -> str:
    return f"{created_at}000.{suffix:08x}"


_PLAN_RUN = _run_id(_PLAN_CREATED_AT, 0xA)


def _run_row(created_at: int, suffix: int, action: str, *, pr_number: int = _PR) -> dict[str, Any]:
    run_id = _run_id(created_at, suffix)
    return {
        "pk": f"run#{run_id}",
        "sk": "meta",
        "gsi1pk": "repo#trigger-1",
        "gsi1sk": f"{created_at:020d}#{run_id}",
        "run_id": run_id,
        "trigger_id": "trigger-1",
        "repo_name": _REPO,
        "commit_hash": _COMMIT,
        "action": action,
        "status": "succeeded",
        "notification_target": {"type": "github_pr", "pr_number": pr_number},
        "created_at": created_at,
        "expire_ttl": _FAR,
    }


class _World:
    """The settings, registry and lock tables, the buckets and the pull request."""

    name = "table"

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.checkpoints: list[dict[str, Any]] = []
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.pointer_folders: dict[str, str] = {}
        self.pointer_reads: list[str] = []
        self.alias_reads: list[str] = []
        self.run_reads: list[str] = []
        self.s3_requests: list[str] = []
        self.run_list_queries = 0
        self.rows[("repo", "trigger-1")] = {
            "sk": "trigger-1",
            "repo_name": _REPO,
            "git_url": "https://github.com/org/repo.git",
            "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
            "upstream_urls": _UPSTREAM_URLS,
        }
        self.rows[("account", _ALIAS)] = {
            "account_id": _ACCOUNT,
            "role_name": "openci-tf-executor-readonly",
            "poweruser_role_name": "openci-tf-executor-poweruser",
            "external_id": "openci-tf-0123456789abcdef",
            "max_ttl": 3600,
            "enable_apply": True,
        }

    # Clients and tables

    def resource(self, service: str, **_kwargs: Any) -> "_World":
        assert service == "dynamodb"
        return self

    def Table(self, _name: str) -> "_World":
        return self

    def client(self, service: str, **_kwargs: Any) -> "_World":
        assert service in {"s3", "ssm", "dynamodb"}, service
        return self

    def get_parameter(self, **_kwargs: Any) -> dict[str, Any]:
        return {"Parameter": {"Value": "clone-token"}}

    def get_item(self, *, Key: dict[str, str], **_kwargs: Any) -> dict[str, Any]:
        if Key["pk"] == "account":
            self.alias_reads.append(Key["sk"])
        if Key["pk"].startswith("run#") and Key["sk"] == "meta":
            self.run_reads.append(Key["pk"].removeprefix("run#"))
        row = self.rows.get((Key["pk"], Key["sk"]))
        return {} if row is None else {"Item": row}

    def put_item(self, *, Item: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        if Item["pk"].startswith("intent#"):
            self.rows[(Item["pk"], Item["sk"])] = Item
        return {}

    def update_item(self, *, Key: dict[str, str], **kwargs: Any) -> dict[str, Any]:
        if Key["pk"].startswith("intent#"):
            row = self.rows[(Key["pk"], Key["sk"])]
            row["used"] = kwargs["ExpressionAttributeValues"][":used"]
            return {"Attributes": row}
        return {}

    def transact_write_items(self, **_kwargs: Any) -> None:
        return None

    def query(
        self,
        *,
        IndexName: str,
        Limit: int = 100,
        ExclusiveStartKey: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if IndexName == "pipeline_apply_step":
            return {"Items": self.checkpoints}
        assert IndexName == "repo_created"
        self.run_list_queries += 1
        runs = self.runs
        if ExclusiveStartKey is not None:
            runs = [row for row in runs if row["gsi1sk"] < ExclusiveStartKey["gsi1sk"]]
        page = runs[:Limit]
        answer: dict[str, Any] = {"Items": page}
        if len(runs) > Limit:
            answer["LastEvaluatedKey"] = {
                key: page[-1][key] for key in ("pk", "sk", "gsi1pk", "gsi1sk")
            }
        return answer

    # S3

    def _object(self, bucket: str, key: str, missing: str) -> dict[str, Any]:
        if (bucket, key) not in self.objects:
            raise ClientError({"Error": {"Code": missing, "Message": "absent"}}, "GetObject")
        body, content_type = self.objects[(bucket, key)]
        return {
            "ContentLength": len(body),
            "ContentType": content_type,
            "LastModified": _PLAN_TIME,
            "ChecksumSHA256": hashlib.sha256(body).hexdigest(),
        }

    def head_object(self, *, Bucket: str, Key: str, **_kwargs: Any) -> dict[str, Any]:
        self.s3_requests.append(f"HEAD {Key.rsplit('/', 1)[-1]}")
        return self._object(Bucket, Key, "404")

    def get_object(self, *, Bucket: str, Key: str, **_kwargs: Any) -> dict[str, Any]:
        self.s3_requests.append(f"GET {Key.rsplit('/', 1)[-1]}")
        if Key in self.pointer_folders:
            self.pointer_reads.append(self.pointer_folders[Key])
        answer = self._object(Bucket, Key, "NoSuchKey")
        return {**answer, "Body": io.BytesIO(self.objects[(Bucket, Key)][0])}

    # GitHub

    def github(self, _session: requests.Session, method: str, url: str, **kwargs: Any) -> Any:
        assert method == "GET", (method, url)
        first_page = (kwargs.get("params") or {}).get("page", 1) == 1
        path = url.removeprefix("https://api.github.com/repos/org/repo/pulls/7")
        if path == "":
            return _Response({"head": {"sha": _COMMIT}, "state": "open", "merged": False})
        assert path == "/files", url
        changed = [{"filename": "infra/a/main.tf", "status": "modified"}]
        return _Response(changed if first_page else [])

    # Stored runs

    def add_run(self, row: dict[str, Any], succeeded_folders: list[str]) -> None:
        self.runs.append(row)
        self.runs.sort(key=lambda run: run["gsi1sk"], reverse=True)
        self.rows[(row["pk"], "meta")] = row
        for folder in succeeded_folders:
            self.rows[(row["pk"], folder_summary_sk(folder))] = {
                "status": "succeeded",
                "expire_ttl": _FAR,
            }

    def add_plan(self, folders: list[str], *, pipeline_plan_focus: bool = False) -> None:
        """Store one finished plan run: rows, artifacts, manifests and PR pointers."""
        self.add_run(_run_row(_PLAN_CREATED_AT, 0xA, "plan"), folders)
        for folder in folders:
            self._store_folder_plan(folder, pipeline_plan_focus=pipeline_plan_focus)

    def _store_folder_plan(self, folder: str, *, pipeline_plan_focus: bool, account: str = _ACCOUNT) -> None:
        execution_id = f"exec-{folder[-1]}"
        scope: dict[str, Any] = {"pr_number": _PR, "pointer_type": "plan"}
        keys = build_folder_artifact_keys_for_run(
            repo_name=_REPO, run_id=_PLAN_RUN, folder_path=folder, **scope
        )
        uris = expected_plan_artifact_uris(
            bucket="tmp", repo_name=_REPO, run_id=_PLAN_RUN, folder_path=folder, **scope
        )
        digest = hashlib.sha256(_PLAN_BODY).hexdigest()
        metadata = {
            "repo": _REPO,
            "run_id": _PLAN_RUN,
            "pinned_sha": _COMMIT,
            "account_id": account,
            "folder": folder,
            "action": "plan",
            "opentofu_runtime": "tofu:1.10.6",
            "created_at": "2099-01-01T00:00:00Z",
            "expires_at": "2099-01-02T00:00:00Z",
            "expires_after_days": 1,
            "plan_s3_uri": uris.plan,
            "sha256_s3_uri": uris.checksum,
            "metadata_s3_uri": uris.metadata,
            "sha256": digest,
        }
        for key in (keys.init_out, keys.validate_out, keys.plan_out):
            self.objects[("tmp", key)] = (b"text", "text/plain")
        if not pipeline_plan_focus:
            self.objects[("tmp", keys.tfsec_output)] = (b"text", "text/plain")
            for key in (keys.tfsec_json, keys.infracost_json):
                self.objects[("tmp", key)] = (b"{}", "application/json")
        self.objects[("tmp", keys.plan_tfplan)] = (_PLAN_BODY, "application/octet-stream")
        self.objects[("tmp", keys.plan_sha256)] = (f"{digest}\n".encode(), "text/plain")
        self.objects[("tmp", keys.plan_metadata)] = (
            json.dumps(metadata).encode(),
            "application/json",
        )
        self.objects[("done", f"{execution_id}/done")] = (b"0", "binary/octet-stream")
        self.objects[("pkg", f"{execution_id}.zip")] = (b"zip", "application/zip")
        key = manifest_key(_REPO, _PLAN_RUN, folder, **scope)
        manifest = build_manifest(
            execution_id=execution_id,
            buckets=BucketSet(
                tmp_bucket="tmp",
                done_bucket="done",
                package_bucket="pkg",
                done_uri=f"s3://done/{execution_id}/done",
                package_uri=f"s3://pkg/{execution_id}.zip",
            ),
            binding=ManifestBinding(
                run_id=_PLAN_RUN,
                repo_name=_REPO,
                commit_hash=_COMMIT,
                account_id=account,
                folder=folder,
                attempt=0,
                **scope,
            ),
            action="plan",
            head_object=head_object,
            read_object_bytes=get_object_bytes,
            plan_metadata=metadata,
            plan_dimensions={
                "repo_name": _REPO,
                "commit_hash": _COMMIT,
                "account_id": account,
                "folder": folder,
                "run_id": _PLAN_RUN,
            },
            folder_keys=keys,
            manifest_object_key=key,
            pipeline_plan_focus=pipeline_plan_focus,
        )
        self.objects[("tmp", key)] = (json.dumps(manifest).encode(), "application/json")
        row = self.rows[(f"run#{_PLAN_RUN}", folder_summary_sk(folder))]
        row["manifest_sha256"] = manifest["manifest_sha256"]
        pointer = pr_pointer_key(repo_name=_REPO, folder_path=folder, **scope)
        self.objects[("tmp", pointer)] = (serialize_execution_pointer(_PLAN_RUN), "text/plain")
        self.pointer_folders[pointer] = folder


class _Response:
    status_code = 200
    links: dict[str, Any] = {}

    def __init__(self, payload: Any) -> None:
        self.payload = payload

    def json(self) -> Any:
        return self.payload

    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _World:
    fake = _World()
    for folder in _FOLDERS:
        config = tmp_path / folder / ".openci_tf" / "config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text(
            f"account_alias: {_ALIAS}\napply:\n  allow: true\n", encoding="utf-8"
        )
    pipeline = tmp_path / ".openci_tf" / "pipelines" / "release.yaml"
    pipeline.parent.mkdir(parents=True)
    pipeline.write_text(
        "steps:\n" + "".join(f"  - folder: {folder}\n" for folder in _FOLDERS),
        encoding="utf-8",
    )
    monkeypatch.setattr(boto3, "client", fake.client)
    monkeypatch.setattr(boto3, "resource", fake.resource)
    monkeypatch.setattr(
        requests.Session,
        "request",
        lambda session, method, url, **kwargs: fake.github(session, method, url, **kwargs),
    )
    for name, value in {
        "RUN_REGISTRY_TABLE_NAME": "registry",
        "LOCKS_TABLE_NAME": "locks",
        "TMP_BUCKET_NAME": "tmp",
    }.items():
        monkeypatch.setenv(name, value)
    for module in (create, validate_and_resolve):
        monkeypatch.setattr(module, "shallow_clone", lambda *_a, **_k: str(tmp_path))
        monkeypatch.setattr(module, "cleanup_clone", lambda *_a: None)
    for module in (create, confirm, validate_and_resolve):
        monkeypatch.setattr(module, "resolve_rules", lambda *_a, **_k: (None, None))
    return fake


def _apply_intent(
    folders: list[str], *, pipeline: str | None = None, step: int | None = None, action: str = "apply"
) -> tuple[Any, dict[str, Any] | None]:
    return create.create_intent(
        action=action,
        folders=folders,
        trigger_id="trigger-1",
        pr_number=_PR,
        commit_hash=_COMMIT,
        pipeline=pipeline,
        pipeline_step=step,
        github=lambda _token_path: ("clone-token", GitHubClient("clone-token")),
    )


def _newest_plan() -> PlanLookupResult:
    return find_newest_fresh_plan_run(
        trigger_id="trigger-1",
        repo_name=_REPO,
        pr_number=_PR,
        folder="infra/a",
        mutation_action="apply",
        commit_hash=_COMMIT,
        account_id=_ACCOUNT,
        expected_tf_runtime="tofu:1.10.6",
    )


def _resolve_plan(**fields: Any) -> dict[str, Any]:
    return validate_and_resolve.handler(
        {
            "run_id": _run_id(_PLAN_CREATED_AT, 0xB),
            "action": "plan",
            "folders": [],
            "all_flag": False,
            "affected_flag": False,
            "notification_target": {"type": "github_pr", "pr_number": _PR},
            "webhook_info": {
                "repo_name": _REPO,
                "commit_hash": _COMMIT,
                "trigger_id": "trigger-1",
                "pr_number": _PR,
            },
            "settings": {
                "git_url": "https://github.com/org/repo.git",
                "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
                "ssm_infracost_api_key": "",
                "upstream_urls": _UPSTREAM_URLS,
            },
            **fields,
        },
        None,
    )


def test_checkpoint_lookups_for_a_four_folder_pipeline(world: _World) -> None:
    """Read every required folder once, including the checkpoint we pin."""
    world.add_plan(_FOLDERS)

    failure, record = _apply_intent([], pipeline="release", step=1)

    assert failure is None
    assert record is not None and record["folders"] == ["infra/a"]
    assert world.pointer_reads == _FOLDERS

    world.pointer_reads.clear()
    prior_run = _run_row(_PLAN_CREATED_AT - 600, 0xC, "apply")
    world.checkpoints = [
        {
            **prior_run,
            "pipeline": "release",
            "step_index": 3,
            "pipeline_sha256": hashlib.sha256(
                json.dumps([[folder] for folder in _FOLDERS], separators=(",", ":")).encode()
            ).hexdigest(),
            "pipeline_checkpoint_completed_at": _PLAN_CREATED_AT - 300,
        }
    ]

    failure, record = _apply_intent([], pipeline="release", step=4)

    assert failure is None
    assert record is not None and record["folders"] == ["infra/d"]
    assert world.pointer_reads == ["infra/d"]


def _confirm_apply(world: _World, record: dict[str, Any], command: str) -> None:
    token = record["token"]
    stored = world.rows[(f"intent#{token}", "meta")]
    # The request and intent comments have been published.
    stored.update(requested_comment_id=1, requested_comment_body=command, intent_comment_id=2)
    failures, confirmed = confirm.confirm_intent(
        token=token,
        action="apply",
        commit_hash=_COMMIT,
        trigger_id="trigger-1",
        pr_number=_PR,
        repo_name=_REPO,
        settings=world.rows[("repo", "trigger-1")],
        github=lambda _token_path: ("clone-token", GitHubClient("clone-token")),
    )

    assert failures == []
    assert confirmed is not None and confirmed["folders"] == record["folders"]
    assert confirmed["pipeline"] == record.get("pipeline")
    assert confirmed["step_index"] == record.get("step_index")
    assert confirmed["source_plan_run_id"] == _PLAN_RUN
    assert {folder: pin["source_run_id"] for folder, pin in confirmed["folder_pins"].items()} == {
        folder: _PLAN_RUN for folder in record["folders"]
    }
    assert stored["used"] is True


@pytest.mark.parametrize("stage", ["issue", "confirm", "both_writers"])
def test_multi_account_apply_requires_writer_in_second_folder(world: _World, tmp_path: Path, stage: str):
    first, second = _FOLDERS[:2]
    other = {**world.rows[("account", _ALIAS)], "account_id": "210987654321"}
    world.rows[("account", "other")] = other
    (tmp_path / second / ".openci_tf/config.yaml").write_text(
        "account_alias: other\napply:\n  allow: true\n", encoding="utf-8"
    )
    world.add_run(_run_row(_PLAN_CREATED_AT, 0xA, "plan"), [first, second])
    world._store_folder_plan(first, pipeline_plan_focus=False)
    world._store_folder_plan(second, pipeline_plan_focus=False, account=other["account_id"])
    if stage == "issue":
        del other["poweruser_role_name"]
    failure, record = _apply_intent([first, second])
    if stage == "issue":
        assert record is None and failure.folder == second and "poweruser_role_name" in failure.message
        assert not any(pk.startswith("intent#") for pk, _ in world.rows)
        return
    assert failure is None and record is not None
    command = f"tf apply {first},{second}"
    if stage == "both_writers":
        _confirm_apply(world, record, command)
        return
    del other["poweruser_role_name"]
    token = record["token"]
    stored = world.rows[(f"intent#{token}", "meta")]
    stored.update(requested_comment_id=1, requested_comment_body=command, intent_comment_id=2)
    # Simulate the matching missing binding stored by older issuers.
    stored["folder_pins"][1]["account_binding"]["poweruser_role_name"] = None
    failures, confirmed = confirm.confirm_intent(
        token=token, action="apply", commit_hash=_COMMIT, trigger_id="trigger-1",
        pr_number=_PR, repo_name=_REPO, settings=world.rows[("repo", "trigger-1")],
        github=lambda _: ("clone-token", GitHubClient("clone-token")),
    )
    assert confirmed is None and not stored["used"]
    assert failures[0].folder == second and "poweruser_role_name" in failures[0].message


def test_next_apply_after_a_replan_in_which_one_folder_failed(world: _World) -> None:
    """A pipeline plan fails for infra/a and succeeds for the others. The repository has no rules.

    A plain apply of B or B,C,D and step 2 after step 1 can all be confirmed.
    A has no fresh plan and stays refused.
    """
    world.add_plan(_FOLDERS[1:], pipeline_plan_focus=True)
    [replan] = world.runs
    replan.update(status="failed", pipeline="release")
    world.rows[(replan["pk"], folder_summary_sk("infra/a"))] = {"status": "failed", "expire_ttl": _FAR}

    # A plain apply checks only the named folders, even for a list.
    for folders in (["infra/b"], _FOLDERS[1:]):
        failure, record = _apply_intent(folders)
        assert failure is None
        assert record is not None and record["source_run_id"] == _PLAN_RUN
        assert record["folders"] == folders
        _confirm_apply(world, record, f"tf apply {','.join(folders)}")

    failure, record = _apply_intent(["infra/a"])

    assert record is None
    assert (failure.folder, failure.message) == ("infra/a", "no fresh plan — run tf plan infra/a first")

    world.checkpoints = [
        {
            **_run_row(_PLAN_CREATED_AT - 600, 0xC, "apply"),
            "pipeline": "release",
            "step_index": 1,
            "pipeline_sha256": hashlib.sha256(
                json.dumps([[folder] for folder in _FOLDERS], separators=(",", ":")).encode()
            ).hexdigest(),
            "pipeline_checkpoint_completed_at": _PLAN_CREATED_AT - 300,
        }
    ]

    failure, record = _apply_intent([], pipeline="release", step=2)

    assert failure is None
    assert record is not None and record["folders"] == ["infra/b"]
    assert record["source_run_id"] == _PLAN_RUN
    assert record["step_index"] == 2
    _confirm_apply(world, record, "tf apply pipeline release step 2")

    failure, record = _apply_intent([], pipeline="release", step=1)

    assert record is None
    assert (failure.folder, failure.message) == ("infra/a", "no fresh plan — run tf plan pipeline release first")

    world.rows[(replan["pk"], folder_summary_sk("infra/c"))]["status"] = "failed"

    failure, record = _apply_intent([], pipeline="release", step=2)

    assert record is None
    assert (failure.folder, failure.message) == ("infra/c", "no fresh plan — run tf plan pipeline release first")

    world.rows[(replan["pk"], folder_summary_sk("infra/b"))]["status"] = "failed"

    failure, record = _apply_intent([], pipeline="release", step=2)

    assert record is None
    assert (failure.folder, failure.message) == ("infra/b", "no fresh plan — run tf plan pipeline release first")


def test_message_when_two_folders_fail(world: _World) -> None:
    """The user sees the first folder that failed, in pipeline order."""
    world.add_plan(_FOLDERS)
    newer_apply = _run_row(_PLAN_CREATED_AT + 600, 0xC, "apply")
    world.add_run(newer_apply, ["infra/a", "infra/c"])

    failure, record = _apply_intent([], pipeline="release", step=1)

    assert record is None
    assert failure.folder == "infra/a"
    assert failure.message == "stale plan — re-run tf plan pipeline release"
    assert world.pointer_reads == _FOLDERS


def test_alias_reads_for_three_folders(world: _World) -> None:
    """The three folders share one alias, and each loop reads it once."""
    folders = _FOLDERS[:3]
    world.add_plan(folders)

    failure, _record = _apply_intent(folders)

    assert failure is None
    assert world.alias_reads == [_ALIAS]

    world.alias_reads.clear()
    # Read-only planning needs no writer.
    del world.rows[("account", _ALIAS)]["poweruser_role_name"]
    resolved = _resolve_plan(folders=folders)

    assert resolved["folders"] == folders
    assert world.alias_reads == [_ALIAS]


@pytest.mark.parametrize(
    ("request_kind", "folders", "walks"),
    [
        ("pipeline plan", _FOLDERS, 1),
        ("all", _FOLDERS, 1),
        ("affected", ["infra/a"], 1),
        ("folder intent", ["infra/a"], 1),
        ("pipeline intent", ["infra/a"], 1),
    ],
)
def test_clone_walks_per_request_kind(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    request_kind: str,
    folders: list[str],
    walks: int,
) -> None:
    """A walk is one search of the whole clone for folder config files."""
    world.add_plan(_FOLDERS)
    searches: list[str] = []
    rglob = Path.rglob

    def recording_rglob(self: Path, pattern: Any, **kwargs: Any) -> Any:
        searches.append(str(pattern))
        return rglob(self, pattern, **kwargs)

    monkeypatch.setattr(Path, "rglob", recording_rglob)

    if request_kind == "pipeline plan":
        answer = _resolve_plan(pipeline="release")
    elif request_kind == "all":
        answer = _resolve_plan(all_flag=True)
    elif request_kind == "affected":
        answer = _resolve_plan(affected_flag=True)
    elif request_kind == "folder intent":
        failure, answer = _apply_intent(["infra/a"])
        assert failure is None
    else:
        failure, answer = _apply_intent([], pipeline="release", step=1)
        assert failure is None

    assert answer is not None and list(answer["folders"]) == folders
    assert searches.count(".openci_tf/config.yaml") == walks


def test_which_error_comes_first_when_two_folders_share_a_name(
    world: _World, tmp_path: Path
) -> None:
    """A run searches the clone before it reads any config, an intent after the pipeline file."""
    for folder in ("infra/\u00e9", "infra/e\u0301"):
        config = tmp_path / folder / ".openci_tf" / "config.yaml"
        config.parent.mkdir(parents=True)
        config.write_text(f"account_alias: {_ALIAS}\n", encoding="utf-8")
    # Not YAML, so a run that reads the repository settings first ends in a YAML error.
    (tmp_path / ".openci_tf" / "config.yaml").write_text("settings: [\n", encoding="utf-8")

    for pipeline in ("release", "missing"):
        with pytest.raises(ConfigResolutionError, match="canonical folder collision"):
            _resolve_plan(pipeline=pipeline)

    with pytest.raises(create.IntentCreationError, match="canonical folder collision"):
        _apply_intent([], pipeline="release", step=1)
    with pytest.raises(create.IntentCreationError, match="unknown pipeline: missing"):
        _apply_intent([], pipeline="missing", step=1)


def _store_100_runs(world: _World, newer_at: int | None = None) -> None:
    """100 runs on 4 pages, newest first. The plan is the 31st, on page 2."""
    world.add_plan(["infra/a"])
    for position in range(100):
        if position == 30:
            continue
        created_at = _PLAN_CREATED_AT + (30 - position) * 60
        # Neither a newer run of another pull request nor an older run of this one
        # makes the plan stale.
        pr_number = _PR if position == newer_at or position > 30 else 8
        world.add_run(
            _run_row(created_at, position, "apply", pr_number=pr_number), ["infra/a"]
        )
    assert [run["run_id"] for run in world.runs].index(_PLAN_RUN) == 30


@pytest.mark.parametrize(
    ("newer_at", "stale", "queries"),
    [
        pytest.param(3, True, 1, id="newer-on-page-1"),
        pytest.param(27, True, 2, id="newer-on-page-2"),
        pytest.param(None, False, 2, id="absent"),
    ],
)
def test_supersession_scan_pages(
    world: _World, newer_at: int | None, stale: bool, queries: int
) -> None:
    _store_100_runs(world, newer_at)

    result = _newest_plan()

    assert result.stale is stale
    if stale:
        assert result.match is None
    else:
        assert result.match is not None
        assert result.match["run_id"] == _PLAN_RUN
        assert result.match["created_at"] == _PLAN_CREATED_AT
    assert world.run_list_queries == queries


def test_supersession_scan_goes_on_past_a_run_without_a_creation_time(world: _World) -> None:
    _store_100_runs(world)
    for run in world.runs:
        if run["run_id"] != _PLAN_RUN:
            del run["created_at"]

    result = _newest_plan()

    assert result.match is not None and result.match["run_id"] == _PLAN_RUN
    assert world.run_list_queries == 4


def test_supersession_scan_with_rules_reads_every_page(world: _World) -> None:
    _store_100_runs(world)

    superseded = _plan_superseded(
        trigger_id="trigger-1",
        pr_number=_PR,
        folder="infra/a",
        plan_run_id=_PLAN_RUN,
        commit_hash=_COMMIT,
        required_plan_action="plan",
        checked=True,
    )

    assert superseded is False
    assert world.run_list_queries == 4


def test_one_plan_lookup_reads_the_run_once_and_sends_no_head(world: _World) -> None:
    world.add_plan(["infra/a"])
    world.s3_requests.clear()

    result = _newest_plan()

    assert result.match is not None and result.match["created_at"] == _PLAN_CREATED_AT
    assert world.run_reads == [_PLAN_RUN]
    assert world.s3_requests == [
        "GET plan.env",
        "GET manifest.json",
        "GET plan-metadata.json",
        "GET plan.tfplan",
    ]


@pytest.mark.parametrize(
    ("artifact_name", "max_bytes"),
    [
        pytest.param("plan-metadata.json", MAX_PLAN_METADATA_BYTES, id="metadata"),
        pytest.param("plan.tfplan", MAX_BINARY_PLAN_BYTES, id="plan"),
    ],
)
@pytest.mark.parametrize("oversize", [False, True], ids=["size-mismatch", "oversize"])
def test_size_mismatch_and_oversize_give_no_plan(
    world: _World, artifact_name: str, max_bytes: int, oversize: bool
) -> None:
    world.add_plan(["infra/a"])
    assert _newest_plan().match is not None
    key = manifest_key(_REPO, _PLAN_RUN, "infra/a", pr_number=_PR, pointer_type="plan")
    body, content_type = world.objects[("tmp", key)]
    manifest = json.loads(body)
    [entry] = [item for item in manifest["entries"] if item["name"] == artifact_name]
    if oversize:
        stored = ("tmp", entry["s3_uri"].removeprefix("s3://tmp/"))
        world.objects[stored] = (b"x" * (max_bytes + 1), world.objects[stored][1])
    else:
        # The checksum still fits the object, so only the size check can refuse it.
        entry["size"] += 1
        manifest["manifest_sha256"] = _canonical_manifest_digest(manifest)
        world.objects[("tmp", key)] = (json.dumps(manifest).encode(), content_type)
        row = world.rows[(f"run#{_PLAN_RUN}", folder_summary_sk("infra/a"))]
        row["manifest_sha256"] = manifest["manifest_sha256"]
    world.run_reads.clear()

    assert _newest_plan() == PlanLookupResult(match=None)
    # The pointer route refuses the plan. The scan then reads the run again.
    assert world.run_reads == [_PLAN_RUN, _PLAN_RUN]


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("folders", [["infra/a"], ["infra/a", "infra/b"]])
def test_the_plan_command_of_a_refusal_is_accepted_and_covers_the_request(
    world: _World, folders: list[str], stale: bool
) -> None:
    """All folders of one apply need the same plan run, so the command names them all."""
    if stale:
        world.add_plan(_FOLDERS)
        world.add_run(_run_row(_PLAN_CREATED_AT + 600, 0xC, "apply"), ["infra/a"])
    failure, record = _apply_intent(folders)
    assert record is None and failure.message.startswith("stale plan" if stale else "no fresh plan")
    command = re.search(r"run (tf .+?)(?: first)?$", failure.message)
    assert command is not None
    assert parse_command(command[1]).folders == folders


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("folder", ["infra/a", "ALL", "pipelines", "--destroy", "--Destroy"])
def test_a_refusal_names_only_a_plan_command_that_plans_this_folder(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, action: str, stale: bool
) -> None:
    """Every folder here can be requested with a command, and ``--destroy`` has no plan command for its apply."""
    assert command_for(action, folders=[folder]) is not None
    (tmp_path / folder / ".openci_tf").mkdir(parents=True, exist_ok=True)
    (tmp_path / folder / ".openci_tf/config.yaml").write_text(
        f"account_alias: {_ALIAS}\n{action}:\n  allow: true\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "src.domain.intent.gates.find_newest_fresh_plan_run", lambda **_: PlanLookupResult(match=None, stale=stale)
    )

    failure, record = _apply_intent([folder], action=action)

    assert record is None and failure.folder == folder
    start = "stale plan — " if stale else "no fresh plan — "
    if (action, folder) == ("apply", "--destroy"):
        assert failure.message == (
            f"{start}plan it through a pipeline that lists only this folder, because no direct command can name `--destroy`"
        )
        return
    command = re.fullmatch(f"{start}re-run (tf .+)" if stale else f"{start}run (tf .+) first", failure.message)
    assert command is not None
    parsed = parse_command(command[1])
    assert (parsed.effective_action, parsed.folders) == ("plan_destroy" if action == "destroy" else "plan", [folder])
