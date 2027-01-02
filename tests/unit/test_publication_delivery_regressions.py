# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Regression tests converted from delivery probes and combined review findings."""

from __future__ import annotations

import re
from typing import Any

import pytest

from src.domain.github.comment_object_id import hidden_line
from src.platform.github.client import comment_url
from src.services.render import handler as render
from src.services.render.publication import (
    GitHubDelivery,
    publication_ref_url,
    replay_delivery_steps,
    resolve_publication_refs_in_text,
)
from tests.helpers.comment_client import CommentClient
from tests.unit.test_render_publication_defer import (
    _InMemoryPublicationStore,
    _event,
    _patch_render_env,
)

_SHA = "a" * 40


def _deliver_event(action: str = "plan") -> dict[str, Any]:
    return {
        "publish_pending_github_pr": True,
        "run_id": _event()["run_id"],
        "action": action,
        "webhook_info": {"repo_name": "org/repo", "pr_number": 7, "commit_hash": _SHA},
        "settings": {"ssm_openci_tf_github_token": "/token"},
    }


def _setup(monkeypatch: pytest.MonkeyPatch) -> tuple[_InMemoryPublicationStore, CommentClient, dict[str, list[Any]]]:
    from src.services.render.comments import _retire_answered_skip_notices

    store = _InMemoryPublicationStore()
    store.install(monkeypatch)
    store.attach_save(monkeypatch)
    gh = CommentClient()
    calls = _patch_render_env(monkeypatch, gh)
    monkeypatch.setattr(render, "_retire_answered_skip_notices", _retire_answered_skip_notices)
    monkeypatch.setattr(render.run_lock, "release_all", lambda *a, **k: None)
    monkeypatch.setattr(render, "_plan_artifact_metadata", lambda *a, **k: None)
    monkeypatch.setattr(render.CommitStatusPublisher, "publish", lambda *a, **k: True)
    return store, gh, calls


def _many_folders(n: int) -> list[dict[str, Any]]:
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


def test_resolve_publication_refs_does_not_truncate_ref_ten_into_ref_one() -> None:
    repo, pr = "org/repo", 7
    body = (
        f"[`infra/f10`]({publication_ref_url(repo, pr, '000010')}) "
        f"[`infra/f1`]({publication_ref_url(repo, pr, '000001')})"
    )
    resolved = {
        "000001": comment_url(repo, pr, 1),
        "000010": comment_url(repo, pr, 10),
    }
    out = resolve_publication_refs_in_text(body, repo=repo, pr=pr, resolved=resolved)
    assert comment_url(repo, pr, 10) in out
    assert comment_url(repo, pr, 1) in out
    assert publication_ref_url(repo, pr, "000010") not in out


def test_replay_void_ops_receive_github_client(monkeypatch: pytest.MonkeyPatch) -> None:
    store, gh, _calls = _setup(monkeypatch)
    monkeypatch.setattr(
        "src.platform.aws.run_registry.pipeline_aggregate.get_pipeline_aggregate_state",
        lambda **_k: None,
    )
    monkeypatch.setattr(
        "src.platform.aws.run_registry.pipeline_aggregate.save_pipeline_aggregate_state",
        lambda **_k: None,
    )
    monkeypatch.setattr(render, "_mutation_outcome_execution_target", lambda *_a, **_k: "codebuild")
    deleted: list[tuple[str, int]] = []

    def _track_delete(_client: Any, _repo: str, pr_number: int, mutation_action: str) -> None:
        deleted.append((mutation_action, pr_number))

    monkeypatch.setattr(render, "_delete_pipeline_plan_preview_placeholder", _track_delete)
    ev = {
        **_event(action="apply"),
        "defer_github_publication": True,
        "folders": ["infra/a"],
        "webhook_info": {
            **_event()["webhook_info"],
            "pipeline": "prod",
            "pipeline_step_index": 1,
            "pipeline_step_count": 2,
            "pipeline_sha256": "b" * 64,
            "trigger_id": "t",
            "comment_id": 55,
        },
    }
    render.handler(ev, None)
    render.handler(_deliver_event("apply"), None)
    assert deleted == [("apply", 7)]


def test_deferred_plan_summary_refs_match_posted_comment_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    store, gh, _calls = _setup(monkeypatch)
    posted_ids: dict[str, int] = {}
    real = render._delete_and_repost_for_delivery

    def post(client, repo, pr, body, action, folder, **kwargs):  # type: ignore[no-untyped-def]
        kwargs.pop("delivery_run_id", None)
        cid = real(client, repo, pr, body, action, folder, **kwargs)
        if folder != "all":
            posted_ids[folder] = cid
        return cid

    monkeypatch.setattr(render, "_delete_and_repost_for_delivery", post)
    folders = [f"infra/f{i:02d}" for i in range(12)]
    render.handler(
        {
            **_event(action="plan"),
            "defer_github_publication": True,
            "outcomes": _many_folders(12),
            "folders": folders,
            "all_flag": True,
        },
        None,
    )
    render.handler(_deliver_event("plan"), None)
    summary = gh.posted[-1]
    bad: list[tuple[str, int, str]] = []
    for folder, cid in posted_ids.items():
        line = next(line for line in summary.splitlines() if folder in line and line.startswith("|"))
        if f"#issuecomment-{cid})" not in line:
            bad.append((folder, cid, line))
    assert bad == []


@pytest.mark.parametrize("folder_count", [20, 50])
def test_large_multi_folder_defer_saves_publication_bundle(
    monkeypatch: pytest.MonkeyPatch, folder_count: int
) -> None:
    from src.services.render import publication as pub

    store, _gh, _calls = _setup(monkeypatch)
    monkeypatch.setattr(render, "save_publication_bundle", pub.save_publication_bundle)
    monkeypatch.setattr(pub, "put_run_publication_pending", lambda *a, **k: None)
    sizes: list[int] = []
    monkeypatch.setattr(pub, "put_text", lambda **k: sizes.append(len(k["body"])))
    res = "\n".join(
        f'  # aws_s3_bucket.b{i} will be created\n  + resource "aws_s3_bucket" "b{i}" {{\n'
        f'      + bucket = "name-{i}-{"x" * 60}"\n    }}\n'
        for i in range(700)
    )
    text = (
        "Terraform will perform the following actions:\n\n"
        + res
        + "\nPlan: 700 to add, 0 to change, 0 to destroy.\n"
    )
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *a, **k: {"tf/plan.out": text, "plan.out": text, "plan-show.out": text},
    )
    render.handler(
        {
            **_event(action="plan"),
            "defer_github_publication": True,
            "outcomes": _many_folders(folder_count),
            "folders": [f"infra/f{i:02d}" for i in range(folder_count)],
            "all_flag": True,
        },
        None,
    )
    assert sizes and max(sizes) > 512_000


def test_delete_and_repost_for_delivery_keeps_newer_run_comment() -> None:
    from src.services.render.handler import _comments_managed_comment_marker

    gh = CommentClient()
    repo, pr = "org/repo", 7
    folder = "infra/a"
    marker = _comments_managed_comment_marker(repo, pr, "plan", folder)
    newer_run = "1787000000999.abc99999"
    older_run = "1787000000000.abc12345"
    sha = _SHA
    evidence = f"<!-- openci-tf:read-run run:{newer_run} commit:{sha} -->"
    gh.comments[1001] = f"newer body\n\n{evidence}\n\n{hidden_line(marker)}"

    posted_before = len(gh.posted)
    comment_id = render._delete_and_repost_for_delivery(
        gh,
        repo,
        pr,
        "older body",
        "plan",
        folder,
        delivery_run_id=older_run,
        delivery_commit_hash=sha,
        evidence=f"<!-- openci-tf:read-run run:{older_run} commit:{sha} -->",
    )
    assert comment_id == 1001
    assert len(gh.posted) == posted_before


def test_delete_and_repost_for_delivery_replaces_when_run_matches() -> None:
    from src.services.render.handler import _comments_managed_comment_marker

    gh = CommentClient()
    repo, pr = "org/repo", 7
    folder = "infra/a"
    marker = _comments_managed_comment_marker(repo, pr, "plan", folder)
    run_id = "1787000000000.abc12345"
    sha = _SHA
    evidence = f"<!-- openci-tf:read-run run:{run_id} commit:{sha} -->"
    gh.comments[1001] = f"same run body\n\n{evidence}\n\n{hidden_line(marker)}"

    comment_id = render._delete_and_repost_for_delivery(
        gh,
        repo,
        pr,
        "updated body",
        "plan",
        folder,
        delivery_run_id=run_id,
        delivery_commit_hash=sha,
        evidence=evidence,
    )
    assert comment_id == 1001
    assert "updated body" in gh.comments[1001]
    assert gh.posted and "updated body" in gh.posted[-1]


def test_delete_and_repost_for_delivery_does_not_block_other_folder_identity() -> None:
    from src.services.render.handler import _comments_managed_comment_marker

    gh = CommentClient()
    repo, pr = "org/repo", 7
    newer_run = "1787000000999.abc99999"
    older_run = "1787000000000.abc12345"
    sha = _SHA
    marker_b = _comments_managed_comment_marker(repo, pr, "plan", "infra/b")
    gh.comments[1002] = (
        f"infra b\n\n"
        f"<!-- openci-tf:read-run run:{newer_run} commit:{sha} -->\n\n"
        f"{hidden_line(marker_b)}"
    )

    posted_before = len(gh.posted)
    comment_id = render._delete_and_repost_for_delivery(
        gh,
        repo,
        pr,
        "infra a result",
        "plan",
        "infra/a",
        delivery_run_id=older_run,
        delivery_commit_hash=sha,
        evidence=f"<!-- openci-tf:read-run run:{older_run} commit:{sha} -->",
    )
    assert comment_id != 1002
    assert len(gh.posted) == posted_before + 1


def test_git_hub_delivery_allocates_zero_padded_refs() -> None:
    delivery = GitHubDelivery(record=True)
    refs = [delivery._allocate_ref() for _ in range(12)]
    assert refs[1] == "000001"
    assert refs[10] == "000010"
    assert refs[11] == "000011"


def test_replay_void_delete_acknowledged_command_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[int] = []

    def _remove(_client: Any, _repo: str, comment_id: int) -> None:
        removed.append(comment_id)

    monkeypatch.setattr(render, "delete_acknowledged_command_comment", _remove)
    replay_delivery_steps(
        [{"op": "delete_acknowledged_command_comment", "args": ["org/repo", 55], "kwargs": {}}],
        delete_and_repost=lambda *_a, **_k: 1,
        void_ops={
            "delete_acknowledged_command_comment": lambda *args, **kwargs: render.delete_acknowledged_command_comment(
                CommentClient(), *args, **kwargs
            ),
        },
        mutation_ops={},
    )
    assert removed == [55]


def test_delete_generated_comment_for_delivery_respects_newer_run_summary() -> None:
    from src.services.render.handler import _comments_managed_comment_marker

    gh = CommentClient()
    repo, pr = "org/repo", 7
    sha = _SHA
    newer_run = "1787000000999.abc99999"
    older_run = "1787000000000.abc12345"
    marker = _comments_managed_comment_marker(repo, pr, "plan", "all", report_all=True)
    gh.comments[2000] = (
        f"newer summary\n\n"
        f"<!-- openci-tf:read-run run:{newer_run} commit:{sha} -->\n\n"
        f"{hidden_line(marker)}"
    )

    render._delete_generated_comment_for_delivery(
        gh,
        repo,
        pr,
        "plan",
        "all",
        delivery_run_id=older_run,
        delivery_commit_hash=sha,
        report_all=True,
    )
    assert 2000 in gh.comments
    assert gh.deleted == []


def test_delivery_supersede_requires_same_commit() -> None:
    from src.services.render.handler import _comments_managed_comment_marker

    gh = CommentClient()
    repo, pr = "org/repo", 7
    folder = "infra/a"
    marker = _comments_managed_comment_marker(repo, pr, "plan", folder)
    other_sha = "b" * 40
    newer_run = "1787000000999.abc99999"
    older_run = "1787000000000.abc12345"
    gh.comments[1001] = (
        f"other commit\n\n"
        f"<!-- openci-tf:read-run run:{newer_run} commit:{other_sha} -->\n\n"
        f"{hidden_line(marker)}"
    )
    posted_before = len(gh.posted)
    comment_id = render._delete_and_repost_for_delivery(
        gh,
        repo,
        pr,
        "allowed replace",
        "plan",
        folder,
        delivery_run_id=older_run,
        delivery_commit_hash=_SHA,
        evidence=f"<!-- openci-tf:read-run run:{older_run} commit:{_SHA} -->",
    )
    assert len(gh.posted) == posted_before + 1
    assert comment_id != 1001 or "allowed replace" in gh.comments.get(1001, "")


def _setup_with_skip_retire(monkeypatch: pytest.MonkeyPatch) -> tuple[_InMemoryPublicationStore, CommentClient, dict[str, list[Any]]]:
    from src.services.render.comments import _retire_answered_skip_notices

    store, gh, calls = _setup(monkeypatch)
    monkeypatch.setattr(render, "_retire_answered_skip_notices", _retire_answered_skip_notices)
    return store, gh, calls


def _skip_table_body_for_folder(gh: CommentClient, folder: str) -> str:
    for body in gh.comments.values():
        visible = body.split("<details>", 1)[0]
        if "| Folder |" not in visible or f"`{folder}`" not in visible:
            continue
        return visible
    raise AssertionError(f"no shared skip table mentions {folder}")


def _table_plan_cell(visible: str, folder: str) -> str:
    for line in visible.splitlines():
        if line.startswith("|") and f"`{folder}`" in line:
            parts = [part.strip() for part in line.split("|")]
            assert len(parts) >= 5
            return parts[3]
    raise AssertionError(f"no table row for {folder}")


@pytest.mark.parametrize("action", ["plan", "drift"])
def test_interleave_delivery_retires_skip_table_from_holder_result(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup_with_skip_retire(monkeypatch)
    holder_run = "1787000000000.abc12345"
    skip_run = "1787000000999.abc99999"
    if action == "plan":
        holder_outcome = {
            **lifecycle._done("infra/a"),
            "status": "failed",
            "succeeded": False,
            "error": "boom",
        }
    else:
        holder_outcome = {**lifecycle._done("infra/a"), "drift_detected": None}
    skip_ev = {
        **_event(
            action=action,
            run_id=skip_run,
            folders=["infra/c", "infra/d", "infra/a"],
            outcomes=[lifecycle._done("infra/c"), lifecycle._done("infra/d")],
            skipped=[lifecycle._busy("infra/a")],
            defer_github_publication=True,
        )
    }
    holder_ev = {
        **_event(
            action=action,
            folders=["infra/a"],
            outcomes=[holder_outcome],
            defer_github_publication=True,
            run_id=holder_run,
        )
    }
    for ev in (skip_ev, holder_ev):
        render.handler(ev, object())
    for ev in (holder_ev, skip_ev):
        render.handler({**_deliver_event(action), "run_id": ev["run_id"]}, object())

    visible = _skip_table_body_for_folder(gh, "infra/a")
    cell = _table_plan_cell(visible, "infra/a")
    if action == "plan":
        assert cell == "❌ failed"
        assert "1 failed" in visible or "failed" in visible.splitlines()[0]
    else:
        assert cell == "❔"
        assert "unknown" in visible.splitlines()[0]
    assert "1 skipped" not in visible.splitlines()[0] or "failed" in visible.splitlines()[0] or "unknown" in visible.splitlines()[0]
    assert "⏭️ blocked" not in _table_plan_cell(visible, "infra/a")


def test_second_newer_failed_run_replaces_older_plan_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    _, gh, _ = _setup_with_skip_retire(monkeypatch)
    older = "1787000000000.abc12345"
    newer = "1787000000999.abc99999"
    for index, run_id in enumerate((older, newer)):
        ev = {**_event(run_id=run_id, folders=["infra/a"], defer_github_publication=True)}
        if index:
            ev["outcomes"][0].update(status="failed", succeeded=False, error="boom")
        render.handler(ev, object())
        render.handler({**_deliver_event("plan"), "run_id": run_id}, object())

    bodies = list(gh.comments.values())
    assert len(bodies) == 1
    body = bodies[0]
    assert "Plan failed" in body or "❌" in body
    assert newer in body
    assert "1787000000000.abc12345" not in body or newer in body


def test_drift_none_busy_skip_retires_to_unknown_in_shared_table(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup_with_skip_retire(monkeypatch)
    monkeypatch.setattr(render, "list_text_prefix", lambda *a, **k: {"tf/plan.out": "Plan: 0 to add, 0 to change, 0 to destroy."})
    skip_run = "1787000000999.abc99999"
    holder_run = "1787000000000.abc12345"
    skip_ev = {
        **_event(
            action="drift",
            run_id=skip_run,
            folders=["infra/c", "infra/d", "infra/a"],
            outcomes=[lifecycle._done("infra/c"), lifecycle._done("infra/d")],
            skipped=[lifecycle._busy("infra/a", holder_run)],
            defer_github_publication=True,
        )
    }
    holder_ev = {
        **_event(
            action="drift",
            run_id=holder_run,
            folders=["infra/a"],
            outcomes=[{**lifecycle._done("infra/a"), "drift_detected": None}],
            defer_github_publication=True,
        )
    }
    for ev in (skip_ev, holder_ev):
        render.handler(ev, object())
        render.handler({**_deliver_event("drift"), "run_id": ev["run_id"]}, object())

    visible = _skip_table_body_for_folder(gh, "infra/a")
    assert _table_plan_cell(visible, "infra/a") == "❔"
    assert "unknown" in visible.splitlines()[0]
    assert "⏭️ blocked" not in visible


def test_single_folder_report_deferred_delivery_posts_one_summary_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup(monkeypatch)
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *a, **k: {
            "tf/plan.out": lifecycle._PLAN,
            "init.out": "Terraform has been successfully initialized!",
            "validate.out": "Success! The configuration is valid.",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
    )
    ev = {**_event(action="report", folders=["infra/a"], defer_github_publication=True)}
    render.handler(
        {**ev, "placeholder": True, "map_items": [{"folder": "infra/a", "account_id": "123456789012"}]},
        None,
    )
    render.handler(ev, None)
    monkeypatch.setattr(render, "_publish_report_all_pointer", lambda **kw: None)
    render.handler(_deliver_event("report"), None)

    table_heads = [
        body.split("<details>", 1)[0]
        for body in gh.comments.values()
        if "| Folder |" in body.split("<details>", 1)[0]
    ]
    assert len(table_heads) == 1
    assert table_heads[0].startswith("## Report of 1 folder:")


def test_single_report_pointer_retry_writes_once_without_duplicate_github_posts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.platform.aws.run_registry import runs as run_rows

    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup(monkeypatch)
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *a, **k: {
            "tf/plan.out": lifecycle._PLAN,
            "init.out": "Terraform has been successfully initialized!",
            "validate.out": "Success! The configuration is valid.",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
    )
    ev = {**_event(action="report", folders=["infra/a"], defer_github_publication=True)}
    render.handler(
        {**ev, "placeholder": True, "map_items": [{"folder": "infra/a", "account_id": "123456789012"}]},
        None,
    )
    render.handler(ev, None)

    pointer_calls: list[dict[str, Any]] = []
    mark_calls: list[str] = []
    failures_left = {"n": 1}

    def publish(**kwargs: Any) -> None:
        pointer_calls.append(kwargs)
        if failures_left["n"]:
            failures_left["n"] -= 1
            raise RuntimeError("lost pointer")

    def mark(run_id: str, *, commit_hash: str) -> bool:
        mark_calls.append(run_id)
        return True

    monkeypatch.setattr(render, "_publish_report_all_pointer", publish)
    monkeypatch.setattr(run_rows, "mark_publication_report_pointer_published", mark)

    posted_before = len(gh.posted)
    with pytest.raises(RuntimeError, match="lost pointer"):
        render.handler(_deliver_event("report"), None)
    posted_after_first = len(gh.posted)
    assert posted_after_first > posted_before
    assert len(pointer_calls) == 1
    assert mark_calls == []

    retry = render.handler(_deliver_event("report"), None)
    assert retry.get("idempotent") is True
    assert len(pointer_calls) == 2
    assert len(mark_calls) == 1
    assert len(gh.posted) == posted_after_first

    bodies = list(gh.comments.values())
    table_comments = [body for body in bodies if "| Folder |" in body.split("<details>", 1)[0]]
    assert len(table_comments) == 1
    visible = table_comments[0].split("<details>", 1)[0]
    assert visible.startswith("## Report of 1 folder:")
    assert "`infra/a`" in visible
    assert all(
        "| Folder |" not in body.split("<details>", 1)[0]
        for body in bodies
        if body not in table_comments
    )


def test_multi_folder_report_still_posts_linked_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup(monkeypatch)
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *a, **k: {
            "tf/plan.out": lifecycle._PLAN,
            "init.out": "Terraform has been successfully initialized!",
            "validate.out": "Success! The configuration is valid.",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
    )
    ev = {
        **_event(
            action="report",
            folders=["infra/a", "infra/b"],
            outcomes=[lifecycle._done("infra/a"), lifecycle._done("infra/b")],
            defer_github_publication=True,
        )
    }
    render.handler(ev, None)
    monkeypatch.setattr(render, "_publish_report_all_pointer", lambda **kw: None)
    render.handler(_deliver_event("report"), None)

    all_markers = [body for body in gh.comments.values() if "## Report of 2 folders:" in body]
    assert len(all_markers) >= 1
    folder_rows = sum(1 for body in gh.comments.values() if "`infra/a`" in body and "`infra/b`" in body)
    assert folder_rows >= 1


def _has_leftover_run_progress(body: str, run_id: str) -> bool:
    from src.domain.formatters.artifacts import PENDING_MARK

    if PENDING_MARK in body.split("<details>", 1)[0]:
        if f"./run/{run_id}" in body or "run `" in body:
            return True
    if "Nothing started: other runs hold every folder" in body:
        return True
    return False


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("action", ["plan", "drift", "report"])
@pytest.mark.parametrize("folder_count", [1, 2])
def test_wholly_blocked_keeps_per_folder_notices_without_run_list_progress(
    monkeypatch: pytest.MonkeyPatch,
    defer: bool,
    action: str,
    folder_count: int,
) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup(monkeypatch)
    run_id = "1787000000999.abc99999"
    holder = "1787000000000.abc12345"
    folders = ["infra/a", "infra/b"][:folder_count]
    ev = {
        **_event(
            action=action,
            run_id=run_id,
            folders=folders,
            outcomes=[],
            skipped=[lifecycle._busy(folder, holder) for folder in folders],
            defer_github_publication=defer,
        ),
    }
    ev["webhook_info"] = {**ev["webhook_info"], "comment_id": 55}
    render.handler({**ev, "placeholder": True, "map_items": []}, None)
    render.handler(ev, None)
    if defer:
        if action == "report":
            monkeypatch.setattr(render, "_publish_report_all_pointer", lambda **kw: None)
        render.handler({**_deliver_event(action), "run_id": run_id}, None)

    bodies = list(gh.comments.values())
    assert not any(_has_leftover_run_progress(body, run_id) for body in bodies)
    if folder_count == 1:
        assert len(bodies) == 1
        assert "blocked" in bodies[0].lower()
        assert "Another run holds" in bodies[0]
    else:
        assert len(bodies) == 3
        skip_notices = [body for body in bodies if "./skipped/" in body and "| Folder |" not in body.split("<details>", 1)[0]]
        assert len(skip_notices) == 2
        for folder in folders:
            notice = next(body for body in skip_notices if f"./skipped/{folder}" in body)
            assert "Another run holds" in notice
            assert folder in notice
        summaries = [
            body
            for body in bodies
            if "| Folder |" in body.split("<details>", 1)[0] and "skipped" in body.split("<details>", 1)[0].lower()
        ]
        assert len(summaries) == 1


_HOLDER_A = "1787000000000.abc12345"
_SKIP_RUN_B = "1787000000999.abc99999"
_CURRENT_HOLDER_C = "1787000000555.abc55555"


@pytest.mark.parametrize("command", [True, False])
def test_deferred_prior_result_does_not_answer_blocked_folder_for_new_holder(
    monkeypatch: pytest.MonkeyPatch,
    command: bool,
) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup_with_skip_retire(monkeypatch)
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *a, **k: {"tf/plan.out": lifecycle._PLAN},
    )
    holder_run = _HOLDER_A
    render.handler(
        {
            **_event(action="plan", run_id=holder_run, folders=["infra/a"], defer_github_publication=True),
        },
        None,
    )
    render.handler({**_deliver_event("plan"), "run_id": holder_run}, None)
    skip_ev = {
        **_event(
            action="plan",
            run_id=_SKIP_RUN_B,
            folders=["infra/c", "infra/a"],
            outcomes=[lifecycle._done("infra/c")],
            skipped=[lifecycle._busy("infra/a", _CURRENT_HOLDER_C)],
            defer_github_publication=True,
        ),
    }
    if command:
        skip_ev["webhook_info"] = {
            **skip_ev["webhook_info"],
            "comment_id": gh.create_comment("org/repo", 7, "tf plan infra/a,infra/c"),
        }
    render.handler(skip_ev, None)
    render.handler({**_deliver_event("plan"), "run_id": _SKIP_RUN_B}, None)

    assert any(
        "⏭️ blocked" in body and "infra/a" in body for body in gh.comments.values()
    )


@pytest.mark.parametrize("defer", [True, False])
@pytest.mark.parametrize("action", ["plan", "drift", "report"])
def test_partial_blocked_delivery_clears_own_run_list_progress(
    monkeypatch: pytest.MonkeyPatch,
    defer: bool,
    action: str,
) -> None:
    from tests.unit import test_outcome_lifecycle as lifecycle

    _, gh, _ = _setup_with_skip_retire(monkeypatch)
    if action == "report":
        monkeypatch.setattr(render, "_publish_report_all_pointer", lambda **kw: None)
    run_id = "1787000000999.abc99999"
    ev = {
        **_event(
            action=action,
            run_id=run_id,
            folders=["infra/c", "infra/a"],
            outcomes=[lifecycle._done("infra/c")],
            skipped=[lifecycle._busy("infra/a", "1787000000000.abc12345")],
            defer_github_publication=defer,
        ),
    }
    render.handler(
        {**ev, "placeholder": True, "map_items": [{"folder": "infra/c", "account_id": "123456789012"}]},
        None,
    )
    render.handler(ev, None)
    if defer:
        render.handler({**_deliver_event(action), "run_id": run_id}, None)

    for body in gh.comments.values():
        assert not _has_leftover_run_progress(body, run_id)
    visible_tables = [
        body.split("<details>", 1)[0]
        for body in gh.comments.values()
        if "| Folder |" in body.split("<details>", 1)[0]
    ]
    assert visible_tables


def test_single_folder_plan_delivery_uses_compact_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    _, gh, _ = _setup(monkeypatch)
    monkeypatch.setattr(
        render,
        "list_text_prefix",
        lambda *a, **k: {
            "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n",
            "tfsec.json": '{"results":[]}',
            "infracost.json": '{"totalMonthlyCost":"0"}',
        },
    )
    ev = {**_event(action="plan", defer_github_publication=True)}
    render.handler(ev, object())
    render.handler(_deliver_event("plan"), object())
    body = gh.posted[-1].split("<details>", 1)[0]
    assert body.startswith("## Plan of 1 folder:")
    assert "| `infra/a` |" in body
    assert gh.posted[-1].count("| Folder | Setup | Plan |") == 1