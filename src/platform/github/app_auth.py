# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Turn the stored GitHub control credential into a token for the GitHub API and Git.

The credential is a personal access token, or a JSON object for a GitHub App that the
user owns. For an App, every call signs a short-lived JWT and asks GitHub for a new
installation token, limited to the registered repository and to what a run needs.
"""

from __future__ import annotations

import base64
import json
import re
import sys
import time
from dataclasses import dataclass, field

from src.platform.github.client import GitHubCallError, call_github, create_webhook, retrying_session

# What a run needs. Registration may use more of what the App was granted.
RUNTIME_PERMISSIONS = {
    "contents": "read",
    "issues": "write",
    "metadata": "read",
    "pull_requests": "write",
}
WEBHOOK_PERMISSIONS = {"metadata": "read", "repository_hooks": "write"}
# Never part of RUNTIME_PERMISSIONS: GitHub refuses the whole token when one permission was not
# granted, and an App that was installed before this one existed must keep working.
STATUS_PERMISSIONS = {"metadata": "read", "statuses": "write"}

_FIELDS = frozenset({"app_id", "installation_id", "private_key", "repository"})
_POSITIVE_ID = re.compile(r"[1-9][0-9]{0,19}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_CLOCK_SKEW_SECONDS = 60
_JWT_LIFETIME_SECONDS = 540


class GitHubAppCredentialError(ValueError):
    """The stored GitHub App credential cannot be used. The text never holds the key."""


@dataclass(frozen=True)
class GitHubAppCredential:
    app_id: str
    installation_id: str
    repository: str
    private_key: str = field(repr=False)


class InstallationToken(str):
    """An installation token that knows the login GitHub gives its comments."""

    bot_login: str


def parse_app_credential(raw: str) -> GitHubAppCredential | None:
    """Return the GitHub App credential, or None when the value is a plain token."""
    if not raw.lstrip().startswith("{"):
        return None
    try:
        values = json.loads(raw)
    except ValueError:
        raise GitHubAppCredentialError("GitHub App credential is not valid JSON") from None
    if set(values) != _FIELDS or not all(isinstance(value, str) for value in values.values()):
        raise GitHubAppCredentialError(
            f"GitHub App credential must hold exactly these strings: {', '.join(sorted(_FIELDS))}"
        )
    for name in ("app_id", "installation_id"):
        if not _POSITIVE_ID.fullmatch(values[name]):
            raise GitHubAppCredentialError(f"GitHub App credential {name} must be a positive integer")
    if not _REPOSITORY.fullmatch(values["repository"]):
        raise GitHubAppCredentialError("GitHub App credential repository must be owner/repo")
    return GitHubAppCredential(**values)


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def app_jwt(credential: GitHubAppCredential, now: int) -> str:
    """Sign the RS256 JWT that proves the caller is the App."""
    # Loaded here so installs with a personal access token do not need the package.
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    try:
        key = load_pem_private_key(credential.private_key.encode(), password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm):
        raise GitHubAppCredentialError("GitHub App private key is not a usable PEM key") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubAppCredentialError("GitHub App private key must be an RSA key")
    claims = {
        "iat": now - _CLOCK_SKEW_SECONDS,
        "exp": now + _JWT_LIFETIME_SECONDS,
        "iss": credential.app_id,
    }
    signed = ".".join(
        _base64url(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"alg": "RS256", "typ": "JWT"}, claims)
    )
    return f"{signed}.{_base64url(key.sign(signed.encode(), padding.PKCS1v15(), SHA256()))}"


def create_installation_token(
    credential: GitHubAppCredential, *, permissions: dict[str, str] = RUNTIME_PERMISSIONS
) -> InstallationToken:
    """Ask GitHub for a new token, good for one hour and for the registered repository only."""
    session = retrying_session()
    session.headers.update({
        "Authorization": f"Bearer {app_jwt(credential, int(time.time()))}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    # An installation token cannot read /user. The App's slug names its bot account.
    slug = call_github(session, "GET", "/app", "GitHub App identity lookup").get("slug")
    if not isinstance(slug, str) or not slug:
        raise GitHubCallError("GitHub App identity lookup returned no slug")
    issued = call_github(
        session,
        "POST",
        f"/app/installations/{credential.installation_id}/access_tokens",
        "GitHub App installation token request",
        {"repositories": [credential.repository.split("/")[1]], "permissions": permissions},
    )
    value = issued.get("token")
    if not isinstance(value, str) or not value:
        raise GitHubCallError("GitHub App installation token request returned no token")
    token = InstallationToken(value)
    token.bot_login = f"{slug}[bot]"
    return token


def resolve_github_token(raw: str, *, permissions: dict[str, str] = RUNTIME_PERMISSIONS) -> str:
    """Return the personal access token as stored, or a new installation token."""
    credential = parse_app_credential(raw)
    if credential is None:
        return raw.strip()
    return create_installation_token(credential, permissions=permissions)


def require_repository(credential: GitHubAppCredential, repo: str) -> None:
    """Refuse a credential that was stored for another repository."""
    if credential.repository.casefold() != repo.casefold():
        raise GitHubAppCredentialError(
            f"GitHub App credential is stored for {credential.repository}, not {repo}"
        )


def main(argv: list[str] | None = None) -> int:
    """Create the repository webhook with the stored credential.

    Stdin holds the webhook secret, a NUL byte and the credential, so neither is an argument.
    """
    import argparse

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--repo", required=True, help="GitHub repository as owner/repo")
    parser.add_argument("--webhook-url", required=True, help="URL that GitHub delivers events to")
    args = parser.parse_args(argv)
    secret, _, raw = sys.stdin.read().partition("\0")
    if not secret.strip() or not raw.strip():
        print("ERROR: the webhook secret or the GitHub credential is empty", file=sys.stderr)
        return 1
    try:
        token = raw.strip()
        credential = parse_app_credential(raw)
        if credential is not None:
            require_repository(credential, args.repo)
            token = create_installation_token(credential, permissions=WEBHOOK_PERMISSIONS)
        hook_id = create_webhook(args.repo, args.webhook_url, secret, token)
    except (GitHubAppCredentialError, GitHubCallError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(f"created webhook {hook_id} for {args.repo}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
