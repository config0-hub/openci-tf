# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Run the upload step of the generated folder script against a fake curl."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from src.domain.cmd_builder.script_generator import ScriptParams, render
from src.domain.engine.artifact_paths import artifact_env_suffix

_TRAP = "trap _on_exit EXIT\n"

# The plan and the apply script each have their own copy of the upload step.
_UPLOADS = [
    ("drift", ("init.out", "validate.out", "tf/plan.out", "drift.json")),
    ("apply", ("init.out", "validate.out", "plan-show.out", "apply.out")),
]


def _run_uploads(tmp_path: Path, verb: str, names: tuple[str, ...], curl_body: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run the script up to its exit trap, then exit 0. The log gets "returned" when the script has ended."""
    definitions, trap, _ = render(ScriptParams(verb, "lambda")).partition(_TRAP)
    assert trap
    script = tmp_path / "run.sh"
    script.write_text(f"{definitions}{trap}exit 0\n")
    curl = tmp_path / "curl"
    curl.write_text(f'#!/usr/bin/env bash\nname="${{@: -1}}"\nname="${{name#https://upload/}}"\n{curl_body}')
    curl.chmod(0o755)
    artifacts = tmp_path / "artifacts"
    for name in names:
        (artifacts / name).parent.mkdir(parents=True, exist_ok=True)
        (artifacts / name).write_text(name)
    log = tmp_path / "ended.log"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "ARTIFACTS_DIR": str(artifacts),
        "ENDED_LOG": str(log),
        **{f"ARTIFACT_PUT_URL_{artifact_env_suffix(name)}": f"https://upload/{name}" for name in names},
    }
    command = 'bash "$1"; status=$?; echo returned >> "$ENDED_LOG"; exit "$status"'
    completed = subprocess.run(["bash", "-c", command, "bash", str(script)], env=env, text=True, capture_output=True, check=False)
    return completed, log.read_text().splitlines()


@pytest.mark.parametrize(("verb", "names"), _UPLOADS)
def test_two_failing_uploads_keep_status_and_messages(tmp_path, verb, names):
    first, slowest, third, _ = names
    completed, ended = _run_uploads(tmp_path, verb, names, f'''case "$name" in
  {first}) sleep 0.3; status=6 ;;
  {slowest}) sleep 0.6; status=0 ;;
  {third}) status=7 ;;
  *) status=0 ;;
esac
echo "$name" >> "$ENDED_LOG"
if [ "$status" -eq 0 ]; then printf 200; fi
exit "$status"
''')

    assert completed.returncode == 7, completed.stderr
    assert [line for line in completed.stderr.splitlines() if line.startswith("Error:")] == [
        f"Error: upload failed for {first} (exit 6)",
        f"Error: upload failed for {third} (exit 7)",
    ]
    assert sorted(ended[:-1]) == sorted(names)
    assert ended[-1] == "returned"


@pytest.mark.parametrize(("verb", "names"), _UPLOADS)
def test_all_uploads_run_at_the_same_time(tmp_path, verb, names):
    completed, ended = _run_uploads(tmp_path, verb, names, f'''mktemp "$ENDED_LOG.started.XXXXXX" > /dev/null
for _ in $(seq 200); do
  if [ "$(ls "$ENDED_LOG".started.* | wc -l)" -eq {len(names)} ]; then
    echo "$name" >> "$ENDED_LOG"
    printf 200
    exit 0
  fi
  sleep 0.05
done
exit 9
''')

    assert completed.returncode == 0, completed.stderr
    assert sorted(ended[:-1]) == sorted(names)
    assert ended[-1] == "returned"
