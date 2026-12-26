# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""STS AssumeRole helper."""

from functools import lru_cache

import boto3


@lru_cache(maxsize=1)
def _sts_client():
    """Return the client of the Lambda role. Never keep one built from passed credentials."""
    return boto3.client("sts")


def get_caller_account_id(credentials: dict[str, str] | None = None) -> str:
    """Return the AWS caller account, optionally for freshly assumed credentials."""
    if credentials is None:
        client = _sts_client()
    else:
        client = boto3.client(
            "sts",
            aws_access_key_id=credentials["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=credentials["AWS_SECRET_ACCESS_KEY"],
            aws_session_token=credentials["AWS_SESSION_TOKEN"],
        )
    return str(client.get_caller_identity()["Account"])


def assume_role(
    role_arn: str,
    session_name: str = "openci-tf",
    duration_seconds: int = 3600,
    external_id: str | None = None,
    policy_json: str | None = None,
) -> dict[str, str]:
    """Assume an IAM role. Returns temp creds as env var dict."""
    request = {"RoleArn": role_arn, "RoleSessionName": session_name, "DurationSeconds": duration_seconds}
    if external_id is not None:
        request["ExternalId"] = external_id
    if policy_json is not None:
        request["Policy"] = policy_json
    resp = _sts_client().assume_role(**request)
    creds = resp["Credentials"]
    return {
        "AWS_ACCESS_KEY_ID": creds["AccessKeyId"],
        "AWS_SECRET_ACCESS_KEY": creds["SecretAccessKey"],
        "AWS_SESSION_TOKEN": creds["SessionToken"],
    }
