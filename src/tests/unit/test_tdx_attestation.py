# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
# Run: python3 -m pytest src/tests/unit
import pathlib

import pytest
import yaml
from ansible_render import render

_ROOT = pathlib.Path(__file__).resolve().parents[3]
_ROLE = _ROOT / "roles" / "tdx"
_DEFAULTS = yaml.safe_load((_ROLE / "defaults" / "main.yaml").read_text())


def daemonset(**overrides):
    variables = {**_DEFAULTS, "kbs_address": "http://192.0.2.1:8080", **overrides}
    return yaml.safe_load(render((_ROLE / "templates" / "attest.yaml.j2").read_text(), variables))


def container(pod, name):
    return next(c for c in pod["initContainers"] + pod["containers"] if c["name"] == name)


def env(c):
    return {e["name"]: e["value"] for e in c["env"]}


def test_configfs_is_a_hostpath_volume_not_an_nri_annotation():
    template = daemonset()["spec"]["template"]
    assert "annotations" not in template["metadata"]
    volumes = {v["name"]: v for v in template["spec"]["volumes"]}
    assert volumes["host-configfs"]["hostPath"] == {"path": "/sys/kernel/config", "type": "Directory"}
    mounts = {m["name"]: m for m in container(template["spec"], "tdx-attestation")["volumeMounts"]}
    assert mounts["host-configfs"]["mountPath"] == "/sys/kernel/config"
    assert mounts["host-configfs"]["readOnly"] is False


def test_attester_is_built_from_the_pinned_commit():
    build = container(daemonset()["spec"]["template"]["spec"], "build-trustee-attester")
    assert env(build)["GUEST_COMPONENTS_REF"] == _DEFAULTS["tdx_guest_components_ref"]
    assert 'git fetch --depth 1 origin "$GUEST_COMPONENTS_REF"' in build["command"][-1]


@pytest.mark.parametrize("address", ["http://192.0.2.1:8080", 'http://x"; touch /tmp/pwned; "'])
def test_trustee_values_reach_the_shell_as_environment(address):
    attest = container(daemonset(kbs_address=address)["spec"]["template"]["spec"], "tdx-attestation")
    assert env(attest)["KBS_ADDRESS"] == address
    assert env(attest)["KBS_RESOURCE_PATH"] == _DEFAULTS["kbs_attestation_resource_path"]
    assert address not in attest["args"][0]


@pytest.mark.parametrize(("tdx_enabled", "expected"), [(False, False), (True, True)])
def test_tdx_component_follows_tdx_enabled(tdx_enabled, expected):
    components = yaml.safe_load((_ROOT / "configs" / "components.yaml").read_text())["components"]
    tdx = next(c for c in components if c["name"] == "tdx")
    assert tdx["depends_on"] == ["kubernetes"]
    assert str(render(tdx["enabled"], {"tdx_enabled": tdx_enabled})) == str(expected)
