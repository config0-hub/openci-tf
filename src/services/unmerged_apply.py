# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Find the unmerged pull request that last applied to a Terraform state.

Advice only: a registry or GitHub failure is logged and never fails the caller.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field

from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-not-found]

from src.core.logging import get_logger
from src.domain.formatters.unmerged_apply import UnmergedApply
from src.platform.aws.run_registry import (
    RunRegistryError,
    get_folder_submission,
    get_state_mutation,
)
from src.platform.github.client import GitHubCallError, PullRequestSummary, get_pull_request_summary

logger = get_logger(__name__)

_REGISTRY_ERRORS = (BotoCoreError, ClientError, RunRegistryError)


@dataclass
class UnmergedApplyLookup:
    """Lookups for one pull request's run. Each earlier pull request is read once."""

    trigger_id: str
    repo_name: str
    pr_number: int
    read_token: Callable[[], str]
    _summaries: dict[int, PullRequestSummary | None] = field(default_factory=dict)
    _github_failed: bool = False

    def for_run_folder(self, run_id: str, folder: str, attempt: int) -> UnmergedApply | None:
        """Look up the state that this run's folder attempt was submitted against."""
        if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
            return None
        try:
            submission = get_folder_submission(run_id, folder, attempt)
        except _REGISTRY_ERRORS as error:
            self._log_registry_failure(error)
            return None
        location = submission.get("state_location") if submission else None
        return self.for_state(location) if isinstance(location, str) else None

    def for_state(self, state_location: str) -> UnmergedApply | None:
        """Return the earlier apply, unless this pull request or a merged one made it."""
        if not os.environ.get("RUN_REGISTRY_TABLE_NAME"):
            return None
        try:
            latest = get_state_mutation(
                trigger_id=self.trigger_id, repo_name=self.repo_name, state_location=state_location
            )
        except _REGISTRY_ERRORS as error:
            self._log_registry_failure(error)
            return None
        # A destroy leaves nothing of the pull request's that a later plan could remove.
        if not latest or latest["action"] != "apply" or latest["pr_number"] == self.pr_number:
            return None
        number, applied_at = latest["pr_number"], latest["completed_at"]
        summary = self._summary(number)
        if summary is None or summary.merged is None:
            return UnmergedApply(
                number, applied_at, "unknown",
                title=summary.title if summary else None,
                author=summary.author if summary else None,
            )
        if summary.merged:
            return None
        return UnmergedApply(
            number, applied_at, "closed" if summary.state == "closed" else "open",
            title=summary.title, author=summary.author,
        )

    def _summary(self, number: int) -> PullRequestSummary | None:
        """After one GitHub failure ask no more, so an outage costs one timeout."""
        if number not in self._summaries and not self._github_failed:
            try:
                self._summaries[number] = get_pull_request_summary(
                    self.repo_name, number, self.read_token()
                )
            except GitHubCallError as error:
                self._github_failed = True
                logger.warning("earlier pull request not readable: %s", error, extra={"pr_number": number})
        return self._summaries.get(number)

    def _log_registry_failure(self, error: Exception) -> None:
        logger.warning("unmerged apply lookup failed: %s", type(error).__name__, extra={"repo": self.repo_name})
