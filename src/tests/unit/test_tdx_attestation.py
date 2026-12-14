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
_SCHEDULING = "tdx | Wait for attestation DaemonSet scheduling"
_PODS_WAIT = "tdx | Wait for attestation pods to run"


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


def _wait_block():
    run = next(t for t in _INSTALL if t.get("name") == "tdx | Run attestation")
    return next(t for t in run["block"] if t.get("name") == "tdx | Wait for attestation readiness")


def _task(tasks, name):
    return next(t for t in tasks if t.get("name") == name)


def _evaluate(task_vars, variables):
    """Template the block's and the task's vars in order, as a play reads them."""
    merged = {**_wait_block()["vars"], **task_vars}
    variables = {**_DEFAULTS, **variables}
    for name, value in merged.items():
        variables[name] = render(value, variables) if isinstance(value, str) else value
    return variables


def _truth(value):
    return value if isinstance(value, bool) else yaml.safe_load(str(value))


def _daemonset_status(desired=1, scheduled=1):
    return {"resources": [{"status": {"desiredNumberScheduled": desired, "currentNumberScheduled": scheduled}}]}


def _pod(phase="Running", init=(), main=(), ready=False):
    status = {"phase": phase, "conditions": [{"type": "Ready", "status": str(ready)}]}
    if init:
        status["initContainerStatuses"] = list(init)
    if main:
        status["containerStatuses"] = list(main)
    return {"metadata": {"name": "tdx-attestation-x"}, "status": status}


_INIT_DONE = [{"name": "one-td-support-checks", "restartCount": 0, "state": {"terminated": {"exitCode": 0}}},
              {"name": "build-trustee-attester", "restartCount": 0, "state": {"terminated": {"exitCode": 0}}}]


def _attester(restarts=0, last_exit=None):
    status = {"name": "tdx-attestation", "restartCount": restarts, "state": {"running": {}}, "lastState": {}}
    if last_exit is not None:
        status["lastState"] = {"terminated": {"exitCode": last_exit, "reason": "Error"}}
    return status


def _pods_wait(pods):
    wait = _task(_wait_block()["block"], _PODS_WAIT)
    variables = _evaluate(wait["vars"], {"_tdx_attestation_status": _daemonset_status(),
                                         "_tdx_attestation_pods": {"resources": pods}})
    return (_truth(render("{{ %s }}" % wait["until"], variables)),
            _truth(render("{{ %s }}" % wait["failed_when"], variables)))


@pytest.mark.parametrize(("pods", "until", "failed"), [
    ([_pod(init=_INIT_DONE, main=[_attester()], ready=True)], True, False),
    ([_pod(init=_INIT_DONE, main=[_attester()])], False, False),  # still attesting
    ([_pod(init=_INIT_DONE, main=[_attester(1, 1)])], True, True),  # failed, restarted, running again
    ([_pod(init=_INIT_DONE, main=[_attester(1, 255)], ready=True)], True, False),  # passed after a restart
    ([_pod(phase="Pending", init=[{"name": "one-td-support-checks", "restartCount": 0, "state": {"terminated": {"exitCode": 0}}},
                                  {"name": "build-trustee-attester", "restartCount": 1, "state": {"running": {}}}])],
     True, True),  # the build failed once and runs again
    ([_pod(phase="Pending")], False, False),  # no containerStatuses yet
])
def test_the_pods_wait_sees_restarted_failures(pods, until, failed):
    assert _pods_wait(pods) == (until, failed)


def _rescue_message(failed_task, attempts, pods, ds_status=None):
    rescue = _wait_block()["rescue"]
    fail = _task(rescue, "tdx | Fail attestation readiness")
    variables = _evaluate(fail["vars"], {
        "_tdx_attestation_status": ds_status or _daemonset_status(),
        "_tdx_failure_pods": {"resources": pods},
        "_tdx_failure_logs": {"results": []},
        "ansible_failed_task": {"name": failed_task},
        "ansible_failed_result": {"attempts": attempts, "failed": True},
    })
    return render(fail["ansible.builtin.fail"]["msg"], variables)


def test_rescue_message_for_a_pod_without_container_statuses():
    message = _rescue_message(_PODS_WAIT, _DEFAULTS["tdx_attestation_wait_retries"], [_pod(phase="Pending")])
    assert "Timed out: no failure was seen" in message
    assert "Pod tdx-attestation-x: Pending" in message
    assert "No container logs are available." in message


def test_rescue_message_names_a_restarted_failure_not_a_timeout():
    pods = [_pod(init=_INIT_DONE, main=[_attester(2, 1)])]
    message = _rescue_message(_PODS_WAIT, 3, pods)
    assert "Timed out" not in message
    assert "tdx-attestation running, tdx-attestation last exited 1 (Error) after 2 restart(s)" in message


def test_a_failure_on_the_last_check_is_not_a_timeout():
    pods = [_pod(init=_INIT_DONE, main=[_attester(1, 1)])]
    assert "Timed out" not in _rescue_message(_PODS_WAIT, _DEFAULTS["tdx_attestation_wait_retries"], pods)


def test_rescue_message_for_a_scheduling_timeout():
    message = _rescue_message(_SCHEDULING, _DEFAULTS["tdx_attestation_wait_retries"], [],
                              ds_status=_daemonset_status(desired=2, scheduled=1))
    assert "Timed out: not all Pods were scheduled within 600 s (1 of 2)." in message
    assert "raise tdx_attestation_wait_retries" not in message


def test_rescue_message_when_no_node_matches():
    message = _rescue_message(_SCHEDULING, _DEFAULTS["tdx_attestation_wait_retries"], [],
                              ds_status=_daemonset_status(desired=0, scheduled=0))
    assert "No attestation Pod was scheduled: no node matches tdx_node_selector ({})." in message


def test_turning_attestation_off_removes_an_earlier_daemonset():
    remove = _task(_INSTALL, "tdx | Remove the attestation DaemonSet of an earlier install")
    assert remove["kubernetes.core.k8s"] == {"state": "absent", "api_version": "apps/v1", "kind": "DaemonSet",
                                             "name": "tdx-attestation", "namespace": "tdx-system"}
    for enabled in (True, False):
        assert _truth(render("{{ %s }}" % remove["when"], {"tdx_attestation_enabled": enabled})) is (not enabled)
