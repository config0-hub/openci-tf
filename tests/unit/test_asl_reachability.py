# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Semantic ASL reachability for outer Step Functions definitions."""
from __future__ import annotations

import pytest

from tests.helpers.asl_reachability import (
    dangling_transitions,
    invalid_choice_states,
    render_github_pr_delivery_definition,
    render_intent_request_definition,
    render_mutation_outer_definition,
    render_read_outer_definition,
    unreachable_states,
)
from tests.helpers.rendered_run_folder_asl import load_rendered_run_folder_definition


@pytest.mark.parametrize(
    "definition_loader",
    [
        render_read_outer_definition,
        lambda: render_mutation_outer_definition("openci_tf_apply"),
        lambda: render_mutation_outer_definition("openci_tf_destroy"),
    ],
    ids=["read", "apply", "destroy"],
)
def test_outer_definition_states_are_reachable(definition_loader):
    definition = definition_loader()
    unreachable = unreachable_states(definition)
    assert unreachable == [], f"unreachable states: {unreachable}"
    dangling = dangling_transitions(definition)
    assert dangling == [], f"dangling transitions: {dangling}"
    invalid_choices = invalid_choice_states(definition)
    assert invalid_choices == [], f"Choice states without Choices: {invalid_choices}"


@pytest.mark.parametrize(
    "definition_loader",
    [
        lambda: render_intent_request_definition("apply"),
        lambda: render_intent_request_definition("destroy"),
    ],
    ids=["apply-request", "destroy-request"],
)
def test_intent_request_definition_states_are_reachable(definition_loader):
    definition = definition_loader()
    assert definition["StartAt"] == "CreateIntent"
    states = definition["States"]
    assert "RenderPR" not in states
    assert "FinalizeAfterRenderFailure" not in states
    assert "RenderPRFailed" not in states
    assert "RenderPipelineFailure" in states
    assert "StartGithubDelivery" in states
    unreachable = unreachable_states(definition)
    assert unreachable == [], f"unreachable states: {unreachable}"
    dangling = dangling_transitions(definition)
    assert dangling == [], f"dangling transitions: {dangling}"


def test_read_outer_skips_intent_create_machine():
    definition = render_read_outer_definition()
    states = definition["States"]
    assert definition["StartAt"] == "ValidateAndResolve"
    assert "ConfirmApplyIntent" not in states
    assert "ConfirmDestroyIntent" not in states
    assert "CreateIntent" not in states
    assert "StartGithubDelivery" in states
    assert "RouteAfterGithubDelivery" in states


@pytest.mark.parametrize(
    "definition_loader",
    [
        render_read_outer_definition,
        lambda: render_mutation_outer_definition("openci_tf_apply"),
        lambda: render_mutation_outer_definition("openci_tf_destroy"),
    ],
    ids=["read", "apply", "destroy"],
)
def test_github_delivery_defers_terminal_route_until_after_delivery(definition_loader):
    definition = definition_loader()
    states = definition["States"]
    delivery = states["StartGithubDelivery"]
    assert delivery["Next"] == "RouteAfterGithubDelivery"
    route = states["RouteAfterGithubDelivery"]
    assert route["Type"] == "Choice"
    assert route["Default"] == "Done"
    failure_choice = route["Choices"][0]
    assert failure_choice["Next"] == "FinalizeRun"
    and_block = failure_choice["And"]
    assert {item["Variable"] for item in and_block} == {"$.render_flags.execution_failed"}
    assert states["RouteAfterRender"]["Choices"][0]["Next"] == "StartGithubDelivery"


def test_github_pr_delivery_machine_only_replays_publication():
    definition = render_github_pr_delivery_definition()
    assert definition["StartAt"] == "DeliverGithubPR"
    deliver = definition["States"]["DeliverGithubPR"]
    assert deliver["Parameters"]["publish_pending_github_pr"] is True
    assert deliver["Retry"] == [
        {
            "ErrorEquals": [
                "Lambda.ServiceException",
                "Lambda.AWSLambdaException",
                "Lambda.SdkClientException",
                "Lambda.TooManyRequestsException",
                "GitHubCallError",
            ],
            "IntervalSeconds": 2,
            "MaxAttempts": 5,
            "BackoffRate": 2.0,
        }
    ]
    assert "Catch" not in deliver


def test_start_github_delivery_retries_transient_start_and_fails_without_done_swallow():
    definition = render_read_outer_definition()
    start = definition["States"]["StartGithubDelivery"]
    assert start["Parameters"]["Name.$"] == "States.Format('pub-{}', $.run_id)"
    assert start["Next"] == "RouteAfterGithubDelivery"
    assert start["Retry"][0]["MaxAttempts"] == 5
    catches = {item["ErrorEquals"][0]: item["Next"] for item in start["Catch"]}
    assert catches["States.ExecutionAlreadyExists"] == "RouteAfterGithubDelivery"
    assert catches["States.ALL"] == "GithubDeliveryStartFailed"
    failed = definition["States"]["GithubDeliveryStartFailed"]
    assert failed["Type"] == "Fail"


@pytest.mark.parametrize(
    ("definition_loader", "top_level_count", "nested_count", "removed"),
    [
        (
            render_read_outer_definition,
            19,
            2,
            {
                "RunStepFolders",
                "CollectStepOutcomes",
                "AdvanceOrStop",
                "FailRunStepFolders",
                "FailCollectStepOutcomes",
                "RenderEarlyPlaceholder",
                "RouteResolved",
                "RenderNoOp",
                "FailRenderNoOp",
                "RouteAfterFinalize",
                "ConfigResolutionFailed",
                "CreateApplyIntent",
                "CreateDestroyIntent",
                "FailCreateApplyIntent",
                "FailCreateDestroyIntent",
                "PreparePipelineIntent",
                "ParseCommand",
                "FailParseCommand",
                "RouteAction",
                "CreateIntent",
                "RouteAfterIntent",
            },
        ),
        (
            lambda: render_mutation_outer_definition("openci_tf_apply"),
            26,
            5,
            {"RenderEarlyPlaceholder", "ParseCommand", "FailParseCommand"},
        ),
        (
            lambda: render_mutation_outer_definition("openci_tf_destroy"),
            26,
            5,
            {"RenderEarlyPlaceholder", "ParseCommand", "FailParseCommand"},
        ),
    ],
    ids=["read", "apply", "destroy"],
)
def test_rendered_outer_state_counts_and_removed_states(
    definition_loader, top_level_count, nested_count, removed
):
    definition = definition_loader()
    states = definition["States"]
    if definition_loader is render_read_outer_definition:
        assert definition["StartAt"] == "ValidateAndResolve"
    else:
        assert definition["StartAt"] == "RouteAction"
    assert len(states) == top_level_count
    assert (
        sum(
            len(state.get("Iterator", {}).get("States", {}))
            for state in states.values()
        )
        == nested_count
    )
    assert removed.isdisjoint(states)


def test_rendered_read_iterator_delegates_all_child_envelopes_to_one_consumer():
    definition = render_read_outer_definition()
    top_level_states = definition["States"]
    assert top_level_states["NormalizeConfigError"]["Type"] == "Task"
    assert top_level_states["NormalizeConfigError"]["Parameters"] == {
        "normalize_config_error": True,
        "state.$": "$",
    }
    assert top_level_states["NextStep"] == {
        "Type": "Choice",
        "Choices": [{"Variable": "$.map_items[0]", "IsPresent": True, "Next": "RunFolders"}],
        "Default": "RenderPR",
    }
    maps = [name for name, state in top_level_states.items() if state["Type"] == "Map"]
    assert maps == ["RunFolders"]
    run_folders = top_level_states["RunFolders"]
    assert run_folders["ItemsPath"] == "$.map_items"
    assert run_folders["ResultPath"] == "$.outcomes"
    assert run_folders["MaxConcurrency"] == 40
    assert run_folders["Next"] == "RenderPR"
    iterator = run_folders["Iterator"]
    states = iterator["States"]
    assert set(states) == {"RunFolder", "NormalizeFolderOutcome"}
    assert states["RunFolder"]["Next"] == "NormalizeFolderOutcome"
    assert states["RunFolder"]["Catch"][0]["Next"] == "NormalizeFolderOutcome"
    assert states["NormalizeFolderOutcome"]["Type"] == "Task"
    assert states["NormalizeFolderOutcome"]["Parameters"] == {
        "normalize_folder_outcome": True,
        "state.$": "$",
    }
    assert states["RunFolder"]["Parameters"]["StateMachineArn"].endswith(
        ":stateMachine:mock-read"
    )


def _collect_state_names(states: dict) -> list[str]:
    names: list[str] = []

    def visit(state_map: dict) -> None:
        for name, state in state_map.items():
            names.append(name)
            if state.get("Type") == "Map" and "Iterator" in state:
                visit(state["Iterator"].get("States", {}))
            if state.get("Type") == "Parallel":
                for branch in state.get("Branches", []):
                    visit(branch.get("States", {}))

    visit(states)
    return names


@pytest.mark.parametrize(
    "definition_loader",
    [
        render_read_outer_definition,
        lambda: render_mutation_outer_definition("openci_tf_apply"),
        lambda: render_mutation_outer_definition("openci_tf_destroy"),
        lambda: load_rendered_run_folder_definition("read"),
        lambda: load_rendered_run_folder_definition("apply"),
        lambda: load_rendered_run_folder_definition("destroy"),
        lambda: render_intent_request_definition("apply"),
        lambda: render_intent_request_definition("destroy"),
    ],
    ids=[
        "read",
        "apply",
        "destroy",
        "run_folder_read",
        "run_folder_apply",
        "run_folder_destroy",
        "apply_request",
        "destroy_request",
    ],
)
def test_rendered_state_machine_state_names_are_globally_unique(definition_loader):
    definition = definition_loader()
    names = _collect_state_names(definition["States"])
    duplicates = sorted({name for name in names if names.count(name) > 1})
    assert duplicates == [], f"duplicate state names: {duplicates}"


@pytest.mark.parametrize(
    ("resource", "expected_child"),
    [
        ("openci_tf_apply", "mock-apply"),
        ("openci_tf_destroy", "mock-destroy"),
    ],
)
def test_rendered_mutation_graph_is_sequential_fail_fast_and_lane_locked(
    resource, expected_child
):
    definition = render_mutation_outer_definition(resource)
    top_level_states = definition["States"]
    assert top_level_states["NormalizeConfigError"]["Type"] == "Task"
    assert top_level_states["NormalizeConfigError"]["Parameters"] == {
        "normalize_config_error": True,
        "state.$": "$",
    }
    assert top_level_states["NormalizeConfigError"]["Retry"] == [
        {
            "ErrorEquals": [
                "Lambda.ServiceException",
                "Lambda.AWSLambdaException",
                "Lambda.SdkClientException",
                "Lambda.TooManyRequestsException",
            ],
            "IntervalSeconds": 1,
            "MaxAttempts": 3,
            "BackoffRate": 2,
        }
    ]
    assert top_level_states["NormalizeConfigError"]["Catch"] == [
        {
            "ErrorEquals": ["States.ALL"],
            "ResultPath": None,
            "Next": "FailValidateAndResolve",
        }
    ]
    run_folders = top_level_states["RunFoldersSequential"]
    assert run_folders["MaxConcurrency"] == 1
    assert top_level_states["FailRunFolders"]["Result"] == {
        "failed_step": "RunFoldersSequential"
    }
    states = run_folders["Iterator"]["States"]
    assert "SequentialMergeFolderOutcome" not in states
    assert states["SequentialNormalizeFolderOutcome"]["Type"] == "Task"
    assert states["SequentialNormalizeFolderOutcome"]["Parameters"] == {
        "normalize_folder_outcome": True,
        "state.$": "$",
    }
    route = states["SequentialRouteChildOutcome"]
    assert route["Default"] == "SequentialFailFolderIteration"
    assert route["Choices"][0]["Next"] == "SequentialNormalizeFolderOutcome"
    assert states["SequentialFailFolderIteration"] == {
        "Type": "Fail",
        "Error": "FolderExecutionFailed",
        "CausePath": "States.Format('sequential folder execution failed: {}', $.folder)",
    }
    assert states["SequentialRunFolder"]["Parameters"]["StateMachineArn"].endswith(
        f":stateMachine:{expected_child}"
    )
