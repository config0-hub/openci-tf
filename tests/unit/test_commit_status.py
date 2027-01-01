# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The plan result of each folder appears next to the merge button, and never greener than the evidence."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import requests
from botocore.exceptions import ClientError

from src.core.registry_schema import MAX_FOLDER_PATH_UTF8_BYTES, normalize_folder_path
from src.domain.formatters.commit_status import (
    MAX_DESCRIPTION_CHARS,
    CommitStatus,
    folder_commit_status,
    stopped_commit_status,
)
from src.domain.formatters.outcome_text import plan_facts
from src.platform.aws import ssm
from src.platform.github.client import create_commit_status
from src.services.commit_status import CommitStatusPublisher
from tests.helpers.fake_github import HEAD_SHA, REPO, FakeGitHub, FakeGitHubApp, http_response

PAT = "github_pat_testtoken"
TOKEN_PATH = "/openci-tf/clone-token/org-repo-control"
COMMENT = f"https://github.com/{REPO}/pull/7#issuecomment-1001"
_ACTIONS = "OpenTofu will perform the following actions:\n\n"
ONE_ADDED = f'{_ACTIONS}  # null_resource.a will be created\n  + resource "null_resource" "a" {{\n    }}\n\nPlan: 1 to add, 0 to change, 0 to destroy.\n'
MIXED = (
    f"{_ACTIONS}"
    '  # null_resource.gone will be destroyed\n  - resource "null_resource" "gone" {\n    }\n\n'
    '  # null_resource.swap must be replaced\n-/+ resource "null_resource" "swap" {\n    }\n\n'
    "Plan: 1 to add, 0 to change, 2 to destroy.\n"
)
ONLY_MOVED = (
    f"{_ACTIONS}  # null_resource.old has moved to null_resource.new\n"
    '    resource "null_resource" "new" {\n    }\n\nPlan: 0 to add, 0 to change, 0 to destroy.\n'
)
NO_CHANGES = "No changes. Your infrastructure matches the configuration.\n"


def _outcome(folder: str = "infra/a", **fields: Any) -> dict[str, Any]:
    return {"folder": folder, "account_id": "123456789012", "succeeded": True, **fields}


def _result(plan_text: str = ONE_ADDED, *, action: str = "plan", verified: bool = True, **fields: Any) -> CommitStatus:
    status = folder_commit_status(_outcome(**fields), action=action, plan_text=plan_text, verified=verified)
    assert status is not None
    return status


@pytest.mark.parametrize(
    ("plan_text", "words"),
    [
        (ONE_ADDED, "Plan passed: 1 to create"),
        (MIXED, "Plan passed: 1 to delete, 1 to replace"),
        (NO_CHANGES, "Plan passed: no resource changes"),
        (ONLY_MOVED, "Plan passed: no resource changes, 1 to move"),
    ],
)
def test_a_verified_plan_passes_with_the_totals_of_the_comment(plan_text: str, words: str) -> None:
    status = _result(plan_text)

    assert (status.state, status.description) == ("success", words)
    assert status.description.endswith(plan_facts(plan_text).words())


_DENIED = [{"status": "pass", "name": "a"}, {"status": "deny", "name": "private-rule"}]


@pytest.mark.parametrize(
    ("fields", "state", "words"),
    [
        ({"succeeded": False}, "failure", "Plan failed"),
        ({"status": "failed"}, "failure", "Plan failed"),
        (
            {"succeeded": False, "failure_details": {"summary": "secret", "error_count": 2, "file": "main.tf", "line": 25}},
            "failure", "Plan failed: 2 errors, first at main.tf line 25",
        ),
        ({"succeeded": False, "failure_details": {"summary": "secret", "error_count": 1}}, "failure", "Plan failed: 1 error"),
        (
            {"status": "infrastructure_error", "succeeded": False, "failure_details": {"error_count": 1}},
            "failure", "Plan failed: 1 error",
        ),
        ({"credential_expired": True}, "failure", "Plan failed: the AWS credentials expired"),
        ({"checks": _DENIED}, "failure", "Plan denied by a plan check"),
        ({"checks": _DENIED, "succeeded": False, "status": "failed"}, "failure", "Plan denied by a plan check"),
        ({"checks": [{"status": "error", "name": "a"}]}, "error", "Plan has a plan check without a result"),
        ({"checks": []}, "error", "Plan has a plan check without a result"),
        (
            {"status": "infrastructure_error", "succeeded": False, "error": "secret"},
            "error", "Plan has no result: the run did not finish",
        ),
        (
            {"succeeded": False, "error": "done marker deadline exceeded after 600s"},
            "error", "Plan has no result: it did not finish in time",
        ),
        ({"status": "unknown"}, "error", "Plan result unknown: do not read this as no changes"),
        ({"succeeded": None}, "error", "Plan result unknown: do not read this as no changes"),
    ],
)
def test_a_plan_without_a_proven_success_never_passes(fields: dict[str, Any], state: str, words: str) -> None:
    status = _result(**fields)

    assert (status.state, status.description) == (state, words)


@pytest.mark.parametrize(
    ("plan_text", "verified"),
    [
        (ONE_ADDED, False),
        ("", True),
        ("[artifact rejected: not verified by the run manifest]", True),
        ("Plan: 1 to add, 0 to change, 0 to destroy.\nPlan: 0 to add, 0 to change, 0 to destroy.\n", True),
    ],
)
def test_a_success_without_readable_evidence_is_an_error(plan_text: str, verified: bool) -> None:
    assert _result(plan_text, verified=verified).state == "error"


@pytest.mark.parametrize("status", ["in_progress", "skipped", "not_applicable"])
def test_a_folder_that_did_not_run_has_no_status(status: str) -> None:
    assert folder_commit_status(_outcome(status=status), action="plan", plan_text=ONE_ADDED, verified=True) is None


@pytest.mark.parametrize("action", ["apply", "destroy", "drift", "report"])
def test_only_plans_have_a_status(action: str) -> None:
    assert folder_commit_status(_outcome(), action=action, plan_text=ONE_ADDED, verified=True) is None
    assert stopped_commit_status("infra/a", action=action) is None


def test_a_configuration_failure_is_not_the_folder_named_config() -> None:
    failed = {"folder": "config", "status": "infrastructure_error"}

    assert folder_commit_status(failed, action="plan", plan_text="", verified=False) is None
    assert _result(folder="config").context == "openci-tf/plan: config"


def test_contexts_are_stable_and_separate() -> None:
    first, replanned = _result(ONE_ADDED), _result(MIXED, succeeded=False)
    contexts = {
        first.context,
        _result(folder="infra/b").context,
        _result(action="plan_destroy").context,
    }

    assert first.context == replanned.context == stopped_commit_status("infra/a", action="plan").context
    assert contexts == {"openci-tf/plan: infra/a", "openci-tf/plan: infra/b", "openci-tf/destroy-plan: infra/a"}


_PREFIXES = {"plan": "openci-tf/plan: ", "plan_destroy": "openci-tf/destroy-plan: "}


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
@pytest.mark.parametrize(
    "folder", ["infra/a", "infra/data-1_b.c", "infra/my folder", "infra/a [blue]", "infra/[a]", "infra/a+b@c~(d)"]
)
def test_an_ordinary_folder_keeps_its_plain_name(action: str, folder: str) -> None:
    assert _result(action=action, folder=folder).context == f"{_PREFIXES[action]}{folder}"


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
def test_two_folders_never_share_a_status_name(action: str) -> None:
    """GitHub compares without regard to case. A folder can be named like the status of another one."""

    def name(folder: str) -> str:
        return _result(action=action, folder=folder).context.removeprefix(_PREFIXES[action])

    folders = [
        "infra/a", "infra/A", "Infra/a", "infra/a b", "infra/a  b", "infra/a\u00a0b", "infra/A B", "infra/[A]", "infra/[a]",
        "infra/\u00e9", "infra/\u00c9", "infra/e", "infra/\u0131", "infra/i", "infra/I", "infra/k", "infra/\u212a",
        "infra/stra\u00dfe", "infra/strasse", "infra/a\u200b", "infra/a [0a7cde5b]",
        # These two share the first eight characters of their digest.
        "iNFra/PRoduCTioN-NEtwork-europe-west", "infRa/prODUctION-NEtwork-europe-west",
        "X" * MAX_FOLDER_PATH_UTF8_BYTES, "x" * MAX_FOLDER_PATH_UTF8_BYTES, "\u00e9" * (MAX_FOLDER_PATH_UTF8_BYTES // 2),
    ]
    # Folders that are named like the status of a folder above, and like the status of such a folder.
    for _ in range(2):
        folders += [found for folder in folders if len((found := name(folder)).encode()) <= MAX_FOLDER_PATH_UTF8_BYTES]
        folders += [folder.lower() for folder in folders]
    folders = list(dict.fromkeys(folders))

    names = [name(folder) for folder in folders]
    for fold in (str.casefold, str.lower, str.upper):
        assert len({fold(found) for found in names}) == len(folders)
    assert all(found.startswith(normalize_folder_path(folder)) for found, folder in zip(names, folders, strict=True))
    assert all(len(_PREFIXES[action] + found) <= 255 and found.isprintable() is folder.isprintable()
               for found, folder in zip(names, folders, strict=True))
    assert names == [name(folder) for folder in folders]


def test_one_folder_in_two_unicode_forms_has_one_status() -> None:
    assert _result(folder="infra/e\u0301").context == _result(folder="infra/\u00e9").context


@pytest.mark.parametrize("longest", ["F" * MAX_FOLDER_PATH_UTF8_BYTES, "\u00e9" * (MAX_FOLDER_PATH_UTF8_BYTES // 2)])
def test_the_longest_folder_and_file_fit_github(longest: str) -> None:
    folder = longest
    details = {"error_count": 3, "file": "g" * MAX_DESCRIPTION_CHARS, "line": 7}
    status = _result(folder=folder, action="plan_destroy", succeeded=False, failure_details=details)

    assert len(status.context) <= 255 and folder in status.context
    assert status.description == "Destroy plan failed: see the comment"


def _publisher(read_token: Callable[[], str] = lambda: PAT, **fields: Any) -> CommitStatusPublisher:
    return CommitStatusPublisher(
        **{"repo_name": REPO, "commit_hash": HEAD_SHA, "action": "plan", "run_id": "run", **fields}, read_token=read_token
    )


def _publish(publisher: CommitStatusPublisher, folder: str = "infra/a", **fields: Any) -> bool:
    return publisher.publish(_outcome(folder, **fields), plan_text=ONE_ADDED, verified=True, target_url=COMMENT)


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    return FakeGitHub(monkeypatch, pat=PAT)


def _stored(monkeypatch: pytest.MonkeyPatch, credential: str) -> Callable[[], str]:
    monkeypatch.setattr(ssm, "get_parameter", lambda _: credential)
    return lambda: ssm.get_commit_status_token(TOKEN_PATH)


def test_a_status_lands_on_the_planned_commit(github: FakeGitHub) -> None:
    assert _publish(_publisher(commit_hash=HEAD_SHA.upper()))

    assert github.statuses == [
        {
            "sha": HEAD_SHA, "state": "success", "context": "openci-tf/plan: infra/a",
            "description": "Plan passed: 1 to create", "target_url": COMMENT,
        }
    ]


def test_mixed_folders_report_apart_and_never_pending(github: FakeGitHub) -> None:
    publisher = _publisher()

    posted = [
        _publish(publisher, "infra/a"),
        _publish(publisher, "infra/b", succeeded=False),
        _publish(publisher, "infra/busy", status="in_progress"),
        publisher.publish_stopped("infra/c"),
    ]

    assert posted == [True, True, False, True]
    assert {status["context"]: status["state"] for status in github.statuses} == {
        "openci-tf/plan: infra/a": "success", "openci-tf/plan: infra/b": "failure", "openci-tf/plan: infra/c": "error",
    }
    assert "target_url" not in github.statuses[-1]


@pytest.mark.parametrize("action", ["plan", "plan_destroy"])
@pytest.mark.parametrize("separate", [False, True], ids=["one-run", "two-runs"])
@pytest.mark.parametrize("denied_first", [False, True])
def test_a_pass_never_hides_the_denial_of_a_folder_with_a_similar_name(
    github: FakeGitHub, action: str, separate: bool, denied_first: bool
) -> None:
    denied = "infra/A"
    names = _result(action=action, folder=denied).context.removeprefix(_PREFIXES[action])
    passed = ["infra/a", names.lower(), "infra/a [0a7cde5b]"]
    runs = [_publisher(action=action, run_id=run) for run in (("first", "second") if separate else ("run",))]
    posts = [lambda: _publish(runs[0], denied, checks=_DENIED)]
    posts.append(lambda: all([_publish(runs[-1], folder) for folder in passed]))

    assert all(post() for post in (posts if denied_first else reversed(posts)))

    shown = {status["context"].lower(): status["state"] for status in github.statuses}
    assert len(shown) == 4 and sorted(shown.values()) == ["failure", "success", "success", "success"]
    assert shown[f"{_PREFIXES[action]}{names}".lower()] == "failure"


def test_the_app_posts_with_a_token_for_statuses_only(monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHubApp(monkeypatch)
    publisher = _publisher(_stored(monkeypatch, github.credential))

    assert _publish(publisher, "infra/a") and _publish(publisher, "infra/b")

    assert github.token_requests == [
        {"repositories": ["repo"], "permissions": {"metadata": "read", "statuses": "write"}}
    ]
    assert len(github.statuses) == 2


def test_an_app_without_the_permission_keeps_its_run_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    github = FakeGitHubApp(monkeypatch)
    github.statuses_granted = False
    read_token = _stored(monkeypatch, github.credential)
    publisher = _publisher(read_token)

    assert ssm.get_github_token(TOKEN_PATH) in github.issued
    assert not _publish(publisher, "infra/a") and not _publish(publisher, "infra/b")

    assert len(github.token_requests) == 2
    assert [record.getMessage() for record in caplog.records] == [
        "commit status not posted: the GitHub credential may not write commit statuses, see docs/GITHUB_TOKEN.md"
    ]


def test_a_token_without_the_permission_costs_one_call(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHub, caplog: pytest.LogCaptureFixture
) -> None:
    github.statuses_granted = False
    publisher = _publisher(_stored(monkeypatch, PAT))

    assert not any(_publish(publisher, f"infra/{number}") for number in range(50))

    assert len(github.calls) == 1
    [record] = caplog.records
    assert "may not write commit statuses" in record.getMessage()
    assert (record.run_id, record.status_code) == ("run", 403)
    assert PAT not in caplog.text and PAT not in repr(publisher) and "Resource not accessible" not in caplog.text


def _answer(monkeypatch: pytest.MonkeyPatch, *answers: requests.Response | Exception) -> list[str]:
    calls: list[str] = []
    left = iter(answers)

    def request(_session: requests.Session, _method: str, url: str, **_: Any) -> requests.Response:
        calls.append(url)
        answer = next(left)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(requests.Session, "request", request)
    return calls


def test_an_outage_stops_later_calls_and_hides_the_exchange(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = _answer(monkeypatch, requests.ConnectionError(f"Bearer {PAT} refused"))
    publisher = _publisher()

    assert not _publish(publisher, "infra/a") and not _publish(publisher, "infra/b")

    assert len(calls) == 1
    assert "GitHub commit status failed: ConnectionError" in caplog.text and PAT not in caplog.text


def test_a_rate_limit_is_not_a_missing_permission(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    limited = http_response(403, {})
    limited.headers["x-ratelimit-remaining"] = "0"
    _answer(monkeypatch, limited)

    assert not _publish(_publisher())

    assert "GitHub rate limit" in caplog.text and "may not write" not in caplog.text


def test_one_refused_status_does_not_hide_the_next_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _answer(monkeypatch, http_response(422, {}), http_response(201, {"id": 1}))
    publisher = _publisher()

    assert [_publish(publisher, "infra/a"), _publish(publisher, "infra/b")] == [False, True]
    assert len(calls) == 2


def test_an_unreadable_credential_does_not_fail_the_run(github: FakeGitHub, caplog: pytest.LogCaptureFixture) -> None:
    def read_token() -> str:
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "private path"}}, "GetParameter")

    assert not _publish(_publisher(read_token))

    assert github.calls == []
    assert "ClientError" in caplog.text and "private path" not in caplog.text


@pytest.mark.parametrize("credential", ["{broken", '{"app_id": "private"}'])
def test_an_unusable_stored_credential_does_not_fail_the_run(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHub, caplog: pytest.LogCaptureFixture, credential: str
) -> None:
    assert not _publish(_publisher(_stored(monkeypatch, credential)))
    assert not _publish(_publisher(lambda: ssm.get_commit_status_token("/private/path")))

    assert github.calls == []
    assert len(caplog.records) == 2 and "private" not in caplog.text and "broken" not in caplog.text


@pytest.mark.parametrize("commit_hash", ["", "main", HEAD_SHA[:7]])
def test_only_a_full_commit_gets_a_status(github: FakeGitHub, commit_hash: str) -> None:
    with pytest.raises(ValueError, match="full 40-character git SHA"):
        create_commit_status(
            REPO, commit_hash, state="success", context="c", description="d", target_url=None, token=PAT
        )

    assert not _publish(_publisher(commit_hash=commit_hash))
    assert github.calls == []


def test_the_permission_is_documented_as_optional() -> None:
    text = (Path(__file__).resolve().parents[2] / "docs" / "GITHUB_TOKEN.md").read_text()

    assert "| Commit statuses | Read and write (optional) |" in text
    for context in ("openci-tf/plan: <folder>", "openci-tf/destroy-plan: <folder>"):
        assert context in text
