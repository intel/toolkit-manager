# Intel® TDX Attestation with an External Trustee

Intel® Trust Domain Extensions (Intel® TDX) uses hardware-backed memory encryption to isolate a virtual machine's memory from the host and hypervisor, helping protect data while it is in use. This guide covers remote attestation of an Intel® TDX guest using Confidential Containers Trustee, which runs on a separate, trusted Docker host reachable by the Kubernetes cluster over the network.

The whole Kubernetes cluster runs inside one Intel® TDX guest, a Trust Domain (TD), on a bare-metal server with Intel® TDX enabled. With `tdx_enabled: true`, the installer starts an attestation DaemonSet in the `tdx-system` namespace. Its Pod checks that the node is a TD, proves the TD's measurements to Trustee, and fetches a test resource from Trustee's Key Broker Service (KBS). The installation continues only after this succeeds.

> **Deployment note:** The upstream Docker Compose setup is intended for evaluation and proof-of-concept use. For production, use a hardened Trustee deployment, enable HTTPS, restrict network access, pin image versions, and protect the generated keys and reference values.

## What this proves, and what it doesn't

The attestation is a gate in the installer. Before the platform and the solutions deploy, the attestation Pod on each node asks the TD's hardware for a quote, sends it to Trustee, and fetches a test resource. Trustee checks that Intel signed the quote and that its `RTMR1` and `RTMR2` registers match the reference values, and its resource policy releases the resource only when they do ([Set the resource policy](#set-the-resource-policy)). The installer goes on only when every Pod got the resource.

Each Pod attests once, when it starts, and then stays Ready. A later run of the installer with unchanged settings, or the `validate` action, checks that the Pods are Ready: it doesn't attest again. So a change on the Trustee side (a new policy, a removed reference value, or Trustee being down) shows only when the Pods restart, for example after the TD reboots. To attest again now, restart the Pods ([Verify attestation](#4-verify-attestation)).

This catches mistakes: installing on a machine without Intel® TDX, a TD booted with an unexpected initrd or kernel command line, or a wrong Trustee address. It does not catch every changed kernel: when the TD boots through its image's boot loader without Secure Boot, as with Canonical's `run_td`, no register covers the kernel file, so a TD with a replaced kernel and the same initrd and command line still passes. It is not a protection against a malicious host:

- The Pod runs inside the TD, but the host runs the TD and carries its network traffic. With a plain `http://` Trustee address, nothing in the Pod checks that it talks to the real Trustee, so the host can answer in Trustee's place and the gate passes.
- Trustee's decision gates only the install. The test resource it releases is not used afterwards, and no workload needs anything from Trustee to start.
- The policy patch in this guide turns off three of Trustee's checks; see [Patch the attestation policy](#patch-the-attestation-policy).

Real protection needs secrets, such as data or model keys, that the workloads get only from Trustee after an attestation, over a connection the host cannot impersonate.

The evidence carries the quote but not the firmware's event log: the Pod isn't privileged, and the container runtime hides `/sys/firmware` from it. Trustee logs `No Eventlog included inside the TDX evidence` and skips its event-log checks. The policy in this guide compares `RTMR1` and `RTMR2` from the quote, so its result is the same; a policy that uses event-log claims refuses the TD.

## Before you begin

- **Intel® TDX host:** a bare-metal server with Intel® TDX enabled in the BIOS, set up as described in the next section, including the quote generation service the TD uses to get its quotes signed.
- **TD size:** the vCPU count, memory, and disk size depend on the solution you deploy in the TD. Use the system requirements in that solution's documentation. The `tdx-measure` metadata must use the same vCPU count and memory as the TD.
- **Trustee host:** a trusted Linux host with Docker Engine and the Docker Compose plugin, reachable from the TD on TCP `8080`.
- **Administration host for `tdx-measure`:** a trusted Linux host with the Rust toolchain. Indirect boot (QCOW2 image) also needs `guestfish`, for example `sudo apt-get install libguestfs-tools` on Ubuntu. Direct boot with generated ACPI tables needs Docker with Buildx.
- **TD guest OS:** a kernel with Intel® TDX guest support (`CONFIG_INTEL_TDX_GUEST`) and configfs quote reports (`CONFIG_TSM_REPORTS`), the `/dev/tdx_guest` device, and configfs mounted at `/sys/kernel/config` (systemd mounts it at boot). The attestation Pod reads `/dev` and writes to `/sys/kernel/config` on the node. It isn't privileged, but it mounts host folders and runs its attester container without AppArmor confinement, so `tdx-system` needs the Pod Security level `privileged`. With `enforce_pss: true` (the default) the installer labels it so; with `enforce_pss: false` and a cluster that enforces Pod Security Admission, label `tdx-system` with `pod-security.kubernetes.io/enforce=privileged` yourself.
- **Network access from the TD:** each time the attestation Pod starts, it pulls the `busybox:1.36`, `rust:1.95.0-trixie`, and `debian:trixie-slim` images from Docker Hub, installs packages from the Debian mirrors, fetches the pinned `confidential-containers/guest-components` commit from GitHub, and builds `trustee-attester` with crates from crates.io and Git dependencies from GitHub. Behind a proxy, see [Configure this deployment](#2-configure-this-deployment).

## Prepare the Intel® TDX Guest VM

Prepare the host and guest OS for Intel® TDX by following Intel's [Host OS Setup](https://cc-enabling.trustedservices.intel.com/intel-tdx-enabling-guide/05/host_os_setup/) and [Guest OS Setup](https://cc-enabling.trustedservices.intel.com/intel-tdx-enabling-guide/06/guest_os_setup/) guides.

## Prepare Reference Values

Trustee's Attestation Service (AS) evaluates Intel® TDX evidence using its attestation policy, and its Reference Value Provider Service (RVPS) supplies expected measurements to that policy. The [`tdx-measure`](https://github.com/virtee/tdx-measure) tool calculates expected Intel® TDX measurements for a configured guest boot. Store its `RTMR1` and `RTMR2` output as RVPS reference-value files and have Rego query those values; do not hardcode the measurements in the policy. The tool does not configure Trustee or validate a live guest by itself, so [check its values against a running TD](#check-the-values-against-a-running-td) before you rely on them.

### Build `tdx-measure`

On a trusted Linux administration host, install the Rust prerequisites described in the upstream README, then build the CLI. Pin a commit instead of building the latest code; this guide uses commit `08fc620`:

```bash
git clone https://github.com/virtee/tdx-measure.git
cd tdx-measure
git checkout 08fc620
cargo build --release
```

The executable is created at `target/release/tdx-measure`. Generating ACPI tables for direct-boot metadata additionally requires Docker with Buildx; see the upstream [tdx-measure README](https://github.com/virtee/tdx-measure#readme) for prerequisites.

### Describe the target guest

Create a `metadata.json` that describes the **same guest boot configuration** that Trustee will attest. The metadata includes the platform settings (such as vCPU count, memory, and firmware) and boot-specific inputs:

- **Direct boot:** kernel, initrd, and kernel command line. ACPI tables can be generated with `--create-acpi-tables` for the distributions supported by the tool, or supplied from the target guest.
- **Indirect boot:** the guest QCOW2 image, kernel command line, and Secure Boot inputs such as MOK and SBAT variables. Firmware and boot-variable files should come from a guest configured identically to the target. `tdx-measure` reads the image with `guestfish`; run it as root if `guestfish` cannot read the host kernel in `/boot`.

See the upstream [tdx-measure README](https://github.com/virtee/tdx-measure#readme) for the exact schema and input-file sources. Differences in firmware, boot chain, kernel/initrd, command line, or platform configuration can produce different register measurements.

### Calculate the measurements

Calculate and save the expected measurements:

```bash
target/release/tdx-measure --json --json-file measurements.json metadata.json
```

The JSON reports expected `MRTD` and `RTMR0`–`RTMR2` values. Confirm that the selected boot method and tool version support your guest before relying on the output; the project README describes its current validation scope.

To calculate only the runtime registers, use `--runtime-only`. It computes `RTMR1` and `RTMR2`; the other registers are omitted from the JSON:

```bash
target/release/tdx-measure --runtime-only --json \
  --json-file runtime-measurements.json metadata.json
```

The output has this shape (values below are placeholders; use the values generated for your own guest):

```json
{
  "rtmr1": "<96 hexadecimal characters>",
  "rtmr2": "<96 hexadecimal characters>"
}
```

The upstream tool warns that `--runtime-only` assumes a VM memory size greater than 2.75 GB. Review the [tdx-measure README](https://github.com/virtee/tdx-measure#readme) and confirm that this mode's assumptions match the target before using the measurements in the Trustee policy.

### Check the values against a running TD

A calculated value can differ from the TD's real value. For example, for a TD started with Canonical's `run_td` script and its stock `OVMF.tdx.fd` firmware, `tdx-measure` `08fc620` calculates a wrong `RTMR1`: it expects an event that this firmware does not record. `RTMR2` matches. With a wrong value in RVPS, Trustee refuses the TD and the installation stops.

Compare the values with a quote from the TD itself. Start the TD with the exact image and boot configuration that you will deploy, before it runs any workload. Inside the TD, as root, ask the kernel for a quote through configfs:

```bash
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config
R=/sys/kernel/config/tsm/report/refvals
mkdir "$R"
head -c 64 /dev/urandom > "$R/inblob"
cat "$R/outblob" > /tmp/td-quote.bin
rmdir "$R"
```

If reading `outblob` fails, the host's quote generation service is not working; see the Host OS Setup guide.

Print the quote header and the two registers:

```bash
od -An -tx1 -N8 /tmp/td-quote.bin
for r in 1 2; do
  printf 'rtmr%s: ' "$r"
  od -An -tx1 -v -j $((48 + 328 + 48 * r)) -N48 /tmp/td-quote.bin | tr -d ' \n'
  echo
done
```

The header line must be `04 00 02 00 81 00 00 00` (quote version 4, Intel® TDX). The quote has a 48-byte header followed by the TD report body; `RTMR1` and `RTMR2` are the 48-byte fields at body offsets 376 and 424.

- If both values equal `runtime-measurements.json`, use them.
- If a value differs, use the value from the quote for this image. Find the cause before you rely on `tdx-measure` for later image updates.

> **Warning:** a value taken from a quote is only as trustworthy as that boot. The host started the TD, so Trustee then trusts whatever that first boot measured (trust on first use): a host that changed the firmware or the boot chain of that TD gets its own values accepted. Where `tdx-measure` is right, as for `RTMR2` (initrd and command line) above, use its calculated value, which depends only on files you checked, and use the quote only to confirm it. Read the quote on a host that you trust.

The register values change when the firmware, boot loader, initrd, or kernel command line change. A kernel package update normally changes them too, because it builds a new initrd. Repeat this check after each such update.

## Install Cluster External Trustee

### 1. Prepare the Trustee host

Use a trusted Linux host with Docker Engine and the Docker Compose plugin installed. It must have a stable IP address or DNS name reachable from the Kubernetes nodes and Pods.

Clone the official Trustee repository. Pin a release tag or commit instead of building the latest code: the policy patch below uses line numbers, so it only fits the Trustee version it was written for. The patch is written for commit `8b0f07877ee1564630f4c8fa204d4ea0eb3b0934` (41 commits after `v0.23.0`):

```bash
git clone https://github.com/confidential-containers/trustee.git
cd trustee
git checkout 8b0f07877ee1564630f4c8fa204d4ea0eb3b0934
```

#### Proxy for KBS and the Attestation Service

Skip this step if the Trustee host reaches the internet directly. To check a quote, the Attestation Service (`as`) downloads Intel's certificates and security status for the platform from `https://api.trustedservices.intel.com`. Without that access, attestation fails, so your proxy or firewall must allow this address.

Behind a proxy, add the proxy variables to the existing `environment` lists of both `kbs` and `as` in `docker-compose.yml`. Use your own proxy's address, as reachable from the Trustee host, and keep the existing environment entries:

```yaml
services:
  kbs:
    environment:
      - RUST_LOG=debug
      - HTTP_PROXY=http://<proxy-host>:<proxy-port>
      - HTTPS_PROXY=http://<proxy-host>:<proxy-port>
      - NO_PROXY=localhost,127.0.0.1,as,rvps
  as:
    environment:
      - RUST_LOG
      - HTTP_PROXY=http://<proxy-host>:<proxy-port>
      - HTTPS_PROXY=http://<proxy-host>:<proxy-port>
      - NO_PROXY=localhost,127.0.0.1,as,rvps
```

Keep the Compose service names used for internal Trustee traffic in `NO_PROXY` so calls to the Attestation Service and RVPS bypass the outbound proxy. Don't add `.intel.com` to it: the Attestation Service would then try to reach Intel's service without the proxy. If the stack is already running, recreate both containers to apply the environment change with `docker compose up -d kbs as`; rebuilding the image is not needed for proxy-variable changes.

#### Patch the attestation policy

Before building Trustee, patch its existing CPU attestation policy at `attestation-service/src/ear_token/ear_default_policy_cpu.rego`. The commands below write the patch to a file, check that it applies, and then apply it. It removes three checks from the bare-metal Intel® TDX branch of the policy, which weakens it:

- `mr_td`: the TD's firmware is not checked. A TD started with different firmware could extend values of its choice into `RTMR1` and `RTMR2`, so matching registers prove less.
- `xfam`: the TD's enabled CPU extended features are not checked.
- `tcb_status == "UpToDate"`: platforms that lack the latest Intel security updates (BIOS, microcode or Intel® TDX module) are accepted, including platforms with a published vulnerability in Intel® TDX itself. Compare your platform with [Intel's security advisories](https://www.intel.com/content/www/us/en/security-center/default.html) and update it.

Trustee's policy doesn't check `rtmr_0` either, with or without this patch. That register covers the firmware's configuration and the virtual hardware that the host describes to the TD (its ACPI tables), so a change there goes unnoticed.

The `mr_td` and `xfam` lookups are removed because the `tdx-measure --runtime-only` workflow used in this guide does not provide `MR_TD` or `XFAM` reference values. The `RTMR1` and `RTMR2` lookups stay, and Trustee's verifier still checks that Intel signed the quote. For production, provide `MR_TD` and `XFAM` reference values, keep all three checks, and add a check of `rtmr_0`.

```bash
cat > /tmp/tdx-policy.patch <<'PATCH'
diff --git a/attestation-service/src/ear_token/ear_default_policy_cpu.rego b/attestation-service/src/ear_token/ear_default_policy_cpu.rego
--- a/attestation-service/src/ear_token/ear_default_policy_cpu.rego
+++ b/attestation-service/src/ear_token/ear_default_policy_cpu.rego
@@ -181 +180,0 @@
-	input.tdx.quote.body.mr_td in query_reference_value("mr_td")
@@ -184 +182,0 @@
-	input.tdx.tcb_status == "UpToDate"
@@ -220 +217,0 @@
-	input.tdx.quote.body.xfam in query_reference_value("xfam")
PATCH

git apply --unidiff-zero --check /tmp/tdx-policy.patch && git apply --unidiff-zero /tmp/tdx-policy.patch
```

If `git apply --check` fails, the checkout is not the version the patch was written for.

#### Create the reference values

Before starting Compose, create the two reference-value files under `kbs/data/reference-values/reference_value/`. The Compose configuration mounts `kbs/data/reference-values` into the RVPS container's reference-value storage. Each file uses the Trustee JSON format: `version`, `name`, `expiration` (a future UTC RFC 3339 timestamp), and `value` (an array containing the 96-character hexadecimal measurement that you [checked against a running TD](#check-the-values-against-a-running-td)).

Create the directory from the Trustee checkout:

```bash
mkdir -p kbs/data/reference-values/reference_value
```

Create `kbs/data/reference-values/reference_value/rtmr_1`:

```json
{
  "version": "0.1.0",
  "name": "rtmr_1",
  "expiration": "<future UTC timestamp, for example 2027-12-31T23:59:59Z>",
  "value": ["<96-character rtmr1 value>"]
}
```

Create `kbs/data/reference-values/reference_value/rtmr_2`:

```json
{
  "version": "0.1.0",
  "name": "rtmr_2",
  "expiration": "<future UTC timestamp, for example 2027-12-31T23:59:59Z>",
  "value": ["<96-character rtmr2 value>"]
}
```

Keep each `name` identical to its filename and renew the references before they expire. To accept more than one TD image, add each image's value to the `value` array. After changing a file on a running Trustee, restart RVPS with `docker compose restart rvps`.

#### Create the test resource

Also provision a non-empty test resource for the attestation workload. From the same Trustee checkout, create it in the local KBS storage mounted by Compose:

```bash
mkdir -p kbs/data/kbs-storage
printf '%s\n' 'tdx-attestation-test' > 'kbs/data/kbs-storage/default\x2Fkey\x2F1'
```

The default resource URI is `kbs:///default/key/1`. KBS LocalFs storage encodes the slashes in `default/key/1` as literal `\x2F` sequences, so the command creates a single file, not nested directories. Compose mounts this directory at `/opt/confidential-containers/kbs/repository` inside KBS. The resource is separate from the RVPS reference values and is not created automatically.

#### Set the resource policy

Trustee makes two separate decisions. The attestation policy grades the TD: its result is `affirming` only when the hardware, the configuration, `RTMR1`, and `RTMR2` all pass. The KBS resource policy then decides who gets a resource. Trustee's built-in resource policy releases resources to any TEE and does not read the grade, so a TD with unexpected measurements would still get the test resource, and the installation would continue. Replace it with a policy that requires `affirming`.

KBS keeps its resource policy in `/opt/confidential-containers/kbs/kbs` inside its container, and the Compose file does not mount that directory. A policy kept only there is lost when the container is recreated, and KBS then writes its built-in policy again. Add this line to the existing `kbs.volumes` list in `docker-compose.yml`, so that KBS keeps the policy on the Trustee host:

```yaml
      - ./kbs/data/kbs-policy:/opt/confidential-containers/kbs/kbs:rw
```

From the same Trustee checkout, create the policy in that directory:

```bash
mkdir -p kbs/data/kbs-policy
cat > kbs/data/kbs-policy/resource-policy.rego <<'EOF'
package policy

import rego.v1

default allow := false

cpu := input.submods.cpu0

# Release a resource only to an Intel TDX TD that Trustee's attestation policy graded "affirming":
# RTMR1 and RTMR2 match the reference values, and the hardware and configuration checks passed.
allow if {
	data.plugin == "resource"
	cpu.ear_attester_claims.tee == "tdx"
	cpu.ear_status == "affirming"
	some id in cpu.ear_appraisal_policy_ids
	startswith(id, "default@")
}
EOF
```

KBS writes its built-in policy only when this file is missing, so it uses this one from its first start. The last two conditions require the grade of Trustee's `default` attestation policy, the one patched above; Trustee names it `default@sha384:<digest of the policy>` in its result. KBS reads the file at each request, so a change applies from the next attestation.

The policy releases every resource in this KBS to any TD graded `affirming`. That fits the test resource; keep real secrets, such as data or model keys, out of this KBS, or first limit this rule to the test resource's path (`data["resource-path"]`), then add rules for the others. Rego releases a resource when any `allow` rule matches, so a stricter rule added next to this one does not protect anything.

#### Keep the AS and RVPS off the network

The resource policy trusts the grade of the AS, so only KBS may reach the AS, and only the AS may reach RVPS. Neither asks for a login: through the AS port (`50004`), anyone can replace the attestation policy, for example with one that grades every TD `affirming`; through the RVPS port (`50003`), anyone can add reference values of their own. The Compose file publishes both ports on every address of the Trustee host. Neither KBS nor the AS uses them: KBS reaches the AS, and the AS reaches RVPS, over the Compose network. In `docker-compose.yml`, bind both ports to loopback, or remove the two `ports` entries; removing them is stricter, because loopback still lets local users of the Trustee host in:

```yaml
  as:
    ports:
      - "127.0.0.1:50004:50004"
  rvps:
    ports:
      - "127.0.0.1:50003:50003"
```

#### Set the lifetime of the token certificate

The AS signs its attestation results, and KBS accepts them only while the certificate of the signing key is valid. The setup service creates this certificate at the first start, valid for 90 days, and does not renew it. After that KBS refuses every TD, so installs, new nodes, and restarted attestation Pods fail. Set a longer lifetime, in days, in `docker-compose.yml` before the first start, keeping the existing environment entry:

```yaml
  setup:
    environment:
      - RUST_LOG
      - TOKEN_CERT_DAYS=365
```

Renew the certificate before it expires ([Renew the token certificate](#renew-the-token-certificate)).

#### Build and start Trustee

```bash
docker compose up -d --build
```

Building is required for the policy change: the AS binary embeds `ear_default_policy_cpu.rego` at compile time. The command above builds and starts the full Compose stack for the initial deployment. For a later policy-only update, rebuild and recreate just AS with `docker compose up -d --build as`.

The Compose file builds and starts the KBS, Attestation Service (AS), Reference Value Provider Service (RVPS), and setup service from the repository's Dockerfiles. Check startup and logs:

```bash
docker compose ps
docker compose logs --tail=100 kbs as rvps
```

Check that KBS uses the resource policy from the Trustee host. The command prints `1`; KBS's built-in policy prints `0`:

```bash
docker compose exec kbs grep -c ear_status /opt/confidential-containers/kbs/kbs/resource-policy.rego
```

The default Compose configuration publishes KBS on TCP `8080`, AS on `50004`, and RVPS on `50003`. Only the KBS endpoint needs to be reachable from the cluster. Restrict TCP `8080` to cluster/node networks. The AS and RVPS ports stay on loopback ([Keep the AS and RVPS off the network](#keep-the-as-and-rvps-off-the-network)). Docker-published ports may bypass host firewall rules, so verify the effective network policy. The Compose setup generates an admin keypair under `kbs/config/`; protect that directory and do not commit its private key.

To stop the services, run `docker compose down` from the Trustee checkout. Persistent configuration and data are stored in the mounted `kbs/config/` and `kbs/data/` directories; back them up and restrict access.

#### Renew the token certificate

Check when the certificate expires, from the Trustee checkout:

```bash
openssl x509 -in kbs/config/docker-compose/token-cert.pem -noout -enddate
```

To renew it, sign a new certificate for the same key with the same CA, then restart the AS, which reads the certificate only when it starts. KBS keeps trusting the CA, so it needs no change:

```bash
K=kbs/config/docker-compose
sudo openssl x509 -req -days 365 -in $K/token-req.csr -CA $K/ca-cert.pem -CAkey $K/ca.key -CAcreateserial -out $K/token-cert.pem
cat $K/token-cert.pem $K/ca-cert.pem | sudo tee $K/token-cert-chain.pem > /dev/null
docker compose restart as
```

### 2. Configure this deployment

Set `kbs_address` in the target environment's `global_config.yaml` to the Trustee host's address, not `localhost`:

```yaml
kbs_address: "http://<trustee-host-or-ip>:8080"
```

For example, if the Trustee host is `192.168.10.1`:

```yaml
kbs_address: "http://192.168.10.1:8080"
```

A plain `http://` address is for evaluation: the host can impersonate Trustee (see [What this proves, and what it doesn't](#what-this-proves-and-what-it-doesnt)). The attestation Pod has no setting for a private CA, so a Trustee whose HTTPS certificate is signed by a private CA is not supported.

**Behind a proxy:** the attestation Pod uses the `http_proxy`, `https_proxy`, and `no_proxy` values from `global_config.yaml` (see [Proxy](configuration.md#proxy)). Add the Trustee host, exactly as written in `kbs_address`, to `no_proxy`. Otherwise the Pod sends its requests to Trustee through the proxy and attestation fails. For example:

```yaml
no_proxy: "localhost,127.0.0.1,.svc,.cluster.local,.monitoring,10.233.0.0/18,10.233.64.0/18,<node-subnet>,192.168.10.1"
```

Enable Intel® TDX in the same file:

```yaml
tdx_enabled: true
```

Intel® TDX supports two CPU policies (see [CPU policy](configuration.md#cpu-policy)):

- `nri-balloons` (the default): recommended for model serving.
- `best-effort`: no CPU pinning. This policy is unrelated to the Kubernetes Pod `BestEffort` QoS class.

Preflight rejects `tdx_enabled: true` with `kubelet-static`: that policy is not supported with Intel® TDX. While `tdx_attestation_enabled` is true, preflight also stops the install when `kbs_address` is empty or does not start with `http://` or `https://`.

Optional settings, also in `global_config.yaml`:

| Setting | Default | What it does |
|---|---|---|
| `kbs_attestation_resource_path` | `kbs:///default/key/1` | The KBS resource the attestation Pod fetches. It must exist and be non-empty |
| `tdx_node_selector` | `{}` (every node) | Node labels that select the nodes that run the attestation Pod. The Pod tolerates every taint, so tainted nodes such as control-plane nodes are attested too |
| `tdx_guest_components_ref` | `8baed6d16e5df610c0c8973876e8d38c4bdad6b2` | The [guest-components](https://github.com/confidential-containers/guest-components) commit the attestation Pod builds `trustee-attester` from. A full commit id, or a tag |
| `tdx_attestation_timeout` | `10m` | How long the installer waits until every attestation Pod is Ready |
| `tdx_attestation_enabled` | `true` | `false` turns the attestation gate off: the installer starts no attestation Pod and deletes one that an earlier install started. For development only |

The installer waits until the attestation Pods on all nodes are Ready, for at most `tdx_attestation_timeout`. The Pods first install packages and build `trustee-attester`, so raise the value on a slow network. A failed attestation also shows only after this time: the Pods keep trying until then.

Then install with the normal installer command, `./toolkit_manager.sh install <layer> --env <environment>`. The `tdx` component is part of the `infrastructure` layer, so installing any layer above it runs the attestation first, for example:

```bash
./toolkit_manager.sh install inference --env <environment>
```

On a cluster that is already installed, install just the component: `./toolkit_manager.sh install tdx --env <environment>`.

The Intel® TDX attestation component reads `kbs_address` and contacts Trustee from its Kubernetes Pod.

### 3. Check connectivity

From a machine with access to the Kubernetes cluster, check that the KBS host returns an HTTP response:

```bash
kubectl run kbs-connectivity --rm -i --restart=Never \
  --image=curlimages/curl -- \
  curl --silent --show-error --max-time 5 \
    --output /dev/null --write-out 'HTTP %{http_code}\n' \
    http://<trustee-host-or-ip>:8080/
```

An HTTP response (including `404` for an unhandled root path) confirms network reachability; it does **not** prove that attestation succeeded. This Pod does not use the proxy settings; the attestation Pod does.

### 4. Verify attestation

Check that the attestation Pods are Ready:

```bash
kubectl -n tdx-system get pods -l app.kubernetes.io/name=tdx-attestation
```

Each Pod shows `1/1` and `Running`. Its log ends with the line that shows that Trustee accepted the TD and KBS released the resource:

```bash
kubectl -n tdx-system logs daemonset/tdx-attestation -c tdx-attestation
```

```text
TDX attestation passed: KBS resource retrieved successfully.
```

The installer's `validate` action checks the same: it fails unless every attestation Pod is Ready. Ready means that the Pod attested when it started, not that it attested now. To attest again now, restart the Pods, wait until they are Ready again, then validate:

```bash
kubectl -n tdx-system rollout restart daemonset/tdx-attestation
kubectl -n tdx-system rollout status daemonset/tdx-attestation --timeout=15m
```

```bash
./toolkit_manager.sh validate tdx --env <environment>
```

When attestation fails, the installer stops at the task `tdx | Fail attestation readiness`. Its message shows the state of the attestation Pods and the last log lines of each container. Read the full build log with `kubectl -n tdx-system logs <pod> -c build-trustee-attester`. On the Trustee host, `docker compose logs --tail=100 kbs as` shows why a request was refused.

| Message | Likely cause |
|---|---|
| `ERROR: The TDX guest device is absent on the node.` | `/dev/tdx_guest` is missing: the node is not an Intel® TDX guest, its kernel is built without `CONFIG_INTEL_TDX_GUEST`, or its TDX guest driver is not loaded |
| `ERROR: configfs-tsm (/sys/kernel/config/tsm/report) is not available on the node.` | configfs is not mounted at `/sys/kernel/config` on the node (`mount -t configfs none /sys/kernel/config`), or the kernel lacks TSM report support (`CONFIG_TSM_REPORTS`) |
| `ERROR: TDX attestation or KBS resource retrieval failed.` | Trustee is unreachable (check `kbs_address`, `no_proxy`, and the firewall), the token certificate has expired (the KBS log shows `Cannot verify token`; see [Renew the token certificate](#renew-the-token-certificate)), Trustee refused the TD (check the reference values; when the KBS log shows `PolicyDeny`, the attestation policy did not grade the TD `affirming`, and the AS log shows which trust claim failed), or the resource at `kbs_attestation_resource_path` does not exist |
| `ERROR: KBS returned an empty resource.` | The resource file in KBS storage is empty |

After a fix in the deployment settings (for example `kbs_address` or `tdx_node_selector`), rerun the installer command: it updates the DaemonSet with the new settings, and its Pods restart. After a fix elsewhere (for example on the Trustee host), delete the attestation Pods so that they start again, then rerun the installer command:

```bash
kubectl -n tdx-system delete pod -l app.kubernetes.io/name=tdx-attestation
```

The attestation also runs again whenever the Pod restarts, for example after the TD reboots.

## Security considerations

- Trustee is part of the trusted computing base for deciding whether to accept a guest. Run it on a trusted, patched host and protect its KBS, AS, and RVPS configuration and data.
- Take reference values only from a TD started from the trusted image, before it runs any workload, on a host that you trust. Anyone who can change that TD, its firmware, or its boot chain before you read its quote can change the values Trustee will trust. Prefer values calculated by `tdx-measure` where they are right.
- The upstream [Docker installation guide](https://confidentialcontainers.org/docs/attestation/installation/docker/) recommends Docker Compose for quick evaluation. Use the upstream [installation overview](https://confidentialcontainers.org/docs/attestation/installation/) to choose an appropriate production deployment method.
- The CoCo [guest attestation API](https://confidentialcontainers.org/docs/features/get-attestation/) has separate security considerations. This guide configures the Trustee KBS endpoint used by this deployment; it does not replace Trustee verification with a direct evidence fetch.
