# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Security tests for package archive construction."""

import base64
import hashlib
import json
import os
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.core.errors import ConfigResolutionError
from src.domain.engine import checks
from src.domain.engine.manifest import BucketSet, ManifestBinding, build_manifest
from src.services.run_folder import prepare_and_submit as prepare
from tests.helpers.frozen_account import frozen_account_fields
from tests.unit.manifest_fixtures import complete_plan_object_mocks
from tests.unit.test_report_fix import _prepare_env
from src.platform.git.package import (
    _RESERVED_MEMBER_BASENAMES,
    PackagePathError,
    build_package,
    validate_reserved_package_names,
)


def _write_package(tmp_path: Path, layout: dict[str, str | None]) -> str:
    root = tmp_path / "root"
    root.mkdir()
    for relative, content in layout.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            os.symlink(path.parent / "target", path)
        else:
            path.write_text(content)
    encrypted = tmp_path / "secrets.enc.json"
    encrypted.write_text("cipher")
    destination = tmp_path / "package.zip"
    return build_package(str(root), str(destination), "#!/bin/sh", str(encrypted))


def test_package_rejects_relative_symlink(tmp_path):
    (tmp_path / "root").mkdir()
    root = tmp_path / "root"
    (root / "target").write_text("secret")
    (root / "link.tf").symlink_to("target")
    encrypted = tmp_path / "secrets.enc.json"
    encrypted.write_text("cipher")
    with pytest.raises(PackagePathError, match="symlink rejected"):
        build_package(str(root), str(tmp_path / "package.zip"), "#!/bin/sh", str(encrypted))


def test_package_rejects_absolute_symlink(tmp_path):
    outside = tmp_path / "outside-secret"
    outside.write_text("outside")
    root = tmp_path / "root"
    root.mkdir()
    (root / "escape.tf").symlink_to(outside)
    encrypted = tmp_path / "secrets.enc.json"
    encrypted.write_text("cipher")
    with pytest.raises(PackagePathError, match="symlink rejected"):
        build_package(str(root), str(tmp_path / "package.zip"), "#!/bin/sh", str(encrypted))


def test_package_rejects_directory_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.tf").write_text("secret")
    root = tmp_path / "root"
    root.mkdir()
    (root / "main.tf").write_text("terraform {}")
    (root / "linked-dir").symlink_to(outside)
    encrypted = tmp_path / "secrets.enc.json"
    encrypted.write_text("cipher")
    destination = tmp_path / "package.zip"
    with pytest.raises(PackagePathError, match="symlink rejected"):
        build_package(str(root), str(destination), "#!/bin/sh", str(encrypted))
    assert not destination.exists()


def test_symlink_target_bytes_never_enter_archive(tmp_path):
    secret = "super-secret-token"
    (tmp_path / "secret").write_text(secret)
    root = tmp_path / "root"
    root.mkdir()
    (root / "main.tf").write_text("resource {}")
    (root / "leak.tf").symlink_to(tmp_path / "secret")
    encrypted = tmp_path / "secrets.enc.json"
    encrypted.write_text("cipher")
    destination = tmp_path / "package.zip"
    with pytest.raises(PackagePathError):
        build_package(str(root), str(destination), "#!/bin/sh", str(encrypted))
    assert not destination.exists()


def test_check_use_swap_is_rejected_and_partial_archive_removed(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    victim = root / "main.tf"
    victim.write_text("safe")
    outside = tmp_path / "outside-secret"
    outside.write_text("leaked-secret")
    encrypted = tmp_path / "secrets.enc.json"
    encrypted.write_text("cipher")
    destination = tmp_path / "package.zip"
    original_open = os.open
    swapped = False

    def racing_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if not swapped and str(path) == str(victim):
            swapped = True
            victim.unlink()
            victim.symlink_to(outside)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises((PackagePathError, OSError)):
        build_package(str(root), str(destination), "#!/bin/sh", str(encrypted))
    assert not destination.exists()


@pytest.mark.parametrize(
    "relative",
    ["openci_tf_run.sh", "nested/module/secrets.enc.json", "openci_tf_checks/0.rego"],
)
def test_reserved_generated_member_name_is_rejected_anywhere(tmp_path, relative):
    root = tmp_path / "root"
    reserved = root / relative
    reserved.parent.mkdir(parents=True, exist_ok=True)
    reserved.write_text("repository-controlled")
    encrypted = tmp_path / "encrypted"
    encrypted.write_text("cipher")
    destination = tmp_path / "package.zip"

    with pytest.raises(ConfigResolutionError, match="reserved package name"):
        build_package(
            str(root),
            str(destination),
            "#!/bin/sh\n",
            str(encrypted),
        )

    assert not destination.exists()


def test_outer_preflight_reports_reserved_name_as_configuration_error(tmp_path):
    root = tmp_path / "root"
    collision = root / "module" / "openci_tf_run.sh"
    collision.parent.mkdir(parents=True)
    collision.write_text("repository-controlled")

    with pytest.raises(ConfigResolutionError, match="module/openci_tf_run.sh"):
        validate_reserved_package_names(str(root))


def test_regular_files_are_packaged_without_changing_generated_members(tmp_path):
    archive = _write_package(
        tmp_path,
        {"main.tf": "terraform {}", "modules/network.tf": "resource {}"},
    )
    with zipfile.ZipFile(archive) as contents:
        assert set(contents.namelist()) == {
            "main.tf",
            "modules/network.tf",
            "openci_tf_run.sh",
            "secrets.enc.json",
        }
        assert contents.read("main.tf") == b"terraform {}"
        assert contents.read("modules/network.tf") == b"resource {}"
        assert contents.read("openci_tf_run.sh") == b"#!/bin/sh"
        assert contents.read("secrets.enc.json") == b"cipher"


@pytest.mark.parametrize("reserved", sorted(_RESERVED_MEMBER_BASENAMES))
@pytest.mark.parametrize("shape", ["directory", "symlink"])
def test_reserved_name_rejected_for_every_entry_type(tmp_path, reserved, shape):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "main.tf").write_text("# ok\n", encoding="utf-8")
    target = folder / "nested"
    target.mkdir()
    if shape == "directory":
        inner = target / reserved
        inner.mkdir()
        (inner / "x.tf").write_text("# hidden\n", encoding="utf-8")
    else:
        (target / reserved).symlink_to(folder / "main.tf")
    with pytest.raises(ConfigResolutionError, match="reserved package name"):
        validate_reserved_package_names(str(folder))


def test_prepare_stages_only_verified_rules_outside_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    folder = _prepare_env(monkeypatch, root)
    untrusted = root / ".openci_tf/rules"
    untrusted.mkdir(parents=True)
    (untrusted / "check.rego").write_text("package pr")
    (folder / "checks.json").write_text('{"status":"pass"}')
    (root / "hashlib.py").write_text('raise AssertionError("PR import")')
    trusted = b"package openci\nchecks := []\n"
    pin = {"rules_commit": "b" * 40, "rules_tree": "c" * 40}
    source = "https://github.com/org/repo.git"
    secrets = {}
    archive = tmp_path / "package.zip"

    def read_rules(url: str, **kwargs: str) -> dict[str, bytes]:
        assert url == source
        assert kwargs == {"token": "github-token", "repo_name": "org/repo", **pin}
        return {"nested/check.rego": trusted}

    def encrypt(path: str, _kms: str) -> str:
        secrets.update(json.loads(Path(path).read_bytes()))
        Path(path).write_bytes(b"encrypted")
        return path

    monkeypatch.setattr(prepare, "read_rules", read_rules)
    monkeypatch.setattr(prepare.sops, "encrypt_file", encrypt)
    monkeypatch.setattr(prepare.s3, "upload_file", lambda path, *_, **__: Path(path).replace(archive))
    event = {
        **frozen_account_fields(), **pin, "action": "plan_destroy", "folder": "folder", "run_id": "run",
        "attempt": 0, "deadline_at": "2999-01-01T00:00:00Z", "budget": 900, "pipeline_plan_focus": True,
        "upstream_urls": {"opa:1.23.2": "https://example/opa"}, "folder_config": {"account_alias": "target"},
        "repo_name": "org/repo", "git_url": source, "ssm_openci_tf_github_token": "/openci-tf/clone-token/test",
        "commit_hash": "a" * 40,
    }
    prepare.handler(event, None)
    assert secrets["UPSTREAM_URL_OPA_1_23_2"] == "https://example/opa"
    assert secrets["ARTIFACT_PUT_URL_CHECKS_JSON"]
    assert "CACHE_GET_URL_OPA_1_23_2" in secrets and "CACHE_PUT_URL_OPA_1_23_2" in secrets
    engine = tmp_path / "engine"
    with zipfile.ZipFile(archive) as package:
        assert package.read("openci_tf_checks/checks.py") == Path(checks.__file__).read_bytes()
        assert package.read("openci_tf_checks/0.rego") == trusted
        package.extractall(engine)
    script = (engine / "openci_tf_run.sh").read_text()
    assert "CACHE_GET_URL_OPA_1_23_2" in script and "tfsec" not in script
    assert "nested/check.rego" in script and "github-token" not in script
    stage = script.split("BIN_DIR=", 1)[0] + '''
echo "$checks_dir"
ls "$checks_dir/rules"
cat "$checks_dir/rules/0.rego"
test ! -e "$checks_dir/checks.json"
'''
    completed = subprocess.run(["bash", "-c", stage], cwd=engine, capture_output=True, check=True)
    path, files, body = completed.stdout.split(b"\n", 2)
    assert files == b"0.rego" and body == trusted
    assert not Path(path.decode()).is_relative_to(engine) and not Path(path.decode()).exists()
    (engine / "openci_tf_checks/0.rego").write_text("package tampered")
    failed = subprocess.run(["bash", "-c", stage], cwd=engine, capture_output=True)
    assert failed.returncode != 0 and b"checksum mismatch" in failed.stderr
    with pytest.raises(ValueError, match="rules pin"):
        prepare.handler({**event, "rules_tree": None}, None)
    del event["rules_commit"]
    with pytest.raises(KeyError, match="rules_commit"):
        prepare.handler(event, None)


class _PackageBucket:
    """Stands in for the S3 client: keeps what each upload stores and notes the call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.objects: dict[tuple[str, str], dict] = {}

    def upload_file(self, path: str, bucket: str, key: str, ExtraArgs: dict) -> None:
        self.calls.append("upload_file")
        self.objects[bucket, key] = {"Body": Path(path).read_bytes(), **ExtraArgs}

    def put_object(self, *, Bucket: str, Key: str, Body, **stored: str) -> None:
        self.calls.append("put_object")
        self.objects[Bucket, Key] = {"Body": Body.read(), **stored}

    def head_object(self, *, Bucket: str, Key: str, ChecksumMode: str) -> dict:
        assert ChecksumMode == "ENABLED"
        stored = dict(self.objects[Bucket, Key])
        return {
            "ContentLength": len(stored.pop("Body")),
            "LastModified": datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc),
            **stored,
        }


@pytest.fixture
def package_bucket(monkeypatch: pytest.MonkeyPatch) -> _PackageBucket:
    client = _PackageBucket()
    monkeypatch.setattr(prepare.s3.boto3, "client", lambda *_args, **_kwargs: client)
    return client


def test_package_upload_is_one_put_with_the_sha256(tmp_path: Path, package_bucket: _PackageBucket) -> None:
    archive = _write_package(tmp_path, {"main.tf": "terraform {}"})
    package = Path(archive).read_bytes()

    prepare._upload_bounded_package(archive, "packages", "run.zip")

    assert package_bucket.calls == ["put_object"]
    assert package_bucket.objects == {
        ("packages", "run.zip"): {
            "Body": package,
            "ContentType": "application/zip",
            "ChecksumSHA256": base64.b64encode(hashlib.sha256(package).digest()).decode(),
        }
    }


def test_package_checksum_is_read_without_a_download(tmp_path: Path, package_bucket: _PackageBucket) -> None:
    archive = _write_package(tmp_path, {"main.tf": "terraform {}"})
    package = Path(archive).read_bytes()
    prepare._upload_bounded_package(archive, "pkg", "run.abc.0.zip")
    commit, account = "b" * 40, "123456789012"
    written_at = datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)
    plan_metadata, head_other, read_other = complete_plan_object_mocks(
        execution_id="run.abc.0", repo_name="org/repo", run_id="run", commit_hash=commit,
        account_id=account, folder="infra/a", attempt=0, last_modified=written_at, package_body=package,
    )
    downloads = []

    def head_object(bucket: str, key: str) -> dict | None:
        return prepare.s3.head_object(bucket, key) if bucket == "pkg" else head_other(bucket, key)

    def read_object_bytes(bucket: str, key: str, max_bytes: int) -> bytes | None:
        if bucket == "pkg":
            downloads.append(key)
        return read_other(bucket, key, max_bytes)

    manifest = build_manifest(
        execution_id="run.abc.0",
        buckets=BucketSet(
            tmp_bucket="tmp", done_bucket="done", package_bucket="pkg",
            done_uri="s3://done/run.abc.0/done", package_uri="s3://pkg/run.abc.0.zip",
        ),
        binding=ManifestBinding(
            run_id="run", repo_name="org/repo", commit_hash=commit, account_id=account, folder="infra/a", attempt=0,
        ),
        action="plan",
        head_object=head_object,
        read_object_bytes=read_object_bytes,
        plan_metadata=plan_metadata,
        plan_dimensions={
            "repo_name": "org/repo", "commit_hash": commit, "account_id": account, "folder": "infra/a", "attempt": 0,
        },
        generated_at_source=written_at,
    )

    entry = next(entry for entry in manifest["entries"] if entry["name"] == "package")
    assert entry["checksum"] == hashlib.sha256(package).hexdigest()
    assert entry["size"] == len(package)
    assert downloads == []
