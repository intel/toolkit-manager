# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

# A pre-2.0 ext/ clone left beside the renamed one must stop every action, not load twice.

import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]


def ensure_repos(ext_dir):
    script = f'source "{ROOT}/toolkit_manager.sh"; EXT_DIR="{ext_dir}"; ENV_NAME=nosuchenv; ensure_repos; echo DONE'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


@pytest.mark.parametrize("old", ["enterprise.ai-inference", "enterprise.ai-erag", "enterprise.agent-toolkit"])
def test_legacy_clone_fails_fast(tmp_path, old):
    (tmp_path / old).mkdir()
    (tmp_path / "inference-toolkit").mkdir()
    r = ensure_repos(tmp_path)
    assert r.returncode == 1 and "DONE" not in r.stdout
    assert f"Delete ext/{old}" in r.stderr


def test_renamed_clones_pass(tmp_path):
    for new in ("inference-toolkit", "chatbot-toolkit", "agent-toolkit"):
        (tmp_path / new).mkdir()
    r = ensure_repos(tmp_path)
    assert r.returncode == 0 and "DONE" in r.stdout, r.stderr
