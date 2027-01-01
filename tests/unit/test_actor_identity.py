# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who asked for a run and who confirmed it, from the webhook to the render input."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from src.domain.formatters.outcome_text import actors_line
from src.services.intent import handler as intent_handler
from src.services.intent.registry import intent_from_dict
from src.services.webhook.run_request import github_run_request
from tests.unit.test_apply_destroy import _plan_for_intent
from tests.unit.test_start_run_comment_correlation import _api_request, _start

_SETTINGS = {"ssm_openci_tf_github_token": "/token", "git_url": "https://github.com/o/r"}


def _request(login: object, event_type: str = "issue_comment", **options):
    return github_run_request(
        {"trigger_id": "trigger-1", "commit_hash": "a" * 40, "pr_number": 1, "event_type": event_type,
         "username": login, "comment_id": 9},
        action=options.pop("action", "plan"), folders=["infra/a"], all_flag=False, affected_flag=False,
        delivery_id="delivery-0001", **options,
    )


@pytest.mark.parametrize(("event_type", "source"), [("issue_comment", "comment"), ("pull_request", "pull_request")])
def test_the_run_names_the_checked_account_and_how_it_asked(monkeypatch, event_type, source):
    record = _start(_request("sample-dev", event_type), monkeypatch)
    assert (record["requested_by"], record["request_source"]) == ("sample-dev", source)
    assert "confirmed_by" not in record


def test_a_confirmation_is_not_recorded_as_the_request(monkeypatch):
    request = _request("sample-lead", action="apply", intent_confirm=True, confirm_token="abc123")
    record = _start(request, monkeypatch)
    assert record["confirmed_by"] == "sample-lead" and "requested_by" not in record


@pytest.mark.parametrize("login", [None, "", 7, "bad name", "x](http://a)", "@team", "a\nb"])
def test_unusable_logins_are_absent(monkeypatch, login):
    assert not {"requested_by", "request_source"} & _start(_request(login), monkeypatch).keys()


def test_app_accounts_and_api_runs(monkeypatch):
    assert _start(_request("sample-app[bot]"), monkeypatch)["requested_by"] == "sample-app[bot]"
    assert not {"requested_by", "confirmed_by", "request_source"} & _start(_api_request(), monkeypatch).keys()


@pytest.fixture
def flow(monkeypatch, request):
    """Request and confirm through both intent handlers, with the intent gates running."""
    plan = _plan_for_intent(monkeypatch, request.param)
    recorded: list[tuple[str, str]] = []
    monkeypatch.setattr(intent_handler, "_current_pr_head_sha", lambda *_, **__: plan.args["commit_hash"])
    monkeypatch.setattr(intent_handler, "_post_comment", lambda *_: 2)
    monkeypatch.setattr(intent_handler, "store_intent_comment_metadata", lambda *_, **__: None)
    monkeypatch.setattr(intent_handler, "_terminalize_intent_create_run", lambda *_: None)
    monkeypatch.setattr(intent_handler, "get_github_token", lambda _: "token")
    monkeypatch.setattr(intent_handler, "set_run_requester", lambda *args: recorded.append(args))

    def event(**actor):
        webhook = dict(**plan.args, repo_name=plan.settings.repo_name, comment_id=1, comment_body="tf", **actor)
        return dict(action=request.param, run_id="run-2", folders=[plan.folder], settings=_SETTINGS, webhook_info=webhook)

    def ask(**actor):
        assert intent_handler.create_handler(event(**actor), None)["intent_created"]
        # What DynamoDB returns, so the login has to survive storage.
        plan.record = replace(intent_from_dict(plan.intents[-1].to_dict()), intent_comment_id=2)

    def confirm(**actor):
        return intent_handler.confirm_handler({**event(**actor), "confirm_token": plan.record.token}, None)

    return SimpleNamespace(ask=ask, confirm=confirm, recorded=recorded)


@pytest.mark.parametrize("flow", ["apply", "destroy"], indirect=True)
def test_requester_and_confirmer_reach_the_render_input(flow):
    flow.ask(requested_by="sample-dev", username="sample-dev")
    result = flow.confirm(confirmed_by="sample-lead", username="sample-lead")
    assert result["intent_confirmed"] is True
    assert result["webhook_info"]["requested_by"] == "sample-dev"
    assert result["webhook_info"]["confirmed_by"] == "sample-lead"
    assert flow.recorded == [("run-2", "sample-dev")]


@pytest.mark.parametrize("flow", ["apply"], indirect=True)
def test_an_intent_without_a_requester_names_only_the_confirmer(flow):
    flow.ask()
    webhook = flow.confirm(confirmed_by="sample-lead", username="sample-lead")["webhook_info"]
    assert "requested_by" not in webhook and webhook["confirmed_by"] == "sample-lead"
    assert flow.recorded == []


@pytest.mark.parametrize("flow", ["apply"], indirect=True)
def test_a_registry_error_does_not_stop_a_confirmed_change(flow, monkeypatch):
    def denied(*_):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "UpdateItem")

    flow.ask(requested_by="sample-dev")
    monkeypatch.setattr(intent_handler, "set_run_requester", denied)
    assert flow.confirm()["webhook_info"]["requested_by"] == "sample-dev"


@pytest.mark.parametrize("login", ["sample_corp", "sample-dev_corp", "sample-app[bot]", "a" * 39])
def test_every_recorded_login_is_named_in_the_comment(monkeypatch, login):
    """A managed user has an underscore in the login. What the webhook records, the comment shows."""
    record = _start(_request(login), monkeypatch)
    assert actors_line(record) == f"Requested by {login}."


@pytest.mark.parametrize("login", ["@team", "x](http://a)", "a\nb", "a`b", "<b>", "_x_", "*x*"])
def test_a_login_cannot_notify_or_add_markup(login):
    assert actors_line({"requested_by": login, "confirmed_by": login}) == ""
