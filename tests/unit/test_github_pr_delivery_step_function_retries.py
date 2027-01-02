# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""openci-tf-github-pr Step Functions retries for safe publication redelivery."""

from __future__ import annotations

import pytest

from src.platform.github.client import GitHubCallError
from tests.helpers.asl_reachability import render_github_pr_delivery_definition

_LAMBDA_SERVICE_ERRORS = frozenset(
    {
        "Lambda.ServiceException",
        "Lambda.AWSLambdaException",
        "Lambda.SdkClientException",
        "Lambda.TooManyRequestsException",
    }
)

_GITHUB_TRANSIENT_FUNCTION_ERRORS = frozenset({"GitHubCallError"})


def _deliver_state() -> dict:
    return render_github_pr_delivery_definition()["States"]["DeliverGithubPR"]


def test_deliver_github_pr_retry_contract_matches_lambda_service_and_github_call():
    deliver = _deliver_state()
    retry = deliver["Retry"]
    assert len(retry) == 1
    block = retry[0]
    assert block["IntervalSeconds"] == 2
    assert block["MaxAttempts"] == 5
    assert block["BackoffRate"] == 2.0
    names = set(block["ErrorEquals"])
    assert _LAMBDA_SERVICE_ERRORS <= names
    assert _GITHUB_TRANSIENT_FUNCTION_ERRORS <= names
    assert "ValueError" not in names
    assert "States.ALL" not in names


def test_deliver_github_pr_invokes_only_saved_publication_replay_path():
    deliver = _deliver_state()
    params = deliver["Parameters"]
    assert params["publish_pending_github_pr"] is True
    assert set(params) == {
        "publish_pending_github_pr",
        "run_id.$",
        "webhook_info.$",
        "settings.$",
        "action.$",
        "notification_target.$",
        "execution_arn.$",
    }
    assert deliver.get("Catch") is None
    assert deliver["End"] is True


def test_github_call_error_is_the_delivery_lambda_surface_error():
    """Render delivery raises GitHubCallError when the client exhausts urllib3 retries."""
    err = GitHubCallError("create comment failed: HTTP 502", status_code=502)
    assert type(err).__name__ == "GitHubCallError"
    assert err.status_code == 502


@pytest.mark.parametrize("status", [429, 502, 503])
def test_github_call_error_models_transient_http_failures(status: int) -> None:
    rate_limited = status == 429
    err = GitHubCallError(
        f"purpose failed: HTTP {status}",
        status_code=status,
        rate_limited=rate_limited,
    )
    assert err.status_code == status
    assert err.rate_limited == rate_limited


def test_delivery_real_client_request_429_surfaces_github_call_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same contract as reviewer probe test_real_client: session.request 429 → GitHubCallError."""
    from requests import Response

    from src.platform.github.client import GitHubClient
    from src.services.render import handler as render
    from tests.helpers.asl_reachability import render_github_pr_delivery_definition
    from tests.unit.test_publication_delivery_regressions import _deliver_event, _setup
    from tests.unit.test_render_publication_defer import _event

    store, _gh, _calls = _setup(monkeypatch)
    defer = {**_event(action="apply", folders=["infra/a"]), "defer_github_publication": True}
    defer["outcomes"][0]["execution_target"] = "lambda"
    render.handler(defer, None)
    client = GitHubClient("fake")
    client._token_login = "bot"
    resp = Response()
    resp.status_code = 429
    resp._content = b"{}"
    monkeypatch.setattr(client.session, "request", lambda *a, **k: resp)
    monkeypatch.setattr(render, "GitHubClient", lambda _: client)
    with pytest.raises(GitHubCallError) as raised:
        render.handler(_deliver_event("apply"), None)
    assert raised.value.status_code == 429
    retry_names = render_github_pr_delivery_definition()["States"]["DeliverGithubPR"]["Retry"][0][
        "ErrorEquals"
    ]
    assert "GitHubCallError" in retry_names
    assert store.delivered == {}


def test_pending_delivery_surfaces_github_call_error_matching_asl_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publication delivery through the real client must raise a Step Functions retriable error."""
    from unittest.mock import patch

    from urllib3.connectionpool import HTTPConnectionPool

    from src.platform.github.client import GitHubClient
    from src.services.render import handler as render
    from tests.unit.test_github_client import _github_response
    from tests.unit.test_publication_delivery_regressions import _deliver_event, _setup
    from tests.unit.test_render_publication_defer import _event

    store, _gh, _calls = _setup(monkeypatch)
    render.handler({**_event(action="plan"), "defer_github_publication": True}, None)
    assert store.pending

    # Listing still uses ``raise_for_status``; only comment writes map 429 to ``GitHubCallError``.
    answers = [
        _github_response(200, b"[]"),
        _github_response(200, b"[]"),
        _github_response(429, b'{"message": "rate limited"}'),
    ]

    def _real_client(_token: str) -> GitHubClient:
        client = GitHubClient("token")
        client._token_login = "openci-bot"
        return client

    monkeypatch.setattr(render, "GitHubClient", _real_client)
    with patch.object(HTTPConnectionPool, "_make_request", side_effect=answers):
        with pytest.raises(GitHubCallError) as raised:
            render.handler(_deliver_event("plan"), None)
    assert raised.value.status_code == 429
    assert raised.value.rate_limited is True
    assert "GitHubCallError" in _deliver_state()["Retry"][0]["ErrorEquals"]
    assert store.delivered == {}