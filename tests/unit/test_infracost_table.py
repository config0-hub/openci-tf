# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for comment bounding with a cost table and stable comment reposts."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.domain.formatters.artifacts import bound_comment, folder_comment
from src.platform.github.client import GitHubClient
from src.services.render import handler as render_handler

_FIXTURES = Path("tests/fixtures/artifacts")
_SAMPLE_JSON = _FIXTURES / "infracost_breakdown.json"
_SAMPLE_TABLE = _FIXTURES / "infracost_table.md"


def _load_sample() -> str:
    if not _SAMPLE_JSON.exists():
        pytest.skip("infracost breakdown fixture unavailable")
    return _SAMPLE_JSON.read_text()


def test_render_repeated_folder_and_summary_delete_and_repost_gets_new_ids(monkeypatch):
    class Session:
        def __init__(self):
            self.store: dict[int, str] = {}
            self.next_id = 5202721251
            self.deleted: list[int] = []

        def post(self, url, json=None):
            cid = self.next_id
            self.next_id += 1
            self.store[cid] = json["body"]
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"id": cid})

        def patch(self, url, json=None):
            raise AssertionError("generated comments must not be PATCHed")

        def delete(self, url):
            cid = int(url.rsplit("/", 1)[-1])
            self.deleted.append(cid)
            del self.store[cid]
            return SimpleNamespace(raise_for_status=lambda: None)

        def get(self, url, params=None):
            page = (params or {}).get("page", 1)
            if page > 1:
                return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [], links={})
            comments = [
                {"id": cid, "body": body, "user": {"login": "openci-bot"}}
                for cid, body in self.store.items()
            ]
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: comments, links={})

    from src.domain.github.comment_object_id import format_comment_object_marker

    session = Session()
    client = GitHubClient("token")
    client.session = session
    client._token_login = "openci-bot"
    repo, pr = "<REPO_ORG>/<REPO_NAME>", 4
    folder_marker = format_comment_object_marker(repo, pr, "plan", "infra/a")
    summary_marker = format_comment_object_marker(repo, pr, "plan", "all")
    folder_id = render_handler._delete_and_repost(
        client, repo, pr, "folder v1", "plan", "infra/a"
    )
    summary_id = render_handler._delete_and_repost(
        client, repo, pr, "summary v1", "plan", "all"
    )
    folder_id_2 = render_handler._delete_and_repost(
        client, repo, pr, "folder v2", "plan", "infra/a"
    )
    summary_id_2 = render_handler._delete_and_repost(
        client, repo, pr, "summary v2", "plan", "all"
    )
    assert folder_id == 5202721251
    assert summary_id == 5202721252
    assert folder_id_2 == 5202721253
    assert summary_id_2 == 5202721254
    assert session.deleted == [folder_id, summary_id]
    assert len(session.store) == 2
    assert session.store[folder_id_2].count(folder_marker) == 1
    assert session.store[summary_id_2].count(summary_marker) == 1


def _assert_balanced_markdown(rendered: str) -> None:
    assert rendered.count("```") % 2 == 0, "unbalanced code fences"
    assert rendered.lower().count("<details>") == rendered.lower().count("</details>"), "unbalanced details tags"


def test_bound_comment_truncation_retains_single_tag_and_cost_totals():
    tag = "#openci-tf:::tag::cost-table"
    table = _SAMPLE_TABLE.read_text()
    body = "## Terraform\n\n### 5 Cost\n```\n" + table + "\n```\n" + ("detail line\n" * 20_000)
    rendered = bound_comment(body, max_chars=8_000, suffix=f"\n\n{tag}")
    assert len(rendered) <= 8_000
    assert rendered.count(tag) == 1
    assert "OVERALL TOTAL" in rendered
    assert "$5.73" in rendered
    assert "truncated" in rendered.lower()
    _assert_balanced_markdown(rendered)


def test_bound_comment_preserves_cost_section_after_huge_plan():
    from src.domain.formatters.artifacts import folder_comment

    tag = "#openci-tf:::tag::folder-infra/a"
    sample = _load_sample()
    artifacts = {
        "init.out": "Terraform has been successfully initialized!",
        "validate.out": "Success! The configuration is valid.",
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n" + ("+ resource aws_instance.probe\n" * 20_000),
        "tfsec.json": '{"results":[]}',
        "tfsec.output": "No problems detected!",
        "infracost.json": sample,
        "infracost.output": _SAMPLE_TABLE.read_text(),
    }
    body = folder_comment("infra/a", {"folder": "infra/a", "succeeded": True, "account_id": "123456789012"}, artifacts)
    rendered = bound_comment(body, max_chars=40_000, suffix=f"\n\n{tag}")
    assert len(rendered) <= 40_000
    assert rendered.count(tag) == 1
    assert "> <summary>Cost" in rendered or "<summary>Cost estimate</summary>" in rendered
    assert "aws_instance.probe" in rendered
    assert "Instance usage (Linux/UNIX, on-demand, t3.nano)" in rendered
    assert "OVERALL TOTAL" in rendered
    assert "$5.73" in rendered
    assert "> Plan output is cut to fit a GitHub comment." in rendered
    assert '{"projects"' not in rendered
    _assert_balanced_markdown(rendered)
    assert "Security ✅" in rendered or "Security: no findings" in rendered


def test_bound_comment_huge_plan_preserves_realistic_folder_comment_order():
    """Regression: adversarial truncation must not orphan fences or details blocks."""
    tag = "#openci-tf:::tag::folder-infra/a"
    tfsec_json = json.dumps(
        {
            "results": [
                {
                    "severity": "HIGH",
                    "rule_description": "S3 bucket encryption disabled",
                    "location": {"filename": "main.tf", "start_line": 12},
                }
            ]
        }
    )
    artifacts = {
        "init.out": "Terraform has been successfully initialized!",
        "validate.out": "Success! The configuration is valid.",
        "tf/plan.out": "Plan: 1 to add, 0 to change, 0 to destroy.\n" + ("+ resource aws_instance.probe\n" * 20_000),
        "tfsec.json": tfsec_json,
        "tfsec.output": "Result #1 HIGH S3 bucket encryption disabled",
        "infracost.json": _load_sample(),
        "infracost.output": _SAMPLE_TABLE.read_text(),
    }
    body = folder_comment("infra/a", {"folder": "infra/a", "succeeded": True, "account_id": "123456789012"}, artifacts)
    rendered = bound_comment(body, max_chars=40_000, suffix=f"\n\n{tag}")
    assert len(rendered) <= 40_000
    assert rendered.count(tag) == 1
    _assert_balanced_markdown(rendered)
    assert "> <summary>Security" in rendered or "<summary>Security findings and cost</summary>" in rendered
    assert "S3 bucket encryption disabled" in rendered
    assert "OVERALL TOTAL" in rendered
    assert "$5.73" in rendered
    assert '{"projects"' not in rendered
    assert '{"results"' not in rendered
