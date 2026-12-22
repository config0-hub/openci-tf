# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
import hashlib
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from src.domain.cmd_builder.installers import (
    OPA_INSTALLER,
    PINNED_INSTALLERS,
    PINNED_UPSTREAM_URLS,
    PinnedInstaller,
    bin_dir,
    cache_key,
    env_suffix,
    render_installer,
    require_pinned_installer,
    require_runtime,
    runtime_release,
)
from src.domain.cmd_builder.script_generator import S3_CURL_HELPER

# One version of each runtime outside the list openci-tf used to pin.
RUNTIMES = (("tofu", "1.11.14"), ("terraform", "1.11.4"))


def _archive(tmp_path: Path) -> Path:
    binary = tmp_path / "tofu"
    binary.write_text("#!/usr/bin/env bash\n")
    binary.chmod(0o755)
    archive = tmp_path / "tofu.tar.gz"
    with tarfile.open(archive, "w:gz") as contents:
        contents.add(binary, arcname="tofu")
    return archive


def _curl(tmp_path: Path, archive: Path, cache_exit: int) -> None:
    curl = tmp_path / "curl"
    curl.write_text(f'''#!/usr/bin/env bash
curl_args=" $* "
ok() {{ case "$curl_args" in *" -w "*) printf 200 ;; esac; }}
is_cache=false
[[ "$*" == *"cache"* ]] && is_cache=true
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-o" ]; then
    if $is_cache && [ {cache_exit} -ne 0 ]; then exit {cache_exit}; fi
    cp "{archive}" "$2"; ok; exit 0
  fi
  shift
done
''')
    curl.chmod(0o755)


def test_installer_version_selects_a_versioned_archive():
    old_version = render_installer("tofu", "1.10.6", "lambda")
    new_version = render_installer("tofu", "1.12.6", "lambda")

    assert 'archive="$BIN_DIR/tofu-1.10.6.download"' in old_version
    assert 'archive="$BIN_DIR/tofu-1.12.6.download"' in new_version
    assert "UPSTREAM_URL_TOFU_1_10_6" in old_version
    assert "UPSTREAM_URL_TOFU_1_12_6" in new_version
    assert old_version != new_version
    assert 'upstream_curl "$archive" "$upstream_url"' in old_version
    assert 'if ! s3_curl "$archive" "$cache_get_url"; then' in old_version
    assert 's3_curl - -H \'Content-Type: application/octet-stream\' --upload-file "$archive" "$cache_put_url"' in old_version
    put_lines = [line for line in old_version.splitlines() if '--upload-file "$archive"' in line and "cache_put_url" in line]
    assert put_lines
    assert all("--location" not in line for line in put_lines)


def test_runtime_downloads_name_the_release_archive_and_its_checksum_file():
    expected = {
        ("tofu", "1.10.6"): "https://github.com/opentofu/opentofu/releases/download/v1.10.6/tofu_1.10.6_linux_amd64.tar.gz",
        ("tofu", "1.11.14"): "https://github.com/opentofu/opentofu/releases/download/v1.11.14/tofu_1.11.14_linux_amd64.tar.gz",
        ("terraform", "1.10.5"): "https://releases.hashicorp.com/terraform/1.10.5/terraform_1.10.5_linux_amd64.zip",
        ("terraform", "1.11.4"): "https://releases.hashicorp.com/terraform/1.11.4/terraform_1.11.4_linux_amd64.zip",
    }

    for (binary, version), url in expected.items():
        release = runtime_release(binary, version)
        directory, archive = url.rsplit("/", 1)
        assert release.url == url
        assert release.archive == archive
        assert release.sums_url == f"{directory}/{binary}_{version}_SHA256SUMS"
        assert cache_key(binary, version) == f"cache/{binary}/{version}"
        assert env_suffix(binary, version) == f"{binary}_{version}".replace(".", "_").upper()


def test_only_the_scan_tools_stay_pinned():
    assert set(PINNED_UPSTREAM_URLS) == {"tfsec:1.28.10", "infracost:0.10.39", "opa:1.23.2"}


@pytest.mark.parametrize("target", ["codebuild", "lambda"])
@pytest.mark.parametrize("hit", [False, True])
def test_opa_raw_binary_verified_before_install_or_cache_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str, hit: bool
) -> None:
    pin = require_pinned_installer(*OPA_INSTALLER)
    assert pin.url.endswith("/v1.23.2/opa_linux_amd64_static")
    assert pin.sha256 == "287fd4055e516c612d6beaf04d29413cdea2c3bcbac57d8e0b385f83ec025c5b"
    binary = tmp_path / "download"
    binary.write_bytes(b"raw executable")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    monkeypatch.setitem(PINNED_INSTALLERS, OPA_INSTALLER, PinnedInstaller(pin.url, digest))
    directory = tmp_path / "bin"
    script = render_installer(*OPA_INSTALLER, target).replace(bin_dir(target), str(directory))
    prefix = f'''set -euo pipefail
s3_curl() {{
  if [ "$1" = - ]; then cp "$5" "{tmp_path}/cached"; return; fi
  {"cp " + str(binary) + ' "$1"' if hit else "return 22"}
}}
upstream_curl() {{ cp "{binary}" "$1"; }}
CACHE_GET_URL_OPA_1_23_2=get
CACHE_PUT_URL_OPA_1_23_2=put
UPSTREAM_URL_OPA_1_23_2=upstream
'''
    subprocess.run(["bash", "-c", prefix + script], check=True)
    installed = directory / "opa"
    assert installed.read_bytes() == binary.read_bytes()
    assert installed.stat().st_mode & 0o111
    cached = tmp_path / "cached"
    assert cached.exists() is not hit
    installed.unlink()
    cached.unlink(missing_ok=True)
    binary.write_bytes(b"wrong executable")
    failed = subprocess.run(["bash", "-c", prefix + script], capture_output=True)
    assert failed.returncode and b"FAILED" in failed.stdout
    assert not installed.exists() and not cached.exists()


def test_unpinned_installer_is_rejected_clearly():
    with pytest.raises(ValueError, match="unsupported unpinned installer tfsec:9.9.9"):
        require_pinned_installer("tfsec", "9.9.9")


@pytest.mark.parametrize(
    ("runtime", "message"),
    [
        ("tofu:latest", "binary:version"),
        ("tofu:1.11", "binary:version"),
        ("tfsec:1.28.10", "binary:version"),
        ("terraform:1.9.8", "predates S3 native state locking"),
    ],
)
def test_malformed_or_pre_lock_file_runtime_is_refused(runtime, message):
    with pytest.raises(ValueError, match=message):
        require_runtime(runtime)


@pytest.mark.parametrize(("binary", "version"), [("tfsec", "1.28.10"), ("infracost", "0.10.39")])
@pytest.mark.parametrize("cache_exit", [0, 22])
def test_installer_fails_on_a_scan_tool_sha256_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary: str, version: str, cache_exit: int
) -> None:
    archive = _archive(tmp_path)
    _curl(tmp_path, archive, cache_exit)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv(f"CACHE_GET_URL_{binary.upper()}", f"https://cache/{binary}")
    monkeypatch.setenv(f"CACHE_PUT_URL_{binary.upper()}", f"https://cache/{binary}")
    monkeypatch.setenv(f"UPSTREAM_URL_{binary.upper()}", f"https://upstream/{binary}")
    script = "set -euo pipefail\n" + S3_CURL_HELPER + "\n" + render_installer(binary, version, "lambda")
    completed = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)
    assert completed.returncode != 0
    assert "FAILED" in completed.stdout


def _runtime_archive(tmp_path: Path, binary: str) -> Path:
    """The release archive shape: tofu ships a .tar.gz, terraform a .zip."""
    source = tmp_path / binary
    source.write_text(f"#!/usr/bin/env bash\necho {binary}\n")
    source.chmod(0o755)
    if binary == "terraform":
        archive = tmp_path / "terraform.zip"
        with zipfile.ZipFile(archive, "w") as contents:
            contents.write(source, arcname=binary)
    else:
        archive = tmp_path / "tofu.tar.gz"
        with tarfile.open(archive, "w:gz") as contents:
            contents.add(source, arcname=binary)
    return archive


def _run_runtime_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binary: str, version: str, sums: str,
    *, hit: bool = False, first_status: int = 200,
):
    """Serve the archive from cache or upstream, and SHA256SUMS from the release."""
    archive = _runtime_archive(tmp_path, binary)
    release = runtime_release(binary, version)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    sums_file = tmp_path / "SHA256SUMS"
    sums_file.write_text(
        {
            "match": f"{digest}  {release.archive}\n",
            "mismatch": f"{'0' * 64}  {release.archive}\n",
            # A sibling archive and a name that only starts with this one.
            "missing_entry": f"{digest}  {release.archive.replace('linux_amd64', 'darwin_arm64')}\n"
            f"{digest}  {release.archive}.sig\n",
            "missing_file": "",
        }[sums]
    )
    sums_answer = (
        'printf 404'
        if sums == "missing_file"
        else f'cp "{sums_file}" "$out"; printf 200'
    )
    cache_answer = (
        f'cp "{archive}" "$out"; printf 200'
        if hit else '''printf '%s' '<Error><Code>AccessDenied</Code></Error>' > "$out"; printf 403'''
    )
    calls = tmp_path / "curl-calls.log"
    curl = tmp_path / "curl"
    curl.write_text(f'''#!/usr/bin/env bash
out=""; url=""; follow=false
while [ "$#" -gt 0 ]; do
  case "$1" in
    --location) follow=true ;;
    -o) out="$2"; shift ;;
    -w|-H|--upload-file) shift ;;
    https://*) url="$1" ;;
  esac
  shift
done
echo "$url" >> "{calls}"
case "$url" in
  https://upstream/*|{release.sums_url})
    $follow || exit 99
    if [ {first_status} -ne 200 ] && [ "$(grep -Fxc "$url" "{calls}")" -eq 1 ]; then
      echo "download failed" > "$out"
      printf {first_status}; exit 0
    fi ;;
esac
case "$url" in
  https://cache-put/*) : > "$out"; printf 200 ;;
  https://cache/*) {cache_answer} ;;
  https://upstream/*) cp "{archive}" "$out"; printf 200 ;;
  {release.sums_url}) {sums_answer} ;;
  *) exit 99 ;;
esac
''')
    curl.chmod(0o755)
    name = env_suffix(binary, version)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv(f"CACHE_GET_URL_{name}", f"https://cache/{binary}")
    monkeypatch.setenv(f"CACHE_PUT_URL_{name}", f"https://cache-put/{binary}")
    monkeypatch.setenv(f"UPSTREAM_URL_{name}", f"https://upstream/{binary}")
    script = "set -euo pipefail\n" + _SLEEP_ADVANCES_CLOCK + S3_CURL_HELPER + "\n" + render_installer(binary, version, "lambda")
    script = script.replace(bin_dir("lambda"), str(tmp_path / "bin"))
    completed = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)
    return completed, calls.read_text().splitlines(), release


@pytest.mark.parametrize("status", [408, 429, 502, 599])
def test_installer_retries_both_upstream_downloads(tmp_path, monkeypatch, status):
    completed, calls, release = _run_runtime_install(
        tmp_path, monkeypatch, "tofu", "1.10.6", "match", first_status=status
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stderr.count(f"Warning: upstream request returned HTTP {status}") == 2
    assert calls == [
        "https://cache/tofu",
        "https://upstream/tofu", "https://upstream/tofu",
        release.sums_url, release.sums_url,
        "https://cache-put/tofu",
    ]


def test_installer_stops_on_upstream_archive_404(tmp_path, monkeypatch):
    completed, calls, _ = _run_runtime_install(tmp_path, monkeypatch, "tofu", "1.10.6", "match", first_status=404)

    assert completed.returncode == 22
    assert "returned error: 404" in completed.stderr
    assert calls == ["https://cache/tofu", "https://upstream/tofu"]


@pytest.mark.parametrize(("binary", "version"), RUNTIMES)
@pytest.mark.parametrize("hit", [False, True])
def test_runtime_installs_once_its_release_checksum_file_matches(tmp_path, monkeypatch, binary, version, hit):
    completed, calls, release = _run_runtime_install(tmp_path, monkeypatch, binary, version, "match", hit=hit)

    assert completed.returncode == 0, completed.stderr
    if hit:
        assert calls == [f"https://cache/{binary}", release.sums_url]
    else:
        assert calls == [
            f"https://cache/{binary}",
            f"https://upstream/{binary}",
            release.sums_url,
            f"https://cache-put/{binary}",
        ]
    installed = subprocess.run([tmp_path / "bin" / binary], text=True, capture_output=True, check=True)
    assert installed.stdout.strip() == binary


@pytest.mark.parametrize(("binary", "version"), RUNTIMES)
@pytest.mark.parametrize("hit", [False, True])
@pytest.mark.parametrize(
    ("sums", "returncode", "message"),
    [
        ("missing_file", 22, "returned error: 404"),
        ("missing_entry", 1, "lists no"),
        ("mismatch", 1, "FAILED"),
    ],
)
def test_runtime_install_fails_loud_without_a_matching_checksum(
    tmp_path, monkeypatch, binary, version, sums, returncode, message, hit
):
    completed, calls, release = _run_runtime_install(tmp_path, monkeypatch, binary, version, sums, hit=hit)

    assert completed.returncode == returncode
    assert message in completed.stdout + completed.stderr
    assert calls.count(release.sums_url) == 1
    assert calls.count(f"https://upstream/{binary}") == (0 if hit else 1)
    assert not (tmp_path / "bin" / binary).exists()
    assert not [call for call in calls if call.startswith("https://cache-put/")], "an unverified archive is never cached"


# The installer script's sleep advances bash's SECONDS instead of waiting, so the
# s3_curl retry window runs instantly.
_SLEEP_ADVANCES_CLOCK = 'sleep() { SECONDS=$((SECONDS + $1)); }\n'
_SLOWDOWN = "<Error><Code>SlowDown</Code><Message>Please reduce your request rate.</Message></Error>"
_TOFU_SUMS_URL = "https://github.com/opentofu/opentofu/releases/download/v1.10.6/tofu_1.10.6_SHA256SUMS"


def _run_installer_against_throttled_cache(tmp_path: Path, monkeypatch, *, put_failures: int):
    """Cache GET misses with 403; the cache PUT answers 503 SlowDown put_failures times, then 200."""
    archive = _archive(tmp_path)
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  tofu_1.10.6_linux_amd64.tar.gz\n")
    calls = tmp_path / "curl-calls.log"
    curl = tmp_path / "curl"
    curl.write_text(f'''#!/usr/bin/env bash
out=""; url=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -w|-H|--upload-file) shift ;;
    https://*) url="$1" ;;
  esac
  shift
done
echo "$url" >> "{calls}"
case "$url" in
  https://cache-put/*)
    if [ "$(grep -c '^https://cache-put/' "{calls}")" -le {put_failures} ]; then
      printf '%s' '{_SLOWDOWN}' > "$out"; printf 503; exit 0
    fi
    : > "$out"; printf 200 ;;
  https://cache/*) printf '%s' '<Error><Code>AccessDenied</Code></Error>' > "$out"; printf 403 ;;
  https://upstream/*) cp "{archive}" "$out"; printf 200 ;;
  {_TOFU_SUMS_URL}) cp "{sums}" "$out"; printf 200 ;;
  *) exit 99 ;;
esac
''')
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("CACHE_GET_URL_TOFU", "https://cache/tofu")
    monkeypatch.setenv("CACHE_PUT_URL_TOFU", "https://cache-put/tofu")
    monkeypatch.setenv("UPSTREAM_URL_TOFU", "https://upstream/tofu")
    script = "set -euo pipefail\n" + _SLEEP_ADVANCES_CLOCK + S3_CURL_HELPER + "\n" + render_installer("tofu", "1.10.6", "lambda")
    completed = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)
    return completed, calls.read_text().splitlines()


def test_installer_cache_put_retries_slowdown_and_succeeds_on_third_attempt(tmp_path, monkeypatch):
    completed, calls = _run_installer_against_throttled_cache(tmp_path, monkeypatch, put_failures=2)

    assert completed.returncode == 0, completed.stderr
    assert calls == [
        "https://cache/tofu",
        "https://upstream/tofu",
        _TOFU_SUMS_URL,
        "https://cache-put/tofu",
        "https://cache-put/tofu",
        "https://cache-put/tofu",
    ]
    assert completed.stderr.count("Warning: S3 request returned HTTP 503") == 2
    assert Path("/tmp/lambda/bin/tofu").exists()


def test_installer_cache_miss_403_is_not_retried(tmp_path, monkeypatch):
    completed, calls = _run_installer_against_throttled_cache(tmp_path, monkeypatch, put_failures=0)

    assert completed.returncode == 0, completed.stderr
    assert calls.count("https://cache/tofu") == 1
    assert "curl: (22) The requested URL returned error: 403" in completed.stderr


def test_installer_cache_put_fails_loud_after_at_least_sixty_seconds_of_slowdown(tmp_path, monkeypatch):
    completed, calls = _run_installer_against_throttled_cache(tmp_path, monkeypatch, put_failures=1_000)

    assert completed.returncode == 22
    assert _SLOWDOWN in completed.stderr
    final = next(line for line in completed.stderr.splitlines() if line.startswith("Error: S3 request still failing"))
    assert "HTTP 503 SlowDown" in final
    waited = int(final.rsplit(" over ", 1)[1].removesuffix("s"))
    assert waited >= 60
    assert 3 < calls.count("https://cache-put/tofu") < 20


def test_s3_curl_redirect_is_failure_and_dest_is_not_written(tmp_path, monkeypatch):
    redirect = "<Error><Code>TemporaryRedirect</Code><Message>Please re-send this request to the specified temporary endpoint.</Message></Error>"
    calls = tmp_path / "curl-calls.log"
    curl = tmp_path / "curl"
    curl.write_text(f"""#!/usr/bin/env bash
out=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -w) shift ;;
    https://*) echo "$1" >> "{calls}" ;;
  esac
  shift
done
printf '%s' '{redirect}' > "$out"; printf 307
""")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    dest = tmp_path / "plan.tfplan"
    script = "set -euo pipefail\n" + _SLEEP_ADVANCES_CLOCK + S3_CURL_HELPER + f'\ns3_curl "{dest}" https://bucket.s3.amazonaws.com/plan.tfplan\n'

    completed = subprocess.run(["bash", "-c", script], text=True, capture_output=True, check=False)

    assert completed.returncode == 22
    assert calls.read_text().splitlines() == ["https://bucket.s3.amazonaws.com/plan.tfplan"]
    assert "curl: (22) The requested URL returned error: 307" in completed.stderr
    assert redirect in completed.stderr
    assert not dest.exists()
