# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Parse the deliberately small, safe ``tf`` comment grammar."""
import re

from src.core.models import Command
from src.domain.run.request import NotificationTarget, RunRequestValidationError, build_run_request


class ParseError(ValueError):
    public_reason: str | None = None

    @classmethod
    def syntax(cls, reason: str) -> "ParseError":
        """Only publish grammar text, never input tokens or exception details."""
        error = cls(reason)
        error.public_reason = reason
        return error


_PUBLIC_VERBS = frozenset({"plan", "report", "apply", "destroy"})


def accepted_verbs() -> tuple[str, ...]:
    return tuple(sorted(_PUBLIC_VERBS))


def pipeline_plan_command(action: str, pipeline: str) -> str:
    plan = "tf plan --destroy" if action == "destroy" else "tf plan"
    return f"{plan} pipeline {pipeline}"


def command_for(
    action: str, *, folders: list[str] | None = None, pipeline: str | None = None, step: int | None = None
) -> str | None:
    """Return the command that requests exactly this, or None when no command can say it.

    The webhook parses a comment and then builds a run request, and either one can refuse it.
    """
    wanted = list(folders or [])
    target = ",".join(wanted) if pipeline is None else f"pipeline {pipeline}{f' step {step}' if step else ''}"
    text = f"tf {'plan --destroy' if action == 'plan_destroy' else action} {target}".rstrip(" ")
    try:
        parsed = parse_command(text)
        request = build_run_request(
            trigger_id="suggestion",
            commit_hash="0" * 40,
            action=parsed.effective_action,
            folder_mode="pipeline" if parsed.pipeline else "all" if parsed.all_flag else "explicit",
            folders=parsed.folders,
            idempotency_key="suggestion",
            notification_target=NotificationTarget("registry"),
            ingress_source="github",
            pipeline=parsed.pipeline,
            pipeline_step=parsed.pipeline_step,
        )
    except (ParseError, RunRequestValidationError):
        return None
    # A mutation of a pipeline without a step starts at step 1.
    wanted_step = (step or 1) if pipeline and action in {"apply", "destroy"} else None
    meant = (request.action, request.folders, request.pipeline, request.pipeline_step)
    return text if meant == (action, wanted, pipeline, wanted_step) and parsed.confirm_token is None else None


_CONFIRM_TOKEN = re.compile(r"^[0-9a-f]{6,8}$")
_PIPELINE_NAME = re.compile(r"^[A-Za-z0-9_./-]+$")
_PIPELINE_STEP = re.compile(r"^[1-9][0-9]*$")
_LINE_BOUNDARIES = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def parse_command(text: str) -> Command:
    if any(char in text for char in _LINE_BOUNDARIES):
        raise ParseError.syntax("tf commands must be a single line")
    tokens = text.strip().split()
    if len(tokens) < 2 or tokens[0].lower() != "tf":
        raise ParseError.syntax("expected: tf <verb> [folder-or-csv]")
    verb = tokens[1].lower()
    if verb == "validate":
        raise ParseError.syntax("validate is not a supported command; use tf plan")
    if verb == "drift":
        # Pipeline drift stays supported; bare and folder-targeted drift are not.
        if len(tokens) > 2 and tokens[2].lower() == "pipeline":
            return _parse_read_only_pipeline_command(verb, tokens[2:], destroy_flag=False)
        raise ParseError.syntax("tf drift is only supported as tf drift pipeline <name>")
    if verb not in _PUBLIC_VERBS:
        raise ParseError.syntax("unknown verb")

    if verb in {"apply", "destroy"}:
        return _parse_mutating_command(verb, tokens[2:])

    destroy_flag = False
    rest = tokens[2:]
    if rest and rest[0] == "--destroy":
        if verb != "plan":
            raise ParseError.syntax("--destroy is only valid with tf plan")
        destroy_flag = True
        rest = rest[1:]

    if rest and rest[0].lower() == "pipeline":
        return _parse_read_only_pipeline_command(verb, rest, destroy_flag=destroy_flag)

    if verb == "report":
        if rest:
            raise ParseError.syntax(
                "tf report does not accept folder targets; use tf plan <folder-or-csv> for one or more folders"
            )
        return Command(action=verb, all_flag=True, destroy_flag=destroy_flag)

    plan = "tf plan --destroy" if destroy_flag else "tf plan"
    if not rest:
        raise ParseError.syntax(f"{plan} requires a folder target")

    if len(rest) > 1:
        raise ParseError.syntax(f"expected: {plan} <folder-or-csv>")

    target = rest[0]
    if target == "all":
        raise ParseError.syntax(
            f"{plan} all is not supported; use explicit folder CSV targets such as {plan} infra/a,infra/b"
        )

    folders = _parse_folder_list([target])
    if not folders:
        if destroy_flag:
            raise ParseError.syntax(f"expected: {plan} <folder-or-csv>")
        raise ParseError.syntax("a folder target is required")
    return Command(action=verb, folders=folders, destroy_flag=destroy_flag)


def _parse_read_only_pipeline_command(
    verb: str,
    tokens: list[str],
    *,
    destroy_flag: bool,
) -> Command:
    if verb == "report":
        raise ParseError.syntax("report is not supported for pipelines")
    if len(tokens) != 2:
        if destroy_flag:
            raise ParseError.syntax("expected: tf plan --destroy pipeline <name>")
        raise ParseError.syntax("expected: tf <verb> [--destroy] pipeline <name>")
    name = _validated_pipeline_name(tokens[1])
    return Command(action=verb, pipeline=name, destroy_flag=destroy_flag)


def _parse_mutating_command(verb: str, tokens: list[str]) -> Command:
    if not tokens:
        raise ParseError.syntax(f"{verb} requires folder targets or 'confirm <token>'")
    if tokens[0].lower() == "pipeline":
        return _parse_mutating_pipeline_command(verb, tokens)
    if tokens[0].lower() == "confirm":
        if len(tokens) != 2:
            raise ParseError.syntax(f"expected: tf {verb} confirm <token>")
        token = tokens[1].lower()
        if not _CONFIRM_TOKEN.fullmatch(token):
            raise ParseError.syntax("confirm token must be 6-8 lowercase hex characters")
        return Command(action=verb, confirm_token=token)
    if len(tokens) > 1:
        raise ParseError.syntax(f"expected: tf {verb} <folders>")
    target = tokens[0]
    if target == "all":
        raise ParseError.syntax(f"{verb} does not support 'all'; specify explicit folders")
    folders = _parse_folder_list([target])
    if not folders:
        raise ParseError.syntax("a folder target is required")
    if verb == "destroy" and len(folders) > 1:
        raise ParseError.syntax(
            "multi-folder destroy is not supported; use tf destroy pipeline <name> "
            "for ordered destroy"
        )
    return Command(action=verb, folders=folders)


def _parse_mutating_pipeline_command(verb: str, tokens: list[str]) -> Command:
    if len(tokens) not in {2, 4}:
        raise ParseError.syntax(f"expected: tf {verb} pipeline <name> [step <n>]")
    name = _validated_pipeline_name(tokens[1])
    step = 1
    if len(tokens) == 4:
        if tokens[2].lower() != "step":
            raise ParseError.syntax(f"expected: tf {verb} pipeline <name> [step <n>]")
        if not _PIPELINE_STEP.fullmatch(tokens[3]):
            raise ParseError.syntax("pipeline step must be an integer >= 1")
        step = int(tokens[3])
    return Command(action=verb, pipeline=name, pipeline_step=step)


def _validated_pipeline_name(name: str) -> str:
    if not name.strip():
        raise ParseError.syntax("pipeline name is required")
    if "," in name:
        raise ParseError.syntax("pipeline accepts exactly one name")
    if name == "all":
        raise ParseError.syntax("pipeline name 'all' is reserved")
    if not _PIPELINE_NAME.fullmatch(name):
        raise ParseError.syntax("invalid pipeline name")
    return name


def _parse_folder_list(tokens: list[str]) -> list[str]:
    raw = " ".join(tokens)
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part or any(char.isspace() for char in part) for part in parts):
        return []
    return parts
