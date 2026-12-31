# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""GitHub clone origin validation."""

import base64
import subprocess
import traceback
from pathlib import Path

import pytest

from src.platform.git import clone

from src.platform.git.origin import canonical_github_https_url, validate_clone_source
from src.services.run_folder import prepare_and_submit

_REPO = "org/repo"
_FULL_SHA = "a" * 40
_CLONE_TOKEN = "/openci-tf/clone-token/test"


def test_canonical_github_https_url():
    assert canonical_github_https_url(_REPO) == "https://github.com/org/repo.git"


@pytest.mark.parametrize(
    "git_url",
    [
        "https://github.com/org/repo.git",
        "https://github.com/org/repo",
    ],
)
def test_validate_clone_source_accepts_canonical_repo(git_url: str):
    assert validate_clone_source(git_url, _REPO) == "https://github.com/org/repo.git"


@pytest.mark.parametrize(
    "git_url,repo_name",
    [
        ("https://attacker.example/repo.git", _REPO),
        ("file:///etc/passwd", _REPO),
        ("https://github.com/org/repo.git", "other/repo"),
        ("https://user:pass@github.com/org/repo.git", _REPO),
        ("https://github.com/org/repo.git?evil=1", _REPO),
        ("https://github.com/org/repo.git#fragment", _REPO),
        ("https://github.com/org/../evil.git", _REPO),
        ("git@github.com:org/repo.git", _REPO),
    ],
)
def test_validate_clone_source_rejects_untrusted_or_mismatched(git_url: str, repo_name: str):
    with pytest.raises(ValueError):
        validate_clone_source(git_url, repo_name)


def test_clone_inputs_rejects_untrusted_git_url_before_token_fetch(monkeypatch):
    monkeypatch.setattr(
        prepare_and_submit,
        "get_github_token",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("token must not be fetched")),
    )
    event = {
        "repo_name": _REPO,
        "git_url": "https://attacker.example/repo.git",
        "commit_hash": _FULL_SHA,
        "ssm_openci_tf_github_token": _CLONE_TOKEN,
    }
    with pytest.raises(ValueError, match="host is not allowed"):
        prepare_and_submit._clone_inputs(event)


_TOKEN = "ghs_123_installation-token"
_ENCODED = base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()


@pytest.mark.parametrize("pin", [{"commit_hash": _FULL_SHA}, {"branch": "main"}, {"no_checkout": True}])
def test_a_git_timeout_never_holds_the_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path, pin: dict[str, object]
) -> None:
    commands: list[list[str]] = []

    def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if "init" in command or "remote" in command:
            return subprocess.CompletedProcess(command, 0, "", "")
        raise subprocess.TimeoutExpired(command, 60)

    monkeypatch.setattr(clone.subprocess, "run", run)
    monkeypatch.setattr(clone.tempfile, "tempdir", str(tmp_path))

    with pytest.raises(subprocess.TimeoutExpired) as error:
        clone.shallow_clone(canonical_github_https_url(_REPO), repo_name=_REPO, token=_TOKEN, **pin)

    seen = repr(commands) + repr(error.value) + "".join(traceback.format_exception(error.value)) + caplog.text
    assert _TOKEN not in seen and _ENCODED not in seen
    assert not list(tmp_path.iterdir())


def test_git_reads_the_token_from_its_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "test.kept")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "yes")

    def read(name: str) -> str:
        command = ["git", "config", "--get", name]
        return subprocess.check_output(command, env=clone._git_auth_env(_TOKEN), text=True).strip()

    assert read("http.extraHeader") == f"Authorization: Basic {_ENCODED}"
    assert read("test.kept") == "yes"
    assert clone._git_auth_env("") is None


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(root), "-c", "user.name=test", "-c", "user.email=test@example.org", *args],
        text=True,
    ).strip()


@pytest.fixture
def default_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "remote"
    root.mkdir()
    _git(root, "init", "-b", "production")
    _git(root, "commit", "--allow-empty", "-m", "initial")
    # Keep origin validation and real clone/fetch. Only the test transport is local.
    url = canonical_github_https_url(_REPO)
    monkeypatch.setattr(clone, "_GIT_TRANSPORT_GUARDS", ["-c", f"url.{root.as_uri()}.insteadOf={url}"])
    monkeypatch.setattr(clone.tempfile, "tempdir", str(tmp_path))
    return root


def _commit(root: Path) -> str:
    _git(root, "add", ".")
    _git(root, "commit", "-m", "change")
    return _git(root, "rev-parse", "HEAD")


def test_rules_follow_remote_head_once_and_read_pinned_blobs_after_branch_moves(default_branch: Path) -> None:
    root = default_branch
    source = dict(git_url=canonical_github_https_url(_REPO), repo_name=_REPO, token="")
    assert clone.resolve_rules(**source) == (None, None)
    rules = root / ".openci_tf/rules"
    (rules / "nested").mkdir(parents=True)
    rule = rules / "nested/check.rego"
    rule.write_text("package trusted")
    (rules / "other.json").write_text("{}")
    commit = _commit(root)
    tree = _git(root, "rev-parse", "HEAD:.openci_tf/rules")
    _git(root, "checkout", "-b", "pull-request")
    rule.write_text("package untrusted")
    _commit(root)
    _git(root, "checkout", "production")
    assert clone.resolve_rules(**source) == (commit, tree)
    for iteration in range(2):
        assert clone.read_rules(**source, rules_commit=commit, rules_tree=tree) == {
            "nested/check.rego": b"package trusted"
        }
        rule.write_text(f"package changed{iteration}")
        _commit(root)
    with pytest.raises(ValueError, match="tree mismatch"):
        clone.read_rules(**source, rules_commit=commit, rules_tree="1" * 40)
    with pytest.raises(RuntimeError, match="fetch"):
        clone.read_rules(**source, rules_commit="2" * 40, rules_tree=tree)
    assert not list(root.parent.glob("openci-tf-clone-*"))


def test_pinned_shallow_clone_returns_the_pr_files(default_branch: Path) -> None:
    root = default_branch
    (root / "main.tf").write_text("# base")
    _commit(root)
    _git(root, "checkout", "-b", "pull-request")
    (root / "main.tf").write_text("# changed by the PR")
    (root / "added.tf").write_text("# added by the PR")
    commit = _commit(root)
    _git(root, "checkout", "production")
    (root / "later.tf").write_text("# merged after the PR branched")
    _commit(root)

    directory = clone.shallow_clone(canonical_github_https_url(_REPO), repo_name=_REPO, commit_hash=commit, token="")

    files = {item.name: item.read_text() for item in Path(directory).iterdir() if item.name != ".git"}
    assert files == {"main.tf": "# changed by the PR", "added.tf": "# added by the PR"}
    assert _git(Path(directory), "rev-parse", "HEAD") == commit
    assert _git(Path(directory), "rev-list", "--count", "HEAD") == "1"


def test_resolve_rules_skips_checkout(default_branch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rules = default_branch / ".openci_tf/rules"
    rules.mkdir(parents=True)
    (rules / "check.rego").write_text("package trusted")
    commit = _commit(default_branch)
    tree = _git(default_branch, "rev-parse", "HEAD:.openci_tf/rules")
    cleanup = clone.cleanup_clone

    def inspect_clone(directory: str) -> None:
        assert {item.name for item in Path(directory).iterdir()} == {".git"}
        cleanup(directory)

    monkeypatch.setattr(clone, "cleanup_clone", inspect_clone)
    assert clone.resolve_rules(canonical_github_https_url(_REPO), repo_name=_REPO, token="") == (commit, tree)


def test_present_but_unusable_or_unreadable_rules_are_not_off(default_branch: Path) -> None:
    root = default_branch
    source = dict(git_url=canonical_github_https_url(_REPO), repo_name=_REPO, token="")
    rules = root / ".openci_tf/rules"
    rules.mkdir(parents=True)
    (rules / "README").touch()
    _commit(root)
    with pytest.raises(ValueError, match="no usable"):
        clone.resolve_rules(**source)
    (rules / "link.rego").symlink_to("README")
    _commit(root)
    with pytest.raises(ValueError, match="regular files"):
        clone.resolve_rules(**source)
    (rules / "link.rego").unlink()
    (rules / "big.rego").write_bytes(b"a" * (256 * 1024 + 1))
    _commit(root)
    with pytest.raises(ValueError, match="limits"):
        clone.resolve_rules(**source)
    root.rename(root.parent / "unreachable")
    with pytest.raises(RuntimeError, match="clone failed"):
        clone.resolve_rules(**source)
    assert not list(root.parent.glob("openci-tf-clone-*"))
