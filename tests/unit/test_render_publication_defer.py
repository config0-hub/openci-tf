# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Separate job completion from deferred GitHub PR publication."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.platform.github.client import comment_url
from src.services.render import handler as render
from src.services.render import registry_update as render_registry
from src.services.render.publication import (
    GitHubDelivery,
    publication_ref_url,
    replay_delivery_steps,
    resolve_publication_refs_in_text,
)
from tests.helpers.comment_client import CommentClient


def _event(**fields: Any) -> dict[str, Any]:
    base = {
        "run_id": "1787000000000.abc12345",
        "action": "plan",
        "webhook_info": {
            "repo_name": "org/repo",
            "pr_number": 7,
            "commit_hash": "a" * 40,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
        "outcomes": [
            {
                "folder": "infra/a",
                "execution_id": "outer.child",
                "account_id": "123456789012",
                "status": "succeeded",
                "succeeded": True,
            }
        ],
        "skipped": [],
    }
    return {**base, **fields}


def _patch_render_env(
    monkeypatch: pytest.MonkeyPatch,
    github: CommentClient,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {
        "persist": [],
        "terminalize": [],
        "grant_checkpoint": [],
        "finalize": [],
        "lock_release": [],
    }
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setattr(render, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render, "GitHubClient", lambda _: github)
    monkeypatch.setattr(render, "list_text_prefix", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(render, "_load_folder_evidence", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(render, "_retire_answered_skip_notices", lambda *_a, **_k: None)
    monkeypatch.setattr("src.services.unmerged_apply.get_folder_submission", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        render.boto3,
        "resource",
        lambda *_args, **_kwargs: SimpleNamespace(Table=lambda *_a, **_k: object()),
    )

    def _release(*args: Any, **kwargs: Any) -> None:
        calls["lock_release"].append((args, kwargs))

    monkeypatch.setattr(render.run_lock, "release", _release)
    monkeypatch.setattr(
        render_registry,
        "_persist_folder_records",
        lambda event, outcomes, action, *, skipped=None, unmerged=None: calls["persist"].append(action)
        or "succeeded",
    )
    monkeypatch.setattr(
        render_registry,
        "_terminalize_run_registry",
        lambda *args, **kwargs: calls["terminalize"].append(str(args[2])),
    )
    monkeypatch.setattr(
        render_registry,
        "_grant_pipeline_checkpoint_registry",
        lambda *args, **kwargs: calls["grant_checkpoint"].append(str(args[1])) or True,
    )
    monkeypatch.setattr(
        render_registry,
        "grant_pipeline_checkpoint_from_publication_bundle",
        lambda bundle, *, run_id: calls["grant_checkpoint"].append(str(bundle.get("action"))) or True,
    )
    monkeypatch.setattr(
        render_registry,
        "_finalize_run_registry",
        lambda *args, **kwargs: calls["finalize"].append(str(args[2])),
    )
    monkeypatch.setattr(
        render,
        "_update_run_registry",
        lambda event, outcomes, action, *, skipped=None, unmerged=None: calls["persist"].append(
            ("full", action)
        ),
    )
    return calls


def test_defer_terminalizes_before_bundle_and_releases_locks_after(monkeypatch: pytest.MonkeyPatch) -> None:
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    saved: list[dict[str, Any]] = []
    release_order: list[str] = []

    def _save(**kwargs: Any) -> dict[str, str]:
        saved.append(kwargs)
        release_order.append("bundle")
        return {"bundle_sha256": "b" * 64}

    monkeypatch.setattr(render, "save_publication_bundle", _save)

    def _persist_folders(*args: Any, **kwargs: Any) -> str:
        calls["persist"].append("folder_rows")
        release_order.append("folders")
        return "succeeded"

    def _terminalize(*args: Any, **kwargs: Any) -> None:
        release_order.append("terminal")

    monkeypatch.setattr(render_registry, "_persist_folder_records", _persist_folders)
    monkeypatch.setattr(render_registry, "_terminalize_run_registry", _terminalize)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *a, **k: True)

    result = render.handler({**_event(action="drift"), "defer_github_publication": True}, object())

    assert result["pending_publication"] is True
    assert result["rendered"] is False
    assert result["execution_failed"] is False
    assert github.posted == []
    assert release_order == ["folders", "bundle", "terminal"]
    assert len(calls["lock_release"]) == 1
    assert saved and saved[0]["statuses_delivered"] is True
    assert saved[0]["bundle"]["terminal"] == "succeeded"
    assert saved[0]["bundle"]["steps"]


def test_deliver_replays_bundle_and_grants_checkpoint_after_delivery_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    grant_order: list[str] = []

    def _finish_credit(run_id: str, commit_hash: str, bundle: dict[str, Any]) -> None:
        grant_order.append("grant")
        calls["grant_checkpoint"].append(str(bundle.get("action")))

    monkeypatch.setattr(render, "_finish_publication_checkpoint_credit", _finish_credit)
    monkeypatch.setattr(render, "record_publication_checkpoint_credit", lambda *_a, **_k: True)

    def _complete(*_args: Any, **_kwargs: Any) -> bool:
        grant_order.append("marked")
        return True

    monkeypatch.setattr(render, "complete_publication_delivery", _complete)
    monkeypatch.setattr(
        render,
        "load_pending_for_delivery",
        lambda run_id, event: (
            {"commit_hash": "a" * 40},
            {
                "version": 1,
                "terminal": "succeeded",
                "execution_failed": False,
                "action": "plan",
                "steps": [
                    {
                        "op": "delete_and_repost",
                        "repo": "org/repo",
                        "pr": 7,
                        "body": "## drift ok",
                        "action": "plan",
                        "folder": "infra/a",
                        "kwargs": {"evidence": "run evidence"},
                    }
                ],
                "outcomes": _event()["outcomes"],
                "skipped": [],
                "event_snapshot": _event(),
            },
        ),
    )
    monkeypatch.setattr(render, "publication_already_delivered", lambda *_args, **_kwargs: False)

    result = render.handler({**_event(), "publish_pending_github_pr": True}, object())

    assert result["publication_delivered"] is True
    assert result["rendered"] is True
    assert calls["finalize"] == []
    assert grant_order == ["marked", "grant"]
    assert calls["grant_checkpoint"] == ["plan"]
    assert len(github.posted) == 1
    assert "## drift ok" in github.posted[0]


def test_deliver_does_not_grant_checkpoint_when_delivery_mark_loses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render, "complete_publication_delivery", lambda *_a, **_k: False)
    monkeypatch.setattr(
        render,
        "load_pending_for_delivery",
        lambda run_id, event: (
            {"commit_hash": "a" * 40},
            {
                "version": 1,
                "terminal": "succeeded",
                "action": "apply",
                "steps": [],
                "outcomes": [],
                "skipped": [],
                "event_snapshot": _event(action="apply"),
            },
        ),
    )
    monkeypatch.setattr(render, "publication_already_delivered", lambda *_args, **_kwargs: False)

    result = render.handler({**_event(action="apply"), "publish_pending_github_pr": True}, object())

    assert result["publication_delivered"] is False
    assert result.get("stale") is True
    assert calls["grant_checkpoint"] == []
    assert calls["finalize"] == []


def test_deliver_is_idempotent_when_already_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render, "publication_already_delivered", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(render, "load_delivered_publication_bundle", lambda *_args, **_kwargs: None)

    result = render.handler({**_event(), "publish_pending_github_pr": True}, object())

    assert result["idempotent"] is True
    assert github.posted == []
    assert calls["grant_checkpoint"] == []


def test_non_defer_path_still_terminalizes_through_update_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render, "_delete_and_repost", lambda *_a, **_k: 1)
    monkeypatch.setattr(render, "_delete_generated_comment", lambda *_a, **_k: None)
    monkeypatch.setattr(render, "_delete_transient_status_comment", lambda *_a, **_k: [])
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *a, **k: True)

    render.handler(_event(action="drift"), object())

    assert ("full", "drift") in calls["persist"]


def test_mark_publication_delivered_is_conditional(monkeypatch: pytest.MonkeyPatch) -> None:
    from botocore.exceptions import ClientError

    from src.platform.aws.run_registry import runs as run_rows

    table = SimpleNamespace()

    def _update_item(**kwargs: Any) -> None:
        if kwargs.get("ExpressionAttributeValues", {}).get(":commit_hash") != ("a" * 40):
            error = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
            raise error

    table.update_item = _update_item
    monkeypatch.setattr("src.platform.aws.run_registry._shared._table", lambda: table)

    assert run_rows.mark_run_publication_delivered("run-1", commit_hash="a" * 40) is True
    assert run_rows.mark_run_publication_delivered("run-1", commit_hash="b" * 40) is False


class _InMemoryPublicationStore:
    """Registry + tmp bundle storage for defer → deliver integration tests."""

    def __init__(self) -> None:
        self.pending: dict[str, dict[str, Any]] = {}
        self.bundles: dict[str, bytes] = {}
        self.delivered: dict[str, str | None] = {}
        self.checkpoint_granted: dict[str, int] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import hashlib
        import json

        from src.platform.aws.run_registry import runs as run_rows
        from src.services.render import publication as pub

        store = self
        store.report_pointer_published: dict[str, int] = {}

        def _put(
            run_id: str,
            *,
            commit_hash: str,
            bundle_s3_uri: str,
            bundle_sha256: str,
            statuses_delivered: bool,
        ) -> None:
            store.pending[run_id] = {
                "commit_hash": commit_hash.lower(),
                "bundle_s3_uri": bundle_s3_uri,
                "bundle_sha256": bundle_sha256,
                "statuses_delivered": statuses_delivered,
            }
            key = bundle_s3_uri.split("/", 3)[-1]
            store.bundles[key] = store._last_bundle_raw

        monkeypatch.setattr(run_rows, "put_run_publication_pending", _put)

        def _get(run_id: str) -> dict[str, Any] | None:
            row = store.pending.get(run_id)
            if not row:
                return None
            delivered_at = store.delivered.get(run_id)
            extras: dict[str, Any] = {}
            if delivered_at:
                extras["delivered_at"] = delivered_at
            if run_id in store.checkpoint_granted:
                extras["checkpoint_granted_at"] = store.checkpoint_granted[run_id]
            if run_id in store.report_pointer_published:
                extras["report_pointer_published_at"] = store.report_pointer_published[run_id]
            return {**row, **extras}

        monkeypatch.setattr(run_rows, "get_run_publication_pending", _get)
        monkeypatch.setattr(pub, "get_run_publication_pending", _get)

        def _mark(run_id: str, *, commit_hash: str) -> bool:
            row = store.pending.get(run_id)
            if not row or row.get("commit_hash") != commit_hash.lower():
                return False
            if store.delivered.get(run_id):
                return False
            store.delivered[run_id] = 1
            return True

        monkeypatch.setattr(run_rows, "mark_run_publication_delivered", _mark)
        monkeypatch.setattr(pub, "mark_run_publication_delivered", _mark)

        def _mark_report_pointer(run_id: str, *, commit_hash: str) -> bool:
            row = store.pending.get(run_id)
            if not row or row.get("commit_hash") != commit_hash.lower():
                return False
            if not store.delivered.get(run_id) or store.report_pointer_published.get(run_id):
                return False
            store.report_pointer_published[run_id] = 1
            return True

        monkeypatch.setattr(
            run_rows, "mark_publication_report_pointer_published", _mark_report_pointer
        )

        def _already_delivered(run_id: str, *, commit_hash: str) -> bool:
            row = store.pending.get(run_id)
            if not row:
                return False
            if store.delivered.get(run_id):
                return True
            return row.get("commit_hash") != commit_hash.lower()

        monkeypatch.setattr(pub, "publication_already_delivered", _already_delivered)

        def _load_pending(run_id: str, event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            pending = _get(run_id)
            if not pending:
                raise ValueError("no pending publication for run")
            if pending.get("delivered_at") or store.delivered.get(run_id):
                raise ValueError("publication already delivered")
            webhook = event.get("webhook_info")
            if not isinstance(webhook, dict):
                raise TypeError("delivery requires webhook_info")
            head = webhook.get("commit_hash") or ""
            if not isinstance(head, str) or head.lower() != str(pending.get("commit_hash") or "").lower():
                raise ValueError("publication commit_hash does not match delivery request")
            bundle = pub.load_publication_bundle(pending)
            return pending, bundle

        monkeypatch.setattr(pub, "load_pending_for_delivery", _load_pending)

        def _complete(run_id: str, *, commit_hash: str) -> bool:
            return _mark(run_id, commit_hash=commit_hash)

        monkeypatch.setattr(pub, "complete_publication_delivery", _complete)
        monkeypatch.setattr(render, "publication_already_delivered", _already_delivered)
        monkeypatch.setattr(render, "load_pending_for_delivery", _load_pending)
        monkeypatch.setattr(render, "complete_publication_delivery", _complete)
        monkeypatch.setattr(pub, "publication_checkpoint_credit_recorded", lambda run_id, *, commit_hash: bool(
            store.checkpoint_granted.get(run_id)
        ))
        monkeypatch.setattr(
            pub,
            "record_publication_checkpoint_credit",
            lambda run_id, *, commit_hash: store.checkpoint_granted.__setitem__(run_id, 1) or True,
        )
        monkeypatch.setattr(render, "publication_checkpoint_credit_recorded", pub.publication_checkpoint_credit_recorded)
        monkeypatch.setattr(render, "record_publication_checkpoint_credit", pub.record_publication_checkpoint_credit)
        monkeypatch.setattr(pub, "load_delivered_publication_bundle", pub.load_delivered_publication_bundle)
        monkeypatch.setattr(render, "load_delivered_publication_bundle", pub.load_delivered_publication_bundle)

        def _save(**kwargs: Any) -> dict[str, str]:
            bundle = kwargs["bundle"]
            store._last_bundle_raw = json.dumps(bundle, separators=(",", ":"), sort_keys=True).encode()
            digest = hashlib.sha256(store._last_bundle_raw).hexdigest()
            uri = f"s3://tmp/{kwargs['run_id']}/github-deliver.json"
            store.bundles[f"{kwargs['run_id']}/github-deliver.json"] = store._last_bundle_raw
            _put(
                kwargs["run_id"],
                commit_hash=kwargs["commit_hash"],
                bundle_s3_uri=uri,
                bundle_sha256=digest,
                statuses_delivered=kwargs["statuses_delivered"],
            )
            return {"bundle_sha256": digest, "bundle_s3_uri": uri}

        monkeypatch.setattr(pub, "put_text", lambda **_k: None)
        monkeypatch.setattr(
            pub,
            "get_object_bytes",
            lambda _bucket, key, _max: store.bundles.get(key),
        )

        store._last_bundle_raw = b"{}"
        self._save_patch = _save

    def attach_save(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(render, "save_publication_bundle", self._save_patch)


def test_deferred_pipeline_failure_then_delivery_handler_posts_comment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render, "_load_folder_rows", lambda *_a, **_k: [])
    monkeypatch.setattr(render, "_recorded_stop_reason", lambda *_a, **_k: "resolution stopped")
    monkeypatch.setattr(render, "_stopped_mutation_links", lambda *_a, **_k: ({}, frozenset(), {}))
    monkeypatch.setattr(
        render,
        "_delete_and_repost_unmanaged",
        lambda client, repo, pr, body: client.create_comment(repo, pr, body),
    )
    monkeypatch.setattr(render.run_lock, "release_all", lambda *_a, **_k: calls["lock_release"].append("all"))

    deferred = render.handler(
        {
            **_event(action="plan"),
            "defer_github_publication": True,
            "pipeline_failure": {"failed_step": "ValidateAndResolve"},
            "folders": ["infra/a"],
        },
        object(),
    )

    assert deferred["pending_publication"] is True
    assert deferred["rendered"] is False
    assert deferred["execution_failed"] is True
    assert deferred.get("error")
    assert github.posted == []
    assert calls["grant_checkpoint"] == []

    delivery_event = {
        "publish_pending_github_pr": True,
        "run_id": _event()["run_id"],
        "webhook_info": {
            "repo_name": "org/repo",
            "pr_number": 7,
            "commit_hash": "a" * 40,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }
    delivered = render.handler(delivery_event, object())

    assert delivered["publication_delivered"] is True
    assert delivered["rendered"] is True
    assert len(github.posted) == 1
    assert "ValidateAndResolve" in github.posted[0]
    assert calls["grant_checkpoint"] == []

    second = render.handler(delivery_event, object())
    assert second.get("idempotent") is True
    assert len(github.posted) == 1


def test_deferred_no_op_round_trips_through_delivery_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render.run_lock, "release_all", lambda *_a, **_k: calls["lock_release"].append("all"))

    deferred = render.handler(
        {
            **_event(),
            "defer_github_publication": True,
            "no_op_reason": "no configured Terraform folders are affected by this pull request",
        },
        object(),
    )

    assert deferred["no_op"] is True
    assert deferred["pending_publication"] is True
    assert deferred["execution_failed"] is False
    assert github.posted == []

    delivered = render.handler(
        {
            "publish_pending_github_pr": True,
            "run_id": _event()["run_id"],
            "webhook_info": {
                "repo_name": "org/repo",
                "pr_number": 7,
                "commit_hash": "a" * 40,
            },
            "settings": {"ssm_openci_tf_github_token": "/token"},
        },
        object(),
    )

    assert delivered["publication_delivered"] is True
    assert len(github.posted) == 1
    assert "Plan skipped" in github.posted[0]
    assert calls["grant_checkpoint"] == []


def test_delivery_rejects_mismatched_commit_before_posting(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    github = CommentClient()
    _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render, "_delete_and_repost", lambda *_a, **_k: 1)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *a, **k: True)

    render.handler({**_event(action="drift"), "defer_github_publication": True}, object())

    stale = render.handler(
        {
            "publish_pending_github_pr": True,
            "run_id": _event()["run_id"],
            "webhook_info": {
                "repo_name": "org/repo",
                "pr_number": 7,
                "commit_hash": "b" * 40,
            },
            "settings": {"ssm_openci_tf_github_token": "/token"},
        },
        object(),
    )
    assert stale.get("idempotent") is True
    assert github.posted == []


def test_idempotent_delivery_grants_checkpoint_credit_after_interrupted_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    github = CommentClient()
    _patch_render_env(monkeypatch, github)
    grants: list[str] = []
    bundle = {
        "version": 1,
        "terminal": "succeeded",
        "action": "apply",
        "outcomes": _event(action="apply")["outcomes"],
        "skipped": [],
        "event_snapshot": _event(action="apply"),
    }

    monkeypatch.setattr(render, "publication_already_delivered", lambda *_a, **_k: True)
    monkeypatch.setattr(
        render,
        "load_delivered_publication_bundle",
        lambda run_id, *, commit_hash: ({"delivered_at": 1}, bundle),
    )
    monkeypatch.setattr(render, "publication_checkpoint_credit_recorded", lambda *_a, **_k: False)
    monkeypatch.setattr(render, "record_publication_checkpoint_credit", lambda *_a, **_k: True)
    monkeypatch.setattr(
        render,
        "grant_pipeline_checkpoint_from_publication_bundle",
        lambda loaded, *, run_id: grants.append(str(loaded.get("action"))) or True,
    )

    result = render.handler(
        {
            "publish_pending_github_pr": True,
            "run_id": _event()["run_id"],
            "webhook_info": {
                "repo_name": "org/repo",
                "pr_number": 7,
                "commit_hash": "a" * 40,
            },
            "settings": {"ssm_openci_tf_github_token": "/token"},
        },
        object(),
    )

    assert result.get("idempotent") is True
    assert grants == ["apply"]
    assert github.posted == []


def test_idempotent_delivery_retries_report_all_pointer_after_pointer_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    github = CommentClient()
    _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *a, **k: True)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *a, **k: None)
    render.handler(
        {
            **_event(action="report"),
            "defer_github_publication": True,
            "all_flag": True,
            "outcomes": [
                {
                    **_event()["outcomes"][0],
                    "pointers": {"plan_metadata": "s3://tmp/x", "manifest": "s3://tmp/y"},
                }
            ],
        },
        object(),
    )
    pointer_calls: list[dict[str, Any]] = []
    failures_left = {"n": 1}

    def publish(**kwargs: Any) -> None:
        pointer_calls.append(kwargs)
        if failures_left["n"]:
            failures_left["n"] -= 1
            raise RuntimeError("lost pointer")

    monkeypatch.setattr(render, "_publish_report_all_pointer", publish)
    deliver = {
        "publish_pending_github_pr": True,
        "run_id": _event()["run_id"],
        "webhook_info": {
            "repo_name": "org/repo",
            "pr_number": 7,
            "commit_hash": "a" * 40,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }
    with pytest.raises(RuntimeError, match="lost pointer"):
        render.handler({**deliver, "action": "report"}, object())
    posted_after_first = len(github.posted)
    retry = render.handler({**deliver, "action": "report"}, object())
    assert retry.get("idempotent") is True
    assert len(pointer_calls) == 2
    assert posted_after_first == 1
    assert len(github.posted) == posted_after_first


def test_deferred_prepare_skips_holder_github_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from requests import HTTPError

    from tests.unit import test_outcome_lifecycle as lifecycle

    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    github = CommentClient()
    calls = _patch_render_env(monkeypatch, github)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *a, **k: True)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *a, **k: None)

    def fail_lookup(*_args: Any, **_kwargs: Any) -> None:
        raise HTTPError("429")

    monkeypatch.setattr(github, "find_comments_by_body_substring", fail_lookup)
    result = render.handler(
        {
            **_event(action="plan"),
            "defer_github_publication": True,
            "folders": ["infra/a", "infra/b"],
            "outcomes": [_event()["outcomes"][0]],
            "skipped": [lifecycle._busy("infra/b")],
        },
        object(),
    )
    assert result["pending_publication"] is True
    assert calls["persist"] or calls["terminalize"]
    assert store._last_bundle_raw


def test_replay_replaces_recorded_publication_refs_with_posted_comment_urls() -> None:
    repo, pr = "org/repo", 7
    folder_ref = "000000"
    summary_ref = "000002"
    folder_pending = publication_ref_url(repo, pr, folder_ref)
    summary_pending = publication_ref_url(repo, pr, summary_ref)
    summary_body = f"See [`infra/a`]({folder_pending})"
    posted: list[str] = []
    comment_ids = iter([101, 102, 103])

    def _post(_repo: str, _pr: int, body: str, _action: str, folder: str) -> int:
        posted.append(body)
        return next(comment_ids)

    folder_urls, _ = replay_delivery_steps(
        [
            {
                "op": "delete_and_repost",
                "repo": repo,
                "pr": pr,
                "body": "folder",
                "action": "plan",
                "folder": "infra/a",
                "ref": folder_ref,
                "kwargs": {},
            },
            {
                "op": "delete_and_repost",
                "repo": repo,
                "pr": pr,
                "body": summary_body,
                "action": "plan",
                "folder": "all",
                "ref": summary_ref,
                "kwargs": {},
            },
        ],
        delete_and_repost=_post,
        void_ops={},
        mutation_ops={},
    )

    resolved = comment_url(repo, pr, 101)
    assert folder_urls["infra/a"] == resolved
    assert summary_pending not in posted[1]
    assert resolved in posted[1]
    assert (
        resolve_publication_refs_in_text(
            summary_body, repo=repo, pr=pr, resolved={folder_ref: resolved}
        )
        == f"See [`infra/a`]({resolved})"
    )
    delivery = GitHubDelivery(record=True)
    assert delivery.delete_and_repost(
        lambda *_a, **_k: 99, None, repo, pr, "x", "plan", "infra/a"
    ) == 0
    assert delivery.last_comment_ref == "000000"