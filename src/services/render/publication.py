# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bounded GitHub PR delivery state: prepare durable outcomes, defer final posts, retry delivery only."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable

from botocore.exceptions import BotoCoreError, ClientError

from src.core.logging import get_logger
from src.domain.engine.artifact_paths import OPENCI_TF_PREFIX
from src.platform.aws.run_registry.runs import (
    get_run_publication_pending,
    mark_publication_checkpoint_granted,
    mark_run_publication_delivered,
    put_run_publication_pending,
)
from src.platform.aws.s3 import get_object_bytes, put_text

logger = get_logger(__name__)

_PUBLICATION_BUNDLE_VERSION = 1
# GitHub comment bodies are bounded at record time; the tmp bucket carries the full delivery bundle.
_MAX_BUNDLE_BYTES = 5_000_000
_PUBLICATION_OBJECT = "publication/github-deliver.json"
_PUBLICATION_REF_MARKER = "openci-tf-publication-ref:"
_REF_PAD_WIDTH = 6


def pull_request_url(repo: str, pr_number: int) -> str:
    """Browser URL for a pull request without a comment fragment."""
    return f"https://github.com/{repo}/pull/{pr_number}"


def publication_ref_url(repo: str, pr_number: int, ref: str) -> str:
    """Temporary summary link recorded before GitHub returns a comment id."""
    return f"{pull_request_url(repo, pr_number)}#{_PUBLICATION_REF_MARKER}{ref}"


def resolve_publication_refs_in_text(
    body: str,
    *,
    repo: str,
    pr: int,
    resolved: dict[str, str],
) -> str:
    """Swap recorded ref links for authoritative comment URLs. Only touches our refs."""
    for ref, target in sorted(
        resolved.items(), key=lambda item: len(str(item[0])), reverse=True
    ):
        pending = publication_ref_url(repo, pr, str(ref))
        if pending in body:
            body = body.replace(pending, target)
    return body


def publication_bundle_s3_key(repo_name: str, run_id: str) -> str:
    if not repo_name or not run_id:
        raise ValueError("repo_name and run_id are required for publication bundle key")
    return f"{OPENCI_TF_PREFIX}/{repo_name}/{run_id}/{_PUBLICATION_OBJECT}"


def _bundle_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _serialize_publication_bundle(bundle: dict[str, Any]) -> bytes:
    """UTF-8 JSON bytes for S3. Non-ASCII plan text must not expand via \\u escapes."""
    return json.dumps(
        bundle,
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")


def save_publication_bundle(
    *,
    repo_name: str,
    run_id: str,
    commit_hash: str,
    bundle: dict[str, Any],
    statuses_delivered: bool,
) -> dict[str, Any]:
    """Persist delivery steps in the tmp bucket and point the run registry at them."""
    bucket = os.environ["TMP_BUCKET_NAME"]
    raw = _serialize_publication_bundle(bundle)
    if len(raw) > _MAX_BUNDLE_BYTES:
        raise ValueError("publication bundle exceeds bounded size")
    digest = _bundle_digest(raw)
    key = publication_bundle_s3_key(repo_name, run_id)
    put_text(bucket=bucket, key=key, body=raw)
    uri = f"s3://{bucket}/{key}"
    put_run_publication_pending(
        run_id,
        commit_hash=commit_hash,
        bundle_s3_uri=uri,
        bundle_sha256=digest,
        statuses_delivered=statuses_delivered,
    )
    return {"bundle_s3_uri": uri, "bundle_sha256": digest}


def load_publication_bundle(pending: dict[str, Any]) -> dict[str, Any]:
    uri = pending.get("bundle_s3_uri")
    if not isinstance(uri, str) or not uri.startswith("s3://"):
        raise ValueError("publication pending record missing bundle_s3_uri")
    expected = pending.get("bundle_sha256")
    bucket_key = uri[5:].split("/", 1)
    if len(bucket_key) != 2:
        raise ValueError("invalid publication bundle_s3_uri")
    bucket, key = bucket_key
    raw = get_object_bytes(bucket, key, _MAX_BUNDLE_BYTES)
    if raw is None:
        raise ValueError("publication bundle object missing")
    if isinstance(expected, str) and _bundle_digest(raw) != expected:
        raise ValueError("publication bundle digest mismatch")
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise TypeError("publication bundle must be a JSON object")
    return parsed


def bounded_event_snapshot(event: dict[str, Any]) -> dict[str, Any]:
    """Keep only fields required to replay GitHub delivery and registry finalization."""
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        raise TypeError("webhook_info is required for publication snapshot")
    snapshot: dict[str, Any] = {
        "action": event.get("action"),
        "run_id": event.get("run_id"),
        "webhook_info": {
            key: webhook.get(key)
            for key in (
                "repo_name",
                "pr_number",
                "commit_hash",
                "trigger_id",
                "comment_id",
                "pipeline",
                "pipeline_step_index",
                "pipeline_step_count",
                "pipeline_sha256",
            )
            if key in webhook
        },
        "settings": {"ssm_openci_tf_github_token": event["settings"]["ssm_openci_tf_github_token"]},
        "folders": event.get("folders"),
        "all_flag": event.get("all_flag"),
        "affected_flag": event.get("affected_flag"),
        "steps": event.get("steps"),
        "skipped": event.get("skipped"),
        "deadline_at": event.get("deadline_at"),
        "execution_arn": event.get("execution_arn"),
        "pipeline_plan_focus": event.get("pipeline_plan_focus"),
        "requested_comment_id": event.get("requested_comment_id"),
        "requested_comment_body": event.get("requested_comment_body"),
        "intent_comment_id": event.get("intent_comment_id"),
        "consumed_confirm_token": event.get("consumed_confirm_token"),
        "confirm_token": event.get("confirm_token"),
    }
    return snapshot


@dataclass
class GitHubDelivery:
    """Record or execute render GitHub side effects."""

    record: bool
    steps: list[dict[str, Any]] = field(default_factory=list)
    last_comment_ref: str | None = field(default=None, init=False)
    _next_ref: int = field(default=0, init=False, repr=False)

    def _capture(self, op: str, **fields: Any) -> None:
        if self.record:
            self.steps.append({"op": op, **fields})

    def _allocate_ref(self) -> str:
        ref = str(self._next_ref).zfill(_REF_PAD_WIDTH)
        self._next_ref += 1
        return ref

    def delete_and_repost(
        self,
        invoke: Callable[..., int],
        client: Any,
        repo: str,
        pr: int,
        body: str,
        action: str,
        folder: str,
        **kwargs: Any,
    ) -> int:
        if self.record:
            ref = self._allocate_ref()
            self.last_comment_ref = ref
            self._capture(
                "delete_and_repost",
                repo=repo,
                pr=pr,
                body=body,
                action=action,
                folder=folder,
                ref=ref,
                kwargs={**kwargs},
            )
            return 0
        self.last_comment_ref = None
        return invoke(client, repo, pr, body, action, folder, **kwargs)

    def call_void(self, op: str, invoke: Callable[..., None], *args: Any, **kwargs: Any) -> None:
        if self.record:
            # The GitHub client is reconstructed on delivery replay and must not be serialized.
            stored_args = list(args[1:]) if args else []
            self._capture(op, args=stored_args, kwargs=kwargs)
            return
        invoke(*args, **kwargs)

    def mutation_show(
        self,
        op: str,
        invoke: Callable[..., int],
        body: str,
    ) -> int:
        if self.record:
            ref = self._allocate_ref()
            self.last_comment_ref = ref
            self._capture(op, body=body, ref=ref)
            return 0
        self.last_comment_ref = None
        return invoke(body)

    def note(self, op: str, **fields: Any) -> None:
        """Record a non-GitHub step that deliver must finish after comments exist."""
        if self.record:
            self._capture(op, **fields)

    def unmanaged_repost(
        self,
        invoke: Callable[..., int],
        client: Any,
        repo: str,
        pr: int,
        body: str,
    ) -> int:
        if self.record:
            ref = self._allocate_ref()
            self.last_comment_ref = ref
            self._capture("delete_and_repost_unmanaged", repo=repo, pr=pr, body=body, ref=ref)
            return 0
        self.last_comment_ref = None
        return invoke(client, repo, pr, body)


def deferred_render_handler_output(
    *,
    execution_failed: bool,
    error: str | None = None,
    blocked: bool | None = None,
) -> dict[str, Any]:
    """Shape consumed by the orchestration worker when GitHub delivery is deferred."""
    result: dict[str, Any] = {
        "pending_publication": True,
        "rendered": False,
        "execution_failed": execution_failed,
    }
    if execution_failed and isinstance(error, str) and error:
        result["error"] = error
    if blocked is True:
        result["blocked"] = True
    return result


def replay_delivery_steps(
    steps: list[dict[str, Any]],
    *,
    delete_and_repost: Callable[..., int],
    delete_and_repost_unmanaged: Callable[..., int] | None = None,
    void_ops: dict[str, Callable[..., None]],
    mutation_ops: dict[str, Callable[[str], int]],
) -> tuple[dict[str, str], int | None]:
    """Replay recorded GitHub steps. Return folder URLs and the last mutation comment id."""
    folder_urls: dict[str, str] = {}
    mutation_comment_id: int | None = None
    resolved_refs: dict[str, str] = {}
    for step in steps:
        op = step.get("op")
        if op == "delete_and_repost":
            body = step["body"]
            if isinstance(body, str):
                body = resolve_publication_refs_in_text(
                    body, repo=step["repo"], pr=step["pr"], resolved=resolved_refs
                )
            comment_id = delete_and_repost(
                step["repo"],
                step["pr"],
                body,
                step["action"],
                step["folder"],
                **step.get("kwargs") or {},
            )
            from src.platform.github.client import comment_url

            authoritative = comment_url(step["repo"], step["pr"], comment_id)
            ref = step.get("ref")
            if isinstance(ref, str):
                resolved_refs[ref] = authoritative
            folder = step.get("folder")
            if isinstance(folder, str):
                folder_urls[folder] = authoritative
        elif op in void_ops:
            void_ops[op](*(step.get("args") or []), **(step.get("kwargs") or {}))
        elif op == "delete_and_repost_unmanaged":
            if delete_and_repost_unmanaged is None:
                raise ValueError("delete_and_repost_unmanaged replay is not configured")
            body = step["body"]
            if isinstance(body, str):
                body = resolve_publication_refs_in_text(
                    body, repo=step["repo"], pr=step["pr"], resolved=resolved_refs
                )
            comment_id = delete_and_repost_unmanaged(step["repo"], step["pr"], body)
            ref = step.get("ref")
            if isinstance(ref, str):
                from src.platform.github.client import comment_url

                resolved_refs[ref] = comment_url(step["repo"], step["pr"], comment_id)
        elif op in mutation_ops:
            mutation_comment_id = mutation_ops[op](step["body"])
        elif op == "pipeline_aggregate_checkpoint":
            continue
        else:
            raise ValueError(f"unknown publication delivery op {op!r}")
    return folder_urls, mutation_comment_id


def publication_already_delivered(run_id: str, *, commit_hash: str) -> bool:
    pending = get_run_publication_pending(run_id)
    if not pending:
        return False
    if pending.get("delivered_at"):
        return True
    return pending.get("commit_hash") != commit_hash.lower()


def complete_publication_delivery(run_id: str, *, commit_hash: str) -> bool:
    return mark_run_publication_delivered(run_id, commit_hash=commit_hash)


def publication_checkpoint_credit_recorded(run_id: str, *, commit_hash: str) -> bool:
    pending = get_run_publication_pending(run_id)
    if not pending or str(pending.get("commit_hash") or "").lower() != commit_hash.lower():
        return False
    return bool(pending.get("checkpoint_granted_at"))


def record_publication_checkpoint_credit(run_id: str, *, commit_hash: str) -> bool:
    return mark_publication_checkpoint_granted(run_id, commit_hash=commit_hash)


def load_delivered_publication_bundle(
    run_id: str, *, commit_hash: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return pending metadata and bundle for a run whose GitHub delivery already finished."""
    pending = get_run_publication_pending(run_id)
    if not pending or not pending.get("delivered_at"):
        return None
    if str(pending.get("commit_hash") or "").lower() != commit_hash.lower():
        return None
    bundle = load_publication_bundle(pending)
    if bundle.get("version") != _PUBLICATION_BUNDLE_VERSION:
        raise ValueError("unsupported publication bundle version")
    return pending, bundle


def load_pending_for_delivery(run_id: str, event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    pending = get_run_publication_pending(run_id)
    if not pending:
        raise ValueError("no pending publication for run")
    if pending.get("delivered_at"):
        raise ValueError("publication already delivered")
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        raise TypeError("delivery requires webhook_info")
    head = webhook.get("commit_hash") or ""
    if not isinstance(head, str) or head.lower() != str(pending.get("commit_hash") or "").lower():
        raise ValueError("publication commit_hash does not match delivery request")
    bundle = load_publication_bundle(pending)
    if bundle.get("version") != _PUBLICATION_BUNDLE_VERSION:
        raise ValueError("unsupported publication bundle version")
    return pending, bundle