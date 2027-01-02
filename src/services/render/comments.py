# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub comment lifecycle helpers for render."""

from __future__ import annotations

import re
from functools import partial
from typing import Any, Callable, NamedTuple

import requests

from src.domain.formatters.artifacts import (
    PENDING_MARK,
    RUN_DETAILS_OPEN,
    answer_skipped_folders,
    bound_comment,
    metadata_section,
    only_answered_skips,
    prominent_command_header,
    run_details,
    split_run_details,
    status_comment_marker_prefix,
)
from src.domain.formatters.outcome_text import actors_line, inline_code
from src.domain.github.comment_object_id import (
    body_has_legacy_opaque_tag,
    body_has_status_comment_marker_prefix,
    body_has_trailing_managed_marker,
    comment_type_for_action,
    find_read_run_marker,
    find_trailing_comment_object_marker,
    folder_value_for_comment,
    format_comment_object_marker,
    hidden_line,
    legacy_folder_suffix,
    legacy_opaque_tag,
    legacy_summary_suffix,
)
from src.platform.github.client import GitHubClient, comment_url, find_bot_comments
from src.platform.github.command_comment_cleanup import delete_acknowledged_command_comment


def _uses_github_pr(event: dict[str, Any]) -> bool:
    webhook = event["webhook_info"]
    notification = (
        event.get("notification_target") or webhook.get("notification_target") or {}
    )
    if isinstance(notification, dict) and notification.get("type") == "registry":
        return False
    return isinstance(webhook.get("pr_number"), int)


def _command_context_from_event(
    event: dict[str, Any],
    run_id: str | None = None,
    *,
    comments_removed: bool = False,
    account_id: str | None = None,
    source_plan_run_id: str | None = None,
    include_account: bool = True,
    include_source_plan_run_id: bool = True,
) -> str:
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return ""
    action = str(event.get("action") or webhook.get("action") or "plan")
    if action == "report":
        return ""
    folders = event.get("folders")
    folder_list = list(folders) if isinstance(folders, list) else []
    all_flag = bool(event.get("all_flag"))
    affected_flag = bool(event.get("affected_flag"))
    comment_id = webhook.get("comment_id")
    comment_link = None
    pr_number = webhook.get("pr_number")
    repo_name = webhook.get("repo_name")
    if isinstance(comment_id, int) and isinstance(pr_number, int) and isinstance(repo_name, str):
        comment_link = comment_url(repo_name, pr_number, comment_id)
    resolved_run_id = run_id
    if not resolved_run_id:
        raw_run_id = event.get("run_id")
        resolved_run_id = raw_run_id if isinstance(raw_run_id, str) and raw_run_id else None
    commit_hash = webhook.get("commit_hash")
    requested_comment_body = event.get("requested_comment_body")
    if action in {"apply", "destroy"} and isinstance(requested_comment_body, str):
        requested_comment_id = event.get("requested_comment_id")
        requested_link = None
        if (
            isinstance(requested_comment_id, int)
            and isinstance(pr_number, int)
            and isinstance(repo_name, str)
        ):
            requested_link = comment_url(repo_name, pr_number, requested_comment_id)
        confirmation_body = (
            webhook.get("comment_body") if isinstance(webhook.get("comment_body"), str) else None
        )
        return metadata_section(
            action=action,
            requested_comment_body=requested_comment_body,
            requested_comment_link=requested_link,
            confirmation_comment_body=confirmation_body,
            confirmation_comment_link=comment_link,
            run_id=resolved_run_id,
            commit_hash=commit_hash if isinstance(commit_hash, str) else None,
            comments_removed=comments_removed,
            account_id=account_id,
            source_plan_run_id=source_plan_run_id,
            include_account=include_account,
            include_source_plan_run_id=include_source_plan_run_id,
        )
    return metadata_section(
        action=action,
        folders=folder_list,
        all_flag=all_flag,
        affected_flag=affected_flag,
        comment_body=webhook.get("comment_body") if isinstance(webhook.get("comment_body"), str) else None,
        comment_link=comment_link,
        run_id=resolved_run_id,
        commit_hash=commit_hash if isinstance(commit_hash, str) else None,
        comments_removed=comments_removed,
        pipeline=webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None,
        pipeline_step=webhook.get("pipeline_step_index")
        if isinstance(webhook.get("pipeline_step_index"), int)
        else None,
        account_id=account_id,
        source_plan_run_id=source_plan_run_id,
        include_account=include_account,
        include_source_plan_run_id=include_source_plan_run_id,
    )


_SKIP_LIST_BUSY_ADVICE = "Skipped folders have no result"
_OPEN_SKIP_LIST_ADVICE = "The other skipped folders have no result"


def strip_shared_skip_list_busy_advice(summary_body: str) -> str:
    """Drop retry lines from a shared skip list before the command header names the command once."""
    visible, opening, details = summary_body.partition(RUN_DETAILS_OPEN)
    parts = [
        part
        for part in visible.split("\n\n")
        if not part.startswith((_SKIP_LIST_BUSY_ADVICE, _OPEN_SKIP_LIST_ADVICE))
    ]
    return "\n\n".join(part for part in parts if part) + opening + details


def attach_unmerged_warning_in_details(body: str, warning: str) -> str:
    """Keep earlier apply facts inside the closing disclosure, not above the plan table."""
    if not warning.strip():
        return body
    visible, lines = split_run_details(body)
    plain = "\n".join(line.lstrip("> ").rstrip() for line in warning.splitlines() if line.strip())
    nested = (
        "<details>\n<summary>Earlier pull request on this state</summary>\n\n"
        f"{plain.rstrip()}\n\n</details>"
    )
    return "\n\n".join(part for part in (visible, run_details(lines, nested)) if part)


def _with_command_context(
    event: dict[str, Any],
    body: str,
    run_id: str | None = None,
    *,
    comments_removed: bool = False,
    account_id: str | None = None,
    source_plan_run_id: str | None = None,
    include_account: bool = True,
    include_source_plan_run_id: bool = True,
    include_metadata: bool = True,
) -> str:
    if not _uses_github_pr(event):
        return body
    webhook = event.get("webhook_info")
    if not isinstance(webhook, dict):
        return body
    action = str(event.get("action") or webhook.get("action") or "plan")
    if action == "report":
        return body
    folders = event.get("folders")
    folder_list = list(folders) if isinstance(folders, list) else []
    commit_hash = webhook.get("commit_hash")
    header = prominent_command_header(
        action=action,
        folders=folder_list,
        all_flag=bool(event.get("all_flag")),
        affected_flag=bool(event.get("affected_flag")),
        comment_body=webhook.get("comment_body") if isinstance(webhook.get("comment_body"), str) else None,
        pipeline=webhook.get("pipeline") if isinstance(webhook.get("pipeline"), str) else None,
        pipeline_step=webhook.get("pipeline_step_index")
        if isinstance(webhook.get("pipeline_step_index"), int)
        else None,
        requested_comment_body=event.get("requested_comment_body")
        if isinstance(event.get("requested_comment_body"), str)
        else None,
        commit_hash=commit_hash if isinstance(commit_hash, str) else None,
        actors=actors_line(webhook),
    )
    # The result comes first. Links, files and run ids share the one closing disclosure.
    visible, details = split_run_details(body)
    metadata = ""
    if include_metadata:
        metadata = _command_context_from_event(
            event,
            run_id=run_id,
            comments_removed=comments_removed,
            account_id=account_id,
            source_plan_run_id=source_plan_run_id,
            include_account=include_account,
            include_source_plan_run_id=include_source_plan_run_id,
        )
        if details and metadata:
            _, metadata_lines = split_run_details(metadata)
            metadata = run_details(details, metadata_lines)
    parts = [visible, header, metadata or run_details(details)]
    return "\n\n".join(part for part in parts if part)


def _bot_authored_comment_ids(
    client: GitHubClient,
    repo: str,
    pr: int,
    *rules: tuple[str, Callable[[str], bool]],
) -> list[int]:
    # Some test fakes only post and delete. There is no bot login to look for.
    if not callable(getattr(client, "token_login", None)):
        return []
    return [comment["id"] for comment in find_bot_comments(client, repo, pr, *rules)]


_READ_FAILURE = "pipeline-failure"
# Releases before the per-run slot put apply and destroy failures in the shared one.
_MUTATION_COMMAND_LINE = re.compile(r"^\*\*Requested command:\*\* ", re.MULTILINE)


def _delete_and_repost_unmanaged(client: GitHubClient, repo: str, pr: int, body: str) -> int:
    """Post why a read-only run stopped, in place of what an earlier one posted."""
    tag = legacy_opaque_tag(repo, pr, _READ_FAILURE)

    def is_replaced(old: str) -> bool:
        return body_has_legacy_opaque_tag(old, tag) and not _MUTATION_COMMAND_LINE.search(old)

    for comment_id in _bot_authored_comment_ids(client, repo, pr, (tag, is_replaced)):
        client.delete_comment(repo, comment_id)
    return client.create_comment(repo, pr, bound_comment(body, suffix=f"\n\n{hidden_line(f'#{tag}')}"))


def _managed_comment_marker(
    repo: str,
    pr: int,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
) -> str:
    comment_type = comment_type_for_action(action, report_all=report_all)
    folder_value = folder_value_for_comment(
        comment_type, folder if not report_all else "all"
    )
    return format_comment_object_marker(repo, pr, comment_type, folder_value)


def _legacy_suffix_for_managed_comment(
    action: str, folder: str, *, report_all: bool = False
) -> str:
    if report_all:
        return legacy_summary_suffix()
    return legacy_folder_suffix(folder)


# A destroy and its preview share a marker. This is the first line of the pipeline result,
# in this release and in the one before it.
_PIPELINE_DESTROY_RESULT = re.compile(
    r"^(?:## Pipeline destroy `|> \*\*Pipeline destroy · checkpoint )", re.MULTILINE
)


def _delete_managed_comment(
    client: GitHubClient,
    repo: str,
    pr: int,
    marker: str,
    *,
    legacy_suffix: str,
    preview: bool = False,
) -> None:
    """Delete what the next comment replaces. A destroy preview never replaces a pipeline result."""
    legacy_tag = legacy_opaque_tag(repo, pr, legacy_suffix)

    def is_replaced(body: str) -> bool:
        kept = preview and _PIPELINE_DESTROY_RESULT.search(body)
        return body_has_trailing_managed_marker(body, marker) and not kept

    for comment_id in _bot_authored_comment_ids(
        client,
        repo,
        pr,
        (legacy_tag, lambda body: body_has_legacy_opaque_tag(body, legacy_tag)),
        (marker, is_replaced),
    ):
        client.delete_comment(repo, comment_id)


def _delete_and_repost(
    client: GitHubClient,
    repo: str,
    pr: int,
    body: str,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
    emit_marker: bool = True,
    evidence: str = "",
) -> int:
    """Replace the managed comment. ``evidence`` is the hidden line that names the run and its commit."""
    marker = _managed_comment_marker(repo, pr, action, folder, report_all=report_all)
    _delete_managed_comment(
        client,
        repo,
        pr,
        marker,
        legacy_suffix=_legacy_suffix_for_managed_comment(
            action, folder, report_all=report_all
        ),
        preview=action == "plan_destroy",
    )
    hidden = [line for line in (evidence, hidden_line(marker)) if line]
    suffix = "\n\n" + "\n".join(hidden) if emit_marker else ""
    return client.create_comment(repo, pr, bound_comment(body, suffix=suffix))


def _delete_generated_comment(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folder: str,
    *,
    report_all: bool = False,
) -> None:
    marker = _managed_comment_marker(repo, pr, action, folder, report_all=report_all)
    _delete_managed_comment(
        client,
        repo,
        pr,
        marker,
        legacy_suffix=_legacy_suffix_for_managed_comment(
            action, folder, report_all=report_all
        ),
        preview=action == "plan_destroy",
    )


def _delete_shared_aggregate(client: GitHubClient, repo: str, pr: int, action: str, comment_id: int | None) -> None:
    """Delete the one comment that an older release kept for all steps of a pipeline.

    The comment of the current step has the same rows. A comment of this release names its run and stays.
    """
    if comment_id is None or not client.owns_comment(repo, comment_id):
        return
    if _has_marker(_managed_comment_marker(repo, pr, action, "all"), client.get_comment_body(repo, comment_id) or ""):
        delete_acknowledged_command_comment(client, repo, comment_id)


# No discovered folder starts with "./", so these never name the comment of a real folder.
SKIPPED_LIST = "./skipped"


def _skip_notice_key(folder: str) -> str:
    return f"{SKIPPED_LIST}/{folder}"


def _run_list_key(run_id: str | None) -> str:
    """Keep the progress list of a run that skipped a folder apart from the list of the owning run."""
    return f"./run/{run_id}"


def _delete_skip_notices(client: GitHubClient, repo: str, pr: int, action: str, folders: list[str]) -> None:
    """Remove what an earlier run said about folders that this run now holds."""
    markers = [
        _managed_comment_marker(repo, pr, action, key)
        for key in (SKIPPED_LIST, *(_skip_notice_key(folder) for folder in folders))
    ]
    rules = [(marker, partial(_has_marker, marker)) for marker in markers]
    for comment_id in _bot_authored_comment_ids(client, repo, pr, *rules):
        delete_acknowledged_command_comment(client, repo, comment_id)


_PIPELINE_PREVIEW_TABLE = "| Step | Folder | Result |"
_PIPELINE_PREVIEW_ROW = re.compile(
    r"^\| \d+/\d+ \| `(?P<folder>[^`]+)` \| (?P<result>[^|\n]+?) \|",
    re.MULTILINE,
)
def _pipeline_preview_answered(folder: str, body: str) -> bool:
    """Return whether a pipeline plan preview comment records a result for ``folder``."""
    for match in _PIPELINE_PREVIEW_ROW.finditer(body):
        if match.group("folder") != folder:
            continue
        if match.group("result").strip() != "❔ no result recorded":
            return True
    escaped = re.escape(inline_code(folder))
    legacy = rf"^- Step \d+/\d+ · \S+ {escaped}: (?!no result recorded$)"
    return re.search(legacy, body, re.MULTILINE) is not None


def _folders_answered_since(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folders: dict[str, str],
    commit_hash: str,
    *,
    run_id: str,
    command_comment_id: int | None,
    holders: dict[str, str],
    skip_answer_started_id: int | None = None,
) -> list[str]:
    """Return the skipped folders whose result another run posted while this run was going.

    ``folders`` maps each folder to the key of its comment. Only a finished result of the same action and
    the same full commit counts, and only one that is newer than the command of this run, or than its
    progress list when it has no command. GitHub numbers comments in the order they are posted.

    ``holders`` maps each folder to the run that held it. That run can post its result after this run was
    refused the folder and before this run posts its first comment, so its result counts at any place. A
    command that is newer than the result asks for another one, so there the order still decides.
    """
    if not folders or not callable(getattr(client, "token_login", None)):
        return []
    commit = commit_hash.lower()
    progress = _managed_comment_marker(repo, pr, action, _run_list_key(run_id))
    whole_run = _managed_comment_marker(repo, pr, action, "all")
    results = {folder: _managed_comment_marker(repo, pr, action, key) for folder, key in folders.items()}

    def answers(folder: str, body: str) -> bool:
        if _has_marker(results[folder], body):
            return True
        if not _has_marker(whole_run, body):
            return False
        return _pipeline_preview_answered(folder, body)

    rules = [
        (marker, lambda body, marker=marker: _has_marker(marker, body))
        for marker in (progress, whole_run, *results.values())
    ]
    found = find_bot_comments(client, repo, pr, *rules)
    started = (
        skip_answer_started_id
        if skip_answer_started_id is not None
        else (
            command_comment_id
            or next((item["id"] for item in found if _has_marker(progress, item["body"])), None)
        )
    )
    # A progress comment names no commit, so only finished results are left here.
    finished = [(item, run) for item in found if (run := find_read_run_marker(item["body"])) and run["commit"] == commit]

    def counts(folder: str, comment_id: int, run: str) -> bool:
        if started is not None and comment_id > started:
            return True
        return command_comment_id is None and holders.get(folder) == run

    return [
        folder for folder in folders
        if any(counts(folder, item["id"], run["run_id"]) and answers(folder, item["body"]) for item, run in finished)
    ]


def _folder_collapse_block(body: str, *, action: str, folder: str) -> str | None:
    label = "Drift" if action == "drift" else "Plan"
    summary = body.find(f"<summary>{folder} · {label} ")
    if summary < 0:
        return None
    start = body.rfind("<details>", 0, summary)
    if start < 0:
        return None
    depth = 0
    index = start
    while index < len(body):
        if body.startswith("<details>", index):
            depth += 1
            index += len("<details>")
            continue
        if body.startswith("</details>", index):
            depth -= 1
            index += len("</details>")
            if depth == 0:
                return body[start:index]
            continue
        index += 1
    return None


def _plan_cell_from_result_body(body: str, *, action: str, folder: str) -> str | None:
    """Read the Plan or Drift column from a verified folder result comment."""
    folder_ref = inline_code(folder)
    if action == "drift":
        if f"### ❌ Drift check failed for {folder_ref}" in body:
            return "❌ failed"
        if f"### ⚠️ Drift found in {folder_ref}" in body:
            return "❌ drift"
        if f"No drift in {folder_ref}" in body:
            return "✅ clean"
        if block := _folder_collapse_block(body, action=action, folder=folder):
            if "<summary>Drift ❌" in block:
                return "❌ drift"
            if "<summary>Drift ✅" in block:
                return "✅ clean"
    elif f"### ❌ Plan failed for {folder_ref}" in body:
        return "❌ failed"
    elif f"No changes in {folder_ref}" in body or f"No resource changes in {folder_ref}" in body:
        return "✅ +0 ~0 -0"
    else:
        match = re.search(
            r"### [^\n]*" + re.escape(folder_ref) + r"[^\n]*: (?P<words>[^\n]+)",
            body,
        )
        if match:
            words = match.group("words")
            add = re.search(r"(\d+) to add", words)
            change = re.search(r"(\d+) to change", words)
            destroy = re.search(r"(\d+) to destroy", words)
            if add and change and destroy:
                return f"✅ +{add.group(1)} ~{change.group(1)} -{destroy.group(1)}"
    label = "Drift" if action == "drift" else "Plan"
    pattern = re.compile(
        rf"<summary>{re.escape(folder)} · {label} (?P<cell>.+?) · Setup ",
        re.DOTALL,
    )
    if match := pattern.search(body):
        return match.group("cell").strip()
    return None


class _VerifiedTableCells(NamedTuple):
    setup: str
    plan: str
    security: str
    cost: str


def _verified_table_cells_from_result_body(
    body: str, *, action: str, folder: str
) -> _VerifiedTableCells | None:
    """Read Setup, Plan, Security, and Cost cells from a verified folder result comment."""
    label = "Drift" if action == "drift" else "Plan"
    pattern = re.compile(
        rf"<summary>{re.escape(folder)} · {label} (?P<plan>.+?) · Setup (?P<setup>.+?) · "
        rf"Security (?P<security>.+?) · Cost (?P<cost>.+?)</summary>",
        re.DOTALL,
    )
    if match := pattern.search(body):
        return _VerifiedTableCells(
            match.group("setup").strip(),
            match.group("plan").strip(),
            match.group("security").strip(),
            match.group("cost").strip(),
        )
    plan = _plan_cell_from_result_body(body, action=action, folder=folder)
    if plan is None or plan == "⏭️ blocked":
        return None
    return None


def _verified_table_cell_rank(cell: str) -> int:
    if cell == "❌ failed" or cell == "❌ drift":
        return 5
    if cell.startswith("✅"):
        return 4
    if cell == "❔":
        return 3
    if cell == "⏭️ blocked":
        return 0
    return 2


def _summary_table_row_names_folder(line: str, folder: str) -> bool:
    if not line.startswith("|") or "| Folder |" in line or line.startswith("|--------"):
        return False
    parts = line.split("|")
    if len(parts) < 3:
        return False
    return f"`{folder}`" in parts[1]


def _summary_table_row_plan_cell(line: str) -> str | None:
    parts = [part.strip() for part in line.split("|")]
    if len(parts) < 5:
        return None
    return parts[3]


def _verified_plan_cell_for_folder(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folder: str,
    commit_hash: str,
) -> str | None:
    cells, _comment_id = _verified_folder_result_for_table(
        client, repo, pr, action, folder, commit_hash
    )
    return cells.plan if cells is not None else None


def _skip_answer_started_comment_id(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    skip_run_id: str,
    command_comment_id: int | None,
) -> int | None:
    if command_comment_id is not None:
        return command_comment_id
    if not skip_run_id:
        return None
    progress = _managed_comment_marker(repo, pr, action, _run_list_key(skip_run_id))

    def matches(body: str) -> bool:
        return _has_marker(progress, body)

    for item in find_bot_comments(client, repo, pr, (progress, matches)):
        return int(item["id"])
    return None


def _result_eligible_for_skip_answer(
    folder: str,
    comment_id: int,
    result_run_id: str,
    *,
    skip_run_id: str,
    started: int | None,
    command_comment_id: int | None,
    holders: dict[str, str],
) -> bool:
    if skip_run_id and result_run_id == skip_run_id:
        return True
    if started is not None and comment_id > started:
        return True
    return command_comment_id is None and holders.get(folder) == result_run_id


def _verified_folder_result_for_table(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folder: str,
    commit_hash: str,
    *,
    skip_run_id: str = "",
    command_comment_id: int | None = None,
    holders: dict[str, str] | None = None,
    skip_answer_started_id: int | None = None,
) -> tuple[_VerifiedTableCells | None, int | None]:
    marker = _managed_comment_marker(repo, pr, action, folder)
    commit = commit_hash.lower()
    holder_map = holders or {}
    started: int | None = None
    if skip_run_id:
        started = (
            skip_answer_started_id
            if skip_answer_started_id is not None
            else _skip_answer_started_comment_id(
                client, repo, pr, action, skip_run_id, command_comment_id
            )
        )

    def matches(body: str) -> bool:
        run = find_read_run_marker(body)
        return run is not None and run["commit"] == commit and _has_marker(marker, body)

    best_cells: _VerifiedTableCells | None = None
    best_id: int | None = None
    best_rank = -1
    for comment in find_bot_comments(client, repo, pr, (marker, matches)):
        run = find_read_run_marker(comment["body"])
        if run is None:
            continue
        if skip_run_id and not _result_eligible_for_skip_answer(
            folder,
            int(comment["id"]),
            run["run_id"],
            skip_run_id=skip_run_id,
            started=started,
            command_comment_id=command_comment_id,
            holders=holder_map,
        ):
            continue
        cells = _verified_table_cells_from_result_body(comment["body"], action=action, folder=folder)
        if cells is None:
            continue
        rank = _verified_table_cell_rank(cells.plan)
        if rank > best_rank:
            best_cells = cells
            best_id = int(comment["id"])
            best_rank = rank
    return best_cells, best_id


_SUMMARY_HEADING_NAMES = {
    "plan": "Plan",
    "plan_destroy": "Destroy plan",
    "drift": "Drift check",
    "report": "Report",
}


def _table_data_plan_cells(visible: str) -> list[str]:
    cells: list[str] = []
    for line in visible.splitlines():
        if not line.startswith("|") or line.startswith("|--------") or "| Folder |" in line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) >= 5:
            cells.append(parts[3])
    return cells


def _plan_cell_shows_changes(cell: str) -> bool:
    match = re.search(r"\+(\d+) ~(\d+) -(\d+)", cell.strip())
    if not match:
        return False
    return any(int(match.group(index)) > 0 for index in range(1, 4))


def _summary_heading_from_table(visible: str, action: str) -> str | None:
    cells = _table_data_plan_cells(visible)
    if not cells:
        return None
    drift = action == "drift"
    name = _SUMMARY_HEADING_NAMES.get(action, "Plan")
    failed = sum(cell == "❌ failed" for cell in cells)
    unknown = sum(cell == "❔" for cell in cells)
    skipped = sum(cell.startswith("⏭️") for cell in cells)
    if drift:
        with_drift = sum("❌ drift" in cell for cell in cells)
        without_drift = sum("✅ clean" in cell for cell in cells)
        count_parts = (
            (failed, "failed"),
            (unknown, "unknown"),
            (skipped, "skipped"),
            (with_drift, "with drift"),
            (without_drift, "without drift"),
        )
    else:
        with_changes = sum(_plan_cell_shows_changes(cell) for cell in cells)
        unchanged = sum(re.fullmatch(r"✅ \+0 ~0 -0", cell.strip()) is not None for cell in cells)
        destructive = sum(
            _plan_cell_shows_changes(cell)
            and re.search(r"-(\d+)", cell) is not None
            and int(re.search(r"-(\d+)", cell).group(1)) > 0
            for cell in cells
        )
        other_changes = max(0, with_changes - destructive)
        count_parts = (
            (failed, "failed"),
            (unknown, "unknown"),
            (skipped, "skipped"),
            (destructive, "with deletions or replacements"),
            (other_changes, "with other changes"),
            (unchanged, "unchanged"),
        )
    words = ", ".join(f"{count} {label}" for count, label in count_parts if count)
    folders = f"{len(cells)} folder{'' if len(cells) == 1 else 's'}"
    return f"## {name} of {folders}: {words}"


def _replace_summary_heading_line(visible: str, action: str) -> str:
    heading = _summary_heading_from_table(visible, action)
    if heading is None:
        return visible
    lines: list[str] = []
    replaced = False
    for line in visible.splitlines():
        if not replaced and line.startswith("## ") and " of " in line and " folder" in line:
            lines.append(heading)
            replaced = True
        else:
            lines.append(line)
    return "\n".join(lines)


def _replace_folder_row_link(line: str, folder: str, repo: str, pr: int, comment_id: int) -> str:
    url = comment_url(repo, pr, comment_id)
    pattern = rf"(\[`{re.escape(folder)}`\]\()[^)]+(\))"
    if re.search(pattern, line):
        return re.sub(pattern, rf"\1{url}\2", line, count=1)
    plain = f"`{folder}`"
    if plain in line:
        return line.replace(plain, f"[`{folder}`]({url})", 1)
    return line


def _balanced_details_span(body: str, start: int) -> tuple[int, int] | None:
    if start < 0 or not body.startswith("<details>", start):
        return None
    depth = 0
    index = start
    while index < len(body):
        if body.startswith("<details>", index):
            depth += 1
            index += len("<details>")
            continue
        if body.startswith("</details>", index):
            depth -= 1
            index += len("</details>")
            if depth == 0:
                return start, index
            continue
        index += 1
    return None


def _prune_answered_folder_detail_blocks(visible: str, folders: list[str]) -> str:
    """Drop top-level blocked folder previews after verified holder results updated the table."""
    folder_set = set(folders)
    pieces: list[str] = []
    index = 0
    depth = 0
    length = len(visible)
    while index < length:
        if visible.startswith("<details>", index):
            if depth == 0:
                span = _balanced_details_span(visible, index)
                if span is None:
                    pieces.append(visible[index:])
                    break
                start, end = span
                block = visible[start:end]
                drop = False
                first_line = block.split("\n", 2)[1] if "\n" in block else block
                for folder in folder_set:
                    if f"<summary>{folder} ·" in first_line and "⏭️ blocked" in first_line:
                        drop = True
                        break
                if not drop:
                    pieces.append(block)
                index = end
                continue
            depth += 1
            index += len("<details>")
            continue
        if visible.startswith("</details>", index):
            depth -= 1
            index += len("</details>")
            continue
        if depth == 0:
            next_details = visible.find("<details>", index)
            if next_details < 0:
                pieces.append(visible[index:])
                break
            pieces.append(visible[index:next_details])
            index = next_details
            continue
        index += 1
    return re.sub(r"\n{3,}", "\n\n", "".join(pieces).strip())


def _skip_table_has_blocked_row(visible: str) -> bool:
    return any(
        line.startswith("|") and "⏭️ blocked" in line
        for line in visible.splitlines()
        if "| Folder |" not in line and not line.startswith("|--------")
    )


def _row_linked_holder_run_id(
    client: GitHubClient, repo: str, line: str, *, commit: str
) -> str | None:
    match = re.search(r"issuecomment-(\d+)", line)
    if not match or not callable(getattr(client, "get_comment_body", None)):
        return None
    body = client.get_comment_body(repo, int(match.group(1)))
    if not body:
        return None
    run = find_read_run_marker(body)
    if run is not None and run["commit"] == commit:
        return run["run_id"]
    return None


def _skip_table_still_owned_by_skip_run(
    client: GitHubClient,
    repo: str,
    visible: str,
    *,
    skip_run_id: str,
    commit: str,
) -> bool:
    """True when a table row links to a folder result posted by the skip list's own run."""
    for line in visible.splitlines():
        if not line.startswith("|") or "| Folder |" in line or line.startswith("|--------"):
            continue
        holder_run = _row_linked_holder_run_id(client, repo, line, commit=commit)
        if holder_run == skip_run_id:
            return True
    return False


def _skip_table_should_retire_entire_comment(
    client: GitHubClient,
    repo: str,
    body: str,
    *,
    commit: str,
) -> bool:
    """Drop the shared skip summary when every row is answered and none belong to this run."""
    visible = body.partition(RUN_DETAILS_OPEN)[0]
    if "| Folder |" not in visible:
        return False
    if _skip_table_has_blocked_row(visible):
        return False
    skip_run = find_read_run_marker(body)
    if skip_run is None:
        return False
    return not _skip_table_still_owned_by_skip_run(
        client, repo, visible, skip_run_id=skip_run["run_id"], commit=commit
    )


def _strip_skip_table_stale_advice(visible: str) -> str:
    parts = [
        part
        for part in visible.split("\n\n")
        if not part.startswith((_SKIP_LIST_BUSY_ADVICE, _OPEN_SKIP_LIST_ADVICE))
    ]
    return "\n\n".join(part for part in parts if part)


def _answer_skipped_table_body(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    body: str,
    folders: list[str],
    commit_hash: str,
    *,
    skip_run_id: str = "",
    command_comment_id: int | None = None,
    holders: dict[str, str] | None = None,
    skip_answer_started_id: int | None = None,
) -> str:
    """Replace blocked cells in a shared skip summary table from verified folder results."""
    visible, sep, rest = body.partition(RUN_DETAILS_OPEN)
    if "| Folder |" not in visible:
        return body
    verified = {
        folder: _verified_folder_result_for_table(
            client,
            repo,
            pr,
            action,
            folder,
            commit_hash,
            skip_run_id=skip_run_id,
            command_comment_id=command_comment_id,
            holders=holders,
            skip_answer_started_id=skip_answer_started_id,
        )
        for folder in folders
    }
    if not any(verified.get(folder, (None, None))[0] for folder in folders):
        return body
    changed = False
    out_lines: list[str] = []
    details_depth = 0
    for line in visible.splitlines():
        details_depth += line.count("<details>")
        details_depth -= line.count("</details>")
        if details_depth == 0 and line.startswith("|"):
            for folder in folders:
                cells, comment_id = verified.get(folder, (None, None))
                if cells is None:
                    continue
                if not _summary_table_row_names_folder(line, folder):
                    continue
                parts = [part.strip() for part in line.split("|")]
                if len(parts) < 6:
                    continue
                current = _summary_table_row_plan_cell(line)
                row_same = (
                    current == cells.plan
                    and parts[2] == cells.setup
                    and parts[4] == cells.security
                    and parts[5] == cells.cost
                )
                if row_same:
                    break
                rebuilt = line.split("|")
                if len(rebuilt) >= 6:
                    rebuilt[2] = f" {cells.setup} "
                    rebuilt[3] = f" {cells.plan} "
                    rebuilt[4] = f" {cells.security} "
                    rebuilt[5] = f" {cells.cost} "
                    line = "|".join(rebuilt)
                    if comment_id is not None:
                        line = _replace_folder_row_link(line, folder, repo, pr, comment_id)
                    changed = True
                break
        out_lines.append(line)
    if not changed:
        return body
    visible_out = "\n".join(out_lines)
    visible_out = _replace_summary_heading_line(visible_out, action)
    visible_out = _strip_skip_table_stale_advice(visible_out)
    answered_folders = [folder for folder in folders if verified.get(folder, (None, None))[0]]
    visible_out = _prune_answered_folder_detail_blocks(visible_out, answered_folders)
    return visible_out + sep + rest


def _shared_skip_summary_has_table(body: str) -> bool:
    """True when the shared skip comment carries the multi-folder results table."""
    return "| Folder |" in body.partition(RUN_DETAILS_OPEN)[0]


def _retire_answered_skip_notices(
    client: GitHubClient,
    repo: str,
    pr: int,
    action: str,
    folders: list[str],
    commit_hash: str,
    *,
    skip_run_id: str = "",
    command_comment_id: int | None = None,
    holders: dict[str, str] | None = None,
    skip_answer_started_id: int | None = None,
) -> None:
    """Remove what runs said about skipping these folders, now that the results of the folders are posted.

    The run that posts a result calls this, and so does a run that skipped the folder and ends later. Each
    posts first and looks after that, so one of the two always sees the other. A notice about another
    commit stays, because that commit has no result yet. Commits are compared in full. A notice that does
    not name its full commit stays too, and so does a list that says more than the skips.
    """
    notices = [_managed_comment_marker(repo, pr, action, _skip_notice_key(folder)) for folder in folders]
    shared = _managed_comment_marker(repo, pr, action, SKIPPED_LIST)
    commit = commit_hash.lower()

    def is_answered(marker: str, body: str) -> bool:
        run = find_read_run_marker(body)
        return run is not None and run["commit"] == commit and _has_marker(marker, body)

    if not callable(getattr(client, "token_login", None)):
        return
    rules = [(marker, partial(is_answered, marker)) for marker in (*notices, shared)]
    for comment in find_bot_comments(client, repo, pr, *rules):
        body = comment["body"]
        if _has_marker(shared, body):
            settled = answer_skipped_folders(body, folders)
            if settled == body:
                settled = _answer_skipped_table_body(
                    client,
                    repo,
                    pr,
                    action,
                    body,
                    folders,
                    commit_hash,
                    skip_run_id=skip_run_id,
                    command_comment_id=command_comment_id,
                    holders=holders,
                    skip_answer_started_id=skip_answer_started_id,
                )
            if settled == body:
                continue
            if _shared_skip_summary_has_table(body) or _shared_skip_summary_has_table(settled):
                if _skip_table_should_retire_entire_comment(
                    client, repo, settled, commit=commit
                ):
                    delete_acknowledged_command_comment(client, repo, comment["id"])
                else:
                    _update_if_there(client, repo, comment["id"], settled)
                continue
            if not only_answered_skips(settled):
                _update_if_there(client, repo, comment["id"], settled)
                continue
        delete_acknowledged_command_comment(client, repo, comment["id"])


def _update_if_there(client: GitHubClient, repo: str, comment_id: int, body: str) -> None:
    """Edit a comment that another run may delete at the same time."""
    try:
        client.update_comment(repo, comment_id, body)
    except requests.HTTPError as error:
        if error.response is None or error.response.status_code != 404:
            raise


def _has_marker(marker: str, body: str) -> bool:
    return body_has_trailing_managed_marker(body, marker)


def _delete_pending_comments(client: GitHubClient, repo: str, pr: int, run_id: str) -> None:
    """Delete the progress comments this run leaves behind when it stops before its results."""

    def is_pending(body: str) -> bool:
        first = body.lstrip().split("\n", 1)[0].removeprefix("## ")
        marker = find_trailing_comment_object_marker(body)
        return (
            marker is not None
            and (first.startswith(PENDING_MARK) or marker["folder"] == _run_list_key(run_id))
            and marker["repo_name"] == repo
            and marker["pr_number"] == str(pr)
        )

    # The run is the key. A report and an automatic plan do not name their folders.
    for comment_id in _bot_authored_comment_ids(client, repo, pr, (f"`{run_id}`", is_pending)):
        delete_acknowledged_command_comment(client, repo, comment_id)


def _delete_transient_status_comment(
    client: GitHubClient, repo: str, pr: int, run_id: str
) -> None:
    prefix = status_comment_marker_prefix(run_id)
    for comment_id in _bot_authored_comment_ids(
        client,
        repo,
        pr,
        (prefix, lambda body: body_has_status_comment_marker_prefix(body, prefix)),
    ):
        delete_acknowledged_command_comment(client, repo, comment_id)
