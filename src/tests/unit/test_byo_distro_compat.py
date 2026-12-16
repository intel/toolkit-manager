# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
# Run: python3 -m pytest src/tests/unit
"""Clusters not built like Kubespray: Istio's CNI platform, Gateway API CRDs from the distribution, CPU reservation."""
import os
import pathlib
import subprocess  # nosec B404

import pytest
import yaml
from ansible_render import render

_ROLES = pathlib.Path(__file__).resolve().parents[3] / "roles"


def _value(raw, variables):
    """A rendered var; ansible-core < 2.19 renders containers as text, a play reads them back."""
    out = render(raw, variables) if isinstance(raw, str) else raw
    return yaml.safe_load(out) if isinstance(out, str) and out[:1] in "[{" else out


def _resolve(var_block, variables):
    for name, raw in var_block.items():
        variables[name] = _value(raw, variables)
    return variables


# ── Istio: global.platform ───────────────────────────────────────────────────
_ISTIO = yaml.safe_load((_ROLES / "istio" / "tasks" / "install.yaml").read_text())
_ISTIO_HELM = next(t for t in next(t for t in _ISTIO if t.get("name") == "istio | Install")["block"]
                   if t.get("name") == "istio | Install Helm chart")
_K3S_NODE = {"metadata": {"annotations": {"k3s.io/hostname": "n1", "node.alpha.kubernetes.io/ttl": "0"}}}
_KUBEADM_NODE = {"metadata": {"annotations": {"kubeadm.alpha.kubernetes.io/cri-socket": "unix:///run/containerd"}}}


def _istio_values(nodes, platform=""):
    v = _resolve(_ISTIO_HELM["vars"], {"istio_platform": platform, "_istio_nodes": {"resources": nodes}})
    return _value(_ISTIO_HELM["kubernetes.core.helm"]["values"], v)


@pytest.mark.parametrize("nodes, want", [
    ([_K3S_NODE], {"global": {"platform": "k3s"}}),
    ([_KUBEADM_NODE, _K3S_NODE], {"global": {"platform": "k3s"}}),
    ([_KUBEADM_NODE], {}),
    ([{"metadata": {}}], {}),
    ([], {}),
])
def test_k3s_is_detected_from_its_node_annotations(nodes, want):
    assert _istio_values(nodes) == want


def test_istio_platform_set_by_hand_wins():
    assert _istio_values([_K3S_NODE], platform="microk8s") == {"global": {"platform": "microk8s"}}


def test_nodes_read_only_when_detecting():
    read = next(t for t in next(t for t in _ISTIO if t.get("name") == "istio | Install")["block"]
                if t.get("name") == "istio | Nodes (CNI platform)")
    for platform, reads in (("", True), (None, True), ("k3s", False)):
        assert bool(_value("{{ " + read["when"] + " }}", {"istio_platform": platform})) is reads


# ── Envoy Gateway: Gateway API CRDs another tool installed ───────────────────
_DETECT = yaml.safe_load((_ROLES / "envoy_gateway" / "tasks" / "detect.yaml").read_text())
_DECIDE = next(t for t in _DETECT if t.get("name", "").startswith("envoy_gateway | detect | Decide"))["vars"]
_NEWER = next(r for r in _DECIDE["_notice_rules"] if "are newer than" in r["msg"])


def _crds(bundle, helm_release=None):
    ann = {"gateway.networking.k8s.io/bundle-version": bundle}
    if helm_release:
        ann["meta.helm.sh/release-name"] = helm_release
    return [{"metadata": {"name": "gateways.gateway.networking.k8s.io", "annotations": ann}}]


def _detect(bundle, ours=False, helm_release=None, platform=False):
    v = {"_crds_ours": ours, "_crd_bundle": bundle, "_platform_crds": platform, "_gwapi_crds": _crds(bundle, helm_release),
         "envoy_gateway_gateway_api_version": "1.6.1", "envoy_gateway_version": "1.10.0"}
    for name in ("_foreign_newer", "_distro_crds", "_distro_hint"):
        v[name] = _value(_DECIDE[name], v)
    return bool(_value(_NEWER["show"], v)), render(_NEWER["msg"], v)


def test_newer_crds_from_a_distribution_add_on_name_the_fix():
    show, msg = _detect("1.7.0", helm_release="gateway-api-crd")
    assert show
    assert "1.7.0 from another tool are newer than the 1.6.1" in msg
    assert "k3s: --disable gateway-api-crd" in msg


def test_newer_crds_from_another_tool_are_reported_without_the_add_on_hint():
    show, msg = _detect("1.7.0", helm_release="someone-else")
    assert show and "--disable gateway-api-crd" not in msg


@pytest.mark.parametrize("bundle, ours, platform", [
    ("1.6.1", False, False),  # same bundle
    ("1.5.0", False, False),  # older: the existing notice covers it
    ("1.7.0", True, False),   # ours
    ("1.7.0", False, True),   # OpenShift's: its own notice
    (None, False, False),     # no bundle version
])
def test_no_newer_notice(bundle, ours, platform):
    assert not _detect(bundle, ours=ours, platform=platform)[0]


# ── nri_cpu_balloons: the 25% reservation warning ────────────────────────────
_SCRIPT = _ROLES / "nri_cpu_balloons" / "files" / "compute_reserved_cpus_advanced.sh"


def _reserve(*args, logical=64):
    half = logical // 2
    env = {**os.environ, "NRI_TOPO_NUMA": "1", "NRI_TOPO_TPC": "2", "NRI_TOPO_LOGICAL": str(logical),
           "NRI_TOPO_SIBLINGS": f"{half}-{logical - 1}", "NRI_TOPO_NODECPUS": f"0:0-{logical - 1}"}
    run = subprocess.run(["bash", str(_SCRIPT), *args, "--strategy", "balanced", "--ht-strategy", "balanced"],  # nosec
                         capture_output=True, text=True, env=env, check=False)
    assert run.returncode == 0, run.stderr
    return run.stderr


def test_all_siblings_is_half_by_design_so_no_warning():
    assert "exceed 25%" not in _reserve("--profile", "siblings")


def test_warning_names_the_limit_and_the_total():
    assert "Reserved vCPUs (32) exceed 25% (16) of the 64 vCPUs." in _reserve("--total", "32")
