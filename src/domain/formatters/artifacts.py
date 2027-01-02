# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure markdown rendering for bounded execution artifacts."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from typing import Any

from src.core.mutation_execution_target import normalize_mutation_execution_target
from src.core.terminal_evidence import (
    MAX_TERMINAL_EVIDENCE_ITEMS,
    redact_and_bound_terminal_evidence,
    redact_output_text,
    redact_text,
)
from src.domain.command.grammar import command_for
from src.domain.engine.artifact_paths import (
    FolderArtifactKeys,
    build_folder_artifact_keys_for_run,
    pointer_type_for_action,
)
from src.domain.engine.outer_execution_id import validate_outer_run_id
from src.domain.engine.plan_details import redact_plan_text
from src.domain.engine.plan_summary import read_plan_totals
from src.domain.formatters.console_urls import s3_object_console_url
from src.domain.formatters.comment_bounds import (  # noqa: F401  (re-exported)
    _MAX_COMMENT_CHARS,
    _TRUNCATION_NOTE,
    bound_comment,
)
from src.domain.run.outcome import is_config_failure
from src.domain.formatters.command_text import (
    normalized_command_context_line,
    redact_confirm_token,
    redact_confirm_token as _redact_confirm_token,  # noqa: F401  (re-exported)
    sanitize_command_line,
)
from src.domain.formatters.outcome_text import (
    MAX_INLINE_CHARS,
    MAX_LISTED_RESOURCES,
    PlanFacts,
    applied_words,
    cause_text,
    completed_words,
    inline_code,
    plan_facts,
    read_plan,
    unfinished_lines,
)
from src.domain.formatters.plan_diff import PlanDiff, plan_diff
from src.domain.formatters import read_only_comments as _roc
from src.domain.formatters.read_only_comments import extract_infracost_monthly, extract_plan_summary
from src.domain.formatters.tfsec_findings import (
    _strip_ansi,
    tfsec_summary_line,
)

_MAX_CONFIGURATION_ERROR_CHARS = 465
_ACCOUNT_ID = re.compile(r"^\d{12}$")
_COMMENT_OBJECT_ID_LINE = re.compile(r"\bcomment_object_id\s*:", re.IGNORECASE)
_HIDDEN_AUDIT_ROW_ID = re.compile(r"<!--\s*[dl]:[^\s>]+\s*-->")
_HIDDEN_ID_LINE = re.compile(r"<!--\s*#?openci-tf:")
_LEGACY_COMMENT_ID_LINE = re.compile(r"^\s*(?:<!--\s*)?#?openci-tf:::(?:tag::|status_comment\b).*$")
_IDENTITY_LINE_PLACEHOLDER = "[identity-line-removed]"


_wrap_collapsed = _roc.wrap_collapsed


def _short_hash(commit_hash: str) -> str:
    return commit_hash[:7] if commit_hash else "unknown"


def _is_comment_identity_line(line: str) -> bool:
    return (
        _COMMENT_OBJECT_ID_LINE.search(line) is not None
        or _HIDDEN_AUDIT_ROW_ID.search(line) is not None
        or _HIDDEN_ID_LINE.search(line) is not None
        or _LEGACY_COMMENT_ID_LINE.match(line) is not None
    )


def _neutralize_comment_identity_lines(text: str) -> str:
    return "\n".join(
        _IDENTITY_LINE_PLACEHOLDER if _is_comment_identity_line(line) else line
        for line in text.splitlines()
    )


def _fenced_block(text: str, language: str = "", *, masked: bool = False) -> str:
    """Fence untrusted text. ``masked`` says that the plan redactor has already run."""
    redacted = redact_confirm_token(text if masked else redact_text(text))
    neutralized = _neutralize_comment_identity_lines(redacted)
    fence = "```"
    while fence in neutralized:
        fence += "`"
    return f"{fence}{language}\n{neutralized}\n{fence}"


def _scan_fenced_block(text: str, language: str = "") -> str:
    """Fence scan output that ``bounded_scan_text`` already redacted with ``redact_output_text``."""
    return _fenced_block(text, language, masked=True)


def _error_block(label: str, text: str) -> str:
    return f"{label}:\n\n{_fenced_block(text)}"


def _require_account_id(outcome: dict[str, Any], folder: str) -> str:
    account_id = outcome.get("account_id")
    if not isinstance(account_id, str) or not _ACCOUNT_ID.fullmatch(account_id):
        raise ValueError(f"missing or invalid account_id for folder {folder}")
    return account_id


def _running_label(action: str) -> str:
    return {
        "plan": "Planning",
        "plan_destroy": "Planning a destroy",
        "drift": "Checking for drift",
        "report": "Preparing a report",
        "apply": "Applying",
        "destroy": "Destroying",
    }[action]


def _mutation_executor_name(execution_target: str) -> str:
    target = normalize_mutation_execution_target(execution_target)
    return "Lambda" if target == "lambda" else "CodeBuild"


def _describe_command_line(
    action: str,
    *,
    folders: list[str] | None = None,
    all_flag: bool = False,
    affected_flag: bool = False,
    comment_body: str | None = None,
    pipeline: str | None = None,
    pipeline_step: int | None = None,
) -> str:
    if comment_body and comment_body.strip():
        return normalized_command_context_line(comment_body)
    verb = action
    if action == "plan_destroy":
        verb = "plan --destroy"
    if action == "report" and all_flag:
        return "tf report"
    parts = [f"tf {verb}"]
    if pipeline:
        parts.append("pipeline")
        parts.append(pipeline)
        if pipeline_step is not None and pipeline_step > 1:
            parts.append("step")
            parts.append(str(pipeline_step))
    elif affected_flag:
        parts.append("affected")
    elif folders:
        parts.extend(folders)
    return normalized_command_context_line(" ".join(parts))


# No comment started the run, so there is no command to show or repeat.
_AUTO_PLAN_TRIGGER = "Automatic plan of changed folders"


RUN_DETAILS_OPEN = "<details>\n<summary>Run details and files</summary>\n\n"


_DETAILS_END = "\n\n</details>"


def split_run_details(body: str) -> tuple[str, str]:
    """Return the body without its closing run details block, and the lines of that block."""
    start = body.rfind(RUN_DETAILS_OPEN)
    if start == -1 or not body.endswith(_DETAILS_END):
        return body, ""
    lines = body[start + len(RUN_DETAILS_OPEN) : -len(_DETAILS_END)]
    if "<details>" in lines:
        return body, ""
    return body[:start].rstrip(), lines


def run_details(*blocks: str) -> str:
    """Put links, files and run ids in one closing disclosure."""
    text = "\n\n".join(block for block in blocks if block)
    return f"{RUN_DETAILS_OPEN}{text}{_DETAILS_END}" if text else ""


def command_commit(commit_hash: str) -> str:
    """Return how the command line of a comment names the commit of its run."""
    return f"**Commit:** `{_short_hash(commit_hash)}`"


def prominent_command_header(
    *,
    action: str,
    folders: list[str] | None = None,
    all_flag: bool = False,
    affected_flag: bool = False,
    comment_body: str | None = None,
    pipeline: str | None = None,
    pipeline_step: int | None = None,
    requested_comment_body: str | None = None,
    commit_hash: str | None = None,
    actors: str = "",
) -> str:
    """One line under the result that says which command, commit and people led to it."""
    if action in {"apply", "destroy"}:
        source = requested_comment_body or comment_body
        command_line = (
            normalized_command_context_line(source)
            if source and source.strip()
            else f"tf {action}"
        )
        label = "Requested command"
    elif affected_flag and not (comment_body and comment_body.strip()):
        command_line = ""
        label = "Trigger"
    else:
        command_line = _describe_command_line(
            action,
            folders=folders,
            all_flag=all_flag,
            affected_flag=affected_flag,
            comment_body=comment_body,
            pipeline=pipeline,
            pipeline_step=pipeline_step,
        )
        label = "Command"
    line = f"**{label}:** `{command_line}`" if command_line else f"**{label}:** {_AUTO_PLAN_TRIGGER}"
    if commit_hash:
        line += f" · {command_commit(commit_hash)}"
    return f"{line}\n{actors}" if actors else line


def _comment_link_line(label: str, link: str | None, *, removed: bool) -> str | None:
    """Link a source comment. One that is removed leaves nothing to open."""
    return None if removed or not link else f"- [{label}]({link})"


def metadata_section(
    *,
    action: str,
    folders: list[str] | None = None,
    all_flag: bool = False,
    affected_flag: bool = False,
    comment_body: str | None = None,
    comment_link: str | None = None,
    run_id: str | None = None,
    commit_hash: str | None = None,
    comments_removed: bool = False,
    pipeline: str | None = None,
    pipeline_step: int | None = None,
    requested_comment_body: str | None = None,
    requested_comment_link: str | None = None,
    confirmation_comment_body: str | None = None,
    confirmation_comment_link: str | None = None,
    account_id: str | None = None,
    source_plan_run_id: str | None = None,
    include_account: bool = True,
    include_source_plan_run_id: bool = True,
) -> str:
    """Run ids and source comments for the closing disclosure of non-report PR comments."""
    if action == "report":
        return ""
    lines: list[str] = []
    sources: tuple[tuple[str, str | None], ...] = (("Command comment", comment_link),)
    if action in {"apply", "destroy"}:
        confirmation_line = (
            normalized_command_context_line(confirmation_comment_body)
            if confirmation_comment_body and confirmation_comment_body.strip()
            else f"tf {action} confirm <redacted>"
        )
        lines.append(f"- Confirmation command: `{confirmation_line}`")
        sources = (("Requested comment", requested_comment_link), ("Confirmation comment", confirmation_comment_link))
    for label, link in sources:
        if line := _comment_link_line(label, link, removed=comments_removed):
            lines.append(line)
    if run_id:
        lines.append(f"- Run ID: `{run_id}`")
    if include_source_plan_run_id and source_plan_run_id:
        source_label = "Source destroy plan run ID" if action == "destroy" else "Source plan run ID"
        lines.append(f"- {source_label}: `{source_plan_run_id}`")
    if include_account and account_id:
        lines.append(f"- Account: `{account_id}`")
    if not lines:
        return ""
    return run_details("\n".join(lines))


_ACTION_NAMES = {
    "plan": "Plan",
    "plan_destroy": "Destroy plan",
    "drift": "Drift check",
    "report": "Report",
    "apply": "Apply",
    "destroy": "Destroy",
}


_REQUEST_NAMES = {
    "plan": "a plan",
    "plan_destroy": "a destroy plan",
    "apply": "an apply",
    "destroy": "a destroy",
}


# A new pipeline file is a new commit, so an apply or destroy through it starts with its own plan.
_PIPELINE_REQUESTS = {
    "plan": "plan {it}",
    "plan_destroy": "plan the destroy of {it}",
    "apply": "plan and then apply {it}",
    "destroy": "plan and then destroy {it}",
}


def _command_code(command: str | None) -> str:
    """Show a command of ``command_for`` as it is, or nothing when Markdown would show another text.

    It never holds a confirm token, so a pipeline named ``confirm`` keeps its step number.
    """
    if not command or not command.isprintable() or sanitize_command_line(command).replace("\\|", "|") != command:
        return ""
    return f"`{command}`"


def _unnamed(action: str, folders: list[str]) -> list[str]:
    """Return the folders that no command can name for ``action``, unless one command names them all."""
    if _command_code(command_for(action, folders=folders)):
        return []
    return [folder for folder in folders if not _command_code(command_for(action, folders=[folder]))]


def _ask(action: str, folders: list[str], *, before: str | None = None) -> str:
    """Say how to request ``action`` for exactly these folders. The words follow "then".

    Only a command that the webhook reads as this action on these folders is shown. ``before`` is the
    apply or destroy that a plan is for. When it needs a pipeline, its plan needs the same one.
    """
    name = _REQUEST_NAMES[action]
    unnamed = _unnamed(action, folders)
    kind = ""
    if before and not unnamed and (unnamed := _unnamed(before, folders)):
        kind = f"{before} "
    if not unnamed and (code := _command_code(command_for(action, folders=folders))):
        if len(code) <= MAX_INLINE_CHARS:
            return f"comment {code}"
        paths = "the full path of the folder" if len(folders) == 1 else "the full paths of these folders, separated by commas"
        return f"request {name} with {paths}. The command is too long to show here"
    if not unnamed:
        return f"request {name} of these folders in smaller groups"
    # The pipeline file refuses a backslash too.
    backslash = [folder for folder in unnamed if "\\" in folder]
    others = [folder for folder in unnamed if folder not in backslash]
    ways = [_ask(action, named)] if (named := [folder for folder in folders if folder not in unnamed]) else []
    if others:
        # A longer pipeline would act on other folders first.
        it, through = ("it", "a pipeline that lists only this folder") if len(others) == 1 else (
            "each of them", "its own pipeline that lists only that folder"
        )
        do = _PIPELINE_REQUESTS[action].format(it=it)
        ways.append(f"{do} through {through}, because no direct {kind}command can name {_some_names(others)}")
    if backslash:
        ways.append(
            f"give the folder a path without a backslash, because neither a command nor a pipeline can name {_some_names(backslash)}. "
            "A new path can also change where its state is stored"
        )
    return ". For the rest, ".join(ways)


def _some_names(folders: list[str]) -> str:
    names = ", ".join(inline_code(folder) for folder in folders[:_MAX_UNNAMED_FOLDERS])
    more = len(folders) - _MAX_UNNAMED_FOLDERS
    return f"{names} and {more} more" if more > 0 else names


def _ask_again(action: str, folders: list[str], pipeline: str | None = None) -> str:
    """Say how to repeat a run. An apply or destroy starts again from its plan."""
    if action == "report":
        return f"comment {_command_code(command_for('report'))}"
    if action == "drift":
        code = _command_code(command_for("drift", pipeline=pipeline)) if pipeline else ""
        return f"comment {code}" if code else "run the drift check of its pipeline again"
    return _ask({"apply": "plan", "destroy": "plan_destroy"}.get(action, action), folders)


def missing_plan_text(action: str, folders: list[str], *, stale: bool) -> str:
    """Say why an apply or destroy of these folders is refused, and how to get the plan that it needs."""
    plan = "plan_destroy" if action == "destroy" else "plan"
    command = command_for(plan, folders=folders)
    if not _command_code(command):
        return f"{'stale' if stale else 'no fresh'} plan — {_ask(plan, folders, before=action)}"
    return f"stale plan — re-run {command}" if stale else f"no fresh plan — run {command} first"


_MAX_UNNAMED_FOLDERS = 10


def _needs_whole_run(outcome: dict[str, Any], run_succeeded: bool) -> bool:
    """With plan checks, only a run that succeeded as a whole gives a plan that can be applied."""
    return outcome.get("checks") is not None and not run_succeeded


# The poller writes this text when it stops waiting. The command itself may still run.
_WAIT_ENDED = "done marker deadline exceeded"


def mutation_state(outcome: dict[str, Any]) -> str:
    """Return succeeded, failed, skipped or unknown. Only a recorded result is a success."""
    status = str(outcome.get("status") or "")
    if status in {"skipped", "not_applicable"}:
        return "skipped"
    if status in {"unknown", "in_progress"}:
        return "unknown"
    if outcome.get("succeeded") is not True and str(outcome.get("error") or "").startswith(_WAIT_ENDED):
        return "unknown"
    if status in {"failed", "infrastructure_error"} or outcome.get("succeeded") is False:
        return "failed"
    if outcome.get("succeeded") is True or status == "succeeded":
        return "succeeded"
    return "unknown"


_MUTATION_GROUPS = (
    ("failed", "❌", "Failed", "failed"),
    ("unknown", "❔", "Result unknown", "result unknown"),
    ("skipped", "⏭️", "Not run", "not run"),
    ("succeeded", "✅", "Succeeded", "succeeded"),
)


_MUTATION_ICONS = {state: icon for state, icon, _, _ in _MUTATION_GROUPS}


def _mutation_entry(outcome: dict[str, Any], state: str) -> str:
    """Say what one folder recorded. Without recorded totals the entry gives none."""
    result = outcome.get("apply_result")
    if state == "succeeded":
        return applied_words(result) or "totals not recorded"
    if state == "skipped":
        return "not run"
    if done := completed_words(result):
        return f"stopped after {done}"
    return "what changed is unknown"


def _mutation_summary(
    outcomes: list[dict[str, Any]],
    *,
    action: str,
    folder_urls: dict[str, str] | None = None,
) -> str:
    order = {state: rank for rank, (state, *_) in enumerate(_MUTATION_GROUPS)}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for outcome in outcomes:
        grouped.setdefault(mutation_state(outcome), []).append(outcome)
    counts = ", ".join(f"{len(grouped[state])} {word}" for state, _, _, word in _MUTATION_GROUPS if state in grouped)
    header, sep = _roc.mutation_table_header(action)
    lines = [f"## {_ACTION_NAMES[action]} of {_folder_count(len(outcomes))}: {counts}", "", header, sep]
    sorted_outcomes = sorted(
        outcomes,
        key=lambda item: (order[mutation_state(item)], str(item.get("folder", "unknown"))),
    )
    for outcome in sorted_outcomes:
        state = mutation_state(outcome)
        folder = str(outcome.get("folder", "unknown"))
        approved = _roc.approved_plan_table_cell(has_plan=False, state=state)
        action_cell = _roc.mutation_outcome_table_cell(state, _mutation_entry(outcome, state))
        lines.append(_roc.mutation_table_line(folder, approved_cell=approved, action_cell=action_cell, folder_urls=folder_urls))
    return "\n".join(lines)


def invalid_command_rejection_comment(
    *,
    parse_error: str,
    comment_link: str | None = None,
    comment_body: str | None = None,
) -> str:
    """Bot comment when a PR command fails grammar validation."""
    trigger = f"[your comment]({comment_link})" if comment_link else "your comment"
    detail = ""
    if comment_body and comment_body.strip():
        redacted = normalized_command_context_line(comment_body)
        detail = f"\n\nRejected command ({trigger}): `{redacted}`"
    return f"openci-tf rejected the command: {parse_error}.{detail}"


def closed_pr_rejection_comment(
    *,
    comment_link: str | None = None,
    comment_body: str | None = None,
) -> str:
    """Bot comment when a command is ignored because the PR is closed or merged."""
    trigger = f"[your comment]({comment_link})" if comment_link else "your comment"
    detail = ""
    if comment_body and comment_body.strip():
        redacted = normalized_command_context_line(comment_body)
        detail = f"\n\nIgnored command ({trigger}): `{redacted}`"
    return (
        "openci-tf ignored the command because this pull request is closed or merged. "
        "Commands must be posted on an open pull request." + detail
    )


def _folder_count(number: int) -> str:
    return f"{number} folder{'' if number == 1 else 's'}"


def _folder_link(folder: str, folder_urls: dict[str, str] | None = None) -> str:
    label = inline_code(folder)
    url = (folder_urls or {}).get(folder)
    return f"[{label}]({url})" if url else label


_REPORT_PLAN_CHARS = 32_000


# The artifacts whose text goes into a comment. The renderer downloads only these; a
# formatter gets "" for any other name.
PRINTED_ARTIFACTS = frozenset(
    {
        "init.out",
        "validate.out",
        "tf/plan.out",
        "destroy.plan.out",
        "plan-show.out",
        "tfsec.json",
        "tfsec.output",
        "infracost.json",
        "infracost.output",
    }
)


def _human_plan_output_key(action: str) -> str:
    if action == "plan_destroy":
        return "destroy.plan.out"
    return "tf/plan.out"


def _human_plan_text(action: str, artifacts: dict[str, str]) -> str:
    return artifacts.get(_human_plan_output_key(action), "")


def _plan_storage_names(action: str) -> frozenset[str]:
    if action == "plan_destroy":
        return frozenset(
            {
                "destroy.plan.out",
                "tf/destroy.plan.tfplan",
                "tf/destroy.plan.tfplan.sha256",
                "tf/destroy-plan-metadata.json",
            }
        )
    return frozenset(
        {"tf/plan.out", "tf/plan.tfplan", "tf/plan.tfplan.sha256", "tf/plan-metadata.json"}
    )


def _plan_text_withheld(plan_text: str) -> bool:
    return plan_text.startswith(_REJECTED)


_MIN_PLAN_CHARS = 1_500


# Room for what the caller adds: the unmerged apply notice, the command line, run ids and the marker.
_COMMENT_RESERVE = 8_000
# The same without the unmerged apply notice, for a caller that gives the length of that notice.
_HEADER_RESERVE = 2_000
# Two sentences that say what a pipeline preview leaves out.
_LEFT_OUT_RESERVE = 400
# Around one plan text: the disclosure, the fence and the words about what is cut.
_PLAN_BLOCK_CHARS = 350


_INLINE_PLAN_LINES = 25


_SCAN_CHARS = 8_000


_PLAN_LIMIT_NOTE = "> Plan output is cut to fit a GitHub comment."


def _plan_view(plan_text: str, *, max_chars: int = _REPORT_PLAN_CHARS) -> PlanDiff:
    """Mask the whole text before any cut, which could leave half of a secret."""
    return plan_diff(_masked_plan(_strip_ansi(plan_text)), max_chars=max_chars)


def _masked_plan(native_text: str) -> str:
    _, masked = read_plan(native_text)
    return _for_comment(masked) if masked else ""


def _for_comment(masked: str) -> str:
    """Finish text that ``redact_plan_text`` returned. Only a comment needs these two steps."""
    return _neutralize_comment_identity_lines(redact_confirm_token(masked))


def _plan_fence(view: PlanDiff, *, full_plan: str) -> str:
    fence = _fenced_block(view.text, "diff", masked=True)
    return f"{fence}\n\n{_PLAN_LIMIT_NOTE} {view.omitted} {full_plan}" if view.omitted else fence


# The reader puts this mark and a reason in the place of a text that it does not accept.
_REJECTED = "[artifact rejected:"


def _not_shown(what: str, text: str) -> str:
    """Say why a rejected text is missing. Return nothing for a text that can be shown."""
    return f"{what} is not shown: {inline_code(text.strip())}." if text.startswith(_REJECTED) else ""


def _plan_block(
    plan_text: str, *, title: str, full_plan: str, max_chars: int = _REPORT_PLAN_CHARS, masked: str | None = None
) -> str:
    """Show a short plan openly and keep a longer one a single click away.

    ``masked`` is the whole plan text from ``read_plan``, when the caller has it.
    """
    if reason := _not_shown("The plan text", plan_text):
        return reason
    if not plan_text.strip():
        return f"The plan text is not available here. {full_plan}".rstrip()
    view = _plan_view(plan_text, max_chars=max_chars) if masked is None else plan_diff(_for_comment(masked), max_chars=max_chars)
    if not view.text:
        return ""
    body = _plan_fence(view, full_plan=full_plan)
    if not view.omitted and view.line_count <= _INLINE_PLAN_LINES:
        return body
    return _wrap_collapsed(f"{title} ({view.line_count} lines)", body)


@dataclass(frozen=True)
class _ReportRow:
    folder: str
    action: str
    status: str
    succeeded: bool | None
    facts: PlanFacts
    # Verified drift for a drift check. Any planned change for the other actions.
    changes_detected: bool | None
    security: str
    finding_count: int | None
    cost: str
    cause: str
    # The plan check that denied this plan, by its recorded name.
    denied_by: str = ""

    @property
    def is_drift_check(self) -> bool:
        return self.action == "drift"

    @property
    def scans(self) -> bool:
        """Only plan and report run the security scan, so only they can miss its result."""
        return self.action in {"plan", "report"}

    @property
    def failed(self) -> bool:
        return self.status in {"failed", "infrastructure_error"} or self.succeeded is False

    @property
    def busy(self) -> bool:
        """Resolution leaves a folder out while another run holds its lock. Nothing is pending."""
        return self.status == "in_progress"

    @property
    def not_run(self) -> bool:
        return self.busy or self.status == "skipped"

    @property
    def result_unknown(self) -> bool:
        return not self.failed and not self.not_run and (self.status == "unknown" or self.changes_detected is None)

    @property
    def unresolved(self) -> bool:
        return self.failed or self.not_run or self.result_unknown or (self.scans and self.security == "unknown")

    @property
    def destructive(self) -> bool:
        return not self.is_drift_check and self.facts.destructive

    @property
    def has_findings(self) -> bool:
        return self.security in {"critical", "high", "medium", "low"}

    @property
    def clean(self) -> bool:
        return not self.unresolved and self.changes_detected is False and not self.has_findings

    @property
    def group(self) -> int:
        if self.unresolved:
            return 0
        if self.destructive or self.security in {"critical", "high"}:
            return 1
        return 3 if self.clean else 2

    @property
    def sort_key(self) -> tuple[int | str, ...]:
        if self.group == 0:
            rank = 0 if self.failed else 1 if self.result_unknown else 2 if not self.not_run else 3
            return (0, rank, self.folder)
        severity = {"critical": 0, "high": 1, "medium": 2, "low": 3}.get(self.security, 4)
        counts = self.facts.counts or (0, 0, 0)
        if self.group == 1:
            return (1, not self.destructive, severity, -(self.finding_count or 0), -counts[2], self.folder)
        return (self.group, severity, -(self.finding_count or 0), -sum(counts), self.folder)

    def icon(self) -> str:
        if self.failed:
            return "❌"
        if self.not_run:
            return "⏭️"
        if self.result_unknown:
            return "❔"
        if self.is_drift_check:
            return "⚠️" if self.changes_detected else "✅"
        if self.destructive:
            return "⚠️"
        if self.changes_detected:
            return "📝"
        # A missing scan result keeps an unchanged folder from reading as clean.
        return "❔" if self.scans and self.security == "unknown" else "✅"

    def result_words(self) -> str:
        if self.failed and self.denied_by:
            return f"failed: denied by plan check {inline_code(self.denied_by)}"
        if self.failed:
            return f"failed: {inline_code(self.cause)}" if self.cause else "failed"
        if self.busy:
            return _BUSY_WORDS
        if self.status == "skipped":
            return "not run"
        if self.result_unknown:
            return "result unknown" if self.is_drift_check or self.status == "unknown" else "change totals unknown"
        if self.is_drift_check:
            return "drift found" if self.changes_detected else "no drift"
        return self.facts.words()

    def security_words(self, *, tfsec_output: str = "") -> str:
        """Return nothing for a check that never scans, or for a run that did not finish."""
        del tfsec_output
        if self.failed or self.not_run:
            return ""
        if not self.scans:
            return ""
        if self.security == "clean":
            return "Security: no findings"
        if self.has_findings:
            count = f", {self.finding_count} finding{'' if self.finding_count == 1 else 's'}" if self.finding_count else ""
            icon = "🛑 " if self.security in {"critical", "high"} else ""
            return f"Security: {icon}{self.security.upper()}{count}"
        return "Security: ❔ result unknown" if self.scans else ""

    def cost_words(self) -> str:
        if self.failed or self.not_run or not self.scans or self.cost == "N/A":
            return ""
        return "Cost: not configured" if self.cost == "not configured" else f"Cost: {self.cost}/mo"

    def check_words(self, *, tfsec_output: str = "") -> list[str]:
        return [words for words in (self.security_words(tfsec_output=tfsec_output), self.cost_words()) if words]


def plan_destroy_count(plan_text: str) -> int | None:
    """Return the destroy total, replacements included, or None when it is unknown."""
    counts = read_plan_totals(_strip_ansi(plan_text)).counts
    return counts[2] if counts is not None else None


def _report_row(
    outcome: dict[str, Any], artifacts: dict[str, str], *, action: str = "report", facts: PlanFacts | None = None
) -> _ReportRow:
    folder = str(outcome.get("folder", "unknown"))
    status = str(
        outcome.get("status", "succeeded" if outcome.get("succeeded") else "unknown")
    )
    if not is_config_failure(outcome):
        _require_account_id(outcome, folder)
    if outcome.get("credential_expired"):
        status = "failed"
    security, finding_count = tfsec_summary_line(artifacts.get("tfsec.json", ""))
    facts = facts or plan_facts(_human_plan_text(action, artifacts))
    if action == "drift":
        # Only Collect verifies drift.json against the manifest. Text counts
        # can be absent or zero even when the detailed exit code was 2.
        detected = outcome.get("drift_detected")
        if status != "succeeded" or type(detected) is not bool:
            detected = None
    else:
        detected = not facts.unchanged if facts.known else None
    details = outcome.get("failure_details")
    return _ReportRow(
        folder=folder,
        action=action,
        status=status,
        succeeded=outcome.get("succeeded"),
        facts=facts,
        changes_detected=detected,
        security=security,
        finding_count=finding_count,
        cost=extract_infracost_monthly(artifacts.get("infracost.json", "")),
        cause=str(details.get("summary") or "") if isinstance(details, dict) else "",
        denied_by=next((str(check["name"]) for check in outcome.get("checks") or [] if check.get("status") == "deny"), ""),
    )


def _scan_block(row: _ReportRow, artifacts: dict[str, str]) -> str:
    """Show scan text only when it says more than the line above it."""
    parts = []
    findings = _strip_ansi(artifacts.get("tfsec.output", "")).strip()
    if row.has_findings:
        shown = _cut_block("Security findings", findings) if findings else "The security output is not available here."
        parts.append(_not_shown("The security output", findings) or shown)
    cost = _strip_ansi(artifacts.get("infracost.output", "")).strip()
    if cost and row.cost not in {"not configured", "N/A"}:
        parts.append(_not_shown("The cost output", cost) or _cut_block("Cost estimate", cost))
    if not parts:
        return ""
    title = "Security findings and cost" if len(parts) == 2 else "Security findings" if row.has_findings else "Cost estimate"
    return _wrap_collapsed(title, "\n\n".join(parts))


def _cut_block(label: str, text: str) -> str:
    """Redact before the cut and stop at a whole line."""
    redacted = redact_output_text(text)
    if len(redacted) <= _SCAN_CHARS:
        return f"**{label}**\n\n{_scan_fenced_block(redacted)}"
    kept = redacted[:_SCAN_CHARS].rsplit("\n", 1)[0]
    return f"**{label}**\n\n{_scan_fenced_block(kept)}\n\n> Output is cut to fit a GitHub comment. The full text is in the run files."


def _setup_problem(artifacts: dict[str, str]) -> str:
    """Mention setup only when its own output shows a problem. A later success speaks for it."""
    failed = [
        name
        for name, text, good in (
            ("init", artifacts.get("init.out", ""), ("successfully initialized",)),
            ("validate", artifacts.get("validate.out", ""), ("success!", "configuration is valid")),
        )
        if text and not any(phrase in _strip_ansi(text).lower() for phrase in good)
    ]
    return f"Setup output for {' and '.join(failed)} does not confirm success." if failed else ""


_REPORT_ARTIFACT_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("Run", (("manifest.json", "manifest.json"),)),
    ("Setup", (("init.out", "init.out"), ("validate.out", "validate.out"))),
    (
        "Plan",
        (
            ("plan.out", "tf/plan.out"),
            ("plan.tfplan", "tf/plan.tfplan"),
            ("plan.tfplan.sha256", "tf/plan.tfplan.sha256"),
            ("plan-metadata.json", "tf/plan-metadata.json"),
        ),
    ),
    (
        "Security",
        (("tfsec.output", "tfsec.output"), ("tfsec.json", "tfsec.json")),
    ),
    (
        "Cost",
        (("infracost.output", "infracost.output"), ("infracost.json", "infracost.json")),
    ),
)


_REPORT_DESTROY_PLAN_ARTIFACT_MEMBERS: tuple[tuple[str, str], ...] = (
    ("destroy.plan.out", "destroy.plan.out"),
    ("destroy.plan.tfplan", "tf/destroy.plan.tfplan"),
    ("destroy.plan.tfplan.sha256", "tf/destroy.plan.tfplan.sha256"),
    ("destroy-plan-metadata.json", "tf/destroy-plan-metadata.json"),
)


def _report_artifact_groups(
    action: str,
) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    plan_members = (
        _REPORT_DESTROY_PLAN_ARTIFACT_MEMBERS
        if action == "plan_destroy"
        else _REPORT_ARTIFACT_GROUPS[2][1]
    )
    return (
        _REPORT_ARTIFACT_GROUPS[0],
        _REPORT_ARTIFACT_GROUPS[1],
        ("Plan", plan_members),
        *_REPORT_ARTIFACT_GROUPS[3:],
    )


def _report_artifact_layout_keys(
    *,
    repo_name: str,
    run_id: str,
    folder: str,
    pr_number: int | None,
    action: str = "report",
) -> FolderArtifactKeys:
    scoped_pr: int | None = None
    pointer_type: str | None = None
    if isinstance(pr_number, int):
        try:
            validate_outer_run_id(run_id)
        except ValueError:
            pass
        else:
            scoped_pr = pr_number
            pointer_type = pointer_type_for_action(action)
    return build_folder_artifact_keys_for_run(
        repo_name=repo_name,
        run_id=run_id,
        folder_path=folder,
        pr_number=scoped_pr,
        pointer_type=pointer_type,
    )


def _report_artifact_key(
    *,
    repo_name: str,
    run_id: str,
    folder: str,
    storage_name: str,
    pr_number: int | None = None,
    action: str = "report",
) -> str:
    keys = _report_artifact_layout_keys(
        repo_name=repo_name,
        run_id=run_id,
        folder=folder,
        pr_number=pr_number,
        action=action,
    )
    by_name = {
        "manifest.json": keys.manifest_json,
        "init.out": keys.init_out,
        "validate.out": keys.validate_out,
        "tf/plan.out": keys.plan_out,
        "tf/plan.tfplan": keys.plan_tfplan,
        "tf/plan.tfplan.sha256": keys.plan_sha256,
        "tf/plan-metadata.json": keys.plan_metadata,
        "destroy.plan.out": keys.destroy_plan_out,
        "tf/destroy.plan.tfplan": keys.destroy_plan_tfplan,
        "tf/destroy.plan.tfplan.sha256": keys.destroy_plan_sha256,
        "tf/destroy-plan-metadata.json": keys.destroy_plan_metadata,
        "tfsec.output": keys.tfsec_output,
        "tfsec.json": keys.tfsec_json,
        "infracost.output": keys.infracost_output,
        "infracost.json": keys.infracost_json,
        "apply.out": f"{keys.prefix}apply.out",
        "destroy.out": f"{keys.prefix}destroy.out",
        "plan-show.out": f"{keys.prefix}plan-show.out",
    }
    return by_name[storage_name]


_MUTATION_APPLY_ARTIFACT_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("Run", (("manifest.json", "manifest.json"),)),
    (
        "Plan",
        (
            ("plan.tfplan", "tf/plan.tfplan"),
            ("plan.tfplan.sha256", "tf/plan.tfplan.sha256"),
            ("plan.out", "tf/plan.out"),
            ("plan-show.out", "plan-show.out"),
        ),
    ),
    ("Apply", (("apply.out", "apply.out"),)),
)

_MUTATION_DESTROY_ARTIFACT_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("Run", (("manifest.json", "manifest.json"),)),
    (
        "Destroy plan",
        (
            ("destroy.plan.tfplan", "tf/destroy.plan.tfplan"),
            ("destroy.plan.tfplan.sha256", "tf/destroy.plan.tfplan.sha256"),
            ("plan-show.out", "plan-show.out"),
        ),
    ),
    ("Destroy", (("destroy.out", "destroy.out"),)),
)


def _mutation_artifact_groups(action: str) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    if action == "apply":
        return _MUTATION_APPLY_ARTIFACT_GROUPS
    return _MUTATION_DESTROY_ARTIFACT_GROUPS


def _artifact_lines(
    *,
    group_specs: tuple[tuple[str, tuple[tuple[str, str], ...]], ...],
    repo_name: str,
    run_id: str,
    folder: str,
    existing_names: frozenset[str],
    tmp_bucket: str,
    region: str,
    hub_account_id: str | None,
    identity_center_start_url: str | None,
    identity_center_role_name: str | None,
    pr_number: int | None = None,
    action: str = "report",
    approved_plan_pointer_key: str | None = None,
) -> str:
    """Return one bullet per group of files that exist."""
    if not repo_name or not run_id or not tmp_bucket or not region:
        return ""

    def link(label: str, key: str) -> str:
        url = s3_object_console_url(
            tmp_bucket,
            key,
            region=region,
            account_id=hub_account_id,
            identity_center_start_url=identity_center_start_url,
            identity_center_role_name=identity_center_role_name,
        )
        return f"[{label}]({url})"

    lines = []
    if approved_plan_pointer_key:
        lines.append(f"- Plan pointer: {link(approved_plan_pointer_key.rsplit('/', 1)[-1], approved_plan_pointer_key)}")
    for group_name, members in group_specs:
        links = [
            link(
                display_name,
                _report_artifact_key(
                    repo_name=repo_name,
                    run_id=run_id,
                    folder=folder,
                    storage_name=storage_name,
                    pr_number=pr_number,
                    action=action,
                ),
            )
            for display_name, storage_name in members
            if storage_name in existing_names
        ]
        if links:
            lines.append(f"- {group_name} files: {', '.join(links)}")
    return "\n".join(lines)


def _execution_lines(
    *,
    console_url: str | None,
    codebuild_url: str | None = None,
    codebuild_account_id: str | None = None,
) -> str:
    lines = []
    if console_url:
        lines.append(f"- [Step Functions execution]({console_url})")
    if codebuild_url:
        note = (
            f" in hub account `{codebuild_account_id}`. Switch the AWS console to this account first."
            if codebuild_account_id
            else ""
        )
        lines.append(f"- [CodeBuild job]({codebuild_url}){note}")
    return "\n".join(lines)


def _effective_mutation_executor(
    execution_target: str | None,
    *,
    codebuild_url: str | None,
) -> str | None:
    """Name the executor that ran Terraform when the run record names it or left a CodeBuild link."""
    if execution_target in {"lambda", "codebuild"}:
        return normalize_mutation_execution_target(execution_target)
    if codebuild_url:
        return "codebuild"
    return None


def _mutation_executor_terminal_fact(action: str, *, executor: str, state: str) -> str | None:
    """Past-tense executor facts for a terminal comment. Pending stop guidance stays in progress only."""
    if executor != "lambda":
        return None
    if state == "skipped":
        return None
    if state == "unknown":
        return (
            f"- This {action} ran on Lambda. "
            "No result was recorded before openci-tf stopped waiting."
        )
    return f"- This {action} ran on Lambda."


def _mutation_execution_lines(
    *,
    action: str,
    state: str = "succeeded",
    console_url: str | None,
    codebuild_url: str | None,
    codebuild_account_id: str | None,
    execution_target: str | None = None,
) -> str:
    """List console links and past-tense executor facts for a finished mutation comment."""
    executor = _effective_mutation_executor(execution_target, codebuild_url=codebuild_url)
    lines: list[str] = []
    if console_url:
        lines.append(f"- [Step Functions execution]({console_url})")
    if executor == "codebuild" and codebuild_url:
        build_line = _execution_lines(
            console_url=None,
            codebuild_url=codebuild_url,
            codebuild_account_id=codebuild_account_id,
        )
        if build_line:
            lines.append(build_line)
        return "\n".join(lines)
    if terminal := _mutation_executor_terminal_fact(action, executor=executor or "", state=state):
        lines.append(terminal)
    return "\n".join(lines)


def _review_only_reason(outcome: dict[str, Any], action: str) -> str:
    """Say which settings refuse the change of this folder. Empty when none is recorded."""
    account, verb = inline_code(outcome.get("account_id") or "unknown"), "destroy" if action == "plan_destroy" else "apply"
    words = {
        "account_disabled": f"account {account} does not allow apply or destroy",
        "account_role_missing": f"account {account} has no role for apply and destroy",
        "folder_not_allowed": f"`{verb}.allow: true` is not set in its `.openci_tf/config.yaml`",
    }
    return " and ".join(text for code, text in words.items() if code in (outcome.get("review_only") or []))


def _review_only_folder(outcome: dict[str, Any], action: str) -> str:
    """Say up front that openci-tf refuses the change that this plan shows, and why."""
    verb = "a destroy" if action == "plan_destroy" else "an apply"
    reason = _review_only_reason(outcome, action)
    return f"**Review only:** openci-tf refuses {verb} of this folder, because {reason}." if reason else ""


def _review_only_lines(outcomes: list[dict[str, Any]], action: str, *, whole_pipeline: bool = False) -> str:
    """Say the same for several folders. Folders with the same reason share a line."""
    verb = "a destroy" if action == "plan_destroy" else "an apply"
    groups: dict[str, list[str]] = {}
    for item in outcomes:
        if reason := _review_only_reason(item, action):
            groups.setdefault(reason, []).append(str(item.get("folder")))
    if not groups:
        return ""
    what = f"openci-tf refuses {verb} of some folders."
    if whole_pipeline:
        what = f"openci-tf refuses {verb} of the whole pipeline while one of its folders does not allow it."
    return "\n".join([f"**Review only:** {what}", "", *(f"- {_some_names(names)}: {reason}." for reason, names in groups.items())])


def _review_unread_notice(outcomes: list[dict[str, Any]], action: str, *, whole_pipeline: bool = False) -> str:
    """Say that the settings of these folders could not be read, so nobody takes the plan for an allowed change."""
    names = [str(item.get("folder")) for item in outcomes if item.get("review_unread")]
    if not names:
        return ""
    verb = "a destroy" if action == "plan_destroy" else "an apply"
    what = "the whole pipeline" if whole_pipeline else _some_names(names)
    return (
        f"**Settings not read:** openci-tf could not read whether the settings allow {verb} of {what}, so this comment "
        "names no command for it. That changes no setting, and a request still gets the normal checks."
    )


def _next_step(
    row: _ReportRow, outcome: dict[str, Any], *, plan_file: bool, pipeline: str | None, run_succeeded: bool
) -> str:
    """Facts only. Read-only comments do not tell the reader what to run next."""
    del plan_file, pipeline
    if row.is_drift_check and row.changes_detected:
        return "This check changed nothing, and openci-tf does not repair drift."
    if row.changes_detected and _needs_whole_run(outcome, run_succeeded) and not outcome.get("review_only"):
        return _whole_run_step(row.action, [row.folder])
    return ""


def _whole_run_step(action: str, folders: list[str]) -> str:
    """Say why a plan from a partly failed run cannot start a mutation."""
    use = "a destroy" if action == "plan_destroy" else "an apply"
    plan = "This plan" if len(folders) == 1 else "These plans"
    return (
        f"{plan} cannot be used for {use}. With plan checks, a plan counts only when its whole run succeeded, "
        "and this run did not."
    )


def _folder_headline(row: _ReportRow, *, plan_file: bool) -> str:
    name, folder = _ACTION_NAMES[row.action], inline_code(row.folder)
    if row.is_drift_check:
        if row.result_unknown:
            return f"### ❔ Drift check result unknown for {folder}\n\nNo verified result was recorded. Do not read this as clean."
        if row.changes_detected:
            return f"### ⚠️ Drift found in {folder}"
        return f"✅ **No drift in {folder}.** The check verified this."
    if row.result_unknown:
        check = " Check the full output for deletions and replacements." if plan_file else ""
        return f"### ❔ {name} for {folder}: {row.result_words()}\n\nDo not read this as no changes.{check}"
    if row.facts.matches_configuration:
        return f"✅ **No changes in {folder}.** The infrastructure matches the configuration."
    if row.facts.unchanged:
        return f"✅ **No resource changes in {folder}.**"
    warning = "⚠️ " if row.destructive else ""
    return f"### {warning}{name} for {folder}: {row.facts.words()}"


def _table_row_for_report(row: _ReportRow, artifacts: dict[str, str]) -> _roc.TableRow:
    return _roc.build_table_row(
        folder=row.folder,
        action=row.action,
        outcome={},
        artifacts=artifacts,
        counts=row.facts.counts,
        changes_detected=row.changes_detected,
        security=row.security,
        finding_count=row.finding_count,
        failed=row.failed,
        busy=row.busy,
        skipped=row.not_run and not row.busy,
        result_unknown=row.result_unknown,
        scans=row.scans,
    )


def _execution_child(console_url: str | None) -> str:
    links = _execution_lines(console_url=console_url)
    if not links:
        return ""
    return _roc.child_collapsible("Execution ✅", links, wrap_collapsed=_wrap_collapsed)


def _read_only_folder_inner(
    row: _ReportRow,
    artifacts: dict[str, str],
    *,
    plan_text: str,
    masked: str | None,
    max_plan_chars: int,
    console_url: str | None,
    full_plan_note: str = "The full plan is in the run files.",
    omit_check_line: bool = False,
) -> str:
    if row.not_run:
        return ""
    withheld = _plan_text_withheld(plan_text)

    def plan_view(text: str, max_chars: int) -> PlanDiff:
        source = masked if masked is not None else _masked_plan(_strip_ansi(text))
        return plan_diff(_for_comment(source), max_chars=max_chars)

    children = [
        _roc.setup_collapsible(
            artifacts.get("init.out", ""),
            artifacts.get("validate.out", ""),
            wrap_collapsed=_wrap_collapsed,
            note=_setup_problem(artifacts),
        ),
        _roc.plan_collapsible(
            plan_text,
            drift=row.is_drift_check,
            changes_detected=row.changes_detected if row.is_drift_check else None,
            plan_view_factory=plan_view,
            plan_fence=lambda view, note: _plan_fence(view, full_plan=note),
            fenced_block=lambda text, lang="": _fenced_block(text, lang),
            wrap_collapsed=_wrap_collapsed,
            max_chars=max_plan_chars,
            full_plan_note=full_plan_note,
            rejected_note=_REJECTED,
        ),
        _roc.tfsec_collapsible(
            artifacts.get("tfsec.json", ""),
            artifacts.get("tfsec.output", ""),
            scans=row.scans,
            fenced_block=_scan_fenced_block,
            wrap_collapsed=_wrap_collapsed,
        ),
        _roc.infracost_collapsible(
            artifacts.get("infracost.json", ""),
            artifacts.get("infracost.output", ""),
            scans=row.scans,
            fenced_block=_scan_fenced_block,
            wrap_collapsed=_wrap_collapsed,
        ),
        _execution_child(console_url),
    ]
    removals = "" if row.is_drift_check or withheld else "\n".join(row.facts.removal_lines())
    if row.failed:
        facts_line = f"**{row.result_words()}**"
    elif row.is_drift_check:
        facts_line = ""
    elif not withheld and row.facts.unchanged and not row.facts.outputs_only and not row.facts.state_only:
        facts_line = ""
    else:
        facts_line = f"**{row.facts.words()}**"
    if withheld and plan_text.strip():
        facts_line = "\n\n".join(part for part in [facts_line, plan_text.strip()] if part)
    checks = "" if omit_check_line else " · ".join(row.check_words(tfsec_output=artifacts.get("tfsec.output", "")))
    return "\n\n".join(
        part
        for part in [
            facts_line,
            checks,
            removals,
            row.facts.native_totals() if not row.is_drift_check and not withheld else "",
            *children,
        ]
        if part
    )


def _report_folder_comment_legacy(
    folder: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
    *,
    action: str = "report",
    files: str = "",
    plan_file: bool = True,
    console_url: str | None = None,
    pipeline: str | None = None,
    run_succeeded: bool = True,
) -> str:
    """Render one finished folder for ``tf report`` using the prior headline layout."""
    plan_text = _human_plan_text(action, artifacts)
    facts, masked = read_plan(plan_text)
    row = _report_row({**outcome, "folder": folder}, artifacts, action=action, facts=facts)
    checks = " · ".join(row.check_words(tfsec_output=artifacts.get("tfsec.output", "")))
    headline = _folder_headline(row, plan_file=plan_file)
    if row.clean and not headline.startswith("#") and checks:
        headline, checks = f"{headline} {checks}", ""
    removals = "" if row.is_drift_check else "\n".join(row.facts.removal_lines())
    details = run_details(_execution_lines(console_url=console_url), files)
    parts = [
        headline,
        _review_only_folder(outcome, action) if row.changes_detected else "",
        _review_unread_notice([outcome], action) if row.changes_detected else "",
        plan_check_section([outcome]),
        row.facts.native_totals() if not row.is_drift_check else "",
        removals,
        checks,
        _setup_problem(artifacts),
        _next_step(row, outcome, plan_file=plan_file, pipeline=pipeline, run_succeeded=run_succeeded),
    ]
    scans = _scan_block(row, artifacts)
    plan = ""
    if not row.facts.matches_configuration and not (row.clean and row.facts.unchanged):
        fixed = sum(len(part) + 2 for part in [*parts, scans, details])
        room = min(_REPORT_PLAN_CHARS, max(_MIN_PLAN_CHARS, _MAX_COMMENT_CHARS - _COMMENT_RESERVE - fixed))
        plan = _plan_block(
            plan_text,
            title="Show the differences" if row.is_drift_check else "Show the plan",
            full_plan="The full plan is in the run files." if files and plan_file else "",
            max_chars=room,
            masked=masked,
        )
    return "\n\n".join(part for part in [*parts, plan, scans, details] if part)


def _read_only_compact_summary_prefix(
    row: _ReportRow,
    *,
    action: str,
    table_row: _roc.TableRow,
    folder_urls: dict[str, str] | None,
) -> str:
    title = _summary_title([row], action)
    lines = _roc.compact_read_only_summary_lines(
        title,
        [table_row],
        action=action,
        folder_urls=folder_urls,
        wrap_collapsed=_wrap_collapsed,
    )
    return "\n".join(lines)


def _report_folder_comment(
    folder: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
    *,
    action: str = "report",
    files: str = "",
    plan_file: bool = True,
    console_url: str | None = None,
    pipeline: str | None = None,
    run_succeeded: bool = True,
    include_compact_summary: bool = False,
    folder_urls: dict[str, str] | None = None,
) -> str:
    """Render one finished folder. Evidence stays in collapsed blockquoted sections."""
    if action == "report":
        include_compact_summary = True
    plan_text = _human_plan_text(action, artifacts)
    withheld = _plan_text_withheld(plan_text)
    facts, masked = read_plan(plan_text)
    row = _report_row({**outcome, "folder": folder}, artifacts, action=action, facts=facts)
    table_row = _table_row_for_report(row, artifacts)
    full_plan = "The full plan is in the run files." if files and plan_file and not withheld else ""
    fixed = 400
    room = min(_REPORT_PLAN_CHARS, max(_MIN_PLAN_CHARS, _MAX_COMMENT_CHARS - _COMMENT_RESERVE - fixed))
    inner = _read_only_folder_inner(
        row,
        artifacts,
        plan_text=plan_text,
        masked=masked,
        max_plan_chars=room,
        console_url=console_url,
        full_plan_note=full_plan or "The full plan is in the run files.",
        omit_check_line=include_compact_summary,
    )
    body = _wrap_collapsed(_roc.folder_collapse_title(folder, table_row, drift=row.is_drift_check), inner)
    details = run_details(_execution_lines(console_url=console_url), files)
    next_step = _next_step(
        row,
        outcome,
        plan_file=plan_file and not withheld,
        pipeline=pipeline,
        run_succeeded=run_succeeded,
    )
    compact = (
        _read_only_compact_summary_prefix(row, action=action, table_row=table_row, folder_urls=folder_urls)
        if include_compact_summary
        else ""
    )
    return "\n\n".join(
        part
        for part in [
            compact,
            _review_only_folder(outcome, action) if row.changes_detected else "",
            _review_unread_notice([outcome], action) if row.changes_detected else "",
            plan_check_section([outcome]),
            body,
            next_step,
            details,
        ]
        if part
    )


def _summary_title(rows: list[_ReportRow], action: str) -> str:
    drift = action == "drift"
    counts = (
        (sum(row.failed for row in rows), "failed"),
        (sum(row.result_unknown for row in rows), "unknown"),
        (sum(row.not_run for row in rows), "skipped"),
        (sum(not row.failed and not row.not_run and not row.result_unknown and row.destructive for row in rows), "with deletions or replacements"),
        (sum(not row.failed and not row.not_run and not row.result_unknown and not row.destructive and bool(row.changes_detected) for row in rows),
         "with drift" if drift else "with other changes"),
        (sum(not row.failed and not row.not_run and row.changes_detected is False for row in rows), "without drift" if drift else "unchanged"),
    )
    words = ", ".join(f"{count} {word}" for count, word in counts if count)
    return f"## {_ACTION_NAMES[action]} of {_folder_count(len(rows))}: {words}"


# The list of a run that skipped a folder says this until another run posts the result of the folder.
_BUSY_WORDS = "skipped, another run holds this folder"
_ANSWERED_WORDS = "skipped, another run posted its result"
_BUSY_ENTRY = re.compile(rf"^- ⏭️ \[?(?P<name>`[^`]+`)(?:\]\([^)\n]*\))?: {_BUSY_WORDS}$", re.MULTILINE)
_BUSY_ADVICE = "Skipped folders have no result and nothing is pending. After the other run ends, "
_OPEN_ADVICE = (
    "The other skipped folders have no result and nothing is pending. Each has its own comment that says how to run it again."
)


def answer_skipped_folders(body: str, folders: list[str]) -> str:
    """Return a posted list once another run has posted the results of these folders.

    The list still says that its run skipped them. Operational advice and the link to the deleted notice go.
    """
    visible, opening, details = body.partition(RUN_DETAILS_OPEN)
    answered = {inline_code(folder) for folder in folders}

    def entry(found: re.Match[str]) -> str:
        return f"- ⏭️ {found['name']}: {_ANSWERED_WORDS}" if found["name"] in answered else found[0]

    shown = _BUSY_ENTRY.sub(entry, visible)
    if shown == visible:
        return body
    parts = [
        part
        for part in shown.split("\n\n")
        if part and not part.startswith((_BUSY_ADVICE, _OPEN_ADVICE))
    ]
    return "\n\n".join(parts) + opening + details


def only_answered_skips(body: str) -> bool:
    """Say whether a list holds nothing but folders whose results another run has posted."""
    visible = body.partition(RUN_DETAILS_OPEN)[0]
    entries = re.findall(r"^- .*$", visible, re.MULTILINE)
    return bool(entries) and "[!" not in body and all(
        entry.startswith("- ⏭️ ") and entry.endswith(f": {_ANSWERED_WORDS}") for entry in entries
    )


def _summary_next_step(
    rows: list[_ReportRow], outcomes: list[dict[str, Any]], action: str, *, pipeline: str | None, run_succeeded: bool
) -> str:
    del pipeline
    lines = []
    if action == "drift" and any(row.changes_detected for row in rows):
        lines.append("This check changed nothing, and openci-tf does not repair drift.")
    changed = [row.folder for row in rows if not row.failed and not row.not_run and row.changes_detected]
    review_only = [item for item in outcomes if item.get("review_only") and item.get("folder") in changed]
    unread = [item for item in outcomes if item.get("review_unread") and item.get("folder") in changed]
    held = {str(item.get("folder")) for item in outcomes if _needs_whole_run(item, run_succeeded)}
    if action in {"plan", "plan_destroy"} and (waiting := [folder for folder in changed if folder in held]):
        lines.append(_whole_run_step(action, waiting))
    if review_only:
        lines.append(_review_only_lines(review_only, action))
    if unread:
        lines.append(_review_unread_notice(unread, action))
    return "\n\n".join(lines)


def _report_summary(
    outcomes: list[dict[str, Any]],
    artifacts_by_folder: dict[str, dict[str, str]] | None = None,
    *,
    action: str = "report",
    folder_urls: dict[str, str] | None = None,
    steps: list[list[str]] | None = None,
    pipeline: str | None = None,
    run_succeeded: bool = True,
) -> str:
    artifacts = artifacts_by_folder or {}
    report_rows = sorted(
        (_report_row(item, artifacts.get(str(item.get("folder", "")), {}), action=action) for item in outcomes),
        key=lambda row: row.sort_key,
    )
    table_rows = [_table_row_for_report(row, artifacts.get(row.folder, {})) for row in report_rows]
    lines = [_summary_title(report_rows, action)]
    if steps is not None and len(steps) > 1:
        lines += ["", *_pipeline_step_lines(steps, outcomes)]
    lines.extend(_roc.compose_summary_table(table_rows, action=action, folder_urls=folder_urls, wrap_collapsed=_wrap_collapsed))
    if action != "report" and (checks_block := plan_check_section(outcomes)):
        lines += ["", checks_block]
    changed_folders = {row.folder for row in report_rows if row.changes_detected}
    unread = [
        item for item in outcomes
        if item.get("review_unread") and str(item.get("folder")) in changed_folders
    ]
    review_only = [
        item for item in outcomes
        if item.get("review_only") and str(item.get("folder")) in changed_folders
    ]
    if review_only:
        lines += ["", _review_only_lines(review_only, action)]
    if unread:
        lines += ["", _review_unread_notice(unread, action)]
    held = {str(item.get("folder")) for item in outcomes if _needs_whole_run(item, run_succeeded)}
    if action in {"plan", "plan_destroy"} and (waiting := [folder for folder in changed_folders if folder in held]):
        lines += ["", _whole_run_step(action, waiting)]
    details: list[str] = []
    for row in report_rows:
        if row.not_run:
            continue
        folder_artifacts = artifacts.get(row.folder, {})
        plan_text = _human_plan_text(action, folder_artifacts)
        _, masked = read_plan(plan_text)
        fixed = len("\n".join(lines)) + sum(len(part) + 2 for part in details) + 400
        room = min(_REPORT_PLAN_CHARS, max(_MIN_PLAN_CHARS, _MAX_COMMENT_CHARS - _COMMENT_RESERVE - fixed))
        inner = _read_only_folder_inner(
            row,
            folder_artifacts,
            plan_text=plan_text,
            masked=masked,
            max_plan_chars=room,
            console_url=None,
            omit_check_line=action == "report",
        )
        if inner:
            table_row = _table_row_for_report(row, folder_artifacts)
            details.append(
                _wrap_collapsed(
                    _roc.folder_collapse_title(row.folder, table_row, drift=action == "drift"),
                    inner,
                )
            )
    if details:
        lines += [""] + details
    return "\n".join(lines)


def status_comment_marker_prefix(run_id: str) -> str:
    """Prefix that uniquely identifies one run's transient status comment."""
    return f"#openci-tf:::status_comment\t{run_id}\t"


def _progress_note(
    console_url: str | None,
    *,
    action: str,
    stoppable: bool,
    execution_target: str = "codebuild",
) -> str:
    """Say what comes next. Only a folder that still waits can be stopped before it starts."""
    note = "openci-tf replaces this text with the result of the run."
    executor = normalize_mutation_execution_target(execution_target)
    if stoppable:
        execution = f"[Step Functions execution]({console_url})" if console_url else "Step Functions execution"
        return (
            f"{note} To stop the run before a folder starts, stop the {execution} during the wait of that folder. "
            "openci-tf cannot update this comment after that."
        )
    if executor == "lambda":
        return f"{note} An active {action} cannot be stopped."
    return f"{note} Open the CodeBuild job below to stop the folder that is running."


def _wait_words(seconds: int) -> str:
    return f"starts after a wait of {seconds} second{'' if seconds == 1 else 's'}" if seconds else "starts next"


def mutation_confirmed_comment(*, action: str, waits: list[tuple[str, int]], console_url: str | None) -> str:
    """Show an accepted confirmation. ``waits`` has each folder in run order, with its wait in seconds."""
    only = inline_code(waits[0][0]) if len(waits) == 1 else _folder_count(len(waits))
    lines = [f"## {PENDING_MARK} {_ACTION_NAMES[action]} confirmed: {only}", ""]
    lines += [f"- {PENDING_MARK} {inline_code(folder)}: {_wait_words(seconds)}" for folder, seconds in waits]
    if len(waits) > 1:
        lines += ["", "The folders run one after the other. A failure stops the folders after it."]
    return "\n".join(
        [
            *lines,
            "",
            _progress_note(
                console_url,
                action=action,
                stoppable=any(seconds for _, seconds in waits),
            ),
        ]
    )


def mutation_progress_comment(
    *,
    action: str,
    folder: str,
    account_id: str,
    number: int,
    count: int,
    finished: list[dict[str, Any]],
    console_url: str | None,
    codebuild_url: str | None,
    codebuild_account_id: str | None = None,
    next_folder: str | None = None,
    next_wait: int | None = None,
    execution_target: str = "codebuild",
) -> str:
    """Show the folder that was sent to its executor, and what the folders before it recorded.

    Nothing updates the comment while the next folder waits, and by then this folder has ended. So as long
    as a folder follows, the text says what was sent and never what runs. ``next_wait`` is None when unknown.
    """
    executor = _mutation_executor_name(execution_target)
    waiting = count - number
    name = inline_code(folder)
    if waiting:
        title = f"{_ACTION_NAMES[action]} in progress: {number} of {count} folders sent to {executor}"
        state_words = (
            f"sent to {executor}. Its result appears here when the next folder starts or the run ends"
        )
    else:
        title = f"{_running_label(action)} {name}" + (f" (folder {number} of {count})" if count > 1 else "")
        state_words = f"sent to {executor}, no result yet"
    lines = [f"## {PENDING_MARK} {title}", ""]
    for row in finished:
        state = _row_state(row)
        lines.append(f"- {_MUTATION_ICONS[state]} {inline_code(row.get('folder', 'unknown'))}: {_mutation_entry(row, state)}")
    account = f" in account {inline_code(account_id)}" if account_id else ""
    lines.append(f"- {PENDING_MARK} {name}{account}: {state_words}")
    if waiting and next_folder and next_wait is not None:
        after = f"{next_wait} second{'' if next_wait == 1 else 's'}" if next_wait else "directly"
        lines.append(f"- {PENDING_MARK} {inline_code(next_folder)}: starts {after} after {name} succeeds")
        waiting -= 1
        if waiting:
            lines.append(f"- {_folder_count(waiting)} to start after that")
    elif waiting:
        lines.append(f"- {_folder_count(waiting)} still to start")
    lines += [
        "",
        _progress_note(
            console_url,
            action=action,
            stoppable=number < count and next_wait != 0,
            execution_target=execution_target,
        ),
    ]
    links = _execution_lines(
        console_url=console_url, codebuild_url=codebuild_url, codebuild_account_id=codebuild_account_id
    )
    return "\n\n".join(["\n".join(lines), run_details(links)]).rstrip()


def _result_block(outcome: dict[str, Any], state: str) -> list[str]:
    """Say what a failed or unconfirmed mutation already did, from recorded evidence only."""
    result = outcome.get("apply_result")
    done = completed_words(result)
    lines = [
        f"**{'Completed before it stopped' if state == 'failed' else 'Completed so far'}:** {done}."
        if done
        else "No completed change was recorded. That does not prove that nothing changed."
    ]
    if unfinished := unfinished_lines(result):
        lines.append("**Not confirmed**\n\n" + "\n".join(unfinished))
    return lines


def _mutation_recovery(
    action: str, folders: list[str], *, pipeline: str | None = None, step: int | None = None, may_run: bool = False
) -> str:
    """State facts after a failed or unknown mutation without naming the next command."""
    del folders, pipeline, step
    if may_run:
        return f"The {action} may still be running. Check that it has ended before you read the result as final."
    return "openci-tf did not roll anything back, and the state may have changed."


def _ask_pipeline_plan(action: str, pipeline: str) -> str:
    code = _command_code(command_for("plan_destroy" if action == "destroy" else "plan", pipeline=pipeline))
    return f"comment {code}" if code else "plan the whole pipeline again"


def _ask_pipeline_step(action: str, pipeline: str, step: int | None) -> str:
    code = _command_code(command_for(action, pipeline=pipeline, step=step)) if step else ""
    return f"comment {code}" if code else f"request the {action} of this pipeline step again"


_MUTATION_TITLES = {
    "succeeded": "succeeded ✅",
    "failed": "failed ❌",
    "unknown": "result unknown ❔",
    "skipped": "not run ⏭️",
}


def mutation_terminal_comment(
    *,
    action: str,
    folder: str,
    account_id: str,
    commit_hash: str,
    succeeded: bool,
    pinned_plan_artifact: str,
    console_url: str | None,
    codebuild_url: str | None,
    codebuild_account_id: str | None,
    plan_show_text: str | None,
    plan_show_pointer: str | None,
    source_plan_run_id: str | None = None,
    error: str | None = None,
    run_id: str = "",
    repo_name: str = "",
    pr_number: int | None = None,
    existing_names: frozenset[str] | None = None,
    tmp_bucket: str = "",
    region: str = "",
    hub_account_id: str | None = None,
    identity_center_start_url: str | None = None,
    identity_center_role_name: str | None = None,
    state: str | None = None,
    apply_result: dict[str, Any] | None = None,
    failure_details: dict[str, Any] | None = None,
    config_failed: bool = False,
    execution_target: str | None = None,
) -> str:
    """One durable result for an apply or destroy of one folder.

    ``plan_show_pointer`` is the key of the source plan text when this run has no copy of its own.
    """
    state = state or ("succeeded" if succeeded else "failed")
    outcome = {"apply_result": apply_result, "failure_details": failure_details}
    action_column = _roc.mutation_action_column(action)
    if config_failed:
        parts = [
            f"## {_ACTION_NAMES[action]} failed ❌",
            "",
            "openci-tf stopped before it started any folder. This run changed nothing.",
        ]
        if error:
            bounded_error = redact_and_bound_terminal_evidence(error)
            if not isinstance(bounded_error, str):
                raise TypeError("mutation terminal error must be a string")
            parts.append(_wrap_collapsed(f"{action_column} ❌", _error_block("**Error**", bounded_error)))
        return "\n\n".join(parts)

    header, sep = _roc.mutation_table_header(action)
    has_plan = bool(plan_show_text or plan_show_pointer)
    approved_cell = _roc.approved_plan_table_cell(has_plan=has_plan, state=state)
    action_cell = _roc.mutation_outcome_table_cell(state, _mutation_entry(outcome, state))
    parts = [
        f"## {_ACTION_NAMES[action]} {_MUTATION_TITLES[state]}",
        "",
        "\n".join(
            [
                header,
                sep,
                _roc.mutation_table_line(
                    folder,
                    approved_cell=approved_cell,
                    action_cell=action_cell,
                    folder_urls=None,
                ),
            ]
        ),
    ]

    files = _artifact_lines(
        group_specs=_mutation_artifact_groups(action),
        repo_name=repo_name,
        run_id=run_id,
        folder=folder,
        existing_names=existing_names or frozenset(),
        tmp_bucket=tmp_bucket,
        region=region,
        hub_account_id=hub_account_id,
        identity_center_start_url=identity_center_start_url,
        identity_center_role_name=identity_center_role_name,
        pr_number=pr_number,
        action=action,
    )
    names = existing_names or frozenset()
    plan_section = ""
    if plan_show_text:
        full_plan = bool(files and "plan-show.out" in names) or bool(plan_show_pointer)
        parts.append(_pinned_plan_block(plan_show_text, full_plan=full_plan))
    elif state == "succeeded":
        parts.append(_wrap_collapsed(_PLAN_TITLE, "The approved plan text is not available here."))

    action_icon = {"succeeded": "✅", "failed": "❌", "unknown": "❔", "skipped": "⏭️"}[state]
    action_lines: list[str] = []
    if state == "succeeded":
        totals = applied_words(apply_result)
        action_lines.append(
            f"**Result:** {totals}. These totals come from the {action} output."
            if totals
            else f"The {action} finished without an error. Its totals were not recorded."
        )
    elif state != "skipped":
        action_lines += _result_block(outcome, state)
    if state != "succeeded":
        if cause := cause_text(failure_details):
            action_lines.append(cause)
        elif error:
            bounded_error = redact_and_bound_terminal_evidence(error)
            if not isinstance(bounded_error, str):
                raise TypeError("mutation terminal error must be a string")
            action_lines.append(_error_block("**Error**", bounded_error))
    if action_lines:
        parts.append(_wrap_collapsed(f"{action_column} {action_icon}", "\n\n".join(action_lines)))

    pinned = [f"- Pinned plan: {inline_code(pinned_plan_artifact)}"] if plan_show_text else []
    if plan_show_pointer:
        url = s3_object_console_url(
            tmp_bucket,
            plan_show_pointer,
            region=region,
            account_id=hub_account_id,
            identity_center_start_url=identity_center_start_url,
            identity_center_role_name=identity_center_role_name,
        )
        pinned.append(f"- Approved plan text: [{plan_show_pointer.rsplit('/', 1)[-1]}]({url})")
    if source_plan_run_id:
        pinned.append(f"- Source plan run ID: {inline_code(source_plan_run_id)}")
    if account_id:
        pinned.append(f"- Target account: {inline_code(account_id)}")
    recovery = ""
    if state != "succeeded" and state != "skipped":
        recovery = _mutation_recovery(action, [folder], may_run=state == "unknown")
    details_blocks = [
        _mutation_execution_lines(
            action=action,
            state=state,
            console_url=console_url,
            codebuild_url=codebuild_url,
            codebuild_account_id=codebuild_account_id,
            execution_target=execution_target,
        ),
        "\n".join(pinned),
        files,
        recovery,
    ]
    details_text = "\n\n".join(block for block in details_blocks if block)
    if details_text:
        parts.append(_wrap_collapsed(_MUTATION_DETAILS_TITLE, details_text))
    return "\n\n".join(part for part in parts if part)


_PINNED_PLAN_CHARS = 8_000


def _pinned_plan_block(text: str, *, full_plan: bool) -> str:
    """Show what was approved. It is the plan, not proof of what was applied."""
    if reason := _not_shown("The approved plan text", text):
        return reason
    view = _plan_view(text, max_chars=_PINNED_PLAN_CHARS)
    if not view.text:
        return ""
    full = "The full plan is in the run files." if full_plan else ""
    return _wrap_collapsed(_PLAN_TITLE, _plan_fence(view, full_plan=full))


_NO_FOLDER_STARTED = frozenset(
    {"RouteAction", "CreateIntent", "ConfirmApplyIntent", "ConfirmDestroyIntent", "ValidateAndResolve"}
)


_STAGE_TEXT = {
    "RouteAction": "while it read the request",
    "CreateIntent": "while it prepared the confirmation",
    "ConfirmApplyIntent": "while it checked the confirmation",
    "ConfirmDestroyIntent": "while it checked the confirmation",
    "ValidateAndResolve": "while it checked the folders and their configuration",
    "RunFolders": "while the folders ran",
    "RunFoldersSequential": "while the folders ran",
    "RenderPR": "while it posted the result",
}


def folders_started(failed_step: str) -> bool:
    """A run that stopped in an earlier step has no folder results and no files."""
    return failed_step not in _NO_FOLDER_STARTED


def _row_state(row: dict[str, Any]) -> str:
    outcome = row.get("outcome") if isinstance(row.get("outcome"), dict) else {}
    # Registry rows can still carry a coarse failed label while the stored outcome
    # records ambiguity as status unknown after write_failure_manifest.
    if isinstance(outcome.get("status"), str):
        return mutation_state(outcome)
    return mutation_state({**outcome, "status": row.get("status")})


def _stopped_rank(row: dict[str, Any] | None) -> int:
    """Put failures first, then recorded doubts, then folders without a row, then the rest."""
    return 2 if row is None else {"failed": 0, "unknown": 1, "skipped": 3, "succeeded": 4}[_row_state(row)]


def shown_stopped_folders(folders: list[str], rows: list[dict[str, Any]]) -> list[str]:
    """Return the folders that the comment of a stopped mutation shows, in its order."""
    by_folder = {str(row.get("folder")): row for row in rows if not is_config_failure(row)}
    # The folder that stopped the run comes first. Equal ones keep their run order.
    names = dict.fromkeys([*folders, *by_folder])
    return sorted(names, key=lambda folder: _stopped_rank(by_folder.get(folder)))[:_MAX_FAILED_FOLDERS]


def stopped_folder_links(
    *,
    action: str,
    folder: str,
    account_id: str,
    source_plan_run_id: str | None,
    codebuild_url: str | None,
    approved_plan_key: str | None,
    verified_names: frozenset[str],
    repo_name: str,
    run_id: str,
    pr_number: int | None,
    tmp_bucket: str,
    region: str,
    hub_account_id: str | None,
    identity_center_start_url: str | None,
    identity_center_role_name: str | None,
    execution_target: str | None = None,
) -> str:
    """List what is known about one folder of a stopped mutation, or return nothing."""
    files = _artifact_lines(
        group_specs=_mutation_artifact_groups(action),
        repo_name=repo_name,
        run_id=run_id,
        folder=folder,
        existing_names=verified_names,
        tmp_bucket=tmp_bucket,
        region=region,
        hub_account_id=hub_account_id,
        identity_center_start_url=identity_center_start_url,
        identity_center_role_name=identity_center_role_name,
        pr_number=pr_number,
        action=action,
        approved_plan_pointer_key=approved_plan_key,
    )
    lines = [
        f"- Target account: {inline_code(account_id)}" if account_id else "",
        f"- Source plan run ID: {inline_code(source_plan_run_id)}" if source_plan_run_id else "",
        _mutation_execution_lines(
            action=action,
            state="unknown",
            console_url=None,
            codebuild_url=codebuild_url,
            codebuild_account_id=hub_account_id,
            execution_target=execution_target,
        ),
        files,
    ]
    text = "\n".join(line for line in lines if line)
    return f"**Folder {inline_code(folder)}**\n\n{text}" if text else ""


# The links of ten folders can be long. What was recorded about each folder comes first.
_MAX_STOPPED_LINK_CHARS = 24_000


def _stopped_links_block(links: dict[str, str]) -> str:
    shown: list[str] = []
    for text in links.values():
        if sum(map(len, shown)) + len(text) > _MAX_STOPPED_LINK_CHARS:
            shown.append(f"Links of {_folder_count(len(links) - len(shown))} are not shown. Open the Step Functions execution.")
            break
        shown.append(text)
    return run_details(*shown)


_PLAN_TITLE = "Approved plan"
_PLAN_LEFT_OUT = "The approved plan is left out to fit this comment. Open the run files to read it."
_MUTATION_DETAILS_TITLE = "Details"


def _mutation_evidence_only(body: str) -> str:
    """Return collapsible evidence when the overview already has the summary table."""
    marker = "| Folder | Approved plan |"
    if marker not in body:
        return body
    table = body[body.index(marker) :].split("\n")
    if len(table) < 4:
        return body
    return "\n".join(table[4:]).lstrip()


def mutation_result_comment(overview: str, folders: list[tuple[dict[str, Any], str]], *, max_chars: int) -> str:
    """Join the folder results of one run. The list of all results comes first and is never cut.

    ``folders`` has each outcome with its own result text. Failures come before successes. When the room
    ends, a folder first loses its plan text and then its section, and the comment says so.
    """
    order = {state: rank for rank, (state, *_) in enumerate(_MUTATION_GROUPS)}
    parts, links, left_out = [overview], {}, 0
    multi = len(folders) > 1
    texts = []
    details_marker = f"<details>\n<summary>{_MUTATION_DETAILS_TITLE}</summary>"
    for outcome, body in sorted(folders, key=lambda item: order[mutation_state(item[0])]):
        visible, details = split_run_details(body)
        if not details and details_marker in body:
            visible, _, details = body.partition(details_marker)
            details = details_marker + details
        folder = str(outcome.get("folder") or "unknown")
        if details:
            inner = details.removeprefix(details_marker).removesuffix(_DETAILS_END).strip()
            links[folder] = f"**Folder {inline_code(folder)}**\n\n{inner}"
        if multi:
            visible = _mutation_evidence_only(visible)
        texts.append((outcome, folder, visible))
    linked = _stopped_links_block(links)
    room = max_chars - len(overview) - len(linked) - 200
    for outcome, folder, visible in texts:
        plain = visible.split(f"<details>\n<summary>{_PLAN_TITLE}</summary>", 1)[0].rstrip()
        for text in dict.fromkeys((visible, f"{plain}\n\n{_PLAN_LEFT_OUT}")):
            section = (
                _wrap_collapsed(f"{_MUTATION_ICONS['succeeded']} {inline_code(folder)}", text)
                if mutation_state(outcome) == "succeeded"
                else text
            )
            if len(section) + 2 <= room:
                parts.append(section)
                room -= len(section) + 2
                break
        else:
            left_out += 1
    if left_out:
        parts.append(f"The details of {_folder_count(left_out)} are left out to fit this comment. The list above has every result.")
    return "\n\n".join(part for part in [*parts, linked] if part)


def _stopped_table_has_plan(folder: str, links: dict[str, str] | None) -> bool:
    text = (links or {}).get(folder, "")
    return "plan-show.out" in text or "Approved plan text:" in text or "- Plan pointer:" in text


def _stopped_mutation_entry(
    row: dict[str, Any] | None, action: str, *, submitted: bool
) -> str:
    if row is None and submitted:
        return "sent, no result recorded"
    if row is None:
        return "may not have started"
    state = _row_state(row)
    outcome = {"apply_result": row.get("apply_result"), "failure_details": row.get("failure_details")}
    return _mutation_entry(outcome, state)


def _stopped_folder_icon(row: dict[str, Any] | None, *, submitted: bool) -> str:
    if row is None:
        return "❔"
    return _MUTATION_ICONS.get(_row_state(row), "❔")


def _stopped_folder_execution_target(
    folder: str,
    *,
    by_folder: dict[str, dict[str, Any]],
    execution_targets: dict[str, str] | None,
    legacy_default: str | None,
) -> str | None:
    if execution_targets and folder in execution_targets:
        target = execution_targets[folder]
        if target in {"lambda", "codebuild"}:
            return target
    row = by_folder.get(folder)
    if isinstance(row, dict) and row.get("execution_target") in {"lambda", "codebuild"}:
        return str(row["execution_target"])
    if legacy_default in {"lambda", "codebuild"}:
        return legacy_default
    return None


def _stopped_folder_body(
    row: dict[str, Any] | None,
    action: str,
    *,
    submitted: bool,
    max_errors: int,
    execution_target: str | None = None,
) -> str:
    """Facts for one folder of a stopped mutation, without a section heading."""
    executor = (
        _mutation_executor_name(execution_target)
        if execution_target in {"lambda", "codebuild"}
        else None
    )
    if row is None and submitted:
        if executor is not None:
            return (
                f"The {action} was sent to {executor}, and no result was recorded. "
                "It may still be running."
            )
        return (
            f"The {action} was sent, and no result was recorded. "
            "It may still be running."
        )
    if row is None:
        return (
            "No result was recorded for this folder. "
            "It may not have started. Check the run before you continue."
        )
    state = _row_state(row)
    outcome = row.get("outcome") if isinstance(row.get("outcome"), dict) else {}
    if state == "succeeded":
        totals = applied_words(row.get("apply_result")) or "totals not recorded"
        return f"{_ACTION_NAMES[action]} succeeded: {totals}."
    lines = list(_result_block(row, state))
    if cause := cause_text(row.get("failure_details"), limit=max_errors):
        lines.append(cause)
    elif outcome.get("error"):
        bounded = redact_and_bound_terminal_evidence(outcome["error"])
        if not isinstance(bounded, str):
            raise TypeError("folder terminal error must be a string")
        lines.append(_error_block(f"**Error during {action}**", redact_confirm_token(bounded)))
    return "\n\n".join(lines)


def _stopped_mutation_table_and_details(
    *,
    action: str,
    names: list[str],
    by_folder: dict[str, dict[str, Any]],
    shown: list[str],
    submitted: frozenset[str],
    links: dict[str, str] | None,
    max_errors: int,
    execution_target: str | None = None,
    execution_targets: dict[str, str] | None = None,
) -> tuple[str, list[str]]:
    header, sep = _roc.mutation_table_header(action)
    table_lines = [header, sep]
    collapsed: list[str] = []
    for folder in names:
        row = by_folder.get(folder)
        state = _row_state(row) if row is not None else "unknown"
        has_plan = _stopped_table_has_plan(folder, links)
        approved = _roc.approved_plan_table_cell(has_plan=has_plan, state=state)
        entry = _stopped_mutation_entry(row, action, submitted=folder in submitted)
        table_lines.append(
            _roc.mutation_table_line(
                folder,
                approved_cell=approved,
                action_cell=_roc.mutation_outcome_table_cell(state, entry),
                folder_urls=None,
            )
        )
    for folder in shown:
        row = by_folder.get(folder)
        body = _stopped_folder_body(
            row,
            action,
            submitted=folder in submitted,
            max_errors=max_errors,
            execution_target=_stopped_folder_execution_target(
                folder,
                by_folder=by_folder,
                execution_targets=execution_targets,
                legacy_default=execution_target,
            ),
        )
        icon = _stopped_folder_icon(row, submitted=folder in submitted)
        collapsed.append(_wrap_collapsed(f"{icon} {inline_code(folder)}", body))
    return "\n".join(table_lines), collapsed


def pipeline_failure_comment(
    *,
    action: str,
    failed_step: str,
    failure_label: str,
    folders: list[str],
    rows: list[dict[str, Any]] | None,
    reason: str | None,
    console_url: str | None,
    pipeline: str | None = None,
    pipeline_step: int | None = None,
    links: dict[str, str] | None = None,
    submitted: frozenset[str] = frozenset(),
    execution_target: str | None = None,
    execution_targets: dict[str, str] | None = None,
) -> str:
    """Explain a run that stopped early. ``rows`` is None when the registry was not read.

    ``links`` has the text of ``stopped_folder_links`` for each shown folder. ``submitted`` names the
    folders without a row that were sent to the executor but have no result yet.
    ``execution_targets`` names the recorded executor per folder when a stopped run mixes folders.
    """
    mutation = action in {"apply", "destroy"}
    name = _ACTION_NAMES.get(action, "Run")
    by_folder = {str(row.get("folder")): row for row in rows or [] if not is_config_failure(row)}
    names = list(dict.fromkeys([*folders, *by_folder]))
    states = [_row_state(row) for row in by_folder.values()]
    started = folders_started(failed_step)
    step = f" step {pipeline_step}" if pipeline_step else ""
    target = (
        f": pipeline {inline_code(pipeline)}{step}"
        if pipeline
        else f": {inline_code(names[0])}" if len(names) == 1 else f": {_folder_count(len(names))}" if names else ""
    )
    if failed_step == "RenderPR" and states and len(states) == len(names) and set(states) == {"succeeded"}:
        title = f"## {name} succeeded ✅{target}, but openci-tf could not post the normal result"
    elif started and mutation and "failed" not in states:
        title = f"## {name} result unknown ❔{target}"
    elif mutation and not started:
        title = f"## {name} not started ❌{target}"
    else:
        title = f"## {name} failed ❌{target}"
    stage = _STAGE_TEXT.get(failed_step, "")
    parts = [title]
    details: list[str] = []
    if stage:
        details.append(f"openci-tf stopped {stage}.")
    if mutation and not started:
        details.append("It did not start any folder, so this run changed nothing.")
    elif not mutation:
        nothing_ran = "It did not start any folder. " if not started else ""
        details.append(f"{nothing_ran}A run of this kind reads only. It changed no resources.")
    if reason:
        details.append(_error_block("**Error**", _format_error({"error": reason})))
    shown: list[str] = []
    if mutation and started:
        if rows is None:
            details.append("The recorded results could not be read, so what changed is unknown.")
        shown = shown_stopped_folders(names, rows) if rows is not None else []
        failed = sum(bool(by_folder.get(folder, {}).get("failure_details")) for folder in shown)
        max_errors = MAX_TERMINAL_EVIDENCE_ITEMS if failed == 1 else _MAX_ERRORS_OF_SEVERAL_FOLDERS
        table_block, collapsed = _stopped_mutation_table_and_details(
            action=action,
            names=names,
            by_folder=by_folder,
            shown=shown,
            submitted=submitted,
            links=links,
            max_errors=max_errors,
            execution_target=execution_target,
            execution_targets=execution_targets,
        )
        if table_block:
            parts.append(table_block)
        parts.extend(collapsed)
        if len(names) > len(shown) and rows is not None:
            details.append(f"{_folder_count(len(names) - len(shown))} more not shown. Check the run.")
    if mutation and started and pipeline and failed_step != "RenderPR":
        details.append(
            "This run is not counted in the results of other steps. Their comments list confirmed results only."
        )
    if mutation:
        unresolved = [folder for folder in names if by_folder.get(folder, {}).get("status") != "succeeded"]
        if unresolved:
            details.append(
                _mutation_recovery(
                    action, unresolved, pipeline=pipeline, step=pipeline_step,
                    may_run="unknown" in states or "failed" not in states or bool(submitted),
                )
            )
    if console_url:
        details.append(
            f"openci-tf {'pipeline' if pipeline else 'run'} failed at {failure_label}. "
            f"See [Step Functions execution]({console_url})."
        )
    else:
        details.append(f"openci-tf {'pipeline' if pipeline else 'run'} failed at {failure_label}.")
    link_block = _stopped_links_block(links or {})
    if link_block:
        details.append(link_block)
    detail_text = "\n\n".join(part for part in details if part)
    if detail_text:
        parts.append(_wrap_collapsed(_MUTATION_DETAILS_TITLE, detail_text))
    return "\n\n".join(part for part in parts if part)


_MAX_FAILED_FOLDERS = 10
# Ten failed folders share one comment, so each shows fewer errors than a folder alone.
_MAX_ERRORS_OF_SEVERAL_FOLDERS = 3


def _format_error(outcome: dict[str, Any]) -> str:
    bounded = redact_and_bound_terminal_evidence(
        outcome.get("error") or "unknown error"
    )
    if not isinstance(bounded, str):
        raise TypeError("folder terminal error must be a string")
    return redact_confirm_token(bounded)


# A later step deletes a comment that still starts with this mark when its run stops early.
PENDING_MARK = "⏳"


def _pending_run(run_id: str) -> str:
    return f" · run `{run_id}`" if run_id else ""


def pending_plan_comment(
    folder: str, account_id: str, commit_hash: str, action: str, *, run_id: str = ""
) -> str:
    return (
        f"{PENDING_MARK} {_running_label(action)}: {inline_code(folder)} "
        f"at `{_short_hash(commit_hash)}`{_pending_run(run_id)}"
    )


def pending_summary(
    folders: list[dict[str, Any]],
    skipped: list[dict[str, Any]] | None = None,
    *,
    action: str = "plan",
    run_id: str = "",
) -> str:
    """List the started folders. ``run_id`` lets a stopped run find and delete this comment."""
    if not folders and skipped:
        return f"⏭️ Nothing started: other runs hold every folder{_pending_run(run_id)}"
    header, sep = _roc.summary_table_header(drift=action == "drift")
    lines = [
        f"{PENDING_MARK} {_running_label(action)}: {_folder_count(len(folders))}{_pending_run(run_id)}",
        "",
        header,
        sep,
    ]
    for item in folders:
        folder = str(item.get("folder", "unknown"))
        lines.append(f"| {_roc.folder_table_cell(folder, None)} | ⏳ | ⏳ | ⏳ | — |")
    for item in skipped or []:
        folder = str(item.get("folder", "unknown"))
        lines.append(f"| {_roc.folder_table_cell(folder, None)} | ⏳ | ⏭️ blocked | ⏳ | — |")
    return "\n".join(lines)


# The checks of one comment share this many characters.
_MAX_CHECK_CHARS = 40_000


def plan_check_section(outcomes: list[dict[str, Any]], *, max_chars: int = _MAX_CHECK_CHARS) -> str:
    """Show blocking reasons first and reserve space for each checked folder."""
    checked = [item for item in outcomes if item.get("checks")]
    if not checked:
        return ""
    groups = []
    budget = min(8192, max_chars // len(checked))
    for outcome in checked:
        lines = []
        checks = sorted(outcome["checks"], key=lambda c: c["status"] not in {"deny", "error"})
        for check in checks:
            fields = (check["status"], outcome["folder"], check["name"], check.get("resource"), check["message"])
            lines.append(" | ".join(_roc.html_escape(str(value))[: budget // 5 - 4] for value in fields if value))
        text = _neutralize_comment_identity_lines("\n".join(lines))
        if len(text) > budget:
            text = text[:budget - 4] + " ..."
        groups.append((checks[0]["status"] not in {"deny", "error"}, text))
    body = "\n".join(text for _, text in sorted(groups))
    return f"### Saved plan checks\n\n<pre>{body}</pre>"


def busy_folder_comment(
    busy: dict[str, Any], *, action: str, folders: list[str], pipeline: str | None,
    pipeline_step: int | None = None, console_url: str | None,
) -> str:
    """Say that a run stopped before its first folder because another run holds one of them.

    ``busy`` is the record of the run. It names the folder, and the other run only as far as it was readable.
    """
    del console_url
    folder = str(busy["folder"])
    number = busy.get("pr_number")
    who = f"PR #{number}" if type(number) is int else "another run"
    folder_code = inline_code(folder)
    if action not in {"apply", "destroy"}:
        target = f"pipeline {inline_code(pipeline)}" if pipeline else folder_code
        if pipeline and pipeline_step:
            target += f" step {pipeline_step}"
        holder = f"PR #{number}" if type(number) is int else "another run"
        return f"{target} blocked: {folder_code} is in use by {holder}."
    if pipeline and pipeline_step:
        return f"⏭️ Blocked: {who} is using {folder_code} (pipeline {inline_code(pipeline)} step {pipeline_step})."
    return f"⏭️ Blocked: {who} is using {folder_code}."


def _folder_failure(
    folder: str,
    outcome: dict[str, Any],
    *,
    action: str,
    files: str,
    console_url: str | None,
    pipeline: str | None,
    artifacts: dict[str, str] | None = None,
    folder_urls: dict[str, str] | None = None,
) -> str:
    """Show what stopped a folder run. The headline stays visible for matchers; evidence is collapsed."""
    del pipeline
    name = inline_code(folder)
    artifact_map = artifacts or {}
    failure_details = outcome.get("failure_details")
    config = is_config_failure({**outcome, "folder": folder})
    if config:
        headline = "### ❌ openci-tf configuration error"
        fact = "openci-tf did not start any folder."
        collapse_title = "Configuration error"
    else:
        headline = f"### ❌ {_ACTION_NAMES[action]} failed for {name}"
        fact = "This run reads only. It changed no resources."
        collapse_title = f"{_ACTION_NAMES[action]} failed"
    error = _format_error(outcome)[:_MAX_CONFIGURATION_ERROR_CHARS]
    if outcome.get("credential_expired"):
        cause = "The credentials expired while the folder ran."
    elif recorded := cause_text(failure_details):
        cause = recorded
    else:
        cause = _error_block("**Error**", error)
    checks = plan_check_section([outcome])
    evidence_parts = [part for part in (checks, cause, fact) if part]
    evidence = "\n\n".join(evidence_parts)
    parts = [headline]
    if action in {"plan", "plan_destroy", "drift", "report"} and not config:
        row = _report_row({**outcome, "folder": folder}, artifact_map, action=action)
        table_row = _table_row_for_report(row, artifact_map)
        parts.append(
            _roc.summary_table_markdown([table_row], action=action, folder_urls=folder_urls)
        )
        inner = evidence
        if artifact_map:
            plan_text = _human_plan_text(action, artifact_map)
            _, masked = read_plan(plan_text)
            folder_inner = _read_only_folder_inner(
                row,
                artifact_map,
                plan_text=plan_text,
                masked=masked,
                max_plan_chars=_MIN_PLAN_CHARS,
                console_url=console_url,
                omit_check_line=True,
            )
            if folder_inner:
                inner = "\n\n".join(part for part in (folder_inner, evidence) if part)
        parts.append(
            _wrap_collapsed(
                _roc.folder_collapse_title(folder, table_row, drift=action == "drift"),
                inner,
            )
        )
    else:
        parts.append(_wrap_collapsed(collapse_title, evidence))
    parts.append(run_details(_execution_lines(console_url=console_url), files))
    return "\n\n".join(part for part in parts if part)


def folder_comment(
    folder: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
    *,
    action: str = "plan",
    commit_hash: str = "",
    console_url: str | None = None,
    run_id: str | None = None,
    repo_name: str = "",
    pr_number: int | None = None,
    existing_names: frozenset[str] | None = None,
    tmp_bucket: str = "",
    region: str = "",
    hub_account_id: str | None = None,
    identity_center_start_url: str | None = None,
    identity_center_role_name: str | None = None,
    approved_plan_pointer_key: str | None = None,
    pipeline: str | None = None,
    run_succeeded: bool = True,
    include_compact_summary: bool = False,
    folder_urls: dict[str, str] | None = None,
) -> str:
    """Render one folder. ``run_succeeded`` says that every folder of its run succeeded."""
    if not is_config_failure({**outcome, "folder": folder}):
        _require_account_id(outcome, folder)
    elif outcome.get("busy"):
        return busy_folder_comment(
            outcome["busy"], action=action, folders=[str(outcome["busy"]["folder"])], pipeline=pipeline, console_url=console_url
        )
    status = outcome.get("status")
    if status == "in_progress":
        reply = str(outcome.get("reply", "Run already in progress."))
        table = _table_row_for_report(
            _report_row({**outcome, "folder": folder}, artifacts, action=action),
            artifacts,
        )
        body = f"Another run holds this folder. {reply}"
        return _wrap_collapsed(_roc.folder_collapse_title(folder, table, drift=action == "drift"), body)
    names = frozenset(artifacts) if existing_names is None else existing_names
    plan_text = _human_plan_text(action, artifacts)
    if _plan_text_withheld(plan_text):
        names = names - _plan_storage_names(action)
    files = _artifact_lines(
        group_specs=_report_artifact_groups(action),
        repo_name=repo_name,
        run_id=str(run_id or ""),
        folder=folder,
        existing_names=names,
        tmp_bucket=tmp_bucket,
        region=region,
        hub_account_id=hub_account_id,
        identity_center_start_url=identity_center_start_url,
        identity_center_role_name=identity_center_role_name,
        pr_number=pr_number,
        action=action,
        approved_plan_pointer_key=approved_plan_pointer_key,
    )
    if status in {"infrastructure_error", "failed"} or outcome.get("succeeded") is False or outcome.get("credential_expired"):
        return _folder_failure(
            folder,
            outcome,
            action=action,
            files=files,
            console_url=console_url,
            pipeline=pipeline,
            artifacts=artifacts,
            folder_urls=folder_urls,
        )
    return _report_folder_comment(
        folder, outcome, artifacts, action=action, files=files,
        plan_file=_human_plan_output_key(action) in names, console_url=console_url,
        pipeline=pipeline, run_succeeded=run_succeeded,
        include_compact_summary=include_compact_summary,
        folder_urls=folder_urls,
    )


def _pipeline_step_lines(
    steps: list[list[str]], outcomes: list[dict[str, Any]]
) -> list[str]:
    by_folder = {str(outcome.get("folder") or ""): outcome for outcome in outcomes}
    return [
        f"- Step {index}/{len(steps)}: {', '.join(inline_code(folder) for folder in folders)}, "
        f"{_pipeline_step_status(folders, by_folder)}"
        for index, folders in enumerate(steps, start=1)
    ]


def _pipeline_step_status(
    folders: list[str], by_folder: dict[str, dict[str, Any]]
) -> str:
    found = [by_folder.get(folder) for folder in folders]
    if not found or any(item is None for item in found):
        return "not run"
    statuses = {str(item.get("status") or "") for item in found if item}
    if statuses & {"failed", "infrastructure_error"} or any(item and item.get("succeeded") is False for item in found):
        return "failed"
    if statuses & {"in_progress", "skipped"}:
        return "not run"
    return "unknown" if "unknown" in statuses else "finished"


def _pipeline_plan_preview_note(action: str) -> str:
    if action == "plan_destroy":
        return (
            "This preview shows only destroy plans, in reverse pipeline order. "
            "Security and cost analysis remain available on a regular single-folder plan."
        )
    return (
        "This preview shows only plans, in the order they interact. "
        "Security and cost analysis remain available on a regular single-folder plan."
    )


def _pipeline_preview_order_label(action: str) -> str:
    return "destroy order" if action == "plan_destroy" else "apply order"


def _pipeline_preview_group_note(action: str) -> str:
    note = "Folders with the same step form one parallel group. "
    if action == "plan_destroy":
        return note + (
            "Destroy takes one folder at a time and starts with the last folder listed in each "
            "group, so the step number in a command does not follow the rows below."
        )
    return note + (
        "Apply takes one folder at a time in the order listed, so the step number in a command "
        "counts folders, not groups."
    )


def _share_room(sizes: list[int], room: int) -> list[int]:
    """Give small plans all they need and split what is left evenly between the large ones."""
    shares = [0] * len(sizes)
    waiting = sorted(range(len(sizes)), key=lambda index: sizes[index])
    while waiting:
        share = max(0, room) // len(waiting)
        index = waiting.pop(0)
        shares[index] = min(sizes[index], share)
        room -= shares[index]
    return shares


def _removal_sections(rows: dict[str, _ReportRow], room: int) -> tuple[list[str], int]:
    """Name what each folder removes within ``room``. Also return how many folders do not fit at all.

    A folder that needs more than its share names fewer resources and says how many are left out.
    """

    def section(folder: str, limit: int = MAX_LISTED_RESOURCES) -> str:
        return "\n".join(["", f"{inline_code(folder)} removes:", "", *rows[folder].facts.removal_lines(limit)])

    folders = [folder for folder, row in rows.items() if row.facts.removals]
    sections = [section(folder) for folder in folders]
    # One more for the line end that joins a section to the next one.
    shares = _share_room([len(text) + 1 for text in sections], room)
    shown = []
    for folder, text, share in zip(folders, sections, shares):
        limit = MAX_LISTED_RESOURCES
        while len(text) >= share and limit > 1:
            limit -= 1
            text = section(folder, limit)
        if len(text) < share:
            shown.append(text)
    return shown, len(folders) - len(shown)


def _pipeline_preview_title(rows: list[_ReportRow], action: str, pipeline: str | None) -> str:
    name = f" {inline_code(pipeline)}" if pipeline else ""
    label = "Pipeline destroy plan" if action == "plan_destroy" else "Pipeline plan"
    known = [row for row in rows if not row.failed and not row.not_run and not row.result_unknown]
    open_rows = len(rows) - len(known)
    totals = [sum(values) for values in zip(*(row.facts.counts or (0, 0, 0) for row in known))]
    if all(row.facts.complete or row.facts.unchanged for row in known) and known:
        replaced = sum(len([item for item in row.facts.changes if item.get("action") == "replace"]) for row in known)
        pairs = ((totals[2] - replaced, "to delete"), (replaced, "to replace"), (totals[0] - replaced, "to create"), (totals[1], "to update"))
    else:
        pairs = tuple(zip(reversed(totals or [0, 0, 0]), ("to destroy, replacements included", "to change", "to add")))
    words = ", ".join(f"{count} {word}" for count, word in pairs if count)
    if not words:
        words = "no resource changes" if known else "no plan totals"
    icon = "⚠️ " if known and totals[2] else ""
    if open_rows:
        others = f". Others: {words}" if known else ""
        return f"## {icon}{label}{name}: {_folder_count(open_rows)} without a result{others}"
    return f"## {icon}{label}{name}: {words}"


def pipeline_plan_preview_comment(
    outcomes: list[dict[str, Any]],
    artifacts_by_folder: dict[str, dict[str, str]],
    *,
    action: str = "plan",
    steps: list[list[str]] | None = None,
    pipeline: str | None = None,
    last_step: int | None = None,
    notice_chars: int = 0,
    run_id: str = "",
) -> str:
    """Focused pipeline plan preview without security, cost, or per-folder report sections.

    ``last_step`` counts folders, as ``step <n>`` does. None means that the progress is not known.
    ``notice_chars`` is the length of the notice that the caller puts above this text. The totals, the
    line of each folder and the next step get their room first, then the checks, the names of what is
    removed and the plan texts.
    """
    by_folder = {str(item.get("folder") or ""): item for item in outcomes}
    planned = [(index, folder) for index, folders in enumerate(steps or [], start=1) for folder in folders]
    ordered = [by_folder[folder] for _, folder in planned if folder in by_folder]
    rows: dict[str, _ReportRow] = {}
    shown: dict[str, str] = {}
    for item in ordered:
        folder = str(item["folder"])
        artifacts = artifacts_by_folder.get(folder, {})
        facts, masked = read_plan(_human_plan_text(action, artifacts))
        rows[folder] = replace(_report_row(item, artifacts, action=action, facts=facts), security="not run", cost="N/A")
        if masked is not None and not facts.matches_configuration:
            shown[folder] = _for_comment(masked)
    step_count = len(steps) if steps else 1
    title = _pipeline_preview_title(list(rows.values()), action, pipeline)
    parallel_groups = any(len(folders) > 1 for folders in steps or [])
    lines = [
        f"**{_folder_count(len(rows))}, in {_pipeline_preview_order_label(action)}**",
        "",
    ]
    header, sep = _roc.pipeline_preview_table_header()
    lines += [header, sep]
    for index, folder in planned:
        row = rows.get(folder)
        result = (
            f"{row.icon()} {row.result_words()}"
            if row
            else "❔ no result recorded"
        )
        lines.append(
            _roc.pipeline_preview_table_line(f"{index}/{step_count}", folder, result, folder_urls=None)
        )
    # A denied plan has totals too, but nothing of it can be applied.
    known = [row.facts for row in rows.values() if not row.failed and not row.not_run and not row.result_unknown]
    if any(facts.native_totals() for facts in known):
        add, change, destroy = (sum(values) for values in zip(*(facts.counts or (0, 0, 0) for facts in known)))
        lines += ["", f"The plans print this as {add} to add, {change} to change, {destroy} to destroy in total. "
                      "A replacement counts as one add and one destroy."]
    overview = "\n".join(lines)
    scope_parts = [_pipeline_plan_preview_note(action)]
    if parallel_groups:
        scope_parts.insert(0, _pipeline_preview_group_note(action))
    scope_block = _wrap_collapsed("Scope of this preview", "\n\n".join(scope_parts))
    checkpoint_block = (
        _wrap_collapsed(
            "Checkpoint progress on this pull request head",
            _roc.pipeline_checkpoint_progress_body(last_step, step_count),
        )
        if pipeline
        else ""
    )
    changed = any(row.changes_detected for row in rows.values())
    # The gate of a pipeline reads the settings of every folder, so one refusal stops it.
    review_only = _review_only_lines(ordered, action, whole_pipeline=True) if changed else ""
    unread = _review_unread_notice(ordered, action, whole_pipeline=True) if changed else ""
    for notice in (review_only, unread):
        if notice:
            overview = f"{notice}\n\n{overview}"
    closing_details = "\n\n".join(block for block in (scope_block, checkpoint_block) if block)
    texts = [(index, folder, _human_plan_text(action, artifacts_by_folder.get(folder, {}))) for index, folder in planned]
    texts = [
        (index, folder, text) for index, folder, text in texts
        if text.strip() and not (folder in rows and rows[folder].facts.matches_configuration)
    ]
    blocks = [reason for _, folder, text in texts if (reason := _not_shown(f"The plan text of {inline_code(folder)}", text))]
    texts = [item for item in texts if not item[2].startswith(_REJECTED)]
    # The whole text is masked before any cut, and only once.
    safe_texts = []
    for _, folder, text in texts:
        if folder in shown:
            safe_texts.append(shown[folder])
            continue
        _, masked = read_plan(text)
        safe_texts.append(_for_comment(masked) if masked else _masked_plan(_strip_ansi(text)))
    views = [plan_diff(text, max_chars=_REPORT_PLAN_CHARS) for text in safe_texts]
    titles = [
        f"Step {index}/{step_count} · `{folder}` · {rows[folder].result_words() if folder in rows else 'no result recorded'}"
        for index, folder, _ in texts
    ]
    room = _MAX_COMMENT_CHARS - max(_COMMENT_RESERVE, notice_chars + _HEADER_RESERVE) - _LEFT_OUT_RESERVE
    room -= sum(len(part) + 2 for part in (title, overview, closing_details, *blocks))
    checks = plan_check_section(ordered, max_chars=max(0, min(_MAX_CHECK_CHARS, room - 100)))
    room -= len(checks) + 2
    removals, unnamed = _removal_sections(rows, room)
    room -= sum(len(text) + 1 for text in removals)
    where = f"Read `{_human_plan_output_key(action)}` of each folder in the files of run `{run_id}`." if run_id else (
        "The full plans are stored with the run."
    )
    parts = [title, *([checks] if checks else []), "\n".join([overview, *removals])]
    if unnamed:
        parts.append(
            f"The deleted and replaced resources of {_folder_count(unnamed)} do not fit in this comment. "
            f"{where}"
        )
    shares = _share_room([len(view.text) for view in views], room - sum(_PLAN_BLOCK_CHARS + len(name) for name in titles))
    left_out = 0
    for name, text, view, share in zip(titles, safe_texts, views, shares):
        if not view.text:
            continue
        if share < len(view.text):
            view = plan_diff(text, max_chars=share)
        if view.text:
            blocks.append(_wrap_collapsed(name, _plan_fence(view, full_plan="The full plan is stored with the run.")))
        else:
            left_out += 1
    if left_out:
        blocks.append(
            f"> The plan text of {_folder_count(left_out)} does not fit in this comment. {where}"
        )
    return "\n\n".join(part for part in [*parts, closing_details, *blocks] if part)


def _pipeline_checkpoint_needs_confirmation_note(checkpoint_rows: list[dict[str, Any]]) -> bool:
    if not checkpoint_rows:
        return False
    last = checkpoint_rows[-1]
    if last.get("confirmation_status") == "Confirmation required":
        return True
    return last.get("result_label") == "Plan ready ⏳"


def _pipeline_mutation_note(action: str) -> str:
    if action == "destroy":
        return (
            "> [!CAUTION]\n"
            "> This pipeline was previewed with `tf plan --destroy pipeline <name>`. "
            "Destroy runs in reverse pipeline order. Before each folder is destroyed, "
            "openci-tf requires a fresh destroy plan using the state left by the previous "
            "checkpoint. That exact pinned destroy plan requires its own confirmation."
        )
    return (
        "> [!IMPORTANT]\n"
        "> This pipeline was previewed with `tf plan pipeline <name>`. Before each folder "
        "is applied, openci-tf requires a fresh plan using the state left by the previous "
        "checkpoint. That exact pinned plan requires its own confirmation."
    )


def _pipeline_mutation_result_label(action: str, *, succeeded: bool) -> str:
    if action == "apply":
        return "Apply succeeded ✅" if succeeded else "Apply failed ❌"
    return "Destroy succeeded ✅" if succeeded else "Destroy failed ❌"


def _pipeline_mutation_plan_label(action: str, *, replanned: bool) -> str:
    if replanned:
        return "Replanned after prior checkpoint"
    if action == "destroy":
        return "Fresh destroy plan"
    return "Fresh plan"


# One registry item holds up to 50 checkpoint rows and at most 400 KiB of UTF-8.
_CHECKPOINT_PLAN_BYTES = 6_000
# The line that the size limit puts in the place of the end of a long entry.
_CLIPPED = re.compile(r"\.\.\. \d+ more lines (?:of this resource )?not shown")


def checkpoint_plan(plan_text: str | None) -> dict[str, str]:
    """Return the masked, bounded plan that a stored checkpoint row may keep."""
    if not plan_text:
        return {}
    if plan_text.startswith(_REJECTED):
        return {"plan_diff": plan_text, "plan_omitted": ""}
    masked = _masked_plan(_strip_ansi(plan_text))
    room = _CHECKPOINT_PLAN_BYTES
    view = plan_diff(masked, max_chars=room)
    while (size := len(view.text.encode())) > _CHECKPOINT_PLAN_BYTES:
        room = room * _CHECKPOINT_PLAN_BYTES // size
        view = plan_diff(masked, max_chars=room)
    return {"plan_diff": view.text, "plan_omitted": view.omitted}


def _mask_stored_diff(text: str) -> str:
    """Mask a stored diff again. The redactor reads native lines, so the gutter is set aside."""
    lines = text.split("\n")
    native = [line[2:] for line in lines]
    masked: list[str] = []
    start = 0
    # A clipped entry has no closing line, so the text after it is read on its own.
    for index in [*(index for index, line in enumerate(native) if _CLIPPED.fullmatch(line)), len(native)]:
        if start < index:
            masked += _masked_plan("\n".join(native[start:index])).split("\n")
        masked += native[index:index + 1]
        start = index + 1
    if masked == native:
        return text
    gutters = [""] * len(masked)
    for _, old, old_end, new, new_end in SequenceMatcher(None, native, masked, autojunk=False).get_opcodes():
        for offset in range(min(old_end - old, new_end - new)):
            gutters[new + offset] = lines[old + offset][:2]
    return "\n".join(f"{gutter or '  '}{line}".rstrip() for gutter, line in zip(gutters, masked))


def stored_checkpoint_row(row: dict[str, Any]) -> dict[str, Any]:
    """Return an earlier row with its plan masked by the current rules, ready to show and to store.

    Rows from before ``plan_diff`` hold the plan text as the tool printed it.
    """
    kept = {name: value for name, value in row.items() if name != "plan_show_text"}
    text = row.get("plan_diff")
    if text is None:
        return {**kept, **checkpoint_plan(row.get("plan_show_text"))}
    return kept if text.startswith(_REJECTED) else {**kept, "plan_diff": _mask_stored_diff(text)}


def _checkpoint_plan_block(row: dict[str, Any]) -> str:
    stored = stored_checkpoint_row(row)
    text = stored.get("plan_diff")
    if not text:
        return ""
    if reason := _not_shown("The approved plan text", text):
        return reason
    return _plan_fence(PlanDiff(text, str(stored.get("plan_omitted") or "")), full_plan="The full plan is stored with the run.")


def pipeline_mutation_aggregate_comment(
    *,
    action: str,
    pipeline: str,
    checkpoint_count: int,
    checkpoint_rows: list[dict[str, Any]],
    footer: str | None = None,
    metadata_lines: list[str] | None = None,
    cumulative_succeeded: int | None = None,
    cumulative_failed: int | None = None,
    reserved_text: str = "",
    current_step: int | None = None,
) -> str:
    """Render one stable aggregate pipeline apply/destroy checkpoint comment.

    A run that stops early does not update it, so it speaks only of confirmed results.
    """
    if not checkpoint_rows:
        raise ValueError("checkpoint_rows must be non-empty")
    succeeded = (
        cumulative_succeeded
        if cumulative_succeeded is not None
        else sum(1 for row in checkpoint_rows if row.get("succeeded") is True)
    )
    failed = (
        cumulative_failed
        if cumulative_failed is not None
        else sum(1 for row in checkpoint_rows if row.get("succeeded") is False)
    )
    remaining = max(checkpoint_count - succeeded - failed, 0)
    last = next((row for row in checkpoint_rows if row["checkpoint_index"] == current_step), checkpoint_rows[-1])
    lines = [
        f"## Pipeline {action} {inline_code(pipeline)}: last recorded result is "
        f"step {last['checkpoint_index']} of {checkpoint_count}, {last['result_label']}",
        "",
        f"**{checkpoint_count} checkpoint{'s' if checkpoint_count != 1 else ''}** · **{succeeded} confirmed succeeded**"
        + (f" · **{failed} failed**" if failed else "")
        + (f" · **{remaining} without a confirmed result**" if remaining else ""),
        "",
        "A run that stopped has its own comment and is not counted here. Check for a newer one before you continue.",
        "",
    ]
    if _pipeline_checkpoint_needs_confirmation_note(checkpoint_rows):
        lines += [_pipeline_mutation_note(action), ""]
    for row in checkpoint_rows:
        plan_label = row.get("plan_label") or _pipeline_mutation_plan_label(
            action, replanned=bool(row.get("replanned_after_prior"))
        )
        totals = applied_words(row.get("apply_result"))
        lines.append(
            f"- Step {row['checkpoint_index']}/{checkpoint_count} · {inline_code(row['folder'])}: {row['result_label']}"
            + (f", {totals}" if totals else "")
            + f" · {plan_label} · {row['confirmation_status']}"
        )
    summary = "\n".join(lines) + "\n"
    details = []
    for row in checkpoint_rows:
        if plan := _checkpoint_plan_block(row):
            account = f" · {row['account_id']}" if row.get("account_id") else ""
            title = f"Step {row['checkpoint_index']}/{checkpoint_count} · `{row['folder']}`{account} · approved plan"
            details.append("\n\n" + _wrap_collapsed(title, plan))
    suffix = f"\n\n{footer}" if footer else ""
    if metadata_lines:
        suffix += "\n\n" + run_details("\n".join(metadata_lines))

    # Leave room for the command header and managed marker added at posting.
    # Omit older plans whole so nested details cannot swallow the next commands.
    max_chars = _MAX_COMMENT_CHARS - len(reserved_text)
    body_chars = max_chars - len(suffix)
    body_bytes = 65_536 - len((reserved_text + suffix).encode())
    body = summary + "".join(details)
    while details and (len(body) > body_chars or len(body.encode()) > body_bytes):
        details.pop(0)
        body = summary + _TRUNCATION_NOTE + "".join(details)
    return bound_comment(body, max_chars=max_chars, suffix=suffix)


def summary(
    outcomes: list[dict[str, Any]],
    artifacts_by_folder: dict[str, dict[str, str]] | None = None,
    *,
    action: str = "plan",
    folder_urls: dict[str, str] | None = None,
    commit_hash: str = "",
    console_url: str | None = None,
    steps: list[list[str]] | None = None,
    pipeline: str | None = None,
    run_succeeded: bool = True,
) -> str:
    if action in {"plan", "plan_destroy", "drift", "report"}:
        return _report_summary(
            outcomes,
            artifacts_by_folder,
            action=action,
            folder_urls=folder_urls,
            steps=steps,
            pipeline=pipeline,
            run_succeeded=run_succeeded,
        )
    if action in {"apply", "destroy"}:
        return _mutation_summary(
            outcomes,
            action=action,
            folder_urls=folder_urls,
        )
    raise ValueError(f"unsupported summary action: {action}")
