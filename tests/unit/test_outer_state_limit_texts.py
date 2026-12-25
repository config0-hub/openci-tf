# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the resolve step says when its state is one byte over each outer limit."""

from __future__ import annotations

import pytest

from src.core.errors import ConfigResolutionError
from src.domain.engine.outer_map_state import validate_outer_resolve_result


def _resolve_result(*, account_pad: int = 0, webhook_pad: int = 0) -> dict:
    """Fifty folders whose projected failure outcomes come close to the aggregate limit.

    ``account_pad`` adds bytes to the state and to the outcomes. ``webhook_pad``
    adds bytes to the state only.
    """
    items = [
        {
            "run_id": "r" * 32,
            "folder": f"{index:02d}" + "f" * 785,
            "account_id": "123456789012",
            "attempt": 0,
        }
        for index in range(50)
    ]
    items[-1]["account_id"] += "0" * account_pad
    return {
        "run_id": "r" * 32,
        "action": "plan",
        "settings": {},
        "webhook_info": {"pad": "w" * webhook_pad},
        "map_shared": {"repo_name": "org/repo"},
        "map_items": items,
        "outcomes": [],
        "skipped": [],
    }


# Each pad puts the state exactly one byte over. The failure outcomes are the
# largest of the five projected shapes, so they are the ones that go over.
@pytest.mark.parametrize(
    ("pads", "text"),
    [
        (
            {"webhook_pad": 164_571},
            "outer state exceeds Step Functions budget at validate-and-resolve (209001 bytes)",
        ),
        (
            {"account_pad": 50},
            "outer map outcomes exceed aggregate budget (215001 bytes)",
        ),
        (
            {"webhook_pad": 1_722},
            "outer state exceeds Step Functions budget at post-map (261101 bytes)",
        ),
    ],
)
def test_exception_text_just_over_each_limit(pads, text):
    with pytest.raises(ConfigResolutionError) as caught:
        validate_outer_resolve_result(_resolve_result(**pads))

    assert str(caught.value) == text
