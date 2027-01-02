# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression tests for bounded UTF-8 publication bundle serialization."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pytest

from src.services.render import handler as render
from src.services.render import publication as pub
from tests.helpers.comment_client import CommentClient
from tests.unit.test_render_publication_defer import _InMemoryPublicationStore, _event, _patch_render_env

_MAX = pub._MAX_BUNDLE_BYTES


def _unicode_plan_text() -> str:
    res = "\n".join(
        f'  + resource "aws_security_group" "b{i}" {{\n'
        f'      + description = "name-{i}-{"東京" * 100}"\n'
        f"    }}\n"
        for i in range(170)
    )
    return (
        "Terraform will perform the following actions:\n\n"
        + res
        + "\nPlan: 170 to add, 0 to change, 0 to destroy.\n"
    )


def _ascii_plan_text() -> str:
    res = "\n".join(
        f'  + resource "aws_s3_bucket" "b{i}" {{\n'
        f'      + bucket = "name-{i}-{"x" * 60}"\n'
        f"    }}\n"
        for i in range(700)
    )
    return (
        "Terraform will perform the following actions:\n\n"
        + res
        + "\nPlan: 700 to add, 0 to change, 0 to destroy.\n"
    )


def _many_outcomes(n: int) -> list[dict[str, Any]]:
    return [
        {
            "folder": f"infra/f{i:02d}",
            "execution_id": f"outer.{i}",
            "account_id": "123456789012",
            "status": "succeeded",
            "succeeded": True,
        }
        for i in range(n)
    ]


def test_utf8_serialization_is_smaller_than_ascii_escaping() -> None:
    sample = {"version": 1, "plan": _unicode_plan_text()}
    utf8_raw = pub._serialize_publication_bundle(sample)
    ascii_raw = json.dumps(sample, separators=(",", ":"), sort_keys=True).encode("utf-8")
    assert len(utf8_raw) < len(ascii_raw)
    assert "東京" in utf8_raw.decode("utf-8")


def test_save_load_roundtrip_unicode_checksum(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[str, bytes] = {}

    def capture_put(*, bucket: str, key: str, body: bytes) -> None:
        stored["body"] = body

    monkeypatch.setenv("TMP_BUCKET_NAME", "tmp")
    monkeypatch.setattr(pub, "put_text", capture_put)
    monkeypatch.setattr(pub, "put_run_publication_pending", lambda *_, **__: None)

    plan = _unicode_plan_text()
    plan_digest = hashlib.sha256(plan.encode("utf-8")).hexdigest()
    bundle = {
        "version": 1,
        "terminal": "succeeded",
        "action": "plan",
        "outcomes": _many_outcomes(3),
        "skipped": [],
        "steps": [{"op": "delete_and_repost", "body": plan, "folder": "infra/f00"}],
        "event_snapshot": {"action": "plan", "run_id": "run", "webhook_info": {"repo_name": "org/repo"}},
        "delivery_run_id": "run",
        "execution_failed": False,
        "report_all": False,
    }
    meta = pub.save_publication_bundle(
        repo_name="org/repo",
        run_id="run",
        commit_hash="a" * 40,
        bundle=bundle,
        statuses_delivered=True,
    )
    raw = stored["body"]
    assert len(raw) <= _MAX
    assert meta["bundle_sha256"] == pub._bundle_digest(raw)

    monkeypatch.setattr(
        pub,
        "get_object_bytes",
        lambda _bucket, _key, _limit: raw,
    )
    loaded = pub.load_publication_bundle(
        {"bundle_s3_uri": meta["bundle_s3_uri"], "bundle_sha256": meta["bundle_sha256"]}
    )
    assert loaded["steps"][0]["body"] == plan
    assert hashlib.sha256(loaded["steps"][0]["body"].encode("utf-8")).hexdigest() == plan_digest


def test_load_accepts_legacy_ascii_escaped_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = {"version": 1, "label": "東京"}
    legacy_raw = json.dumps(bundle, separators=(",", ":"), sort_keys=True).encode("utf-8")
    assert "\\u" in legacy_raw.decode("utf-8")
    monkeypatch.setattr(pub, "get_object_bytes", lambda _b, _k, _limit: legacy_raw)
    loaded = pub.load_publication_bundle(
        {
            "bundle_s3_uri": "s3://tmp/key",
            "bundle_sha256": pub._bundle_digest(legacy_raw),
        }
    )
    assert loaded["label"] == "東京"


def _defer_plan_setup(monkeypatch: pytest.MonkeyPatch) -> tuple[_InMemoryPublicationStore, CommentClient, dict[str, list[Any]]]:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    gh = CommentClient()
    calls = _patch_render_env(monkeypatch, gh)
    monkeypatch.setattr(render.run_lock, "release_all", lambda *_, **__: None)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *_, **__: True)
    monkeypatch.setattr(render, "save_publication_bundle", pub.save_publication_bundle)
    monkeypatch.setattr(pub, "put_run_publication_pending", lambda *_, **__: None)
    return store, gh, calls


@pytest.mark.parametrize("n", [20, 50])
def test_ascii_multi_folder_deferred_bundle_within_bound(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    sizes: list[int] = []

    def measure_put(*, bucket: str, key: str, body: bytes) -> None:
        sizes.append(len(body))

    _defer_plan_setup(monkeypatch)
    monkeypatch.setattr(pub, "put_text", measure_put)
    text = _ascii_plan_text()
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *_, **__: {"tf/plan.out": text, "plan.out": text, "plan-show.out": text},
    )
    ev = {
        **_event(action="plan"),
        "defer_github_publication": True,
        "outcomes": _many_outcomes(n),
        "folders": [f"infra/f{i:02d}" for i in range(n)],
        "all_flag": True,
    }
    render.handler(ev, None)
    assert sizes
    assert sizes[-1] <= _MAX


def test_fifty_folder_unicode_deferred_bundle_within_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: list[int] = []

    def measure_put(*, bucket: str, key: str, body: bytes) -> None:
        sizes.append(len(body))

    _defer_plan_setup(monkeypatch)
    monkeypatch.setattr(pub, "put_text", measure_put)
    text = _unicode_plan_text()
    assert len(text.encode("utf-8")) > 100_000
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *_, **__: {"tf/plan.out": text, "plan.out": text, "plan-show.out": text},
    )
    ev = {
        **_event(action="plan"),
        "defer_github_publication": True,
        "outcomes": _many_outcomes(50),
        "folders": [f"infra/f{i:02d}" for i in range(50)],
        "all_flag": True,
    }
    render.handler(ev, None)
    assert sizes
    assert sizes[-1] <= _MAX
    assert sizes[-1] < 5_500_000


def test_summary_folder_links_match_posted_comments_for_eleven_folders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    gh = CommentClient()
    _patch_render_env(monkeypatch, gh)
    monkeypatch.setattr(render.run_lock, "release_all", lambda *_, **__: None)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *_, **__: None)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *_, **__: True)
    ids: dict[str, int] = {}
    last_summary: list[str] = []
    real = render._delete_and_repost

    def recording_post(
        client: Any,
        repo: str,
        pr: int,
        body: str,
        action: str,
        folder: str,
        **kwargs: Any,
    ) -> int:
        comment_id = real(client, repo, pr, body, action, folder, **kwargs)
        ids[folder] = comment_id
        if folder == "all" and "| Folder |" in body:
            last_summary.append(body)
        return comment_id

    monkeypatch.setattr(render, "_delete_and_repost", recording_post)
    n = 11
    run_id = _event()["run_id"]
    deliver = {
        "publish_pending_github_pr": True,
        "run_id": run_id,
        "action": "plan",
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "commit_hash": "a" * 40},
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }
    ev = {
        **_event(action="plan"),
        "defer_github_publication": True,
        "outcomes": _many_outcomes(n),
        "folders": [f"infra/f{i:02d}" for i in range(n)],
        "all_flag": True,
    }
    render.handler(ev, None)
    render.handler(deliver, None)
    assert last_summary
    summary = last_summary[-1]
    bad: list[tuple[str, int, str]] = []
    for folder, comment_id in ids.items():
        if folder == "all":
            continue
        line = next(
            ln for ln in summary.splitlines() if folder in ln and ln.startswith("|")
        )
        if not re.search(rf"#issuecomment-{comment_id}\)", line):
            bad.append((folder, comment_id, line))
    assert not bad