# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The colored plan view, checked on text that the real Terraform and OpenTofu CLIs printed."""
from __future__ import annotations

from pathlib import Path

import pytest

from src.domain.formatters.artifacts import _plan_view
from src.domain.formatters.plan_diff import plan_diff

_FIXTURES = Path("tests/fixtures/plan_text")
_TOOLS = ("terraform", "tofu")
_NO_LIMIT = 1_000_000


def _text(tool: str, name: str) -> str:
    return (_FIXTURES / f"{tool}-{name}.txt").read_text()


def _lines(tool: str, name: str) -> list[str]:
    return plan_diff(_text(tool, name), max_chars=_NO_LIMIT).text.split("\n")


def _gutter(lines: list[str], native: str) -> str:
    """Return the two added characters of the one line that ends with the native text."""
    [found] = [line for line in lines if line[2:] == native]
    return found[:2]


@pytest.mark.parametrize("tool", _TOOLS)
def test_every_line_keeps_its_native_text_after_a_two_character_gutter(tool: str) -> None:
    native = set(_text(tool, "mixed").splitlines())
    for line in _lines(tool, "mixed"):
        assert line == "" or (line[:2] in {"+ ", "- ", "! ", "  "} and line[2:] in native), line


@pytest.mark.parametrize("tool", _TOOLS)
def test_both_replacement_orders_are_shown_as_destructive(tool: str) -> None:
    lines = _lines(tool, "mixed")
    assert _gutter(lines, '+/- resource "terraform_data" "cbd" {') == "- "
    assert _gutter(lines, '-/+ resource "terraform_data" "rep" {') == "- "
    assert _gutter(lines, "  # terraform_data.cbd must be replaced") == "- "
    assert _gutter(lines, "  # terraform_data.rep must be replaced") == "- "


@pytest.mark.parametrize("tool", _TOOLS)
def test_headings_and_fields_take_the_color_of_their_change(tool: str) -> None:
    lines = _lines(tool, "mixed")
    assert _gutter(lines, '  # terraform_data.each["c d"] will be created') == "+ "
    assert _gutter(lines, '  # terraform_data.each["b@x.com"] will be destroyed') == "- "
    assert _gutter(lines, "  # terraform_data.keep will be updated in-place") == "! "
    assert _gutter(lines, '      ~ input  = "one" -> "two"') == "! "


@pytest.mark.parametrize("tool", _TOOLS)
def test_data_reads_and_embedded_file_text_stay_neutral(tool: str) -> None:
    lines = _lines(tool, "mixed")
    assert _gutter(lines, "  # data.terraform_remote_state.x will be read during apply") == "  "
    assert _gutter(lines, '      + backend = "local"') == "  "
    embedded = [line for line in lines if "fake.thing" in line or "9 to destroy" in line]
    assert embedded and all(line.startswith("  ") for line in embedded)


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_heredoc_with_diff_like_content_is_neutral_except_the_sign_of_the_cli(tool: str) -> None:
    text = (
        "Terraform will perform the following actions:\n\n"
        "  # test_file.a will be updated in-place\n"
        '  ~ resource "test_file" "a" {\n'
        "      ~ body = <<-EOT\n"
        "            + looks added\n"
        "            - looks removed\n"
        "          - real old line\n"
        "          + real new line\n"
        "        EOT\n"
        "    }\n\n"
        "Plan: 0 to add, 1 to change, 0 to destroy.\n"
    ).replace("Terraform", "OpenTofu" if tool == "tofu" else "Terraform")
    lines = plan_diff(text, max_chars=_NO_LIMIT).text.split("\n")
    assert _gutter(lines, "            + looks added") == "  "
    assert _gutter(lines, "            - looks removed") == "  "
    assert _gutter(lines, "          - real old line") == "- "
    assert _gutter(lines, "          + real new line") == "+ "


@pytest.mark.parametrize("tool", _TOOLS)
def test_progress_legend_and_local_advice_are_dropped_and_warnings_stay(tool: str) -> None:
    noise = (
        "terraform_data.keep: Refreshing state... [id=abc]\n"
        "data.test.x: Reading...\n"
        "data.test.x: Read complete after 0s [id=abc]\n"
    )
    shown = plan_diff(noise + _text(tool, "forget-and-move"), max_chars=_NO_LIMIT).text
    for text in ("Refreshing", "Reading", "Read complete", "used the selected providers", "To perform exactly"):
        assert text not in shown
    if tool == "terraform":
        assert "Warning: Some objects will no longer be managed by Terraform" in shown


@pytest.mark.parametrize("tool", _TOOLS)
def test_a_short_limit_keeps_totals_and_deletions_and_names_the_rest(tool: str) -> None:
    created = "".join(
        f'  # terraform_data.new[{index}] will be created\n  + resource "terraform_data" "new" {{\n      + id = (known after apply)\n    }}\n\n'
        for index in range(200)
    )
    name = "OpenTofu" if tool == "tofu" else "Terraform"
    text = (
        f"{name} will perform the following actions:\n\n{created}"
        '  # terraform_data.gone will be destroyed\n  - resource "terraform_data" "gone" {\n      - id = "x" -> null\n    }\n\n'
        "Plan: 200 to add, 0 to change, 1 to destroy.\n"
    )
    view = plan_diff(text, max_chars=1_500)
    assert len(view.text) <= 1_500
    assert view.text.startswith("  Plan: 200 to add, 0 to change, 1 to destroy.")
    assert "-   # terraform_data.gone will be destroyed" in view.text
    # Every shown resource is whole, and the shown and the omitted ones add up.
    shown = view.text.count(" will be created")
    assert shown == view.text.count("+ resource") == view.text.count("known after apply")
    assert view.omitted == f"Not shown: {200 - shown} resources ({200 - shown} created)."


def test_one_huge_deletion_is_cut_and_says_so() -> None:
    fields = "".join(f'      - field_{index} = "value" -> null\n' for index in range(500))
    text = (
        "Terraform will perform the following actions:\n\n"
        f'  # test_big.a will be destroyed\n  - resource "test_big" "a" {{\n{fields}    }}\n\n'
        "Plan: 0 to add, 0 to change, 1 to destroy.\n"
    )
    view = plan_diff(text, max_chars=1_000)
    assert len(view.text) <= 1_000
    assert "-   # test_big.a will be destroyed" in view.text
    assert "more lines of this resource not shown" in view.text
    assert "cut short" in view.omitted


@pytest.mark.parametrize("tool", _TOOLS)
def test_secrets_are_masked_before_the_text_is_cut(tool: str) -> None:
    name = "OpenTofu" if tool == "tofu" else "Terraform"
    text = (
        f"{name} will perform the following actions:\n\n"
        "  # test_db.a will be updated in-place\n"
        '  ~ resource "test_db" "a" {\n'
        '      ~ db_password = "sample-old-value" -> "sample-new-value"\n'
        "    }\n\nPlan: 0 to add, 1 to change, 0 to destroy.\n"
    )
    for limit in (_NO_LIMIT, 300, 120):
        shown = _plan_view(text, max_chars=limit).text
        assert "sample-old-value" not in shown and "sample-new-value" not in shown
