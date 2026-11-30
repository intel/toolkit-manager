#!/usr/bin/env python
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
#
# Unit tests for source_only manifest entries: init pins such a repo like any other but
# seeds no config.<layer>.yaml, and the installer then loads no config for it.
#
#   python3 -m pytest src/tests/unit

import pathlib
import shutil
import subprocess

import pytest
import yaml

INSTALLER = pathlib.Path(__file__).resolve().parents[3] / "toolkit_manager.sh"

pytestmark = pytest.mark.skipif(shutil.which("yq") is None, reason="the installer's helpers need yq v4")


def run(tmp_path, body):
    script = (f'source "{INSTALLER}"\n'
              f'EXT_DIR="{tmp_path}/ext" ENV_ROOT="{tmp_path}/env" ENV_DIR="{tmp_path}/env/t" ENV_NAME=t\n'
              f'mkdir -p "$EXT_DIR" "$ENV_DIR"\n'
              f'{body}\n')
    env = {"PATH": f"/usr/bin:/bin:{pathlib.Path(shutil.which('yq')).parent}", "HOME": str(tmp_path)}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60)


def manifest(tmp_path, **source_only):
    entries = [{"layer": "lib", "url": "https://example.invalid/lib", "dest": "lib", "rev": "v1", **source_only}]
    path = tmp_path / "repos.t.yaml"
    path.write_text(yaml.safe_dump({"repos": entries}))
    return path


@pytest.mark.parametrize("flag,column", [({}, "false"), ({"source_only": True}, "true")])
def test_manifest_rows_carry_source_only(tmp_path, flag, column):
    out = run(tmp_path, f'manifest_rows "{manifest(tmp_path, **flag)}"')
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().split("|")[-1] == column


def test_source_only_repo_is_recorded_and_seeds_no_config(tmp_path):
    (tmp_path / "ext" / "lib").mkdir(parents=True)   # cloned: no config.yaml, no roles/
    mf = manifest(tmp_path, source_only=True)
    out = run(tmp_path, f'sol="$ENV_DIR/.solutions.yaml"; new="$ENV_DIR/new.yaml"; _solutions_create "$new"\n'
                        f'while IFS= read -r row; do _init_seed_layer "$row" t t "" false "$sol" "$new"; done '
                        f'< <(manifest_rows "{mf}")\n'
                        f'mv "$new" "$sol"; solution_configs')
    assert out.returncode == 0, out.stderr
    assert not (tmp_path / "env" / "t" / "config.lib.yaml").exists()
    record = yaml.safe_load((tmp_path / "env" / "t" / ".solutions.yaml").read_text())
    (entry,) = [layer for layer in record["layers"] if layer["name"] == "lib"]
    assert entry["rev"] == "v1" and entry["repo"] == "lib" and not entry["config"]
    assert "config.lib.yaml" not in out.stdout


def test_a_repo_without_config_still_needs_source_only(tmp_path):
    (tmp_path / "ext" / "lib").mkdir(parents=True)
    mf = manifest(tmp_path)
    out = run(tmp_path, f'new="$ENV_DIR/new.yaml"; _solutions_create "$new"\n'
                        f'_init_seed_layer "$(manifest_rows "{mf}")" t t "" false "$ENV_DIR/.solutions.yaml" "$new"')
    assert out.returncode != 0
    assert "nothing to seed config.lib.yaml" in out.stdout + out.stderr
