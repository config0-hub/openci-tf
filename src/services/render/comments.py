# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub comment lifecycle helpers for render."""

from __future__ import annotations

import re
from functools import partial
from typing import Any, Callable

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
) -> list[str]:
    """Return the skipped folders whose result another run posted while this run was going.

    ``folders`` maps each folder to the key of its comment. Only a finished result of the same action and
    the same full commit counts, and only one that is newer than the command of this run, or than its
    progress list when it has no command. GitHub numbers comments in the order they are posted.

    ``holders`` maps each folder to the run that held it. That run can post its result after this run was
    refused the folder and before this run posts its first comment, so its result counts at any place. A
    command that is newer than the result asks for another one, so there the order still decides.
    """
    if not callable(getattr(client, "token_login", None)):
        return []
    commit = commit_hash.lower()
    progress = _managed_comment_marker(repo, pr, action, _run_list_key(run_id))
    whole_run = _managed_comment_marker(repo, pr, action, "all")
    results = {folder: _managed_comment_marker(repo, pr, action, key) for folder, key in folders.items()}

    def answers(folder: str, body: str) -> bool:
        if _has_marker(results[folder], body):
            return True
        # The preview of a pipeline is one comment for all its folders, with a line for each.
        line = rf"^- Step \d+/\d+ · \S+ {re.escape(inline_code(folder))}: (?!no result recorded$)"
        return _has_marker(whole_run, body) and re.search(line, body, re.MULTILINE) is not None

    rules = [
        (marker, lambda body, marker=marker: _has_marker(marker, body))
        for marker in (progress, whole_run, *results.values())
    ]
    found = find_bot_comments(client, repo, pr, *rules)
    started = command_comment_id or next((item["id"] for item in found if _has_marker(progress, item["body"])), None)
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


def _answer_skipped_table_body(body: str, folders: list[str]) -> str:
    """Update plan summary tables when another run posts a skipped folder's result."""
    answered = set(folders)
    changed = False
    lines: list[str] = []
    for line in body.splitlines():
        if line.startswith("|") and "⏭️ blocked" in line:
            for folder in answered:
                if f"`{folder}`" in line:
                    line = line.replace("⏭️ blocked", "✅", 1)
                    changed = True
                    break
        lines.append(line)
    return "\n".join(lines) if changed else body


def _only_answered_skips_table(body: str) -> bool:
    visible = body.partition(RUN_DETAILS_OPEN)[0]
    if "| Folder |" not in visible:
        return False
    for line in visible.splitlines():
        if not line.startswith("|"):
            continue
        if line.startswith("|--------"):
            continue
        if line.startswith("| Folder |"):
            continue
        if "⏭️ blocked" in line:
            return False
    return any(line.startswith("|") and not line.startswith("|--") for line in visible.splitlines())


def _retire_answered_skip_notices(
    client: GitHubClient, repo: str, pr: int, action: str, folders: list[str], commit_hash: str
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
                settled = _answer_skipped_table_body(body, folders)
            if settled == body:
                continue
            if not only_answered_skips(settled) and not _only_answered_skips_table(settled):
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
