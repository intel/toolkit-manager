# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
# Run: python3 -m pytest src/tests/unit
"""Headlamp validate: the API server must accept a realm token, on BYO clusters too once trust is declared."""
import pathlib

import pytest
import yaml
from ansible_render import render

_TASKS = yaml.safe_load((pathlib.Path(__file__).resolve().parents[3]
                         / "roles" / "headlamp" / "tasks" / "validate.yaml").read_text())
_BLOCK = next(t for t in _TASKS if t.get("name") == "headlamp | validate | API server accepts Keycloak tokens")["block"]
_CHECK = next(t for t in _BLOCK if t.get("name") == "headlamp | validate | Keycloak identities reach Kubernetes")
_USER = "oidc:service-account-headlamp-check"


def _vars(byo, status, username=_USER):
    v = {"headlamp_oidc_prefix": "oidc:", "__headlamp_check_client_id": "headlamp-check",
         "existing_kubernetes": "/k/config" if byo else "", "keycloak_platform_realm": "platform",
         "log_dir": "/env/logs", "__headlamp_issuer_host": "keycloak.example.com",
         "__headlamp_authn_file": "/etc/kubernetes/authn/authentication-config.yaml",
         "__headlamp_val_whoami": {"status": status, "json": {"status": {"userInfo": {"username": username}}}}}
    for name, raw in _CHECK["vars"].items():
        v[name] = render(raw, v)
    return v


def _passes(v):
    return render("{{ " + _CHECK["ansible.builtin.assert"]["that"] + " }}", v) in (True, "True")


@pytest.mark.parametrize("byo", [False, True])
def test_accepted_token_passes(byo):
    assert _passes(_vars(byo, 201))


@pytest.mark.parametrize("byo, status, username", [
    (True, 401, _USER), (False, 401, _USER), (True, 201, "oidc:someone-else"), (True, 0, _USER)])
def test_rejected_token_fails_on_byo_too(byo, status, username):
    assert not _passes(_vars(byo, status, username))


def test_byo_failure_names_the_owner_side_causes():
    msg = render(_CHECK["ansible.builtin.assert"]["fail_msg"], _vars(True, 401))
    assert "HTTP 401" in msg
    for hint in ("--authentication-config", "/env/logs/headlamp-authentication-config.yaml",
                 "keycloak.example.com", "NO_PROXY"):
        assert hint in msg
    assert "kubernetes_apiserver_authn_enabled" not in msg


def test_installer_cluster_failure_keeps_its_hint():
    msg = render(_CHECK["ansible.builtin.assert"]["fail_msg"], _vars(False, 401))
    assert "kubernetes_apiserver_authn_enabled" in msg and "NO_PROXY" not in msg


_DNS_FACTS = next(t for t in _TASKS if t.get("name") == "headlamp | validate | Hosts that resolve")["ansible.builtin.set_fact"]


def _dns(headlamp_ip, issuer_ip):
    hosts = [("headlamp.example.com", headlamp_ip), ("keycloak.example.com", issuer_ip)]
    v = {"__headlamp_val_dns": {"results": [{"ansible_facts": {"getent_ahostsv4": {h: ip}}} for h, ip in hosts]}}
    return {k: render(raw, v) in (True, "True") for k, raw in _DNS_FACTS.items()}


@pytest.mark.parametrize("headlamp_ip, issuer_ip, both, issuer", [
    (["10.0.0.1"], ["10.0.0.1"], True, True),
    (None, ["10.0.0.1"], False, True),
    (["10.0.0.1"], None, False, False),
    (None, None, False, False)])
def test_token_check_needs_only_the_issuer_in_dns(headlamp_ip, issuer_ip, both, issuer):
    got = _dns(headlamp_ip, issuer_ip)
    assert got == {"__headlamp_val_resolves": both, "__headlamp_val_issuer_resolves": issuer}


_AUTHN = (pathlib.Path(__file__).resolve().parents[3] / "roles" / "headlamp" / "templates"
          / "authentication-config.yaml.j2").read_text()


def _authn(**extra):
    v = {"__headlamp_issuer_url": "https://keycloak.example.com/realms/platform", "headlamp_oidc_client_id": "headlamp",
         "__headlamp_ca_pem": "", "headlamp_oidc_prefix": "oidc:", **extra}
    return yaml.safe_load(render(_AUTHN, v))


def test_owner_file_allows_anonymous_health_checks_only():
    cfg = _authn(__headlamp_byo_render=True)
    assert cfg["anonymous"] == {"enabled": True,
                                "conditions": [{"path": "/livez"}, {"path": "/readyz"}, {"path": "/healthz"}]}
    assert cfg["jwt"][0]["issuer"]["audiences"] == ["headlamp"]


@pytest.mark.parametrize("extra", [{}, {"__headlamp_byo_render": False}, {"__headlamp_trust": False, "__headlamp_byo_render": True}])
def test_installer_and_untrusted_files_have_no_anonymous_block(extra):
    # Installer clusters pass --anonymous-auth, which kube-apiserver refuses alongside the field.
    assert "anonymous" not in _authn(**extra)
