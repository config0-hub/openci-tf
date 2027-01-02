# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Summary tables and collapsed evidence for plan, drift, and report PR comments."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from src.core.terminal_evidence import redact_output_text
from src.domain.formatters.outcome_text import inline_code
from src.domain.formatters.plan_diff import PlanDiff, plan_diff
from src.domain.formatters.tfsec_findings import _artifact_skipped, _strip_ansi, tfsec_summary_line

_SCAN_OUTPUT_CHARS = 8_000

_FenceFn = Callable[[str, str], str]
_WrapCollapsedFn = Callable[[str, str], str]


def extract_plan_summary(plan_output: str) -> dict[str, str] | None:
    clean = _strip_ansi(plan_output)
    match = re.search(
        r"Plan:\s+(?:(?P<import>\d+)\s+to\s+import,\s+)?(?P<add>\d+)\s+to\s+add,\s+(?P<change>\d+)\s+to\s+change,"
        r"\s+(?P<destroy>\d+)\s+to\s+destroy",
        clean,
    )
    if match:
        return {name: number for name, number in match.groupdict().items() if number is not None}
    if "No changes." in clean or "No changes to infrastructure" in clean:
        return {"add": "0", "change": "0", "destroy": "0"}
    return None


def extract_infracost_monthly(text: str) -> str:
    if not text:
        return "N/A"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "N/A"
    if data.get("skipped"):
        return "not configured"
    monthly_cost = data.get("totalMonthlyCost")
    if monthly_cost is None:
        return "N/A"
    formatted = f"${float(monthly_cost):.2f}" if float(monthly_cost) > 0 else "$0"
    diff_cost = data.get("diffTotalMonthlyCost")
    if diff_cost and float(diff_cost) != 0:
        prefix = "+" if float(diff_cost) > 0 else ""
        formatted += f" ({prefix}${float(diff_cost):.2f})"
    return formatted


def html_escape(text: str) -> str:
    return html.escape(text, quote=False)


def wrap_collapsed(summary_line: str, body: str) -> str:
    """One closed disclosure. Backticks in the summary become HTML code spans."""
    title = re.sub(r"`([^`]*)`", r"<code>\1</code>", html_escape(summary_line))
    return f"<details>\n<summary>{title}</summary>\n\n{body.rstrip()}\n\n</details>"


def child_collapsible(summary_line: str, body: str, *, wrap_collapsed: _WrapCollapsedFn) -> str:
    return wrap_collapsed(summary_line, body)


def bounded_scan_text(text: str, *, max_chars: int = _SCAN_OUTPUT_CHARS) -> str:
    """Redact every secret shape, then crop at a whole line so a cut cannot leak a span."""
    redacted = redact_output_text(_strip_ansi(text))
    if len(redacted) <= max_chars:
        return redacted
    return redacted[:max_chars].rsplit("\n", 1)[0]


def init_status_icon(text: str) -> str:
    if not text:
        return "❔"
    return "✅" if "successfully initialized" in _strip_ansi(text).lower() else "❔"


def validate_status_icon(text: str) -> str:
    if not text:
        return "❔"
    clean = _strip_ansi(text).lower()
    return "✅" if "success!" in clean or "configuration is valid" in clean else "❌"


def setup_status_icon(init_text: str, validate_text: str) -> str:
    icons = {init_status_icon(init_text), validate_status_icon(validate_text)}
    if "❌" in icons:
        return "❌"
    if "❔" in icons:
        return "❔"
    return "✅"


def setup_failed(init_text: str, validate_text: str) -> bool:
    return setup_status_icon(init_text, validate_text) == "❌"


def plan_counts_text(counts: tuple[int, int, int] | None) -> str:
    if counts is None:
        return "❔"
    add, change, destroy = counts
    return f"✅ {add:+d} ~{change} -{destroy}"


def result_column_label(*, drift: bool) -> str:
    return "Drift" if drift else "Plan"


def action_heading(action: str) -> str:
    if action == "plan_destroy":
        return "## openci-tf plan --destroy"
    if action == "report":
        return "## openci-tf report"
    return f"## openci-tf {action}"


def action_type_line(action: str) -> str:
    return {
        "plan": "**Type:** Plan",
        "plan_destroy": "**Type:** Destroy plan",
        "drift": "**Type:** Drift check",
        "report": "**Type:** Report",
    }[action]


def folder_table_cell(folder: str, folder_urls: dict[str, str] | None) -> str:
    from src.domain.formatters.command_text import sanitize_command_line

    label = sanitize_command_line(folder)
    if folder_urls and folder in folder_urls:
        return f"[`{label}`]({folder_urls[folder]})"
    return f"`{label}`"


def security_status_icon(tfsec_json: str) -> str:
    security, _ = tfsec_summary_line(tfsec_json)
    if security == "clean":
        return "✅"
    if security in {"critical", "high"}:
        return "🛑"
    if security in {"medium", "low"}:
        return "⚠️"
    return "❔"


def security_table_label(tfsec_json: str, *, scans: bool = True, tfsec_output: str = "") -> str:
    del tfsec_output
    if not scans:
        return "—"
    security, count = tfsec_summary_line(tfsec_json)
    if security == "clean":
        return "✅ none"
    if security in {"critical", "high", "medium", "low"}:
        noun = "finding" if count == 1 else "findings"
        return f"{security_status_icon(tfsec_json)} {security.upper()}" + (
            f" · {count} {noun}" if count is not None else ""
        )
    return "❔"


def cost_table_label(infracost_json: str, *, scans: bool) -> str:
    if not scans:
        return "—"
    monthly = extract_infracost_monthly(infracost_json)
    if monthly == "not configured":
        return "not configured"
    if monthly == "N/A":
        return "❔"
    formatted = monthly if monthly.startswith("$") else f"${monthly}"
    return f"{formatted}/mo" if monthly != "$0" else "✅ $0/mo"


@dataclass(frozen=True)
class TableRow:
    folder: str
    setup_icon: str
    setup_bad: bool
    plan_cell: str
    security_cell: str
    cost_cell: str
    attention: bool


def summary_table_header(*, drift: bool) -> tuple[str, str]:
    plan = result_column_label(drift=drift)
    header = f"| Folder | Setup | {plan} | Security | Cost |"
    sep = "|--------|-------|" + ("-" * (len(plan) + 2)) + "|----------|------|"
    return header, sep


def summary_table_line(row: TableRow, *, folder_urls: dict[str, str] | None) -> str:
    folder = folder_table_cell(row.folder, folder_urls)
    return f"| {folder} | {row.setup_icon} | {row.plan_cell} | {row.security_cell} | {row.cost_cell} |"


def folder_collapse_title(folder: str, row: TableRow, *, drift: bool) -> str:
    plan = result_column_label(drift=drift)
    return (
        f"{folder} · {plan} {row.plan_cell} · Setup {row.setup_icon} · "
        f"Security {row.security_cell} · Cost {row.cost_cell}"
    )


def setup_collapsible(
    init_text: str,
    validate_text: str,
    *,
    wrap_collapsed: _WrapCollapsedFn,
    note: str = "",
) -> str:
    parts: list[str] = []
    if note:
        parts.append(note)
    parts.extend(
        [
            f"terraform init {init_status_icon(init_text)}",
            f"terraform validate {validate_status_icon(validate_text)}",
        ]
    )
    if init_text.strip():
        parts.append(f"**init.out**\n\n```\n{bounded_scan_text(init_text)}\n```")
    if validate_text.strip():
        parts.append(f"**validate.out**\n\n```\n{bounded_scan_text(validate_text)}\n```")
    body = "\n\n".join(parts)
    return child_collapsible(f"Setup {setup_status_icon(init_text, validate_text)}", body, wrap_collapsed=wrap_collapsed)


def drift_collapsible_icon(*, changes_detected: bool | None) -> str:
    """Icon for nested drift evidence. Uses Collect's bool only, not plan text counts."""
    if changes_detected is True:
        return "❌"
    if changes_detected is False:
        return "✅"
    return "❔"


def plan_collapsible(
    plan_text: str,
    *,
    drift: bool,
    changes_detected: bool | None = None,
    plan_view_factory: Callable[[str, int], PlanDiff],
    plan_fence: Callable[[PlanDiff, str], str],
    fenced_block: _FenceFn,
    wrap_collapsed: _WrapCollapsedFn,
    max_chars: int,
    full_plan_note: str,
    rejected_note: str,
) -> str:
    if plan_text.startswith(rejected_note.split(":")[0]):
        return child_collapsible("Plan ❔", fenced_block(_strip_ansi(plan_text).strip()), wrap_collapsed=wrap_collapsed)
    clean = _strip_ansi(plan_text)
    if not clean.strip():
        return child_collapsible(
            "Plan ❔", "The plan text is not available here.", wrap_collapsed=wrap_collapsed
        )
    view = plan_view_factory(plan_text, max_chars)
    if not view.text:
        return ""
    body = plan_fence(view, full_plan_note)
    counts = None
    if parsed := extract_plan_summary(clean):
        counts = (int(parsed.get("add", 0)), int(parsed.get("change", 0)), int(parsed.get("destroy", 0)))
    if drift:
        label = "Drift"
        icon = drift_collapsible_icon(changes_detected=changes_detected)
    else:
        label = "Plan"
        icon = "❔" if counts is None else "✅"
    return child_collapsible(f"{label} {icon}", body, wrap_collapsed=wrap_collapsed)


def tfsec_collapsible(
    tfsec_json: str,
    tfsec_output: str,
    *,
    scans: bool,
    fenced_block: _FenceFn,
    wrap_collapsed: _WrapCollapsedFn,
) -> str:
    if not scans:
        return scan_not_run_collapsible("Security", wrap_collapsed=wrap_collapsed)
    if tfsec_json and _artifact_skipped(tfsec_json, "not run"):
        return child_collapsible("Security —", "Security scan not run.", wrap_collapsed=wrap_collapsed)
    security, finding_count = tfsec_summary_line(tfsec_json) if tfsec_json else ("unknown", None)
    if security == "unknown":
        return child_collapsible(
            "Security ❔",
            "Security output unavailable.",
            wrap_collapsed=wrap_collapsed,
        )
    readable = bounded_scan_text(tfsec_output) if _strip_ansi(tfsec_output).strip() else ""
    if security == "clean" and not readable.strip():
        readable = "Structured scan results reported no findings."
    elif not readable.strip():
        if finding_count:
            noun = "finding" if finding_count == 1 else "findings"
            readable = (
                f"Structured scan results reported {finding_count} {noun}. "
                "Raw scanner output is not in the run files."
            )
        else:
            readable = "Structured scan results recorded a finding. Raw scanner output is not in the run files."
    return child_collapsible(
        f"Security {security_status_icon(tfsec_json)}",
        fenced_block(readable),
        wrap_collapsed=wrap_collapsed,
    )


def scan_not_run_collapsible(kind: str, *, wrap_collapsed: _WrapCollapsedFn) -> str:
    return child_collapsible(f"{kind} —", "—", wrap_collapsed=wrap_collapsed)


def infracost_collapsible(
    infracost_json: str,
    infracost_output: str,
    *,
    scans: bool,
    fenced_block: _FenceFn,
    wrap_collapsed: _WrapCollapsedFn,
) -> str:
    if not scans:
        return scan_not_run_collapsible("Cost", wrap_collapsed=wrap_collapsed)
    if infracost_json and _artifact_skipped(infracost_json, "not run"):
        return ""
    monthly = extract_infracost_monthly(infracost_json)
    title = {
        "not configured": "Cost · not configured",
        "N/A": "Cost · ❔",
    }.get(monthly, f"Cost · {monthly}/mo")
    if monthly == "N/A":
        return child_collapsible("Cost · ❔", "Cost output unavailable.", wrap_collapsed=wrap_collapsed)
    body = (
        "Cost output unavailable."
        if not infracost_output.strip()
        else fenced_block(bounded_scan_text(infracost_output))
    )
    return child_collapsible(title, body, wrap_collapsed=wrap_collapsed)


def build_table_row(
    *,
    folder: str,
    action: str,
    outcome: dict[str, Any],
    artifacts: dict[str, str],
    counts: tuple[int, int, int] | None,
    changes_detected: bool | None,
    security: str,
    finding_count: int | None,
    failed: bool,
    busy: bool,
    skipped: bool,
    result_unknown: bool,
    scans: bool,
) -> TableRow:
    init_text = artifacts.get("init.out", "")
    validate_text = artifacts.get("validate.out", "")
    setup_bad = False if busy or skipped else setup_failed(init_text, validate_text)
    setup_icon = "—" if busy or skipped else setup_status_icon(init_text, validate_text)
    drift = action == "drift"
    if failed:
        plan_cell = "❌ failed"
    elif busy:
        plan_cell = "⏭️ blocked"
    elif skipped:
        plan_cell = "⏭️ not run"
    elif setup_bad:
        plan_cell = "—"
    elif result_unknown or changes_detected is None:
        plan_cell = "❔"
    elif drift:
        plan_cell = "❌ drift" if changes_detected else "✅ clean"
    else:
        plan_cell = plan_counts_text(counts)
    if failed or busy or skipped:
        security_cell = "—"
    elif not scans and drift:
        security_cell = "—"
    elif security == "unknown":
        security_cell = "❔"
    else:
        security_cell = security_table_label(
            artifacts.get("tfsec.json", ""),
            scans=scans,
            tfsec_output=artifacts.get("tfsec.output", ""),
        )
    if action == "plan_destroy" or busy or skipped:
        cost_cell = "—"
    else:
        cost_cell = cost_table_label(artifacts.get("infracost.json", ""), scans=scans)
    attention = (
        failed
        or busy
        or result_unknown
        or setup_bad
        or changes_detected is True
        or security in {"critical", "high", "medium", "low"}
        or (scans and security == "unknown")
    )
    return TableRow(
        folder=folder,
        setup_icon=setup_icon,
        setup_bad=setup_bad,
        plan_cell=plan_cell,
        security_cell=security_cell,
        cost_cell=cost_cell,
        attention=attention,
    )


def compose_summary_table(
    rows: list[TableRow],
    *,
    action: str,
    folder_urls: dict[str, str] | None,
    wrap_collapsed: _WrapCollapsedFn,
) -> list[str]:
    del wrap_collapsed
    drift = action == "drift"
    header, sep = summary_table_header(drift=drift)
    lines: list[str] = ["", header, sep]
    lines.extend(summary_table_line(row, folder_urls=folder_urls) for row in rows)
    return lines


def summary_table_markdown(
    rows: list[TableRow],
    *,
    action: str,
    folder_urls: dict[str, str] | None,
) -> str:
    """One Markdown table block with single newlines between rows (no blank lines inside)."""
    drift = action == "drift"
    header, sep = summary_table_header(drift=drift)
    body = [header, sep, *(summary_table_line(row, folder_urls=folder_urls) for row in rows)]
    return "\n".join(body)


def compact_read_only_summary_lines(
    title: str,
    rows: list[TableRow],
    *,
    action: str,
    folder_urls: dict[str, str] | None,
    wrap_collapsed: _WrapCollapsedFn,
) -> list[str]:
    """Visible heading and one summary table row before collapsed folder evidence."""
    return [title, *compose_summary_table(rows, action=action, folder_urls=folder_urls, wrap_collapsed=wrap_collapsed)]


def mutation_action_column(action: str) -> str:
    return "Destroy" if action == "destroy" else "Apply"


def mutation_table_header(action: str) -> tuple[str, str]:
    column = mutation_action_column(action)
    header = f"| Folder | Approved plan | {column} |"
    sep = "|--------|---------------|" + ("-" * (len(column) + 2)) + "|"
    return header, sep


def approved_plan_table_cell(*, has_plan: bool, state: str) -> str:
    if has_plan:
        return "✅"
    if state == "skipped":
        return "—"
    return "❔"


def mutation_outcome_table_cell(state: str, entry: str) -> str:
    icons = {"succeeded": "✅", "failed": "❌", "unknown": "❔", "skipped": "⏭️"}
    icon = icons.get(state, "❔")
    return f"{icon} {entry}" if entry else icon


def mutation_table_line(
    folder: str,
    *,
    approved_cell: str,
    action_cell: str,
    folder_urls: dict[str, str] | None,
) -> str:
    folder_col = folder_table_cell(folder, folder_urls)
    return f"| {folder_col} | {approved_cell} | {action_cell} |"


def pipeline_preview_table_header() -> tuple[str, str]:
    header = "| Step | Folder | Result |"
    sep = "|------|--------|--------|"
    return header, sep


def pipeline_preview_table_line(
    step_label: str,
    folder: str,
    result_cell: str,
    *,
    folder_urls: dict[str, str] | None,
) -> str:
    folder_col = folder_table_cell(folder, folder_urls)
    return f"| {step_label} | {folder_col} | {result_cell} |"


def pipeline_checkpoint_progress_body(last_step: int | None, checkpoint_count: int) -> str:
    """Facts only. ``last_step`` is None when the registry could not be read."""
    if last_step is None:
        return "Recorded checkpoint progress is not available. The registry could not be read."
    if last_step == 0:
        return (
            f"No checkpoint of this pipeline has succeeded on this pull request head yet "
            f"({checkpoint_count} step{'s' if checkpoint_count != 1 else ''})."
        )
    return (
        f"The last succeeded checkpoint on this pull request head is step {last_step} "
        f"of {checkpoint_count}."
    )