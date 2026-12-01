# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""toolkit_manager.sh parse_args: chatbot / chatbot-toolkit resolve to the erag layer."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "toolkit_manager.sh"


def parse(*args):
    out = subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; parse_args "$@"; echo "$INIT_LAYER|$TARGET|$SKIP"', "_", *args],
        capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.mark.parametrize("name", ["chatbot", "chatbot-toolkit", "erag"])
def test_init_maps_to_erag(name):
    assert parse("init", name) == "erag||"


@pytest.mark.parametrize("action", ["install", "teardown", "validate"])
def test_target_maps_to_erag(action):
    assert parse(action, "chatbot-toolkit") == "|erag|"


def test_skip_maps_each_name():
    assert parse("install", "platform", "--skip", "chatbot,metallb") == "|platform|erag,metallb"


def test_skip_is_not_glob_expanded_and_last_wins():
    assert parse("install", "platform", "--skip", "x", "--skip", "*") == "|platform|*"
