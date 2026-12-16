# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
# Run: python3 -m pytest src/tests/unit
"""Where the Envoy proxy DaemonSet runs: every control-plane node, whatever value its label has."""
import pathlib

import pytest
import yaml

_ROLE = pathlib.Path(__file__).resolve().parents[3] / "roles" / "envoy_gateway"
_CONTROLLER = yaml.safe_load((_ROLE / "tasks" / "controller.yaml").read_text())
_CP_LABEL = "node-role.kubernetes.io/control-plane"


def _pod():
    t = next(t for t in _CONTROLLER if t.get("name", "").startswith("envoy_gateway | Create EnvoyProxy config"))
    return t["vars"]["_eg_k8s_provider"]["controlplane_daemonset"]["envoyDaemonSet"]["pod"]


def _terms():
    return _pod()["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]


def _schedules(labels):
    """Kubernetes ORs the terms and ANDs each term's Exists expressions."""
    return any(all(e["key"] in labels for e in t["matchExpressions"]) for t in _terms())


@pytest.mark.parametrize("value", ["", "true"])  # kubeadm/Kubespray, k3s/RKE2
def test_runs_on_control_plane_nodes_whatever_the_label_value(value):
    assert _schedules({_CP_LABEL: value})


def test_skips_workers():
    assert not _schedules({"node-role.kubernetes.io/worker": ""})
    assert not _schedules({})


def test_label_is_matched_by_existence_only():
    assert [e for t in _terms() for e in t["matchExpressions"]] == [{"key": _CP_LABEL, "operator": "Exists"}]


def test_older_node_selector_is_removed_on_upgrade():
    # The EnvoyProxy is merge-patched: only an explicit null drops the old selector.
    pod = _pod()
    assert "nodeSelector" in pod and pod["nodeSelector"] is None


def test_control_plane_taint_is_tolerated():
    assert {"key": _CP_LABEL, "operator": "Exists", "effect": "NoSchedule"} in _pod()["tolerations"]
