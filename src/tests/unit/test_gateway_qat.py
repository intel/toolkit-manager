# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
# Run: python3 -m pytest src/tests/unit
"""Gateway QAT TLS offload: which certificates get the key provider, the proxy settings, the off order."""
import pathlib

import pytest
import yaml
from ansible_render import render

_ROOT = pathlib.Path(__file__).resolve().parents[3]
_EG = _ROOT / "roles" / "envoy_gateway"
_GW_DEFAULTS = yaml.safe_load((_ROOT / "roles" / "gateway" / "defaults" / "main.yaml").read_text())
_QAT_DEFAULTS = yaml.safe_load((_ROOT / "roles" / "intel_qat" / "defaults" / "main.yaml").read_text())
_SECRETS = yaml.safe_load((_EG / "tasks" / "qat_secrets.yaml").read_text())
_PROVIDER = yaml.safe_load((_EG / "tasks" / "qat_key_provider.yaml").read_text())
_CONTROLLER = yaml.safe_load((_EG / "tasks" / "controller.yaml").read_text())
_QAT_INSTALL = yaml.safe_load((_ROOT / "roles" / "intel_qat" / "tasks" / "install.yaml").read_text())
_COMPONENTS = yaml.safe_load((_ROOT / "configs" / "components.yaml").read_text())


def task(tasks, prefix):
    return next(t for t in tasks if t.get("name", "").startswith(prefix))


def value(raw, variables):
    """A rendered var; ansible-core < 2.19 renders containers as text, a play reads them back."""
    out = render(raw, variables) if isinstance(raw, str) else raw
    return yaml.safe_load(out) if isinstance(out, str) and out[:1] in "[{" else out


def resolve(var_block, variables, only=None):
    for name, raw in var_block.items():
        if only is None or name in only:
            variables[name] = value(raw, variables)
    return variables


def listenerset(namespace, secret, gateway="eg-gateway", ref_namespace=None):
    ref = {"kind": "Secret", "name": secret, **({"namespace": ref_namespace} if ref_namespace else {})}
    return {"metadata": {"namespace": namespace},
            "spec": {"parentRef": {"name": gateway, "namespace": "envoy-gateway-system"},
                     "listeners": [{"name": "https", "tls": {"certificateRefs": [ref]}}]}}


def secrets(listenersets=(), exclude=None):
    v = {"gateway_name": "eg-gateway", "gateway_namespace": "envoy-gateway-system",
         "_gw_platform_certs": [{"host": "example.com", "secret": "gateway-tls"},
                                {"host": "*.example.com", "secret": "gateway-wildcard-tls"}],
         "_eg_qat_ls": {"resources": list(listenersets)}}
    if exclude is not None:
        v["_eg_qat_exclude"] = exclude
    t = task(_SECRETS, "envoy_gateway | QAT | Certificates to patch")
    resolve(t["vars"], v)
    return value(t["ansible.builtin.set_fact"]["_eg_qat_secrets"], v)


def test_platform_and_listenerset_certificates_are_patched():
    got = secrets([listenerset("grafana", "grafana-listener-tls"), listenerset("keycloak", "keycloak-listener-tls")])
    assert got == ["envoy-gateway-system/gateway-tls", "envoy-gateway-system/gateway-wildcard-tls",
                   "grafana/grafana-listener-tls", "keycloak/keycloak-listener-tls"]


def test_listenersets_of_other_gateways_are_left_out():
    assert "other/other-tls" not in secrets([listenerset("other", "other-tls", gateway="another-gateway")])


def test_custom_mode_listenerset_reuses_the_platform_certificate_once():
    got = secrets([listenerset("grafana", "gateway-tls", ref_namespace="envoy-gateway-system")])
    assert got.count("envoy-gateway-system/gateway-tls") == 1


def test_removed_listenerset_is_excluded_before_it_is_deleted():
    got = secrets([listenerset("grafana", "grafana-listener-tls")], exclude=["grafana/grafana-listener-tls"])
    assert "grafana/grafana-listener-tls" not in got


def patches(names, enabled=True):
    t = task(_PROVIDER, "envoy_gateway | QAT | Key provider on the listener certificates")
    v = dict(_GW_DEFAULTS, gateway_qat_enabled=enabled, gateway_name="eg-gateway",
             gateway_namespace="envoy-gateway-system")
    if names is not None:
        v["_eg_qat_secrets"] = names
    return render(t["kubernetes.core.k8s"]["state"], v), value(t["vars"]["_eg_qat_patches"], v)


def test_each_certificate_gets_the_provider_with_fallback_and_its_own_key():
    state, got = patches(["grafana/grafana-listener-tls"])
    assert state == "present"
    add, copy = got
    assert add["operation"]["op"] == "add" and add["operation"]["path"] == "/tls_certificate/private_key_provider"
    assert add["operation"]["value"]["fallback"] is True
    assert add["operation"]["value"]["typed_config"]["poll_delay"] == _GW_DEFAULTS["gateway_qat_poll_delay"]
    assert copy["operation"] == {"op": "copy", "from": "/tls_certificate/private_key",
                                 "path": "/tls_certificate/private_key_provider/typed_config/private_key"}


def test_qat_off_deletes_the_patch_without_a_certificate_list():
    state, got = patches(None, enabled=False)
    assert state == "absent" and got == []


def proxy(enabled, concurrency=32, shape="controlplane_daemonset"):
    t = task(_CONTROLLER, "envoy_gateway | Create EnvoyProxy config")
    v = dict(_GW_DEFAULTS, intel_qat_device_gid=_QAT_DEFAULTS["intel_qat_device_gid"], gateway_qat_enabled=enabled,
             gateway_qat_image="registry/envoy-qat:1", gateway_qat_concurrency=concurrency,
             _envoy_gateway_proxy_shape=shape)
    return resolve(t["vars"], v, only={"_eg_k8s_provider", "_eg_workload", "_eg_qat", "_eg_concurrency"})


def test_qat_on_sets_image_vfs_and_keeps_the_default_requests():
    c = proxy(True)["_eg_qat"]["envoyDaemonSet"]["container"]
    assert c["image"] == "registry/envoy-qat:1"
    assert c["resources"]["requests"] == {"cpu": "100m", "memory": "512Mi",
                                          "qat.intel.com/cy": str(_GW_DEFAULTS["gateway_qat_vfs"])}
    assert c["resources"]["limits"] == {"qat.intel.com/cy": str(_GW_DEFAULTS["gateway_qat_vfs"])}


def test_qat_on_starts_qatmgr_before_envoy():
    patch = proxy(True)["_eg_qat"]["envoyDaemonSet"]["patch"]["value"]["spec"]["template"]["spec"]
    assert patch["containers"][0]["command"] == ["/usr/local/bin/qat-entry", "envoy"]


@pytest.mark.parametrize("enabled,concurrency,want", [(True, 32, {"concurrency": 32}), (True, 0, {}),
                                                     (False, 32, {})])
def test_worker_threads_only_with_qat_on(enabled, concurrency, want):
    assert proxy(enabled, concurrency)["_eg_concurrency"] == want


def test_qat_off_adds_nothing_to_the_proxy():
    assert proxy(False)["_eg_qat"] == {}


def test_gateway_pod_rolls_with_surge():
    ds = proxy(False)["_eg_k8s_provider"]["controlplane_daemonset"]["envoyDaemonSet"]
    assert ds["strategy"]["rollingUpdate"] == {"maxSurge": 1, "maxUnavailable": 0}


def test_turn_off_removes_the_patch_before_the_plain_image():
    names = [t.get("name", "") for t in _CONTROLLER]
    remove = next(i for i, n in enumerate(names) if n.startswith("envoy_gateway | QAT | Remove the patch"))
    proxy_task = next(i for i, n in enumerate(names) if n.startswith("envoy_gateway | Create EnvoyProxy config"))
    assert remove < proxy_task


@pytest.mark.parametrize("policy,want", [("balanced", ["-allocation-policy", "balanced"]), ("", [])])
def test_plugin_allocation_policy_argument(policy, want):
    render_task = task(task(_QAT_INSTALL, "intel_qat | Install")["block"], "intel_qat | Install on the QAT nodes")
    ds = task(render_task["block"], "intel_qat | Render the DaemonSet")["ansible.builtin.set_fact"]["_intel_qat_ds"]
    expr = ds[ds.index("'args':"):ds.index("})]", ds.index("'args':"))].removeprefix("'args':")
    v = dict(_QAT_DEFAULTS, intel_qat_allocation_policy=policy)
    assert value("{{ " + expr + " }}", v) == ["-max-num-devices", str(_QAT_DEFAULTS["intel_qat_max_devices"])] + want


def test_intel_qat_component_is_opt_in_and_not_on_openshift():
    comp = next(c for c in _COMPONENTS["components"] if c["name"] == "intel_qat")
    assert comp["depends_on"] == ["node_feature_discovery"] and comp["teardown"] == "role"
    on = {"intel_qat_enabled": True, "cluster_distribution": "kubernetes"}
    assert render(comp["enabled"], {}) is False or render(comp["enabled"], {}) == "False"
    assert str(render(comp["enabled"], on)) == "True"
    assert str(render(comp["enabled"], dict(on, cluster_distribution="openshift"))) == "False"
