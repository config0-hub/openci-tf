# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The engine recipes run the engine scripts on the ENGINE_REPO_PATH checkout."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENGINE_SCRIPTS = ("engine_install.sh", "engine_uninstall.sh")


def _run_engine_recipe(tmp_path: Path, recipe: str) -> tuple[str, list[str]]:
    """Run one recipe of the real justfile with both engine scripts stubbed.

    Returns the engine path and what the stubs recorded: the script name, then
    each argument on its own line.
    """
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    shutil.copy(_REPO_ROOT / "justfile", work / "justfile")
    shutil.copy(_REPO_ROOT / "scripts/phase_timing.sh", work / "scripts/phase_timing.sh")
    # The kit modules the justfile imports are gitignored; just needs the files to exist.
    for line in (work / "justfile").read_text(encoding="utf-8").splitlines():
        if line.startswith("import '"):
            module = work / line.split("'")[1]
            module.parent.mkdir(parents=True, exist_ok=True)
            module.write_text("", encoding="utf-8")
    calls = tmp_path / "calls"
    for name in _ENGINE_SCRIPTS:
        stub = work / "scripts" / name
        stub.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" {name} "$@" >> "{calls}"\n', encoding="utf-8"
        )
        stub.chmod(0o755)
    engine = tmp_path / "engine checkout"
    engine.mkdir()

    completed = subprocess.run(
        ["just", "--justfile", str(work / "justfile"), "--working-directory", str(work), recipe],
        env=os.environ | {"ENGINE_REPO_PATH": str(engine)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return str(engine), calls.read_text(encoding="utf-8").splitlines()


def test_engine_recipe_calls_the_install_script(tmp_path):
    engine, calls = _run_engine_recipe(tmp_path, "engine")
    assert calls == ["engine_install.sh", engine]


def test_engine_destroy_recipe_calls_the_uninstall_script(tmp_path):
    engine, calls = _run_engine_recipe(tmp_path, "engine-destroy")
    assert calls == ["engine_uninstall.sh", engine]
