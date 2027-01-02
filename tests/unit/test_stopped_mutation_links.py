# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The comment of a stopped apply or destroy links the verified evidence of its folders, and nothing else."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from src.platform.aws import engine, run_registry
from src.services.render import handler as render
from src.services.run_folder import write_failure_manifest
from tests.helpers.fake_github import HEAD_SHA, PR_NUMBER, REPO, FakeGitHub
from tests.helpers.stored_run import ACCOUNT, PLAN_TEXT, FakeS3, StoredRun

_RUN = "1787000000000.abc12345"
_SOURCE_RUN = "1786000000000.abc12345"
_TOKEN = "sample-clone-token"
_HUB = "210987654321"
_BUILD = "engine-project:01234567-89ab-cdef-0123-456789abcdef"
_ERROR = "sample provider error"
_EXECUTION = f"arn:aws:states:us-east-1:{_HUB}:execution:openci-tf:{_RUN}"


class _Run:
    """One stopped mutation with its stored files, folder rows and CodeBuild submissions."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in {
            "AWS_REGION": "us-east-1", "LOCKS_TABLE_NAME": "locks", "TMP_BUCKET_NAME": "tmp", "RUN_REGISTRY_TABLE_NAME": "registry",
            "ENGINE_CODEBUILD_PROJECT_NAME": "engine-project", "ENGINE_CODEBUILD_ACCOUNT_ID": _HUB,
        }.items():
            monkeypatch.setenv(name, value)
        for name in ("AWS_CONSOLE_START_URL", "AWS_CONSOLE_ROLE_NAME"):
            monkeypatch.delenv(name, raising=False)
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.submissions: dict[tuple[str, int], dict[str, Any]] = {}
        self.lookups: list[str] = []
        monkeypatch.setattr(render, "get_github_token", lambda _path: _TOKEN)
        monkeypatch.setattr(run_registry, "list_folder_records", lambda run: [row for key, row in self.rows.items() if key[0] == run])
        monkeypatch.setattr(run_registry, "get_folder_record", lambda run, folder: self.rows.get((run, folder)))
        monkeypatch.setattr(run_registry, "get_run", lambda _run: {})
        monkeypatch.setattr(run_registry, "get_folder_submission", lambda _run, folder, attempt: self.submissions.get((folder, attempt)))
        monkeypatch.setattr(engine, "resolve_codebuild_build_id", lambda _project, execution, **_: self.lookups.append(execution))
        self.bucket = FakeS3(monkeypatch)
        self.github = FakeGitHub(monkeypatch, pat=_TOKEN)

    def store(
        self, action: str, folder: str = "infra/vpc", *, error: str | None = _ERROR, submitted: bool = True, attempt: int = 0, **texts: str
    ) -> StoredRun:
        files = {"plan-show.out": "Plan: 1 to add, 0 to change, 0 to destroy.", f"{action}.out": "sample log", **texts}
        stored = StoredRun(self.bucket, action, _RUN, folder, files, error=error, source_run_id=_SOURCE_RUN, attempt=attempt)
        self.rows[_RUN, folder] = stored.row(outcome={"succeeded": error is None, "error": error})
        if submitted:
            self.submissions[folder, attempt] = {
                "folder": folder, "account_id": ACCOUNT, "execution_id": stored.execution_id, "codebuild_build_id": _BUILD,
            }
        return stored

    def source_plan(self, action: str, folder: str = "infra/vpc") -> StoredRun:
        kind = "plan_destroy" if action == "destroy" else "plan"
        stored = StoredRun(self.bucket, kind, _SOURCE_RUN, folder, {PLAN_TEXT[kind]: "Plan: 1 to add, 0 to change, 0 to destroy."})
        self.rows[_SOURCE_RUN, folder] = stored.row()
        return stored

    def stop(self, action: str, *folders: str, failed_step: str = "RunFoldersSequential", **webhook: Any) -> str:
        names = list(folders or ["infra/vpc"])
        command = f"tf {action} {','.join(names)}"
        render.handler({
            "action": action, "run_id": _RUN, "folders": names, "requested_comment_body": command,
            "execution_arn": _EXECUTION, "pipeline_failure": {"failed_step": failed_step},
            "settings": {"ssm_openci_tf_github_token": "/sample/token"},
            "webhook_info": {"repo_name": REPO, "pr_number": PR_NUMBER, "commit_hash": HEAD_SHA, "comment_body": f"tf {action} confirm 0a1b2c3d",
                             "requested_by": "sample-requester", "confirmed_by": "sample-confirmer", **webhook},
        }, None)
        [body] = self.github.bodies("pat-owner")
        assert "[Step Functions execution](https://console.aws.amazon.com/states/" in body
        assert "Requested by sample-requester. Confirmed by sample-confirmer." in body
        assert "0a1b2c3d" not in body and f"- Run ID: `{_RUN}`" in body
        return body


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> _Run:
    return _Run(monkeypatch)


def _files(body: str) -> set[str]:
    return set(re.findall(r"\[([\w./-]+\.(?:out|json|tfplan|sha256))\]\(", body))


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_failed_folder_links_its_verified_plan_log_and_build(run: _Run, action: str) -> None:
    run.store(action)
    body = run.stop(action)
    assert body.startswith(f"## {action.title()} failed ❌: `infra/vpc`\n") and _ERROR in body
    assert _files(body) == {"manifest.json", "plan-show.out", f"{action}.out"}
    details = body.split("<summary>Run details and files</summary>", 1)[1]
    assert f"- Target account: `{ACCOUNT}`" in details and f"- Source plan run ID: `{_SOURCE_RUN}`" in details
    assert f"/build/{_BUILD}/" in details and f"in hub account `{_HUB}`" in details
    assert body.count("<summary>Run details and files</summary>") == 1
    assert "roll anything back" in body or "may still be running" in body
    assert run.lookups == []


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_the_guide_shows_the_details_of_a_failed_folder(run: _Run, action: str) -> None:
    run.store(action)
    body = run.stop(action)
    guide = (Path(__file__).parents[2] / "docs" / "APPLY.md").read_text(encoding="utf-8")
    section = guide.split("**Run details and files** of that comment", 1)[1]
    example = section.split("```markdown\n", 1)[1].split("```", 1)[0].rstrip()
    shown = re.escape(example).replace(r"\.\.\.", "[^)`]*")
    if action == "apply":
        assert re.search(shown, body), body


def _drop_manifest(stored: StoredRun) -> None:
    stored.remove("manifest.json")


def _break_manifest(stored: StoredRun) -> None:
    stored.write("manifest.json", "not json")


def _replace_manifest(stored: StoredRun) -> None:
    stored.write("manifest.json", json.dumps({**stored.manifest, "source_plan_run_id": "1785000000000.abc12345"}))


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("damage", [_drop_manifest, _break_manifest, _replace_manifest])
def test_without_a_trusted_manifest_no_file_is_linked(run: _Run, action: str, damage: Any) -> None:
    damage(run.store(action))
    run.source_plan(action)
    body = run.stop(action)
    assert _files(body) == set() and "Source plan run ID" not in body and "1785000000000" not in body
    assert f"/build/{_BUILD}/" in body and _ERROR in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_row_without_a_manifest_digest_links_no_file(run: _Run, action: str) -> None:
    run.store(action)
    del run.rows[_RUN, "infra/vpc"]["manifest_sha256"]
    run.rows[_RUN, "infra/vpc"]["codebuild_url"] = "https://console.example.test/build"
    body = run.stop(action)
    assert _files(body) == set() and "console.example.test" not in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_changed_or_unlisted_file_is_not_linked(run: _Run, action: str) -> None:
    stored = run.store(action)
    stored.write(f"{action}.out", "changed log")
    stored.write("extra.out", "not in the manifest")
    assert _files(run.stop(action)) == {"manifest.json", "plan-show.out"}


def test_a_changed_plan_copy_falls_back_to_the_verified_source_plan(run: _Run) -> None:
    run.store("apply").write("plan-show.out", "changed plan")
    source = run.source_plan("apply")
    body = run.stop("apply")
    assert "- Plan pointer: [plan.out](" in body and f"{source.prefix}tf/plan.out" in body
    assert "plan-show.out" not in _files(body)


def test_a_source_plan_that_changed_is_not_linked(run: _Run) -> None:
    run.store("apply").write("plan-show.out", "changed plan")
    run.source_plan("apply").write("tf/plan.out", "changed plan")
    assert _files(run.stop("apply")) == {"manifest.json", "apply.out"}


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_run_that_ended_before_collect_links_its_source_plan_and_build(
    run: _Run, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The real failure manifest names the source plan and lists no files, so the log has no link."""
    stored = run.store(action)
    stored.remove("manifest.json")
    run.source_plan(action)
    monkeypatch.setenv("DONE_BUCKET_NAME", "done")
    monkeypatch.setenv("PACKAGE_BUCKET_NAME", "packages")
    monkeypatch.setattr("src.domain.engine.run_artifact_layout.get_run", lambda _run: {
        "notification_target": {"type": "github_pr", "pr_number": PR_NUMBER},
    })
    monkeypatch.setattr(write_failure_manifest, "put_folder_attempt", lambda **row: run.rows.update({(_RUN, row["folder"]): row}))
    write_failure_manifest.handler({
        "exec_id": stored.execution_id, "run_id": _RUN, "folder": "infra/vpc", "account_id": ACCOUNT, "repo_name": REPO,
        "commit_hash": HEAD_SHA, "action": action, "attempt": 0, "rules_commit": None, "rules_tree": None,
        "source_plan_run_id": _SOURCE_RUN, "submitted_at": 1_787_000_000, "error": _ERROR,
    }, None)
    body = run.stop(action)
    plan = "destroy.plan.out" if action == "destroy" else "plan.out"
    assert _files(body) == {"manifest.json", plan} and f"- Source plan run ID: `{_SOURCE_RUN}`" in body
    assert f"/build/{_BUILD}/" in body


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_a_partial_run_links_each_folder_apart(run: _Run, action: str) -> None:
    run.store(action, "a", error=None)
    run.store(action, "b")
    body = run.stop(action, "a", "b", "c")
    assert body.startswith(f"## {action.title()} failed ❌: 3 folders\n")
    assert "| `b` |" in body and "| `a` |" in body and "| `c` |" in body
    assert body.index("**Folder `b`**") < body.index("**Folder `a`**") and "**Folder `c`**" not in body
    assert body.count(f"[{action}.out](") == 2 and "It may not have started." in body


@pytest.mark.parametrize("attempt", [0, 1])
def test_a_sent_folder_without_a_result_links_its_build(run: _Run, attempt: int) -> None:
    run.submissions["infra/vpc", attempt] = {
        "folder": "infra/vpc", "account_id": ACCOUNT, "execution_id": "sample", "codebuild_build_id": _BUILD,
    }
    body = run.stop("apply")
    assert body.startswith("## Apply result unknown ❔: `infra/vpc`\n")
    assert "was sent to CodeBuild, and no result was recorded. It may still be running." in body
    assert "may not have started" not in body and "The apply may still be running." in body
    assert f"/build/{_BUILD}/" in body and f"- Target account: `{ACCOUNT}`" in body and _files(body) == set()


def test_the_build_of_another_attempt_is_not_linked(run: _Run) -> None:
    run.store("apply")
    run.submissions["infra/vpc", 0]["execution_id"] = "another.execution"
    body = run.stop("apply")
    assert "CodeBuild job" not in body and run.lookups == [run.rows[_RUN, "infra/vpc"]["execution_id"]]


def test_a_run_that_started_no_folder_reads_and_links_nothing(run: _Run) -> None:
    run.store("apply")
    body = run.stop("apply", failed_step="ConfirmApplyIntent")
    assert body.startswith("## Apply not started ❌") and _files(body) == set() and "CodeBuild job" not in body


_READ_ERRORS = [EndpointConnectionError(endpoint_url="https://aws.example.test"), ClientError({"Error": {"Code": "AccessDenied"}}, "Read")]


@pytest.mark.parametrize("error", _READ_ERRORS)
@pytest.mark.parametrize("broken", ["submission", "manifest", "files", "build"])
def test_the_result_is_posted_when_evidence_cannot_be_read(
    run: _Run, monkeypatch: pytest.MonkeyPatch, broken: str, error: Exception
) -> None:
    def fail(*_: Any, **__: Any) -> None:
        raise error

    run.store("apply", submitted=broken != "build")
    target = {
        "submission": (run_registry, "get_folder_submission"), "manifest": (render, "_verified_manifest"),
        "files": (render, "list_text_prefix"), "build": (engine, "resolve_codebuild_build_id"),
    }[broken]
    monkeypatch.setattr(*target, fail)
    body = run.stop("apply")
    assert _ERROR in body
    assert "roll anything back" in body or "may still be running" in body
    assert _files(body) == {"manifest": set(), "files": {"manifest.json"}}.get(broken, {"manifest.json", "plan-show.out", "apply.out"})
    assert (f"/build/{_BUILD}/" in body) is (broken in {"manifest", "files"})


@pytest.mark.parametrize("failed_step", ["RunFoldersSequential", "RenderPR"])
def test_a_wrong_console_setting_does_not_stop_the_failure_comment(
    run: _Run, monkeypatch: pytest.MonkeyPatch, failed_step: str
) -> None:
    monkeypatch.setenv("AWS_CONSOLE_START_URL", "http://console.example.test/start")
    monkeypatch.setenv("AWS_CONSOLE_ROLE_NAME", "sample-console-role")
    run.store("apply")
    body = run.stop("apply", failed_step=failed_step)
    assert _ERROR in body
    assert "roll anything back" in body or "may still be running" in body
    assert _files(body) == set()


def test_a_pipeline_step_keeps_its_recovery_and_gets_the_links(run: _Run) -> None:
    run.store("apply", "all")
    body = run.stop("apply", "all", pipeline="core", pipeline_step_index=2, pipeline_step_count=3)
    assert "not counted in the results of other steps" in body
    assert "| `all` |" in body and _files(body) == {"manifest.json", "plan-show.out", "apply.out"}


def test_many_long_links_never_push_out_the_results(run: _Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_CONSOLE_START_URL", f"https://{'sample-' * 20}.awsapps.example.test/start")
    monkeypatch.setenv("AWS_CONSOLE_ROLE_NAME", "sample-console-role")
    folders = [f"infra/{'long-name-' * 15}{index:02d}" for index in range(12)]
    for folder in folders:
        run.store("apply", folder, error=f"{_ERROR} " + "x " * 3_000)
    body = run.stop("apply", *folders)
    assert len(body) <= 60_000 and len(body.encode()) <= 65_536
    assert body.count("| `infra/") >= 10 and "2 folders more not shown." in body
    assert re.search(r"Links of \d+ folders? (?:is|are) not shown\. Open the Step Functions execution\.", body)
    assert body.count("<details>") == body.count("</details>")
