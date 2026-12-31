# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shallow clone a repo to read .openci_tf configs."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from typing import Optional

from src.core.logging import get_logger
from src.platform.git.origin import validate_clone_source

logger = get_logger(__name__)


def _git_auth_env(token: Optional[str]) -> dict[str, str] | None:
    """Return an environment that authenticates Git, or None to inherit this one.

    A command line shows in process listings and in the text of a timeout error.
    """
    if not token:
        return None
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    index = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    return {
        **os.environ,
        "GIT_CONFIG_COUNT": str(index + 1),
        f"GIT_CONFIG_KEY_{index}": "http.extraHeader",
        f"GIT_CONFIG_VALUE_{index}": f"Authorization: Basic {auth}",
    }


_GIT_TRANSPORT_GUARDS = [
    "-c",
    "protocol.file.allow=never",
    "-c",
    "protocol.ext.allow=never",
]


def shallow_clone(
    git_url: str,
    *,
    repo_name: str,
    commit_hash: Optional[str] = None,
    branch: Optional[str] = None,
    token: Optional[str] = None,
    no_checkout: bool = False,
) -> str:
    """Shallow clone a repo to a temp directory. Returns the clone path.

    The clone is depth=1 — just enough to read config files.
    """
    validated_url = validate_clone_source(git_url, repo_name)
    with ExitStack() as failure:
        clone_dir = tempfile.mkdtemp(prefix="openci-tf-clone-")
        failure.callback(cleanup_clone, clone_dir)
        _checkout(validated_url, clone_dir, token, commit_hash, branch, no_checkout=no_checkout)
        failure.pop_all()
    return clone_dir


def _checkout(
    validated_url: str, clone_dir: str, token: str | None, commit_hash: str | None, branch: str | None,
    *, no_checkout: bool,
) -> None:
    auth_env = _git_auth_env(token)

    if commit_hash and not branch:
        # The fetch is the first network trip, so an unreachable remote reports the fetch error here.
        for setup_cmd in (
            ["git", "init", "-q", clone_dir],
            ["git", "-C", clone_dir, "remote", "add", "origin", validated_url],
        ):
            setup_result = subprocess.run(setup_cmd, capture_output=True, text=True, timeout=60)
            if setup_result.returncode != 0:
                logger.error("Git clone failed")
                raise RuntimeError("git clone failed")
        fetch_cmd = [
            "git", *_GIT_TRANSPORT_GUARDS, "-C", clone_dir, "fetch", "--depth", "1", "origin", commit_hash,
        ]
        fetch_result = subprocess.run(fetch_cmd, capture_output=True, text=True, timeout=60, env=auth_env)
        if fetch_result.returncode != 0:
            raise RuntimeError("git fetch of pinned commit failed")
        if no_checkout:
            return
        checkout_cmd = ["git", *_GIT_TRANSPORT_GUARDS, "-C", clone_dir, "checkout", commit_hash]
        checkout_result = subprocess.run(checkout_cmd, capture_output=True, text=True, timeout=60, env=auth_env)
        if checkout_result.returncode != 0:
            raise RuntimeError("git checkout of pinned commit failed")
        return

    cmd = ["git", *_GIT_TRANSPORT_GUARDS, "clone", "--depth", "1"]
    if no_checkout:
        cmd.append("--no-checkout")
    if branch:
        cmd.extend(["--branch", branch])
    cmd.extend([validated_url, clone_dir])

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=60,
        env=auth_env,
    )
    if result.returncode != 0:
        logger.error("Git clone failed")
        raise RuntimeError("git clone failed")


def cleanup_clone(clone_dir: str) -> None:
    """Remove the temporary clone directory."""
    if os.path.isdir(clone_dir):
        shutil.rmtree(clone_dir, ignore_errors=True)


_MAX_RULE_FILES = 128
_MAX_RULE_BYTES = 256 * 1024
_GIT_ID = re.compile(r"[0-9a-f]{40}")


def _git(directory: str, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", directory, *args], capture_output=True, timeout=60)
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed reading trusted rules")
    return result.stdout


def _rules_tree(directory: str, commit: str) -> str | None:
    # A missing path is off only after successful listings. In particular, a
    # link or submodule in place of the parent must not look like absence.
    for path in (".openci_tf", ".openci_tf/rules"):
        entry = _git(directory, "ls-tree", "-z", commit, "--", path)
        if not entry:
            return None
        match = re.fullmatch(rb"040000 tree ([0-9a-f]{40})\t" + re.escape(path.encode()) + b"\0", entry)
        if not match:
            raise ValueError(f"expected a Git directory at {path}")
    return match[1].decode("ascii")


def _rule_blobs(directory: str, tree: str) -> dict[str, str]:
    listing = _git(directory, "ls-tree", "-rlz", tree)
    blobs: dict[str, str] = {}
    total = 0
    for entry in listing.removesuffix(b"\0").split(b"\0"):
        header, _, raw_path = entry.partition(b"\t")
        mode, kind, oid, size = header.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("trusted rules must be regular files")
        path = raw_path.decode("utf-8")
        if (not path.isprintable() or "\\" in path or len(raw_path) > 1024
                or any(part in ("", ".", "..", ".git") for part in path.split("/"))):
            raise ValueError("invalid trusted rule path")
        if not path.endswith(".rego"):
            continue
        total += int(size)
        if total > _MAX_RULE_BYTES or len(blobs) >= _MAX_RULE_FILES:
            raise ValueError("trusted rules exceed package limits")
        blobs[path] = oid.decode("ascii")
    if not blobs or not total:
        raise ValueError("trusted rules directory contains no usable Rego files")
    return blobs


def resolve_rules(git_url: str, *, repo_name: str, token: str) -> tuple[str | None, str | None]:
    """Pin the registered remote's default branch, independently of the PR checkout."""
    directory = shallow_clone(git_url, repo_name=repo_name, token=token, no_checkout=True)
    try:
        commit = _git(directory, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
        if not _GIT_ID.fullmatch(commit):
            raise ValueError("invalid trusted rules commit")
        tree = _rules_tree(directory, commit)
        if tree is None:
            return None, None
        _rule_blobs(directory, tree)
        return commit, tree
    finally:
        cleanup_clone(directory)


def read_rules(
    git_url: str, *, repo_name: str, token: str, rules_commit: str, rules_tree: str
) -> dict[str, bytes]:
    """Read only tracked blobs at the run's pin, never working-tree files."""
    if not _GIT_ID.fullmatch(rules_commit) or not _GIT_ID.fullmatch(rules_tree):
        raise ValueError("invalid trusted rules pin")
    directory = shallow_clone(git_url, repo_name=repo_name, token=token, commit_hash=rules_commit)
    try:
        if _rules_tree(directory, rules_commit) != rules_tree:
            raise ValueError("trusted rules tree mismatch")
        return {
            path: _git(directory, "cat-file", "blob", oid)
            for path, oid in _rule_blobs(directory, rules_tree).items()
        }
    finally:
        cleanup_clone(directory)
