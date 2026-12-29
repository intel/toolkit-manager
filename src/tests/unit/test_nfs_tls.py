# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
# Run: python3 -m pytest src/tests/unit
"""NFS over TLS in the nfs_storage role: the switch, tlshd's files, and the certificate scripts, run for real."""
import pathlib
import shutil
import subprocess

import pytest
import yaml
from ansible_render import render, trust_as_template

_ROLE = pathlib.Path(__file__).resolve().parents[3] / "roles" / "nfs_storage"
_DEFAULTS = {name: trust_as_template(value) if isinstance(value, str) else value
             for name, value in yaml.safe_load((_ROLE / "defaults" / "main.yaml").read_text()).items()}
_IPS = {"cp1": "10.0.0.1", "w1": "10.0.0.2"}

needs_openssl = pytest.mark.skipif(not (shutil.which("openssl") and shutil.which("bash")), reason="openssl and bash")


def find_task(tasks, suffix):
    for task in tasks:
        if task.get("name", "").endswith(suffix):
            return task
        found = find_task(task.get("block", []), suffix)
        if found:
            return found
    return None


def task(file, suffix):
    found = find_task(yaml.safe_load((_ROLE / "tasks" / file).read_text()), suffix)
    assert found, f"{file} has no task ending in '{suffix}'"
    return found


@pytest.mark.parametrize("settings, options", [
    ({}, _DEFAULTS["nfs_export_options"]),
    ({"tdx_enabled": True}, _DEFAULTS["nfs_export_options"] + ",xprtsec=mtls"),
    ({"tdx_enabled": True, "nfs_tls_enabled": False}, _DEFAULTS["nfs_export_options"]),
    ({"nfs_tls_enabled": True}, _DEFAULTS["nfs_export_options"] + ",xprtsec=mtls"),
])
def test_export_and_storage_class_follow_the_switch(settings, options):
    variables = {**_DEFAULTS, **settings}
    assert render("{{ _nfs_export_options }}", variables) == options
    storage_class = task("install.yaml", "Create StorageClass")["kubernetes.core.k8s"]["definition"]
    mount_options = render(storage_class["mountOptions"], variables)
    assert mount_options == ["nfsvers=4.1"] + (["xprtsec=mtls"] if "xprtsec" in options else [])


@pytest.mark.parametrize("tls", [True, False])
def test_the_driver_gets_the_tls_option_for_its_own_mounts(tls):
    """Snapshots and deletions ignore mountOptions; the driver reads them from a Secret that the classes name."""
    variables = {**_DEFAULTS, "nfs_tls_enabled": tls, "nfs_server": "10.0.0.1"}
    storage_class, snapshot_class, secret = (
        task("install.yaml", name)["kubernetes.core.k8s"]["definition"]
        for name in ("Create StorageClass", "Create VolumeSnapshotClass", "for snapshots and deletions"))
    parameters = render(storage_class["parameters"], variables)
    base = {"server": "10.0.0.1", "share": "/data/nfs", "subDir": "${pv.metadata.name}"}
    assert {k: v for k, v in parameters.items() if k in base} == base
    extra = {k: v for k, v in parameters.items() if k not in base} | render(snapshot_class["parameters"], variables)
    name, namespace = (render(secret["metadata"][k], variables) for k in ("name", "namespace"))
    assert extra == ({
        "csi.storage.k8s.io/provisioner-secret-name": name,
        "csi.storage.k8s.io/provisioner-secret-namespace": namespace,
        "csi.storage.k8s.io/snapshotter-secret-name": name,
        "csi.storage.k8s.io/snapshotter-secret-namespace": namespace,
    } if tls else {})
    if tls:
        assert render(secret["stringData"]["mountOptions"], variables) == "nfsvers=4.1,xprtsec=mtls"


@pytest.mark.parametrize("export, tls, allowed", [
    ("", True, True),
    ("/data/nfs 10.0.0.1(rw,sync)", False, True),
    ("/data/nfs 10.0.0.1(rw,sync)", True, False),
    ("/data/nfs 10.0.0.1(rw,sync,xprtsec=mtls)", True, True),
    ("/data/nfs 10.0.0.1(rw,sync,xprtsec=mtls)", False, False),
])
def test_an_existing_export_keeps_its_mode(export, tls, allowed):
    check = task("refresh_exports.yaml", "under existing volumes")["ansible.builtin.assert"]
    variables = {**_DEFAULTS, "nfs_tls_enabled": tls, "_nfs_target": "cp1", "_nfs_export_now": {"stdout": export}}
    assert render("{{ " + check["that"] + " }}", variables) is allowed
    if not allowed:
        assert f"Set nfs_tls_enabled: {str(not tls).lower()} " in render(check["fail_msg"], variables)


@pytest.mark.parametrize("hosts, ips", [
    ({"cp1": {"ansible_host": "10.0.0.1"}, "w1": {"ansible_host": "10.0.0.2"}}, _IPS),
    ({"localhost": {"ansible_connection": "local"}}, {"localhost": "127.0.0.1"}),
    ({"node1": {}}, {"node1": ""}),
])
def test_node_addresses_come_from_the_inventory(hosts, ips):
    names = list(hosts)
    facts = task("tls.yaml", "every node's address")["ansible.builtin.set_fact"]
    variables = {"hostvars": hosts, "groups": {"kube_control_plane": names[:1], "kube_node": names},
                 "_nfs_refresh_hosts": names, "_nfs_target": names[0]}
    assert render(facts["_nfs_tls_ips"], variables) == ips
    assert render(facts["_nfs_tls_nodes"], variables) == names


def volume(name, server, options=None, csi=True):
    source = {"csi": {"volumeAttributes": {"server": server}}} if csi else {"nfs": {"server": server}}
    return {"metadata": {"name": name}, "spec": {**source, **({"mountOptions": options} if options else {})}}


@pytest.mark.parametrize("tls, names", [(True, ["clear", "static"]), (False, ["tls"])])
def test_volumes_made_with_the_other_setting_are_found(tls, names):
    volumes = [
        volume("tls", "10.0.0.1", ["nfsvers=4.1", "xprtsec=mtls"]),
        volume("clear", "10.0.0.1", ["nfsvers=4.1"]),
        volume("static", "10.0.0.1", csi=False),
        volume("other-server", "10.0.0.9"),
        {"metadata": {"name": "local"}, "spec": {"local": {"path": "/data"}}},
        {"metadata": {"name": "ceph"}, "spec": {"csi": {"driver": "rbd"}}},
    ]
    check = task("install.yaml", "Refuse volumes of this server made with the other nfs_tls_enabled")
    variables = {"_nfs_pvs": {"resources": volumes}, "nfs_server": "10.0.0.1", "nfs_path": "/data/nfs",
                 "nfs_tls_enabled": tls}
    found = render(check["vars"]["_nfs_other_pvs"], variables)
    assert found == names
    assert "when" not in check and "when" not in task("install.yaml", "List the PersistentVolumes")
    message = render(check["ansible.builtin.assert"]["fail_msg"], {**variables, "_nfs_other_pvs": found})
    assert f"made {'without' if tls else 'with'} TLS: {', '.join(names)}." in message
    assert f"set nfs_tls_enabled: {'false' if tls else 'true'}." in message


@pytest.mark.parametrize("lines, allowed, reason", [
    (["debian", "6.8.0-155-generic", "found"], True, None),
    (["debian", "6.8.0-87-generic", "missing"], False, "kernel 6.8.0-87-generic, no ktls-utils in its package sources."),
    (["debian", "5.15.0-1-generic", "found"], False, "kernel 5.15.0-1-generic."),
    (["other", "6.12.0-1.el10", "missing"], False, "another operating system, no ktls-utils in its package sources."),
])
def test_a_node_needs_the_kernel_and_the_package(lines, allowed, reason):
    check = task("tls.yaml", "Check the operating system, the kernel and the package")["ansible.builtin.assert"]
    variables = {"item": {"item": "w1", "stdout_lines": lines}}
    assert all(render("{{ " + condition + " }}", variables) for condition in check["that"]) is allowed
    if reason:
        assert reason in render(check["fail_msg"], variables)


@pytest.mark.parametrize("present, options, tls, allowed", [
    (False, None, True, True),
    (True, ["nfsvers=4.1"], True, False),
    (True, ["nfsvers=4.1", "xprtsec=mtls"], True, True),
    (True, ["nfsvers=4.1", "xprtsec=mtls"], False, False),
    (True, ["nfsvers=4.1"], False, True),
])
def test_an_existing_storage_class_keeps_its_mode(present, options, tls, allowed):
    check = task("install.yaml", "made with the other nfs_tls_enabled")["ansible.builtin.assert"]
    variables = {"_nfs_sc_present": present, "nfs_tls_enabled": tls,
                 "_nfs_sc_existing": {"resources": [{"mountOptions": options}] if present else []}}
    assert render("{{ " + check["that"][0] + " }}", variables) is allowed


def test_tlshd_sees_the_nfs_ca_and_inventory_names_only():
    variables = {**_DEFAULTS, "_nfs_tls_ips": _IPS}
    text = {p.name: render(p.read_text(), variables) for p in (_ROLE / "templates").glob("tlshd*.j2")}
    binds = [l.split("=", 1)[1] for l in text["tlshd-dropin.conf.j2"].splitlines() if l.startswith("Bind")]
    # One directory: bind mounts over single files vanish when the system replaces those files.
    assert binds == ["/etc/tlshd:/etc"]
    # Every file the configuration names has to exist in that directory.
    named = {l.split("=", 1)[1] for l in text["tlshd.conf.j2"].splitlines() if l.startswith("x509.")}
    assert named == {"/etc/ssl/certs/ca-certificates.crt", "/etc/cert.pem", "/etc/key.pem"}
    assert text["tlshd-hosts.j2"].splitlines()[1:] == ["10.0.0.1 cp1", "10.0.0.2 w1"]
    assert text["tlshd-nsswitch.conf.j2"].splitlines()[1:] == ["hosts: files"]


class Node:
    """Runs the role's own certificate scripts in a temporary directory."""

    def __init__(self, tmp_path, name="w1"):
        self.name = name
        self.ca_dir = tmp_path / "ca"
        self.dir = tmp_path / "node"
        self.ca_dir.mkdir(exist_ok=True)
        self.dir.mkdir(exist_ok=True)
        self.ips = dict(_IPS)

    def run(self, file, suffix, stdin="", **extra):
        found = task(file, suffix)
        variables = {**_DEFAULTS, "nfs_tls_dir": self.dir.as_posix(), "nfs_tls_ca_dir": self.ca_dir.as_posix(),
                     "_nfs_tls_ips": self.ips, "_nfs_tls_node": self.name, **extra}
        script = render(found["ansible.builtin.shell"], variables)
        return subprocess.run(["bash", "-c", script], input=stdin, check=True, capture_output=True, text=True).stdout

    def create_ca(self):
        self.run("tls.yaml", "Create the NFS CA")
        (self.dir / "ssl/certs").mkdir(parents=True, exist_ok=True)
        shutil.copy(self.ca_dir / "ca.pem", self.dir / "ssl/certs/ca-certificates.crt")

    def request(self, **extra):
        return self.run("tls_node.yaml", "Key and signing request", **extra)

    def install(self, **extra):
        (self.dir / "cert.pem").write_text(self.run("tls_node.yaml", "| Sign", stdin=self.request(), **extra))

    def openssl(self, *args):
        return subprocess.run(["openssl", *args], cwd=self.dir, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def node(tmp_path):
    created = Node(tmp_path)
    created.create_ca()
    return created


@needs_openssl
def test_certificate_names_the_node_and_verifies(node):
    node.install()
    node.openssl("verify", "-CAfile", "ssl/certs/ca-certificates.crt", "-purpose", "sslserver", "cert.pem")
    node.openssl("verify", "-CAfile", "ssl/certs/ca-certificates.crt", "-purpose", "sslclient", "cert.pem")
    text = node.openssl("x509", "-in", "cert.pem", "-noout", "-text")
    assert "DNS:w1, IP Address:10.0.0.2" in text
    assert "CA:FALSE" in text


@needs_openssl
def test_a_good_certificate_is_kept(node):
    node.install()
    assert node.request() == ""


@needs_openssl
def test_a_renewal_keeps_the_key(node):
    node.install(nfs_tls_cert_days=30)
    key = (node.dir / "key.pem").read_text()
    assert "CERTIFICATE REQUEST" in node.request()
    assert (node.dir / "key.pem").read_text() == key


@needs_openssl
def test_a_new_ca_key_name_or_address_needs_a_new_certificate(node):
    node.install()
    node.ips["w1"] = "10.0.0.20"
    assert "CERTIFICATE REQUEST" in node.request()
    node.ips["w1"] = "10.0.0.2"
    assert node.request() == ""

    node.name = "cp1"
    node.ips["cp1"] = "10.0.0.2"
    assert "CERTIFICATE REQUEST" in node.request()
    node.name = "w1"

    key = node.dir / "key.pem"
    saved = key.read_text()
    key.unlink()
    assert "CERTIFICATE REQUEST" in node.request()
    key.write_text(saved)
    assert node.request() == ""

    node.create_ca()
    assert "CERTIFICATE REQUEST" in node.request()
