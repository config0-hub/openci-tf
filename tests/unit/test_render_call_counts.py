# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What one PR render reads from S3, and how often."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from src.services.render import artifact_access
from src.services.render import handler as render

_FOLDER = "infra/a"
_RUN_ID = "1787000000000.abc12345"
_SOURCE_RUN_ID = "1786000000000.7e34ddd6"


def _render_event(action: str, output: dict[str, Any], **webhook: Any) -> dict[str, Any]:
    return {
        "action": action,
        "run_id": _RUN_ID,
        "webhook_info": {
            "repo_name": "org/repo",
            "pr_number": 7,
            "commit_hash": "a" * 40,
            **webhook,
        },
        "settings": {"ssm_openci_tf_github_token": "/token"},
        "outcomes": [
            {
                "folder": _FOLDER,
                "account_id": "123456789012",
                "execution_id": "outer.child",
                "output": {"exec_id": "inner.0", "succeeded": True, **output},
            }
        ],
        "skipped": [],
    }


def _posted_comments(monkeypatch) -> list[str]:
    """Let a render run without AWS or GitHub. Returns the list its comments go to."""
    posted: list[str] = []
    github = SimpleNamespace(
        create_comment=lambda _repo, _pr, body: posted.append(body) or len(posted)
    )
    monkeypatch.setenv("LOCKS_TABLE_NAME", "locks")
    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.delenv("ENGINE_CODEBUILD_PROJECT_NAME", raising=False)
    monkeypatch.setattr(render, "get_github_token", lambda _: "token")
    monkeypatch.setattr(render, "GitHubClient", lambda _: github)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    return posted


@pytest.mark.parametrize(
    ("webhook", "manifest", "plan_text_reads"),
    [
        pytest.param({}, {"source_plan_run_id": _SOURCE_RUN_ID}, 1, id="one-folder"),
        pytest.param({}, {}, 0, id="manifest-names-no-source-plan"),
        pytest.param(
            {"pipeline": "core", "pipeline_step_index": 1, "pipeline_step_count": 2},
            {"source_plan_run_id": _SOURCE_RUN_ID},
            0,
            id="pipeline-step",
        ),
    ],
)
def test_one_source_plan_read_per_applied_folder(monkeypatch, webhook, manifest, plan_text_reads):
    posted = _posted_comments(monkeypatch)
    manifests_read: list[str] = []
    plan_texts_read: list[str] = []
    monkeypatch.setattr(render, "list_text_prefix", lambda *_: {})
    monkeypatch.setattr(
        render, "get_bounded_json", lambda _bucket, key, _max: manifests_read.append(key) or manifest
    )
    # The source plan has no text, so the renderer looks for it under each key it knows.
    monkeypatch.setattr(
        artifact_access, "get_object_bytes", lambda _bucket, key, _max: plan_texts_read.append(key)
    )

    render.handler(
        _render_event("apply", {"manifest_s3_uri": "s3://tmp/run/manifest.json"}, **webhook), None
    )

    assert manifests_read == ["run/manifest.json"]
    assert len(plan_texts_read) == plan_text_reads
    assert len(posted) == 1
    assert (_SOURCE_RUN_ID in posted[0]) is bool(manifest)
