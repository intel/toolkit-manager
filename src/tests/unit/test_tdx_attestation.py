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


_DS_UID = "0d5e-ds-uid"


def _daemonset_status(desired=1, scheduled=1, generation=1, observed=1):
    return {"resources": [{"metadata": {"uid": _DS_UID, "generation": generation},
                           "status": {"desiredNumberScheduled": desired, "currentNumberScheduled": scheduled,
                                      "observedGeneration": observed}}]}


def _revision(hash_, number, owner=_DS_UID):
    return {"metadata": {"name": f"tdx-attestation-{hash_}", "labels": {"controller-revision-hash": hash_},
                         "ownerReferences": [{"kind": "DaemonSet", "uid": owner}]},
            "revision": number}


def _pod(phase="Running", init=(), main=(), ready=False, name="tdx-attestation-x", revision="new", deleting=False):
    status = {"phase": phase, "conditions": [{"type": "Ready", "status": str(ready)}]}
    if init:
        status["initContainerStatuses"] = list(init)
    if main:
        status["containerStatuses"] = list(main)
    metadata = {"name": name, "labels": {"app.kubernetes.io/name": "tdx-attestation",
                                         "controller-revision-hash": revision}}
    if deleting:
        metadata["deletionTimestamp"] = "2026-12-14T13:30:00Z"
    return {"metadata": metadata, "status": status}


_INIT_DONE = [{"name": "one-td-support-checks", "restartCount": 0, "state": {"terminated": {"exitCode": 0}}},
              {"name": "build-trustee-attester", "restartCount": 0, "state": {"terminated": {"exitCode": 0}}}]


def _attester(restarts=0, last_exit=None):
    status = {"name": "tdx-attestation", "restartCount": restarts, "state": {"running": {}}, "lastState": {}}
    if last_exit is not None:
        status["lastState"] = {"terminated": {"exitCode": last_exit, "reason": "Error"}}
    return status


def _pods_wait(pods, revisions=None):
    wait = _task(_wait_block()["block"], _PODS_WAIT)
    variables = _evaluate(wait["vars"], {"_tdx_attestation_status": _daemonset_status(),
                                         "_tdx_attestation_revisions": {"resources": revisions or []},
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


def _rescue_message(failed_task, attempts, pods, ds_status=None, previous_logs=(), logs=()):
    rescue = _wait_block()["rescue"]
    fail = _task(rescue, "tdx | Fail attestation readiness")
    variables = _evaluate(fail["vars"], {
        "_tdx_attestation_status": ds_status or _daemonset_status(),
        "_tdx_failure_pods": {"resources": pods},
        "_tdx_previous_logs": {"results": list(previous_logs)},
        "_tdx_failure_logs": {"results": list(logs)},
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
    message = _rescue_message(_SCHEDULING, 1, [], ds_status=_daemonset_status(desired=0, scheduled=0))
    assert "No attestation Pod was scheduled: no node matches tdx_node_selector ({})." in message
    assert "Timed out" not in message


def _scheduling_wait(ds_status):
    wait = _task(_wait_block()["block"], _SCHEDULING)
    variables = _evaluate({}, {"_tdx_attestation_status": ds_status})
    return (_truth(render("{{ %s }}" % wait["until"], variables)),
            _truth(render("{{ %s }}" % wait["failed_when"], variables)))


@pytest.mark.parametrize(("ds_status", "until", "failed"), [
    (_daemonset_status(desired=0, scheduled=0), True, True),  # no node matches: stop at once
    (_daemonset_status(desired=0, scheduled=0, generation=2, observed=1), False, False),  # status not current yet
    (_daemonset_status(desired=1, scheduled=1, generation=2, observed=1), False, False),  # counts of the old template
    (_daemonset_status(desired=1, scheduled=1, generation=2, observed=2), True, False),
    (_daemonset_status(desired=2, scheduled=1), False, False),
    ({"resources": [{"metadata": {"generation": 1}, "status": {}}]}, False, False),  # just created
    ({"resources": []}, False, False),
])
def test_the_scheduling_wait_stops_early_when_no_node_matches(ds_status, until, failed):
    assert _scheduling_wait(ds_status) == (until, failed)


def test_the_daemonset_is_replaced_not_merged():
    # A merge keeps a nodeSelector key that tdx_node_selector no longer has; a replace drops it.
    run = next(t for t in _INSTALL if t.get("name") == "tdx | Run attestation")
    start = _task(run["block"], "tdx | Start attestation DaemonSet")["kubernetes.core.k8s"]
    assert start["state"] == "present" and start["force"] is True
    assert "apply" not in start
    assert daemonset(tdx_node_selector={})["spec"]["template"]["spec"]["nodeSelector"] == {}


_REVISIONS = [_revision("old", 1), _revision("new", 2), _revision("other", 9, owner="another-uid")]


@pytest.mark.parametrize(("pods", "revisions", "until", "failed"), [
    # After a kbs_address fix: the old Pod failed and is being deleted; the new one is still starting.
    ([_pod(init=_INIT_DONE, main=[_attester(1, 1)], name="old", revision="old", deleting=True),
      _pod(phase="Pending", name="new")], _REVISIONS, False, False),
    ([_pod(init=_INIT_DONE, main=[_attester(1, 1)], name="old", revision="old", deleting=True),
      _pod(phase="Pending", name="new")], [], False, False),  # revision unknown: deletionTimestamp alone
    # The old Pod is not deleted yet, but runs an earlier template.
    ([_pod(init=_INIT_DONE, main=[_attester(1, 1)], name="old", revision="old"),
      _pod(phase="Pending", name="new")], _REVISIONS, False, False),
    ([_pod(init=_INIT_DONE, main=[_attester(1, 1)], name="old", revision="old", deleting=True),
      _pod(init=_INIT_DONE, main=[_attester()], ready=True, name="new")], _REVISIONS, True, False),
    # A Ready Pod of the old template does not count for the new one.
    ([_pod(init=_INIT_DONE, main=[_attester()], ready=True, name="old", revision="old")], _REVISIONS, False, False),
    ([_pod(init=_INIT_DONE, main=[_attester(1, 1)], name="new")], _REVISIONS, True, True),
])
def test_the_pods_wait_judges_only_current_pods(pods, revisions, until, failed):
    assert _pods_wait(pods, revisions) == (until, failed)


def test_the_current_revision_is_the_newest_of_this_daemonset():
    variables = _evaluate({}, {"_tdx_attestation_status": _daemonset_status(),
                               "_tdx_attestation_revisions": {"resources": _REVISIONS}})
    assert variables["_tdx_revision"] == "new"
    assert _evaluate({}, {"_tdx_attestation_status": _daemonset_status()})["_tdx_revision"] == ""


def _previous_logs_loop(pods):
    task = _task(_wait_block()["rescue"], "tdx | Collect the previous logs of restarted containers")
    assert task["kubernetes.core.k8s_log"]["previous"] is True
    variables = _evaluate(task["vars"], {"_tdx_attestation_status": _daemonset_status(),
                                         "_tdx_failure_pods": {"resources": pods}})
    return [(item[0]["metadata"]["name"], item[1]["name"]) for item in render(task["loop"], variables)]


def test_previous_logs_are_collected_only_for_restarted_containers():
    build_restarted = [_INIT_DONE[0], {**_INIT_DONE[1], "restartCount": 1}]
    pods = [_pod(init=_INIT_DONE, main=[_attester(2, 1)], name="a"),
            _pod(init=build_restarted, main=[_attester()], name="b"),
            _pod(init=_INIT_DONE, main=[_attester()], ready=True, name="c"),
            _pod(phase="Pending", name="d"),
            _pod(init=_INIT_DONE, main=[_attester(3, 1)], name="e", deleting=True)]
    assert _previous_logs_loop(pods) == [("b", "build-trustee-attester"), ("a", "tdx-attestation")]


def test_rescue_message_shows_the_failed_run_first_and_leaves_out_old_pods():
    pods = [_pod(init=_INIT_DONE, main=[_attester(1, 1)], name="new"),
            _pod(init=_INIT_DONE, main=[_attester(1, 1)], name="old", revision="old", deleting=True)]
    previous = [{"item": [pods[0], {"name": "tdx-attestation", "restartCount": 1}],
                 "log": "ERROR: TDX attestation or KBS resource retrieval failed.\n"}]
    current = [{"item": ["new", "tdx-attestation"], "log": "Get:1 http://archive.ubuntu.com noble InRelease\n"}]
    message = _rescue_message(_PODS_WAIT, 3, pods, previous_logs=previous, logs=current)
    assert "Pod new: Running" in message
    assert "Pod old" not in message
    assert "Not shown: 1 Pod(s) being deleted or of an earlier template." in message
    first = message.index("--- new / tdx-attestation, the run before the last restart ---")
    assert first < message.index("ERROR: TDX attestation") < message.index("--- new / tdx-attestation ---")


def test_turning_attestation_off_removes_an_earlier_daemonset():
    remove = _task(_INSTALL, "tdx | Remove the attestation DaemonSet of an earlier install")
    assert remove["kubernetes.core.k8s"] == {"state": "absent", "api_version": "apps/v1", "kind": "DaemonSet",
                                             "name": "tdx-attestation", "namespace": "tdx-system"}
    for enabled in (True, False):
        assert _truth(render("{{ %s }}" % remove["when"], {"tdx_attestation_enabled": enabled})) is (not enabled)
