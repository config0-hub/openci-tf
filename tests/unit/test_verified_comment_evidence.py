# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pull request comments show only evidence that the run's manifest vouches for, and lose none of it."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.domain.engine.failure_details import parse_failure_details
from src.domain.formatters.artifacts import checkpoint_plan, folder_comment, pipeline_failure_comment, stored_checkpoint_row
from src.platform.aws import run_registry
from src.platform.aws.run_registry import pipeline_aggregate
from src.services.render import handler as render
from src.services.run_folder import collect, write_failure_manifest
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub
from tests.helpers.stored_run import ACCOUNT, PLAN_TEXT, FakeS3, StoredRun

_TOKEN = "sample-clone-token"
_RUN = "1787000000000.abc12345"
_SOURCE_RUN = "1786000000000.abc12345"
_FIXTURES = Path(__file__).parents[1] / "fixtures" / "plan_text"
_CLEAN = "No changes. Your infrastructure matches the configuration.\n"
_REASON = "not verified by the run manifest"
_TOOLS = ("terraform", "tofu")


def _mixed(tool: str) -> str:
    """One deletion and two replacements."""
    return (_FIXTURES / f"{tool}-mixed.txt").read_text()


def numeric_password_plan(tool: str, form: str, code: str) -> tuple[str, str]:
    """A YAML list with a password of digits and a changed size after it, and a real plan that prints it."""
    old = f'- "name": "DB_PASS"\n  "value": |-\n    {code}\n- "name": "SIZE"\n  "value": "4"'
    new = old.replace('"4"', '"5"')
    if form == "heredoc":
        same = "".join(f"            {line}\n" for line in new.splitlines()[:-1])
        value = f'<<-EOT\n{same}          -   "value": "4"\n          +   "value": "5"\n        EOT'
    else:
        value = f"{json.dumps(old)} -> {json.dumps(new)}"
    head, rest = _mixed(tool).split("      ~ input  = <<-EOT\n", 1)
    return new, f"{head}      ~ input  = {value}{rest.split('        EOT', 1)[1]}"


def port_beside_password_plan(tool: str, form: str, style: str) -> tuple[str, str]:
    """The entry before an unchanged password of digits changes its port from 8080 to 8081."""
    new = f'- name: PORT\n  value: "8081"\n- value:{style}\n    739215\n  name: "DB_PASS"\n- name: "ZONE"\n  value: "8443"'
    old = new.replace("8081", "8080")
    if form == "heredoc":
        name, _, *rest = new.splitlines()
        same = "".join(f"            {line}\n" for line in rest)
        value = f'<<-EOT\n            {name}\n          -   value: "8080"\n          +   value: "8081"\n{same}        EOT'
    else:
        value = f"{json.dumps(old)} -> {json.dumps(new)}"
    head, rest_of_plan = _mixed(tool).split("      ~ input  = <<-EOT\n", 1)
    return new, f"{head}      ~ input  = {value}{rest_of_plan.split('        EOT', 1)[1]}"


def _clean_of_equal_size(text: str) -> str:
    return _CLEAN + " " * (len(text.encode()) - len(_CLEAN) - 1) + "\n"


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    for name, value in {"AWS_REGION": "us-east-1", "LOCKS_TABLE_NAME": "locks", "TMP_BUCKET_NAME": "tmp"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("PLAN_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME", raising=False)
    monkeypatch.setattr(render, "get_github_token", lambda _path: _TOKEN)
    monkeypatch.setattr(render.boto3, "resource", lambda *_: SimpleNamespace(Table=lambda _name: object()))
    monkeypatch.setattr(render.run_lock, "release", lambda *_, **__: None)
    monkeypatch.setattr(render, "_publish_report_all_pointer", lambda *_, **__: None)
    return FakeS3(monkeypatch)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch, stored: FakeS3) -> FakeGitHub:
    return FakeGitHub(monkeypatch, pat=_TOKEN)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, stored: FakeS3) -> dict[tuple[str, str], dict[str, Any]]:
    """Folder rows by run and folder, and what the renderer writes back."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    monkeypatch.setenv("RUN_REGISTRY_TABLE_NAME", "registry")
    monkeypatch.setattr(run_registry, "get_folder_record", lambda run, folder: rows.get((run, folder)))
    monkeypatch.setattr(run_registry, "get_run_review_only", lambda _run: {})
    monkeypatch.setattr(run_registry, "get_run_busy_folder", lambda _run: {})
    monkeypatch.setattr(run_registry, "list_folder_records", lambda run: [row for key, row in rows.items() if key[0] == run])
    monkeypatch.setattr(run_registry, "get_run", lambda _run: {})
    monkeypatch.setattr(run_registry, "get_folder_submission", lambda *_: None)
    monkeypatch.setattr(run_registry, "put_folder_record", lambda **row: rows.update({("posted", row["folder"]): row}))
    monkeypatch.setattr(run_registry, "update_run_status", lambda *_, **__: None)
    monkeypatch.setattr(run_registry, "mark_pipeline_checkpoint_succeeded", lambda *_, **__: None)
    monkeypatch.setattr(run_registry, "find_latest_successful_pipeline_checkpoint", lambda **_: None)
    monkeypatch.setattr(render.UnmergedApplyLookup, "for_run_folder", lambda *_: None)
    return rows


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {}
    monkeypatch.setattr(pipeline_aggregate, "get_pipeline_aggregate_state", lambda **_: state or None)
    monkeypatch.setattr(pipeline_aggregate, "save_pipeline_aggregate_state", lambda **fields: state.update(fields))
    return state


def _event(action: str, *outcomes: dict[str, Any], **fields: Any) -> dict[str, Any]:
    command = {"plan_destroy": "plan --destroy"}.get(action, action)
    return {
        "action": action, "run_id": _RUN, "folders": [item["folder"] for item in outcomes],
        "webhook_info": {"repo_name": REPO, "pr_number": PR_NUMBER, "commit_hash": HEAD_SHA,
                         "comment_body": f"tf {command} infra/a", "requested_by": "alice"},
        "settings": {"ssm_openci_tf_github_token": "/sample/token"}, "outcomes": list(outcomes), "skipped": [], **fields,
    }


def _post(github: FakeGitHub, event: dict[str, Any]) -> str:
    render.handler(copy.deepcopy(event), None)
    return github.bodies("pat-owner")[-1]


def _step(event: dict[str, Any], step: int = 1, count: int = 2) -> dict[str, Any]:
    event["webhook_info"] |= {"trigger_id": "sample-trigger", "pipeline": "core", "pipeline_sha256": "1" * 64,
                              "pipeline_step_index": step, "pipeline_step_count": count}
    return event


def _stored(stored: FakeS3, action: str, text: str, folder: str = "infra/a", **fields: Any) -> StoredRun:
    texts = {PLAN_TEXT[action]: text}
    if action in {"apply", "destroy"}:
        texts[f"{action}.out"] = "done"
        fields.setdefault("source_run_id", _SOURCE_RUN)
    return StoredRun(stored, action, _RUN, folder, texts, **fields)


def _change_text(run: StoredRun, text: str) -> None:
    run.write(PLAN_TEXT[run.action], _clean_of_equal_size(text))


def _change_manifest(run: StoredRun, _text: str) -> None:
    """The manifest agrees with the changed text, but the run did not record this manifest."""
    _change_text(run, _text)
    other = StoredRun(run.bucket, run.action, _RUN, run.folder, {PLAN_TEXT[run.action]: _clean_of_equal_size(_text)})
    assert other.manifest["manifest_sha256"] != run.manifest["manifest_sha256"]


def _drop_manifest(run: StoredRun, _text: str) -> None:
    run.remove("manifest.json")


def _change_manifest_entry(run: StoredRun, _text: str) -> None:
    """The entry names the changed text, and the digest in the file is still the recorded one."""
    _change_text(run, _text)
    manifest = copy.deepcopy(run.manifest)
    entry = next(item for item in manifest["entries"] if item["name"] == PLAN_TEXT[run.action])
    entry["checksum"] = hashlib.sha256(_clean_of_equal_size(_text).encode()).hexdigest()
    run.write("manifest.json", json.dumps(manifest))


def _list_manifest(run: StoredRun, _text: str) -> None:
    run.write("manifest.json", "[]")


def _break_manifest(run: StoredRun, _text: str) -> None:
    run.write("manifest.json", "not json")


def _other_execution(run: StoredRun, _text: str) -> None:
    run.outcome["output"]["exec_id"] = f"{_RUN}.other.0"


def _no_digest(run: StoredRun, _text: str) -> None:
    del run.outcome["output"]["manifest_sha256"]


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("action", ["plan", "report", "drift", "plan_destroy"])
def test_verified_plan_text_is_shown(github: FakeGitHub, stored: FakeS3, action: str, tool: str) -> None:
    run = _stored(stored, action, _mixed(tool))
    if action == "drift":
        run.outcome["output"]["drift_detected"] = True
    render.handler(_event(action, run.outcome), None)
    body = github.bodies("pat-owner")[0]
    assert _REASON not in body and "terraform_data.rep" in body
    if action != "drift":
        assert "1 to delete, 2 to replace" in body


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("action", ["plan", "report", "plan_destroy"])
@pytest.mark.parametrize(
    "damage", [_change_text, _change_manifest, _change_manifest_entry, _drop_manifest, _break_manifest, _list_manifest,
               _other_execution, _no_digest]
)
def test_unverified_plan_text_is_withheld_and_never_reads_as_clean(
    github: FakeGitHub, stored: FakeS3, damage: Any, action: str, tool: str
) -> None:
    text = _mixed(tool)
    run = _stored(stored, action, text)
    damage(run, text)
    render.handler(_event(action, run.outcome), None)
    body = github.bodies("pat-owner")[0]
    assert "No changes" not in body and "matches the configuration" not in body
    assert "✅ no changes" not in body and "Plan ✅" not in body
    assert "change totals unknown" in body and _REASON in body
    assert "terraform_data" not in body and "/plan.out" not in body
    assert "read the full plan output" not in body


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("action", ["plan", "report", "drift", "plan_destroy", "apply", "destroy"])
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("attempt", [0, 1])
def test_what_collect_commits_is_what_the_comment_accepts(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
    action: str, tool: str, changed: bool, attempt: int,
) -> None:
    """The real collector and the real renderer agree on the key, the identity and the digest."""
    text = _mixed(tool)
    run = _stored(stored, action, text, attempt=attempt)
    run.remove("manifest.json")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", lambda _run: {
        "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER},
    })
    monkeypatch.setattr(collect, "_record_state_mutation", lambda **_: None)
    monkeypatch.setattr(collect, "put_folder_attempt", lambda **row: registry.update({(_RUN, row["folder"]): row}))
    output = collect.handler({
        "exec_id": run.execution_id, "run_id": _RUN, "folder": "infra/a", "account_id": ACCOUNT, "repo_name": REPO,
        "commit_hash": HEAD_SHA, "action": action, "attempt": attempt, "succeeded": True, "rules_commit": None, "rules_tree": None,
        "pointers": run.outcome["output"]["pointers"], "source_plan_run_id": _SOURCE_RUN, "submitted_at": 1_787_000_000,
    }, None)
    outcome = render.handler({"normalize_folder_outcome": True, "state": {
        "folder": "infra/a", "account_id": ACCOUNT, "execution_id": run.execution_id, "attempt": attempt, "step_index": 1,
        "child_execution": {"Output": output},
    }}, None)
    if changed:
        _change_text(run, text)
    render.handler(_event(action, outcome), None)
    body = github.bodies("pat-owner")[0]
    assert (_REASON in body) is changed and ("terraform_data.rep" in body) is not changed
    assert "matches the configuration" not in body


@pytest.mark.parametrize("action", ["plan", "apply", "destroy"])
def test_a_run_that_ends_before_collect_keeps_its_error_and_its_log_links(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """The failure manifest of such a run lists no files."""
    log = "init.out" if action == "plan" else f"{action}.out"
    run = _stored(stored, action, _mixed("tofu"))
    run.remove("manifest.json")
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", lambda _run: {
        "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER},
    })
    monkeypatch.setattr(write_failure_manifest, "put_folder_attempt", lambda **row: registry.update({(_RUN, row["folder"]): row}))
    output = write_failure_manifest.handler({
        "exec_id": run.execution_id, "run_id": _RUN, "folder": "infra/a", "account_id": ACCOUNT, "repo_name": REPO,
        "commit_hash": HEAD_SHA, "action": action, "attempt": 0, "rules_commit": None, "rules_tree": None,
        "source_plan_run_id": _SOURCE_RUN, "submitted_at": 1_787_000_000, "error": "sample provider error",
    }, None)
    outcome = {"folder": "infra/a", "account_id": ACCOUNT, "execution_id": "outer.child", "output": output}
    render.handler(_event(action, outcome), None)
    body = github.bodies("pat-owner")[0]
    assert "failed" in body and "sample provider error" in body and f"[{log}](" in body
    assert "terraform_data" not in body
    assert action == "plan" or _SOURCE_RUN in body


@pytest.mark.parametrize("pipeline", [False, True])
@pytest.mark.parametrize("damage", [_drop_manifest, _break_manifest, _list_manifest, _change_manifest_entry])
def test_a_finished_apply_is_reported_without_a_usable_manifest(
    github: FakeGitHub, stored: FakeS3, damage: Any, pipeline: bool
) -> None:
    text = _mixed("tofu")
    run = _stored(stored, "apply", text)
    damage(run, text)
    event = _event("apply", run.outcome)
    render.handler(_step(event) if pipeline else event, None)
    body = github.bodies("pat-owner")[0]
    assert "succeeded" in body and _REASON in body
    assert _SOURCE_RUN not in body and "terraform_data" not in body


@pytest.mark.parametrize("tool", _TOOLS)
def test_other_verified_evidence_stays_when_the_plan_text_was_changed(
    github: FakeGitHub, stored: FakeS3, tool: str
) -> None:
    text = _mixed(tool)
    run = _stored(stored, "plan", text)
    _change_text(run, text)
    body = _post(github, _event("plan", run.outcome))
    assert "Security ✅ none" in body and ("Cost ✅ $0/mo" in body or "Cost: $0/mo" in body)
    assert "[init.out](" in body and "[tfsec.json](" in body


def test_a_changed_scan_result_is_not_shown_as_clean(github: FakeGitHub, stored: FakeS3) -> None:
    text = _mixed("tofu")
    run = _stored(stored, "plan", text)
    run.write("tfsec.json", '{"findings":[]}'[:-1] + "}")
    body = _post(github, _event("plan", run.outcome))
    assert "1 to delete, 2 to replace" in body
    assert "| Security | Cost |" in body
    assert re.search(r"\| `infra/a` \| [^|]+ \| [^|]+ \| ❔ \|", body)
    assert "<summary>Security ❔</summary>" in body
    assert "Security output unavailable." in body
    assert "Security: no findings" not in body
    assert "Structured scan results reported no findings." not in body
    assert "Security ✅ none" not in body
    assert "tfsec.json]" not in body


def test_verified_drift_stays_when_the_plan_text_was_changed(github: FakeGitHub, stored: FakeS3) -> None:
    text = _mixed("terraform")
    run = _stored(stored, "drift", text)
    run.outcome["output"]["drift_detected"] = True
    _change_text(run, text)
    body = _post(github, _event("drift", run.outcome))
    assert "❌ drift" in body
    assert _REASON in body


def test_expired_plan_text_is_withheld(github: FakeGitHub, stored: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from src.services.render import artifact_access

    run = _stored(stored, "drift", _mixed("tofu"))
    run.outcome["output"]["drift_detected"] = True

    class Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(timezone.utc) + timedelta(days=3)

    monkeypatch.setattr(artifact_access, "datetime", Later)
    body = _post(github, _event("drift", run.outcome))
    assert _REASON in body and "terraform_data" not in body


def test_missing_plan_text_reads_as_unknown(github: FakeGitHub, stored: FakeS3) -> None:
    run = _stored(stored, "plan", _mixed("tofu"))
    run.remove("tf/plan.out")
    body = _post(github, _event("plan", run.outcome))
    assert "change totals unknown" in body and "The plan text is not available here" in body
    assert "No changes" not in body and "/plan.out" not in body


@pytest.mark.parametrize("damaged", [False, True])
def test_a_failed_plan_keeps_its_error(github: FakeGitHub, stored: FakeS3, damaged: bool) -> None:
    run = _stored(stored, "plan", "Error: sample", error="plan failed in the sample provider")
    if damaged:
        _drop_manifest(run, "")
    body = _post(github, _event("plan", run.outcome))
    assert body.startswith("### ❌ Plan failed for `infra/a`") and "plan failed in the sample provider" in body


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("error", [None, "sample provider error"])
def test_approved_plan_text_is_shown_only_when_it_is_verified(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], action: str, tool: str, error: str | None
) -> None:
    text = _mixed(tool)
    run = _stored(stored, action, text, error=error)
    result = {"completed": {"create": 1, "update": 0, "delete": 0}, "operations": [],
              **({} if error else {"totals": {"add": 3, "change": 2, "destroy": 3}})}
    registry[_RUN, "infra/a"] = run.row(apply_result=result)
    event = _event(action, run.outcome)
    title = f"## {action.title()} {'failed ❌' if error else 'succeeded ✅'}"
    recorded = "1 created, 0 updated, 0 deleted" if error else "3 added, 2 changed, 3 destroyed"
    good = _post(github, event)
    assert good.startswith(title) and recorded in good and "`infra/a`" in good
    assert ("<summary>Approved plan</summary>" in good or "Approved plan" in good) and "terraform_data.rep" in good

    _change_text(run, text)
    body = _post(github, event)
    assert body.startswith(title) and recorded in body
    assert f"The approved plan text is not shown: `[artifact rejected: {_REASON}]`." in body
    assert "No changes" not in body and "terraform_data" not in body and "plan-show.out" not in body


@pytest.mark.parametrize("damaged", [False, True])
def test_pipeline_preview_withholds_unverified_plan_text(
    github: FakeGitHub, stored: FakeS3, damaged: bool
) -> None:
    text = _mixed("terraform")
    good, bad = _stored(stored, "plan", text, "infra/a"), _stored(stored, "plan", text, "infra/b")
    if damaged:
        _change_text(bad, text)
    event = _event("plan", good.outcome, bad.outcome, pipeline_plan_focus=True, steps=[["infra/a"], ["infra/b"]])
    event["webhook_info"]["pipeline"] = "core"
    body = _post(github, event)
    assert "| 1/2 | `infra/a` | ⚠️ 1 to delete, 2 to replace, 1 to create, 2 to update |" in body
    assert "matches the configuration" not in body
    if damaged:
        assert "| 2/2 | `infra/b` | ❔ change totals unknown |" in body
        assert "a folder without a result is not clean" not in body and "**Next:**" not in body
        assert f"The plan text of `infra/b` is not shown: `[artifact rejected: {_REASON}]`." in body
    else:
        assert "2 to delete, 4 to replace" in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_pipeline_checkpoint_stores_no_unverified_plan_text(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], saved: dict[str, Any], action: str
) -> None:
    text = _mixed("tofu")
    run = _stored(stored, action, text)
    registry[_RUN, "infra/a"] = run.row()
    _change_text(run, text)
    body = _post(github, _step(_event(action, run.outcome)))
    assert "Step 1/2 · `infra/a`: " in body and f"{action.title()} succeeded ✅" in body
    assert "**1 confirmed succeeded**" in body and "No changes" not in body
    assert f"The approved plan text is not shown: `[artifact rejected: {_REASON}]`." in body
    assert "No changes" not in json.dumps(saved["checkpoint_rows"])


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("source", ["valid", "changed", "missing row", "other commit"])
def test_a_missing_approved_plan_comes_only_from_the_verified_source_plan(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], action: str, source: str
) -> None:
    text = _mixed("terraform")
    plan_action = "plan_destroy" if action == "destroy" else "plan"
    plan = StoredRun(stored, plan_action, _SOURCE_RUN, "infra/a", {PLAN_TEXT[plan_action]: text})
    run = _stored(stored, action, text)
    run.remove("plan-show.out")
    registry[_RUN, "infra/a"] = run.row()
    registry[_SOURCE_RUN, "infra/a"] = plan.row()
    if source == "changed":
        _change_text(plan, text)
    elif source == "missing row":
        del registry[_SOURCE_RUN, "infra/a"]
    elif source == "other commit":
        registry[_SOURCE_RUN, "infra/a"]["manifest_sha256"] = "2" * 64
    body = _post(github, _event(action, run.outcome))
    assert body.startswith(f"## {action.title()} succeeded ✅") and "matches the configuration" not in body
    assert "plan-show.out" not in body
    if source == "valid":
        assert "terraform_data.rep" in body
        assert f"- Approved plan text: [{PLAN_TEXT[plan_action].rsplit('/', 1)[-1]}](https://" in body
        assert f"prefix={plan.prefix}{PLAN_TEXT[plan_action]})" in body
    else:
        assert "terraform_data" not in body and "The approved plan text is not available here." in body


# The full approved plan

@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_long_approved_plan_links_to_the_stored_file(github: FakeGitHub, stored: FakeS3, action: str) -> None:
    text = _mixed("terraform").replace("# terraform_data.cbd", "# terraform_data.long\n" + "  + x = 1\n" * 4_000 + "  # terraform_data.cbd")
    run = _stored(stored, action, text)
    body = _post(github, _event(action, run.outcome))
    assert "Plan output is cut to fit a GitHub comment." in body and "The full plan is in the run files." in body
    assert f"[plan-show.out](https://us-east-1.console.aws.amazon.com/s3/object/tmp?region=us-east-1&prefix={run.prefix}plan-show.out)" in body
    assert ("tmp", f"{run.prefix}plan-show.out") in stored.objects
    assert f"openci-tf/{_RUN}/infra/a" not in body


# A denied replacement

_DENIED = [{"kind": "opa", "name": "openci.replace", "status": "deny", "message": "Replacement is not allowed.",
            "rules_commit": "b" * 40}]


@pytest.mark.parametrize("with_success", [False, True])
@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_a_denied_replacement_ends_the_pipeline_preview(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], action: str, with_success: bool
) -> None:
    text = _mixed("terraform")
    denied = _stored(stored, action, text, "infra/a", error="Saved plan denied by repository rules.")
    registry[_RUN, "infra/a"] = denied.row(checks=_DENIED)
    runs = [denied]
    if with_success:
        runs.append(_stored(stored, action, text, "infra/b"))
        registry[_RUN, "infra/b"] = runs[1].row()
    event = _event(action, *(run.outcome for run in runs), pipeline_plan_focus=True, steps=[[run.folder] for run in runs])
    event["webhook_info"] |= {"pipeline": "core", "trigger_id": "sample-trigger"}
    items = [{"folder": run.folder, "account_id": ACCOUNT} for run in runs]
    render.handler(copy.deepcopy({**event, "placeholder": True, "map_items": items}), None)
    assert "⏳" in github.bodies("pat-owner")[0]

    render.handler(copy.deepcopy(event), None)
    [body] = github.bodies("pat-owner")
    assert "⏳" not in body and "Replacement is not allowed." in body
    assert "deny | infra/a" in body and "**Next:** review the plans" not in body
    totals = "The plans print this as 3 to add, 2 to change, 3 to destroy in total."
    assert (totals in body) is with_success and ("1 to delete, 2 to replace" in body) is with_success


# A real folder named config

_CONFIG_STOP = {"folder": "config", "status": "infrastructure_error", "error": "configuration resolution failed"}


@pytest.mark.parametrize("status", ["succeeded", "denied"])
def test_a_real_folder_named_config_is_planned_and_recorded_like_any_other(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], status: str
) -> None:
    denied = status == "denied"
    run = _stored(stored, "plan", _mixed("tofu"), "config",
                  error="Saved plan denied by repository rules." if denied else None)
    checks = _DENIED if denied else [{**_DENIED[0], "status": "warn", "message": "Review this."}]
    registry[_RUN, "config"] = run.row(checks=checks)
    body = _post(github, _event("plan", run.outcome))
    assert "configuration error" not in body and "did not start any folder" not in body
    assert checks[0]["message"] in body
    if denied:
        assert "### ❌ Plan failed for `config`" in body
    else:
        assert "config" in body and ("1 to delete" in body or "+3 ~2 -3" in body) and "<details>" in body
    posted = registry["posted", "config"]
    assert posted["account_id"] == ACCOUNT and posted["execution_id"] == run.execution_id
    assert posted["manifest_sha256"] == run.manifest["manifest_sha256"] and posted["checks"] == checks


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("pipeline", [False, True])
@pytest.mark.parametrize("failed", [False, True])
def test_a_real_folder_named_config_keeps_its_mutation_result(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], saved: dict[str, Any],
    action: str, pipeline: bool, failed: bool,
) -> None:
    run = _stored(stored, action, _mixed("tofu"), "config", error="sample provider error" if failed else None)
    result = {"completed": {"create": 1, "update": 0, "delete": 0}, "operations": [],
              **({} if failed else {"totals": {"add": 1, "change": 0, "destroy": 0}})}
    registry[_RUN, "config"] = run.row(apply_result=result)
    event = _event(action, run.outcome)
    body = _post(github, _step(event) if pipeline else event)
    word = f"{action.title()} {'failed ❌' if failed else 'succeeded ✅'}"
    assert word in body and "`config`" in body
    assert "could not be resolved" not in body and "changed nothing" not in body and "not started" not in body
    if not pipeline:
        assert ("1 created, 0 updated, 0 deleted" if failed else "1 added, 0 changed, 0 destroyed") in body


def test_a_failed_child_of_a_real_config_folder_gets_its_recorded_cause(
    github: FakeGitHub, registry: dict[tuple[str, str], dict[str, Any]]
) -> None:
    registry[_RUN, "config"] = {"folder": "config", "status": "failed", "account_id": ACCOUNT, "execution_id": f"{_RUN}.config.0",
                                "attempt": 0, "outcome": {"error": "the real cause", "succeeded": False}}
    outcome = {"folder": "config", "account_id": ACCOUNT, "execution_id": f"{_RUN}.config.0",
               "status": "infrastructure_error", "succeeded": False, "error": "nested execution failed"}
    body = _post(github, _event("apply", outcome))
    assert "Apply failed" in body and "`config`" in body and "the real cause" in body
    assert "changed nothing" not in body


def test_a_locked_real_config_folder_is_skipped(github: FakeGitHub, stored: FakeS3) -> None:
    skipped = {"folder": "config", "account_id": ACCOUNT, "status": "in_progress", "reply": "Run already in progress."}
    event = _event("plan", skipped=[skipped])
    render.handler(event, None)
    body = github.bodies("pat-owner")[0]
    assert "config" in body and "blocked" in body and "configuration error" not in body


@pytest.mark.parametrize("action", ["plan", "apply"])
def test_a_configuration_stop_still_reads_as_one(
    github: FakeGitHub, registry: dict[tuple[str, str], dict[str, Any]], action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_registry, "get_run", lambda _run: {"failure": {"summary": "unknown folder: infra/z"}})
    body = _post(github, _event(action, _CONFIG_STOP))
    assert "unknown folder: infra/z" in body
    assert ("openci-tf did not start any folder." if action == "plan" else "This run changed nothing.") in body
    assert registry["posted", "config"]["execution_id"] == f"config-{_RUN}"


def test_a_stopped_mutation_lists_a_real_config_folder_and_not_the_configuration_stop() -> None:
    def body(row: dict[str, Any]) -> str:
        return pipeline_failure_comment(
            action="apply", failed_step="RunFoldersSequential", failure_label="RunFoldersSequential", folders=[], rows=[row],
            reason=None, console_url=None,
        )

    real = {"folder": "config", "account_id": ACCOUNT, "execution_id": f"{_RUN}.config.0", "status": "failed"}
    assert "| `config` |" in body(real) and "<summary>❌" in body(real)
    stop = {"folder": "config", "account_id": "", "execution_id": f"config-{_RUN}", "status": "infrastructure_error"}
    assert "`config`" not in body(stop)


# A late failure

@pytest.mark.parametrize("never_started", [0, 12])
def test_a_late_failure_comes_before_the_folders_that_succeeded(
    github: FakeGitHub, registry: dict[tuple[str, str], dict[str, Any]], never_started: int
) -> None:
    done = [f"infra/ok{index:02d}" for index in range(10)]
    waiting = [f"infra/wait{index:02d}" for index in range(never_started)]
    for folder in done:
        registry[_RUN, folder] = {"folder": folder, "account_id": ACCOUNT, "status": "succeeded",
                                  "apply_result": {"totals": {"add": 1, "change": 0, "destroy": 0}}}
    registry[_RUN, "infra/unsure"] = {"folder": "infra/unsure", "account_id": ACCOUNT, "status": "failed",
                                      "outcome": {"error": "done marker deadline exceeded", "succeeded": False}}
    registry[_RUN, "infra/late"] = {
        "folder": "infra/late", "account_id": ACCOUNT, "status": "failed", "outcome": {"succeeded": False, "error": "x"},
        "failure_details": {"stage": "apply", "summary": "Sample quota reached"},
        "apply_result": {"completed": {"create": 2, "update": 0, "delete": 0},
                         "operations": [{"address": "test_thing.b", "action": "create", "status": "failed"}]},
    }
    folders = [*waiting, *done, "infra/unsure", "infra/late"]
    event = _event("apply", folders=folders, pipeline_failure={"failed_step": "RunFoldersSequential"})
    body = _post(github, event)
    assert body.startswith("## Apply failed ❌: ") and "`Sample quota reached`" in body
    assert "**Completed before it stopped:** 2 created, 0 updated, 0 deleted." in body and "`test_thing.b`" in body
    places = [body.index("<summary>❌ <code>infra/late</code></summary>"), body.index("<summary>❔ <code>infra/unsure</code></summary>")]
    places.append(
        body.index("<summary>❔ <code>infra/wait00</code></summary>")
        if never_started
        else body.index("<summary>✅ <code>infra/ok00</code></summary>")
    )
    assert places == sorted(places)
    assert f"{len(folders) - 10} folders more not shown." in body


# Secrets

_SECRET = "sample-hunter-value"


@pytest.mark.parametrize("line", [
    f"  12 |   DB_PASSWORD={_SECRET}", f'  12 |   db_password = "{_SECRET}"', f'{{"apiToken": "{_SECRET}"}}',
    f"  12 |   url = postgres://app:{_SECRET}@db.example.test/app",
])
@pytest.mark.parametrize("name", ["tfsec.output", "infracost.output"])
@pytest.mark.parametrize("padding", [0, 7_980])
def test_scan_text_is_redacted_before_it_is_cut(name: str, line: str, padding: int) -> None:
    lines = "".join(f"{'x' * 75}\n" for _ in range(padding // 76))
    lines += "x" * (padding - len(lines) - 1) + "\n" if padding else ""
    artifacts = {
        "tf/plan.out": _mixed("tofu"), "tfsec.json": '{"results":[{"severity":"HIGH"}]}',
        "infracost.json": '{"totalMonthlyCost":"12"}', name: f"{lines}{line}\nlast line\n" + "y\n" * (padding // 2),
    }
    body = folder_comment("infra/a", {"account_id": ACCOUNT, "succeeded": True, "status": "succeeded"}, artifacts, action="plan")
    assert _SECRET[:8] not in body
    if name == "tfsec.output":
        assert "<summary>Security" in body or "Security findings" in body
    else:
        assert "<summary>Cost" in body or "Cost estimate" in body


@pytest.mark.parametrize("action", ["plan", "apply"])
@pytest.mark.parametrize("step", ["ValidateAndResolve", "RunFolders"])
def test_the_stop_reason_hides_a_named_secret(action: str, step: str) -> None:
    body = pipeline_failure_comment(
        action=action, failed_step=step, failure_label=step, folders=["infra/a"], rows=[],
        reason=f"clone failed: DB_PASSWORD={_SECRET} for the sample repository", console_url=None,
    )
    assert _SECRET not in body and "clone failed" in body


# The links of a finished apply or destroy

@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize(("damage", "linked"), [
    (lambda run, log: None, {"manifest.json", "plan-show.out", "log"}),
    (lambda run, log: run.write(log, "altered sample"), {"manifest.json", "plan-show.out"}),
    (lambda run, log: run.write(log, "x" * 262_145), {"manifest.json", "plan-show.out"}),
    (lambda run, log: run.write("tf/plan.tfplan", "not in the manifest"), {"manifest.json", "plan-show.out", "log"}),
    (lambda run, log: _break_manifest(run, ""), set()),
    (lambda run, log: _list_manifest(run, ""), set()),
    (lambda run, log: _drop_manifest(run, ""), set()),
])
def test_a_finished_mutation_links_only_verified_files(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], action: str, damage: Any, linked: set[str]
) -> None:
    run = _stored(stored, action, _mixed("tofu"))
    registry[_RUN, "infra/a"] = run.row()
    log = f"{action}.out"
    damage(run, log)
    body = _post(github, _event(action, run.outcome))
    names = {"manifest.json", "plan-show.out", "plan.tfplan", log}
    assert {name for name in names if f"[{name}](" in body} == {log if name == "log" else name for name in linked}
    assert body.startswith(f"## {action.title()} succeeded ✅") and "altered sample" not in body


@pytest.mark.parametrize("action", ["plan", "report", "drift", "plan_destroy"])
def test_an_invalid_manifest_is_not_linked(github: FakeGitHub, stored: FakeS3, action: str) -> None:
    run = _stored(stored, action, _mixed("tofu"))
    _break_manifest(run, "")
    render.handler(_event(action, run.outcome), None)
    assert "[manifest.json](" not in github.bodies("pat-owner")[0]


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_the_folder_list_names_a_recorded_denial(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], action: str
) -> None:
    texts = {"infra/a": _DENIED, "infra/b": None, "infra/c": [{**_DENIED[0], "status": "error"}]}
    runs = [_stored(stored, action, _mixed("tofu"), folder, error="sample stop") for folder in texts]
    for run in runs:
        checks = texts[run.folder]
        if checks:
            run.outcome["output"]["checks"] = checks
        registry[_RUN, run.folder] = run.row(**({"checks": checks} if checks else {}))
    body = _post(github, _event(action, *(run.outcome for run in runs)))
    assert "`infra/a`" in body and "❌ failed" in body
    assert (
        "denied by plan check" in body
        or "deny | infra/a" in body
        or "`openci.replace`" in body
    )
    between_b_c = body.split("`infra/b`", 1)[-1].split("`infra/c`", 1)[0] if "`infra/b`" in body else ""
    assert "denied by plan check" not in between_b_c


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("form", ["heredoc", "escaped"])
@pytest.mark.parametrize("code", ["739215", "0073921"])
def test_a_password_of_digits_in_yaml_is_hidden(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], tool: str, form: str, code: str,
) -> None:
    """The password did not change, so the plan prints it only as context for the size."""
    yaml_text, plan = numeric_password_plan(tool, form, code)
    assert code in plan
    run = _stored(stored, "plan", plan)
    registry[_RUN, "infra/a"] = run.row()
    comment = _post(github, _event("plan", run.outcome))
    checkpoint = checkpoint_plan(plan)
    failure = parse_failure_details(f"Error: refused\n\n{yaml_text}")
    for shown in (comment, checkpoint, stored_checkpoint_row(checkpoint), failure):
        assert shown and code not in json.dumps(shown)
    assert "terraform_data.rep" in comment and "SIZE" in json.dumps(failure)


@pytest.mark.parametrize("tool", _TOOLS)
@pytest.mark.parametrize("form", ["heredoc", "escaped"])
@pytest.mark.parametrize("style", ["", " |-", " >-"])
def test_a_changed_port_beside_a_password_stays_visible(
    github: FakeGitHub, stored: FakeS3, registry: dict[tuple[str, str], dict[str, Any]], tool: str, form: str, style: str,
) -> None:
    yaml_text, plan = port_beside_password_plan(tool, form, style)
    run = _stored(stored, "plan", plan)
    registry[_RUN, "infra/a"] = run.row()
    comment = _post(github, _event("plan", run.outcome))
    checkpoint = checkpoint_plan(plan)
    for shown in (comment, checkpoint, stored_checkpoint_row(checkpoint)):
        text = json.dumps(shown)
        assert "739215" in plan and "739215" not in text
        assert all(value in text for value in ("PORT", "8080", "8081", "DB_PASS", "***", "ZONE", "8443"))
    failure = json.dumps(parse_failure_details(f"Error: refused\n\n{yaml_text}"))
    assert "739215" not in failure and "8081" in failure and "8443" in failure
