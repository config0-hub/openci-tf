# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user-owned GitHub App works wherever the personal access token does."""
from __future__ import annotations

import base64
import io
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from src.core.terminal_evidence import redact_and_bound_terminal_evidence
from src.domain.github.comment_object_id import format_intent_marker
from src.platform.aws import ssm
from src.platform.git.clone import _git_auth_env
from src.platform.github import app_auth, capability_verifier
from src.platform.github.client import GitHubClient
from src.services.mutation_comment import MutationComment
from src.services.render import handler as render
from src.services.run_folder import prepare_and_submit
from tests.helpers.asl_reachability import render_read_outer_definition
from tests.helpers.fake_github import PR_NUMBER, REPO, FakeGitHubApp
from tests.helpers.pull_request_flow import TOKEN_PATH, PullRequestFlow


@pytest.fixture(scope="module")
def definition() -> dict[str, Any]:
    return render_read_outer_definition()


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHubApp:
    return FakeGitHubApp(monkeypatch)


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, github: FakeGitHubApp) -> PullRequestFlow:
    github.changed_files = [{"filename": "infra/b/main.tf", "status": "modified"}]
    flow = PullRequestFlow(monkeypatch, tmp_path, github, github.credential, ["infra/a", "infra/b"])
    flow.settings_row["auto_plan"] = True
    return flow


def _key_lines(github: FakeGitHubApp) -> list[str]:
    return [line for line in github.private_key.splitlines() if line and not line.startswith("-----")]


def test_auto_plan_runs_end_to_end_as_the_app(
    flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    assert flow.pull_request("opened")[0] == 200
    webhook_token = github.issued[-1]
    assert flow.run_execution(definition) == "Done"

    assert flow.planned_folders() == [["infra/b"]]
    [body] = github.bodies(FakeGitHubApp.LOGIN)
    assert "# plan of infra/b" in body
    assert not any(path == "/user" for _, path, _ in github.calls)
    # The webhook, resolve, placeholder and render steps each get their own token, and the commit status one more.
    assert len(github.issued) == len(set(github.issued)) == 5
    [clone_token] = flow.clone_tokens
    assert clone_token in github.issued and clone_token != webhook_token
    public = json.dumps(flow.executions) + json.dumps(flow.read_run.maps) + body + caplog.text
    for secret in (*_key_lines(github), *github.issued):
        assert secret not in public


def test_each_token_is_limited_to_the_repository_and_the_run(github: FakeGitHubApp) -> None:
    app_auth.resolve_github_token(github.credential)

    assert github.token_requests == [
        {
            "repositories": ["repo"],
            "permissions": {"contents": "read", "issues": "write", "metadata": "read", "pull_requests": "write"},
        }
    ]


def test_the_app_replaces_only_its_own_comments(
    flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any]
) -> None:
    flow.pull_request("opened")
    flow.run_execution(definition)
    [(first_id, first)] = github.comments.items()
    copied = github.add_comment("alice", first["body"])
    slug_user = github.add_comment("my-openci", first["body"])

    flow.executions.clear()
    flow.read_run.rows.clear()
    flow._runs.clear()
    flow.pull_request("synchronize", delivery="a1b2c3d4-e5f6-7890-abcd-ef1234567890")
    flow.run_execution(definition)

    assert first_id not in github.comments
    assert {copied, slug_user} <= set(github.comments)
    assert len(github.bodies(FakeGitHubApp.LOGIN)) == 1


def test_a_comment_command_is_audited_as_the_app(flow: PullRequestFlow, github: FakeGitHubApp) -> None:
    assert flow.comment("tf plan infra/a")[0] == 200

    [audit] = github.bodies(FakeGitHubApp.LOGIN)
    assert "tf plan infra/a" in audit
    assert github.bodies("alice") == []


@pytest.mark.parametrize("event", ["pull_request", "comment"])
def test_a_suspended_installation_is_not_read_as_a_closed_pull_request(
    flow: PullRequestFlow, github: FakeGitHubApp, event: str
) -> None:
    github.suspended = True

    status, _ = flow.pull_request("opened") if event == "pull_request" else flow.comment("tf plan infra/a")

    assert status == 502
    assert flow.executions == []
    assert github.bodies(FakeGitHubApp.LOGIN) == []


def test_a_broken_credential_fails_the_webhook_without_the_key(
    flow: PullRequestFlow, github: FakeGitHubApp, caplog: pytest.LogCaptureFixture
) -> None:
    flow.parameters[TOKEN_PATH] = github.credential[:-1]

    assert flow.pull_request("opened")[0] == 502

    assert "not valid JSON" in caplog.text
    assert not any(line in caplog.text for line in _key_lines(github))


def test_later_operations_never_reuse_a_token(monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp) -> None:
    monkeypatch.setattr(ssm, "get_parameter", lambda _: github.credential)

    first, second = ssm.get_github_token(TOKEN_PATH), ssm.get_github_token(TOKEN_PATH)

    assert [first, second] == github.issued
    del github.logins[first]  # GitHub expires it after an hour.
    with pytest.raises(requests.HTTPError):
        GitHubClient(first).get_pr_head_sha(REPO, PR_NUMBER)
    assert GitHubClient(second).get_pr_head_sha(REPO, PR_NUMBER)


def test_a_personal_access_token_is_used_as_stored(monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp) -> None:
    monkeypatch.setattr(ssm, "get_parameter", lambda _: "github_pat_testtoken\n")
    github.logins["github_pat_testtoken"] = "pat-owner"

    token = ssm.get_github_token(TOKEN_PATH)

    assert token == "github_pat_testtoken"
    assert github.calls == []
    assert GitHubClient(token).token_login() == "pat-owner"
    assert [path for _, path, _ in github.calls] == ["/user"]


def test_the_job_gets_neither_the_key_nor_a_token(
    monkeypatch: pytest.MonkeyPatch, flow: PullRequestFlow, github: FakeGitHubApp, definition: dict[str, Any],
    tmp_path: Path,
) -> None:
    flow.pull_request("opened")
    flow.run_execution(definition)
    [[item]] = flow.read_run.maps
    before = len(github.issued)
    sent: list[str] = []
    cloned: list[str] = []
    prepare = prepare_and_submit

    def encrypt(plain: str, _key: str) -> str:
        sent.append(Path(plain).read_text(encoding="utf-8"))
        return plain

    def package(_clone: str, _destination: str, script: str, _encrypted: str, files: dict[str, bytes]) -> str:
        sent.append(script + repr(files))
        return str(tmp_path / "package.zip")

    for name, value in {
        "PACKAGE_BUCKET_NAME": "packages", "DONE_BUCKET_NAME": "done", "TMP_BUCKET_NAME": "tmp",
        "KMS_KEY_ARN": "kms", "ENGINE_INIT_LAMBDA_NAME": "engine", "PROJECT_NAME": "openci-tf",
        "AWS_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("RUN_REGISTRY_TABLE_NAME")
    for target, name, fake in (
        (prepare.boto3, "Session", lambda: SimpleNamespace(get_credentials=lambda: None)),
        (prepare, "_validated_external_id", lambda stored, _: stored),
        (prepare, "_assume_target_role", lambda *_: {"AWS_ACCESS_KEY_ID": "target"}),
        (prepare, "shallow_clone", lambda *_, token, **__: cloned.append(token) or str(tmp_path)),
        (prepare, "cleanup_clone", lambda _: None),
        (prepare.s3, "presign_get", lambda *args: f"get://{args[1]}"),
        (prepare.s3, "presign_put", lambda *args, **_: f"put://{args[1]}"),
        (prepare.s3, "head_object", lambda *_, **__: None),
        (prepare.s3, "upload_file", lambda *_, **__: None),
        (prepare.sops, "encrypt_file", encrypt),
        (prepare, "build_package", package),
        (prepare.engine, "invoke_init_job", lambda _name, body: sent.append(json.dumps(body))),
    ):
        monkeypatch.setattr(target, name, fake)

    result = prepare.handler(item, None)

    assert result["submission_status"] == "accepted"
    assert cloned == github.issued[before:] and len(cloned) == 1
    assert len(sent) == 3
    job = "".join(sent) + json.dumps(result)
    for secret in (*_key_lines(github), *github.issued):
        assert secret not in job


def test_pinned_clone_uses_the_installation_token_as_git_password(github: FakeGitHubApp) -> None:
    token = app_auth.resolve_github_token(github.credential)

    environment = _git_auth_env(token)
    assert environment is not None
    header = environment[f"GIT_CONFIG_VALUE_{int(environment['GIT_CONFIG_COUNT']) - 1}"].removeprefix(
        "Authorization: Basic "
    )

    assert base64.b64decode(header).decode() == f"x-access-token:{github.issued[0]}"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"app_id": "abc"}, "app_id must be a positive integer"),
        ({"installation_id": "1/access_tokens?x="}, "installation_id must be a positive integer"),
        ({"repository": "repo"}, "repository must be owner/repo"),
        ({"private_key": 1}, "must hold exactly these strings"),
        ({"extra": "x"}, "must hold exactly these strings"),
        ({"private_key": "PRIVATE"}, "not a usable PEM key"),
    ],
)
def test_unusable_credentials_say_what_is_wrong(github: FakeGitHubApp, change: dict[str, Any], message: str) -> None:
    raw = json.dumps({**json.loads(github.credential), **change})

    with pytest.raises(app_auth.GitHubAppCredentialError, match=message) as error:
        app_auth.resolve_github_token(raw)

    assert "PRIVATE" not in str(error.value)
    assert github.calls == []


def test_the_credential_repr_hides_the_key(github: FakeGitHubApp) -> None:
    assert "private_key" not in repr(app_auth.parse_app_credential(github.credential))


def _run(monkeypatch: pytest.MonkeyPatch, module: Any, stdin: str, *args: str) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return module.main(["--repo", REPO, *args])


def test_registration_verifies_the_app(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ("--token-stdin", "--github-capability-collaborator", "alice")

    assert _run(monkeypatch, capability_verifier, github.credential, *args) == 0

    output = capsys.readouterr().out
    assert "login=my-openci[bot]" in output
    assert "returned permission=write" in output
    assert not any(path == "/user" for _, path, _ in github.calls)


def test_registration_of_an_app_needs_a_collaborator(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, capability_verifier, github.credential, "--token-stdin") == 1
    assert "--github-capability-collaborator" in capsys.readouterr().err


@pytest.mark.parametrize("module", [app_auth, capability_verifier])
def test_a_credential_for_another_repository_is_refused(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp, capsys: pytest.CaptureFixture[str], module: Any
) -> None:
    raw = json.dumps({**json.loads(github.credential), "repository": "org/other"})
    if module is capability_verifier:
        assert _run(monkeypatch, module, raw, "--token-stdin") == 1
    else:
        assert _run(monkeypatch, module, f"{_HMAC}\0{raw}", *_WEBHOOK) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "is stored for org/other, not org/repo" in captured.err
    assert github.calls == []


_HMAC = 'hmac"secret\\value'
_WEBHOOK = ("--webhook-url", "https://api.example/webhook/trigger")


def test_the_app_creates_the_webhook_with_a_token_for_webhooks_only(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, app_auth, f"{_HMAC}\0{github.credential}", *_WEBHOOK) == 0

    assert github.hooks == [
        {
            "name": "web",
            "active": True,
            "events": ["issue_comment", "pull_request"],
            "config": {"url": _WEBHOOK[1], "content_type": "json", "secret": _HMAC, "insecure_ssl": "0"},
        }
    ]
    assert github.token_requests[0]["permissions"] == {"metadata": "read", "repository_hooks": "write"}
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("created webhook 77 for org/repo\n", "")


def test_a_refused_webhook_reports_the_status_and_no_secret(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp, capsys: pytest.CaptureFixture[str]
) -> None:
    github.logins["github_pat_testtoken"] = "pat-owner"
    stdin = f"{_HMAC}\0github_pat_testtoken\n"

    assert _run(monkeypatch, app_auth, stdin, *_WEBHOOK) == 0
    capsys.readouterr()
    assert _run(monkeypatch, app_auth, stdin, *_WEBHOOK) == 1

    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "ERROR: GitHub webhook creation failed: HTTP 422\n")


@pytest.mark.parametrize("stdin", ["", "\0github_pat_testtoken", f"{_HMAC}\0", _HMAC])
def test_webhook_setup_needs_both_secrets(
    monkeypatch: pytest.MonkeyPatch, github: FakeGitHubApp, capsys: pytest.CaptureFixture[str], stdin: str
) -> None:
    assert _run(monkeypatch, app_auth, stdin, *_WEBHOOK) == 1

    assert "is empty" in capsys.readouterr().err
    assert github.calls == []


def _show_progress(token: str, prompt: int | None) -> int:
    return MutationComment(GitHubClient(token), REPO, PR_NUMBER, "run-1", prompt).show_progress("applying")


def test_an_apply_keeps_updating_its_own_comment(github: FakeGitHubApp) -> None:
    github.logins["github_pat_testtoken"] = "pat-owner"

    for token in ("github_pat_testtoken", app_auth.resolve_github_token(github.credential)):
        first = _show_progress(token, None)
        assert _show_progress(token, first) == _show_progress(token, None) == first


def test_the_app_starts_its_own_comment_after_a_token_switch(github: FakeGitHubApp) -> None:
    github.logins["github_pat_testtoken"] = "pat-owner"
    personal = _show_progress("github_pat_testtoken", None)
    before = dict(github.comments[personal])

    own = _show_progress(app_auth.resolve_github_token(github.credential), personal)

    assert own != personal
    assert github.comments[personal] == before
    assert github.comments[own]["user"]["login"] == FakeGitHubApp.LOGIN
    assert not any(method in {"PATCH", "DELETE"} for method, _, _ in github.calls)


@pytest.mark.parametrize("author", ["pat-owner", FakeGitHubApp.LOGIN])
def test_only_the_author_removes_a_prompt_that_the_run_could_not_use(github: FakeGitHubApp, author: str) -> None:
    command, confirmation = (github.add_comment("alice", text) for text in ("tf apply infra/a", "tf apply confirm x"))
    prompt = github.add_comment(author, f"## Confirm\n{format_intent_marker('apply', 'x1')}\n\ntf apply confirm x1")
    event = {
        "action": "apply",
        "requested_comment_id": command,
        "intent_comment_id": prompt,
        "consumed_confirm_token": "x1",
        "webhook_info": {"comment_id": confirmation},
    }

    client = GitHubClient(app_auth.resolve_github_token(github.credential))
    render._cleanup_terminal_mutation_comments(client, REPO, PR_NUMBER, event)

    assert set(github.comments) == ({prompt} if author == "pat-owner" else set())


def test_installation_tokens_are_redacted_whole(github: FakeGitHubApp) -> None:
    token = str(app_auth.resolve_github_token(github.credential))

    for text in (
        str(redact_and_bound_terminal_evidence(f"fatal: {token} rejected")),
        capability_verifier.redact_secret(f"fatal: {token} rejected"),
    ):
        assert text.startswith("fatal: ") and text.endswith(" rejected")
        assert not any(part in text for part in token.split("."))
