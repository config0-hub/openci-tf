# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Say in one GitHub commit status how the plan of one folder ended.

Only a verified plan whose totals are known is a success. The words hold counts and the place
of an error. They never hold a resource name, a value or the text of an error.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from src.core.registry_schema import folder_opaque_key, normalize_folder_path
from src.domain.engine.checks import blocks_mutation
from src.domain.formatters.outcome_text import plan_facts
from src.domain.run.outcome import is_config_failure

# GitHub cuts or refuses longer descriptions.
MAX_DESCRIPTION_CHARS = 140
# A branch rule names the whole context, so these texts must never change.
_CONTEXTS = {"plan": "openci-tf/plan", "plan_destroy": "openci-tf/destroy-plan"}
_NAMES = {"plan": "Plan", "plan_destroy": "Destroy plan"}
# Lowercase printable ASCII with single spaces. GitHub can read any other path as the same name as another one.
_PLAIN_PATH = re.compile(r"[!-@\[-~]+(?: [!-@\[-~]+)*")
# A path that already ends like a code gets one of its own, so no plain name looks like a coded one.
_CODE_ENDING = re.compile(r" \[[0-9a-f]+\]$")
# A folder name is easy to vary in case, so a short code could be matched on purpose.
_CODE_CHARS = 16
# The folder did not run. Another run can hold it, and then that run reports it.
_NOT_RUN = frozenset({"in_progress", "skipped", "not_applicable"})
# The poller writes this text when it stops waiting. The command itself may still run.
_WAIT_ENDED = "done marker deadline exceeded"


@dataclass(frozen=True)
class CommitStatus:
    state: str
    context: str
    description: str


def _context(action: str, folder: str) -> str:
    """Name the status of one folder. It depends on the folder alone, so every plan replaces the last.

    GitHub ignores case here. Without the code a pass of ``infra/a`` could hide a failure of
    ``infra/A``. Two names are equal only when the paths are, because a plain name never ends like a
    code. A path has at most 192 bytes, so the name always fits GitHub's 255 characters.
    """
    path = normalize_folder_path(folder)
    plain = _PLAIN_PATH.fullmatch(path) and not _CODE_ENDING.search(path)
    code = "" if plain else f" [{folder_opaque_key(path)[:_CODE_CHARS]}]"
    return f"{_CONTEXTS[action]}: {path}{code}"


def _status(action: str, folder: object, state: str, words: str) -> CommitStatus:
    return CommitStatus(state, _context(action, str(folder)), f"{_NAMES[action]} {words}")


def _fits(action: str, words: str) -> bool:
    return len(f"{_NAMES[action]} {words}") <= MAX_DESCRIPTION_CHARS


def _failure_words(details: object) -> str:
    """Give the number of errors and the place of the first. A place that does not fit is left out."""
    if not isinstance(details, Mapping):
        return "failed"
    count = details.get("error_count")
    words = f"failed: {count} error{'' if count == 1 else 's'}" if type(count) is int and count > 0 else "failed"
    file, line = details.get("file"), details.get("line")
    if not isinstance(file, str) or not file.isprintable():
        return words
    return f"{words}, first at {file}" + (f" line {line}" if type(line) is int else "")


def folder_commit_status(
    outcome: Mapping[str, Any], *, action: str, plan_text: str, verified: bool
) -> CommitStatus | None:
    """Return the status of one finished folder, or None when this run has nothing to report on it.

    ``verified`` says that the run manifest proved which files belong to this run.
    """
    status, folder = str(outcome.get("status") or ""), outcome.get("folder")
    if action not in _CONTEXTS or status in _NOT_RUN or is_config_failure(dict(outcome)):
        return None
    checks, details = outcome.get("checks"), outcome.get("failure_details")
    if outcome.get("credential_expired"):
        return _status(action, folder, "failure", "failed: the AWS credentials expired")
    if checks and any(check.get("status") == "deny" for check in checks):
        return _status(action, folder, "failure", "denied by a plan check")
    if str(outcome.get("error") or "").startswith(_WAIT_ENDED):
        return _status(action, folder, "error", "has no result: it did not finish in time")
    if checks is not None and not details and blocks_mutation(checks):
        return _status(action, folder, "error", "has a plan check without a result")
    # A folder that failed can reach the run as a bare infrastructure error. Its details prove the failure.
    if status == "infrastructure_error" and not details:
        return _status(action, folder, "error", "has no result: the run did not finish")
    if details or status in {"failed", "infrastructure_error"} or outcome.get("succeeded") is False:
        words = _failure_words(details)
        return _status(action, folder, "failure", words if _fits(action, words) else "failed: see the comment")
    facts = plan_facts(plan_text)
    if outcome.get("succeeded") is not True or status not in {"", "succeeded"} or not verified or not facts.known:
        return _status(action, folder, "error", "result unknown: do not read this as no changes")
    words = f"passed: {facts.words()}"
    return _status(action, folder, "success", words if _fits(action, words) else "passed: see the comment for the totals")


def stopped_commit_status(folder: str, *, action: str) -> CommitStatus | None:
    """Return the status of a folder whose run stopped before it could report the folder."""
    if action not in _CONTEXTS:
        return None
    return _status(action, folder, "error", "has no result: the run stopped early")
