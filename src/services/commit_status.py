# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Post the plan result of each folder as a GitHub commit status, next to the merge button.

The comment is the result. A status that cannot be posted is logged and never fails the run,
because the credential of an existing install may not have the permission.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError  # type: ignore[import-not-found]

from src.core.logging import get_logger
from src.domain.formatters.commit_status import CommitStatus, folder_commit_status, stopped_commit_status
from src.platform.github.client import GitHubCallError, create_commit_status

logger = get_logger(__name__)

_NO_PERMISSION = "the GitHub credential may not write commit statuses, see docs/GITHUB_TOKEN.md"


@dataclass
class CommitStatusPublisher:
    """The statuses of one run on its pinned commit.

    Call it while the run still holds the lock of the folder. Then no later run of that folder
    can have posted, and this result cannot replace a newer one.
    """

    repo_name: str
    commit_hash: str
    action: str
    run_id: str
    read_token: Callable[[], str]
    _token: str | None = field(default=None, repr=False)
    _stopped: bool = False

    def publish(
        self, outcome: Mapping[str, Any], *, plan_text: str, verified: bool, target_url: str | None = None
    ) -> bool:
        """Post the result of one folder. Return True only when GitHub accepted it."""
        return self._post(
            folder_commit_status(outcome, action=self.action, plan_text=plan_text, verified=verified), target_url
        )

    def publish_stopped(self, folder: str, *, target_url: str | None = None) -> bool:
        """Say that this run started the folder and stopped without reporting it."""
        return self._post(stopped_commit_status(folder, action=self.action), target_url)

    def _post(self, status: CommitStatus | None, target_url: str | None) -> bool:
        """After a failure ask no more, so a missing permission or an outage costs one call."""
        if status is None or self._stopped:
            return False
        try:
            if self._token is None:
                self._token = self.read_token()
        except GitHubCallError as error:
            # The run has just used this credential, so 422 means that the App lacks the permission.
            return self._stop(_reason(error, refused=(403, 404, 422)), error.status_code)
        except (ValueError, BotoCoreError, ClientError) as error:
            # A stored path or GitHub App credential that cannot be used raises ValueError.
            return self._stop(type(error).__name__)
        try:
            create_commit_status(
                self.repo_name,
                self.commit_hash.lower(),
                state=status.state,
                context=status.context,
                description=status.description,
                target_url=target_url,
                token=self._token,
            )
        except GitHubCallError as error:
            if error.status_code == 422:
                # GitHub refuses this one, for example after 1000 statuses. Another folder can still pass.
                self._log("GitHub refused it", 422)
                return False
            return self._stop(_reason(error, refused=(403, 404)), error.status_code)
        except ValueError as error:
            return self._stop(str(error))
        return True

    def _stop(self, reason: str, status_code: int | None = None) -> bool:
        self._stopped = True
        self._log(reason, status_code)
        return False

    def _log(self, reason: str, status_code: int | None) -> None:
        logger.warning(
            "commit status not posted: %s", reason,
            extra={"run_id": self.run_id, "repo": self.repo_name, "action": self.action, "status_code": status_code},
        )


def _reason(error: GitHubCallError, *, refused: tuple[int, ...]) -> str:
    if error.rate_limited:
        return "GitHub rate limit"
    return _NO_PERMISSION if error.status_code in refused else str(error)
