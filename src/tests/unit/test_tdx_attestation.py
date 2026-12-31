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
_INSTALL = yaml.safe_load((_ROLE / "tasks" / "install.yaml").read_text())
_PREFLIGHT = yaml.safe_load((_ROOT / "playbooks" / "includes" / "preflight.yaml").read_text())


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


def test_attestation_tolerates_every_taint():
    # A tainted node (a control-plane node) that the DaemonSet skips would never be attested.
    assert daemonset()["spec"]["template"]["spec"]["tolerations"] == [{"operator": "Exists"}]


def test_no_attestation_container_is_privileged():
    pod = daemonset()["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    for c in pod["initContainers"] + pod["containers"]:
        assert not c.get("securityContext", {}).get("privileged", False), c["name"]
    check = container(pod, "one-td-support-checks")["securityContext"]
    assert check["capabilities"] == {"drop": ["ALL"]}
    assert check["allowPrivilegeEscalation"] is False
    attest = container(pod, "tdx-attestation")["securityContext"]
    assert attest["allowPrivilegeEscalation"] is False
    assert attest["appArmorProfile"] == {"type": "Unconfined"}
    assert attest["seccompProfile"] == {"type": "RuntimeDefault"}


def test_attestation_container_gets_only_the_tdx_device_node():
    template = daemonset()["spec"]["template"]["spec"]
    volumes = {v["name"]: v for v in template["volumes"]}
    assert volumes["tdx-guest-device"]["hostPath"] == {"path": "/dev/tdx_guest"}
    mounts = {m["name"]: m["mountPath"] for m in container(template, "tdx-attestation")["volumeMounts"]}
    assert mounts == {"attester-bin": "/usr/local/bin", "host-configfs": "/sys/kernel/config",
                      "tdx-guest-device": "/dev/tdx_guest"}


def test_support_check_relies_on_the_tdx_device_only():
    # A kernel built with TDX guest support also runs in an ordinary VM; only a TD has the device.
    pod = daemonset()["spec"]["template"]["spec"]
    check = container(pod, "one-td-support-checks")
    assert "test -e /host/dev/tdx_guest ||" in check["command"][-1]
    assert [m["name"] for m in check["volumeMounts"]] == ["host-dev"]
    assert "/boot" not in {v.get("hostPath", {}).get("path") for v in pod["volumes"]}


def test_attester_is_built_from_the_pinned_commit():
    build = container(daemonset()["spec"]["template"]["spec"], "build-trustee-attester")
    assert env(build)["GUEST_COMPONENTS_REF"] == _DEFAULTS["tdx_guest_components_ref"]
    assert 'git fetch --depth 1 origin "$GUEST_COMPONENTS_REF"' in build["command"][-1]


def test_attester_build_uses_the_lock_file():
    build = container(daemonset()["spec"]["template"]["spec"], "build-trustee-attester")
    assert "cargo build --release --locked -p kbs_protocol" in build["command"][-1]


def test_attestation_stops_when_configfs_tsm_is_missing():
    script = container(daemonset()["spec"]["template"]["spec"], "tdx-attestation")["args"][0]
    check = script.index("[ -d /sys/kernel/config/tsm/report ] ||")
    assert check < script.index("/usr/local/bin/trustee-attester")
    assert "ERROR: configfs-tsm (/sys/kernel/config/tsm/report) is not available on the node." in script


def test_kbs_address_is_trimmed():
    attest = container(daemonset(kbs_address="  http://192.0.2.1:8080 ")["spec"]["template"]["spec"], "tdx-attestation")
    assert env(attest)["KBS_ADDRESS"] == "http://192.0.2.1:8080"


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


@pytest.mark.parametrize(("address", "accepted"), [
    ("", False), ("http://", False), ("ftp://x", False), ("https://h:8080", True), (" http://192.0.2.1:8080 ", True),
])
def test_preflight_checks_the_trustee_address(address, accepted):
    check = next(t for t in _PREFLIGHT if t.get("name") == "Preflight - TDX: require the Trustee address")
    assert "tdx_attestation_enabled | default(true) | bool" in check["when"]
    (condition,) = check["ansible.builtin.assert"]["that"]
    assert render("{{ %s }}" % condition, {"kbs_address": address}) in (accepted, str(accepted))


def _task(tasks, name):
    return next(t for t in tasks if t.get("name") == name)


def _truth(value):
    return value if isinstance(value, bool) else yaml.safe_load(str(value))


def test_install_waits_for_the_attestation_and_then_checks_it():
    run = _task(_INSTALL, "tdx | Run attestation")
    start, wait, check = run["block"]
    # a key removed from tdx_node_selector must go (not with a plain merge), the ownership labels must stay (not with force)
    assert start["kubernetes.core.k8s"]["apply"] is True
    assert "force" not in start["kubernetes.core.k8s"]
    command = render(wait["ansible.builtin.command"], _DEFAULTS)
    assert command == "kubectl -n tdx-system rollout status daemonset/tdx-attestation --timeout=10m"
    assert "failed_when" not in wait and "ignore_errors" not in wait
    assert check["ansible.builtin.include_tasks"] == "validate.yaml"
    assert "ansible.builtin.fail" in run["rescue"][-1]


@pytest.mark.parametrize(("result", "expected"), [
    ({"msg": "non-zero return code", "stderr": "error: timed out"}, "error: timed out"),
    ({"msg": "0 of 1 attestation Pods are Ready"}, "0 of 1 attestation Pods are Ready"),
])
def test_the_failure_message_shows_the_reason_and_the_logs(result, expected):
    fail = _task(_INSTALL, "tdx | Run attestation")["rescue"][-1]["ansible.builtin.fail"]
    message = render(fail["msg"], {"ansible_failed_task": {"name": "wait"}, "ansible_failed_result": result,
                                   "_tdx_state": {"stdout": "ERROR: TDX attestation failed"}})
    assert message == f"wait: {expected}\nERROR: TDX attestation failed"


def test_turning_attestation_off_removes_an_earlier_daemonset():
    remove = _task(_INSTALL, "tdx | Remove the attestation DaemonSet of an earlier install")
    assert remove["kubernetes.core.k8s"] == {"state": "absent", "api_version": "apps/v1", "kind": "DaemonSet",
                                             "name": "tdx-attestation", "namespace": "tdx-system"}
    for enabled in (True, False):
        assert _truth(render("{{ %s }}" % remove["when"], {"tdx_attestation_enabled": enabled})) is (not enabled)


def _pod(ready, deleting=False):
    metadata = {"deletionTimestamp": "2026-12-14T13:30:00Z"} if deleting else {}
    return {"metadata": metadata, "status": {"conditions": [{"type": "Ready", "status": str(ready)}]}}


# The DaemonSet's own numberReady isn't used: right after a boot it still counts Pods that are not Ready.
@pytest.mark.parametrize(("status", "pods", "passed"), [
    ({}, [_pod(True)], True),
    ({}, [_pod(False)], False),
    ({}, [], False),
    ({}, [_pod(True, deleting=True)], False),
    ({"desiredNumberScheduled": 2, "updatedNumberScheduled": 2}, [_pod(True)], False),
    ({"desiredNumberScheduled": 0, "updatedNumberScheduled": 0}, [], False),
    ({"updatedNumberScheduled": 0}, [_pod(True)], False),
    ({"observedGeneration": 0}, [_pod(True)], False),
    (None, [], False),
])
def test_validate_passes_only_when_every_node_attested(status, pods, passed):
    tasks = yaml.safe_load((_ROLE / "tasks" / "validate.yaml").read_text())
    block = _task(tasks, "tdx | validate | Check attestation DaemonSet")["block"]
    check = _task(block, "tdx | validate | Assert all attestation Pods are Ready")
    full = {"desiredNumberScheduled": 1, "updatedNumberScheduled": 1, "observedGeneration": 1, "numberReady": 1}
    daemonsets = [] if status is None else [{"metadata": {"generation": 1}, "status": {**full, **status}}]
    variables = {"_tdx_val_ds": {"resources": daemonsets}, "_tdx_val_pods": {"resources": pods}}
    for name, value in check["vars"].items():
        variables[name] = render(value, variables)
    conditions = check["ansible.builtin.assert"]["that"]
    # as Ansible does, stop at the first condition that fails
    assert all(_truth(render("{{ %s }}" % condition, variables)) for condition in conditions) is passed
    assert "attestation Pods are Ready" in render(check["ansible.builtin.assert"]["fail_msg"], variables)
