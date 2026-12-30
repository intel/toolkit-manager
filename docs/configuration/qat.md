# Intel® QAT TLS Offload for the Gateway — Quick Guide

[← Docs index](../README.md)

Intel® QuickAssist Technology (QAT) is a crypto and compression accelerator built into many Intel® Xeon® processors. Toolkit Manager can use it for one job: the **RSA signing in every new TLS connection at the gateway**. With QAT on, that work runs on the QAT devices instead of the gateway's CPU cores.

> [!NOTE]
> Off by default. It helps only when the gateway sees **many new TLS connections per second** (from about 2,000 per second, see [When to turn it on](#3-when-to-turn-it-on)). At light load it adds about 1 ms to each new connection, so leave it off unless your load needs it.

Two terms used throughout:

- **VF (virtual function)**: a slice of a QAT device that a pod can use. Each QAT device offers up to 16 VFs.
- **Crypto and compression devices**: QAT devices run either crypto or compression work. This feature uses **only the crypto devices** and leaves the compression devices untouched, so other compression users on the same hosts keep them.

---

## 1. What it does

```mermaid
flowchart LR
  U[Users and API clients] -- "new TLS connection" --> GW[Gateway<br/>Envoy, envoy-qat image]
  GW -- "RSA signing" --> QAT[(QAT crypto VFs)]
  GW -. "fallback when QAT is missing" .-> CPU[(Gateway CPU)]
  GW --> S[Services]
```

Turning it on does three things:

1. **`intel_qat` component** (platform layer): installs the Intel QAT device plugin on the nodes that Node Feature Discovery labels as having QAT. On those nodes it enables VFs on the **crypto** QAT devices only and offers them to pods as `qat.intel.com/cy`.
2. **Gateway image**: the gateway's Envoy runs from the `envoy-qat` image (`images/envoy-qat`): Envoy contrib with the QAT key provider, plus Intel `qatmgr` started inside the container. The gateway pod requests its VFs from the device plugin. It stays non-root and is not privileged.
3. **Key provider on every certificate**: an `EnvoyPatchPolicy` adds the QAT key provider to every certificate the gateway serves (platform certificates and every ListenerSet certificate). It is updated when a solution is published or removed. `fallback: true` keeps TLS on the CPU if QAT is not available.

## 2. Requirements

| Need | Detail |
|---|---|
| QAT on the gateway nodes | Intel Xeon with QAT (for example PCI `8086:4944`, 4xxx / 402xx family) on the nodes that run the gateway (the control-plane nodes on Kubernetes), with the kernel QAT driver and firmware loaded. Check with `ls /sys/bus/pci/drivers/4xxx` |
| Node Feature Discovery | The `node_feature_discovery` component (installed by default) |
| Kubernetes | Not OpenShift. Envoy Gateway's `EnvoyPatchPolicy` API (on by default) |
| `envoy-qat` image | Built from `images/envoy-qat` and pushed to a registry your nodes can pull from. Its Envoy version must match the gateway's Envoy (1.40.2) |
| Free VFs | `gateway_qat_vfs` per gateway pod, **twice that during a rollout** (the new pod starts before the old one stops) |

## 3. When to turn it on

| Peak new TLS connections per second at the gateway | Setting |
|---|---|
| Below about 2,000 | **Off** (default). QAT saves under 1 core and adds about 1 ms to each new connection |
| About 2,000 to 10,000 | **On if CPU cores are short**. Saves 1 to 5.5 cores; p50 +0.4 to 0.8 ms, p99 about the same |
| Above 10,000 | **On**. Saves 5.5 to 16 cores; p50 +0.4 ms, p99 about the same or better |
| Your certificates can be ECDSA P-256 | **Off**. ECDSA P-256 on the CPU is as cheap as RSA on QAT ([3.3](#33-by-key-type)) |
| Stronger keys (RSA-3072, RSA-4096) or client certificates | **On at lower rates**: QAT saves 3 to 7 times more per connection than for RSA-2048 ([3.3](#33-by-key-type)) |

What to know before you decide:

- **Count new connections, not requests.** Clients that keep connections open (HTTP keep-alive, HTTP/2) or resume TLS sessions make far fewer full handshakes than requests ([3.2](#32-real-traffic-requests-per-connection)). Envoy's `ssl.handshake` counter shows the real rate.
- **QAT takes over the RSA signing only.** Key exchange, encryption and the gateway's routing work stay on the CPU, so the saving per connection is about 0.45–0.55 ms with RSA-2048.
- **Results may vary.** The numbers below come from one server and one setup. Speed depends on your hardware, settings, certificates and traffic. Measure with your own load before you turn it on in production.

### 3.1 Measured on the gateway

The Toolkit Manager gateway with this switch, QAT off and on, at fixed rates of new TLS connections. Each chart has its values in a table under it.

![Gateway CPU cores for new TLS connections](../assets/qat/1_gateway_cores_by_rate.png)

![Handshake time by rate of new TLS connections](../assets/qat/2_handshake_latency_by_rate.png)

| New TLS connections per second | Gateway cores, QAT off → on | Cores saved | QAT off with 32 workers (test only) | p50, off → on | p99, off → on |
|---|---|---|---|---|---|
| 100 | 0.18 → 0.07 | 0.1 | – | 2.62 → 3.57 ms | 5.16 → 5.88 ms |
| 1,000 | 1.01 → 0.47 | 0.5 | 0.87 | 2.25 → 3.24 ms | 3.42 → 3.96 ms |
| 5,000 | 4.82 → 2.19 | 2.6 | – | 2.17 → 2.95 ms | 3.46 → 3.62 ms |
| 10,000 | 9.38 → **3.85** | **5.5** | 8.34 | 2.10 → 2.50 ms | 3.60 → **3.17 ms** |
| 20,000 | 18.70 → **7.75** | **11.0** | 16.98 | 1.99 → 2.38 ms | 5.02 → **3.47 ms** |
| 30,000 | 28.68 → **12.70** | **16.0** | could not keep up (p99 about 360 ms) | 1.87 → 2.31 ms | 5.71 → 6.03 ms |

- **QAT, not the worker count, makes the saving.** QAT on runs 32 Envoy workers (`gateway_qat_concurrency`), QAT off runs Envoy's default (one per CPU). At the same 32 workers, QAT still uses 46–54% fewer cores. Fewer workers alone save 9–14% on the CPU path but cannot carry 30,000 per second, so the QAT-off default stays Envoy's own.

- **Idle:** QAT on costs no extra CPU at rest.
- **Peak with a fixed number of clients:** with 128 clients each opening connections back to back, QAT off reached 55,400 per second on 52 cores, and QAT on 43,000 per second on 24 cores. Each QAT handshake takes a little longer, so each client finishes fewer. At a fixed rate, both carried the same load up to 30,000 per second.
- **Settings tried:** 16 VFs instead of 4 gave no more speed and used more CPU. 64 Envoy workers halved the peak; 16 and 32 were best. The `balanced` VF policy gave about 8% more peak than leaving the choice to the kubelet.

### 3.2 Real traffic: requests per connection

Browsers and API clients usually send many requests over one TLS connection. The gateway at a fixed 10,000 HTTPS requests per second, with 1, 10 or 100 requests per connection:

![Gateway cores by requests per connection](../assets/qat/4_cores_by_requests_per_connection.png)

| Requests per connection | New TLS connections per second | Cores, QAT off → on | QAT off with 32 workers (test only) | p50, off → on | p99, off → on |
|---|---|---|---|---|---|
| 1 | 10,000 | 12.38 → **7.00** | 11.50 | 3.21 → 3.96 ms | 7.29 → 6.71 ms |
| 10 | 1,000 | 4.53 → 3.31 | 3.75 | 2.04 → 2.18 ms | 5.75 → 6.24 ms |
| 100 | 100 | 3.53 → 2.85 | 2.83 | 2.03 → 1.93 ms | 5.40 → 5.44 ms |

Against the same worker count, QAT alone saves 39% at 1 request per connection, 12% at 10, and nothing at 100. **The rate of new connections decides the gain, not the rate of requests.**

### 3.3 By key type

A test Envoy that only does TLS, on 4 pinned cores, shows how much each key type costs and how much QAT takes away. Its costs are lower than the gateway's, because the gateway also routes and authenticates.

![Server CPU per new TLS connection, by key type](../assets/qat/3_cpu_per_connection_by_key_type.png)

| Key type | Server TLS: CPU per connection, on CPU → QAT | Mutual TLS: on CPU → QAT |
|---|---|---|
| RSA-2048 | 0.59 → 0.13 ms | 0.64 → 0.18 ms |
| RSA-3072 | 1.61 → 0.14 ms | 1.70 → 0.22 ms |
| RSA-4096 | 3.56 → 0.19 ms | not tested |
| ECDSA P-256 (CPU only) | 0.12 ms | 0.24 ms |
| ECDSA P-384 (CPU only) | 0.43 ms | 1.12 ms |

- With server certificates only and about 128-bit security, **ECDSA P-256 on the CPU is as cheap as RSA-2048 on QAT**.
- With **stronger keys**, RSA-3072 on QAT costs a third of ECDSA P-384 on the CPU.
- With **client certificates** (mutual TLS), the server also verifies each client's signature. ECDSA is slow to verify, so RSA on QAT wins even at the common key size (0.18 vs 0.24 ms).
- RSA-4096 at high rates fills the QAT devices before the CPU: 4 crypto devices handled about 7,700 RSA-4096 connections per second.

### 3.4 Test setup

| | |
|---|---|
| Server | Intel® Xeon® 6 6783P-C, 2 sockets × 80 cores, 2 threads per core, 4 NUMA nodes, 1 TB DDR5-6400 |
| QAT | 8 QAT devices (PCI `8086:4944`): 4 crypto, used here with 16 VFs each; 4 compression, untouched |
| Software | Ubuntu 24.04.5 LTS, kernel 6.8.0-134, Kubernetes 1.35.4 (single node), Envoy Gateway 1.10.0, Envoy 1.40.2 contrib, `qatlib` / `qatmgr` 26.02.0, Intel QAT device plugin 0.37.3 |
| Gateway (3.1, 3.2) | This switch with 4 VFs (`balanced`), 32 Envoy workers, `poll_delay` 1 ms, RSA-2048 certificates on all 9 listeners |
| Load (3.1, 3.2) | Python 3.12 client on the same host, sent to the gateway pod's IP: fixed rates, latency counted from each connection's or request's planned start (queueing included); 20 s per point, median of 2 runs. CPU from the gateway pod's cgroup. 3.2: `GET /` on a route the gateway answers itself (a sign-in redirect), HTTP/1.1 keep-alive |
| Test Envoy (3.3) | The same Envoy build on the host, pinned to 4 cores, TLS 1.3 only (`direct_response`); 128 clients opening new connections; 3 runs × 20 s, median |
| Date | December 2026 |

### 3.5 Safety checks

| Check | Result |
|---|---|
| CPU when idle | No extra cost with QAT on (test Envoy: 0.002 core with QAT, 0.001 core without) |
| QAT not available (no VFs or no access), with `fallback: true` and the normal key | Envoy starts and serves on the CPU (test Envoy: 6,592 connections per second, 0 errors) |
| QAT available, same configuration | Uses QAT (20,435 per second) |
| QAT device present but `qatmgr` not running | Envoy crashes. The `envoy-qat` image starts `qatmgr` before Envoy and exits with a clear message if it fails |
| Turn on, turn off, VF and worker changes on the gateway | 0 failures in over 4,000 one-second HTTPS checks; once, a single 2-second check failed while the old pod stopped |
| Turn off | No QAT fields left; the gateway's spec is the same as before QAT, except the new rollout strategy |

## 4. Turn it on

### 4.1 Build and push the image

```bash
docker build -t <registry>/envoy-qat:1.40.2-qatlib26.02.0 images/envoy-qat
docker push <registry>/envoy-qat:1.40.2-qatlib26.02.0
```

The build verifies the Intel `qatlib` source against a fixed commit. `images/envoy-qat/NOTICE` lists the licences.

### 4.2 Set the switch

In `env/<name>/global_config.yaml`:

```yaml
intel_qat_enabled: true
gateway_qat_enabled: true
gateway_qat_image: "<registry>/envoy-qat:1.40.2-qatlib26.02.0"
```

### 4.3 Install

```bash
./toolkit_manager.sh install intel_qat --only --env <name>
./toolkit_manager.sh install gateway --only --env <name>
./toolkit_manager.sh validate gateway --only --env <name>
```

Before it changes anything, the gateway install checks four things: the settings, that this is not OpenShift, that the `EnvoyPatchPolicy` API is on, and that every gateway node has enough free `qat.intel.com/cy`. The new gateway pod starts and becomes ready before the old one stops, so HTTPS stays up.

## 5. Settings

| Setting | Default | What it does |
|---|---|---|
| `intel_qat_enabled` | `false` | Installs the `intel_qat` component (device plugin, crypto VFs) |
| `intel_qat_allocation_policy` | `balanced` | How the plugin picks VFs for a pod: `balanced` takes one from each QAT device first, `packed` fills one device first, `""` leaves it to the kubelet. `balanced` gave about 8% more peak handshakes |
| `intel_qat_max_devices` | `128` | Most VFs the plugin offers per node (the plugin's own default, 64, hides some on hosts with many QAT devices) |
| `intel_qat_device_gid` | `4944` | Group that owns the VF device files; the gateway pod joins it |
| `gateway_qat_enabled` | `false` | The gateway switch |
| `gateway_qat_image` | `""` | The `envoy-qat` image (required when on) |
| `gateway_qat_vfs` | `4` | QAT VFs per gateway pod. 16 VFs gave no more speed in our tests and used more CPU |
| `gateway_qat_concurrency` | `32` | Envoy worker threads while QAT is on. 16 and 32 were best; 64 halved the peak; `0` (one per CPU) cost more CPU per connection |
| `gateway_qat_poll_delay` | `0.001s` | How long Envoy waits before collecting a QAT result. 1 ms is the minimum; it is the source of the light-load latency |

## 6. Check it

`./toolkit_manager.sh validate gateway --only --env <name>` checks, with QAT on:

- every gateway pod runs the `envoy-qat` image with `gateway_qat_vfs` QAT VFs;
- `qatmgr` is running in each pod and the VFs are visible;
- the key-provider patch is accepted and programmed, and covers every certificate the gateway serves;
- the Envoy logs have no QAT key-provider errors.

With QAT off, it checks that no QAT patch is left and no gateway pod still runs the `envoy-qat` image.

## 7. Turn it off

Set `gateway_qat_enabled: false` and run `./toolkit_manager.sh install gateway --only --env <name>`. The install removes the key-provider patch first and waits for the gateway to receive the plain certificates. Only then does it put back the normal Envoy image. In the other order, the normal image would refuse certificates that still name the QAT provider. In our tests HTTPS stayed up during turn-on and turn-off; once, a single 2-second check failed while the old gateway pod was stopping.

To also remove the device plugin and turn the VFs off on the hosts:

```bash
./toolkit_manager.sh teardown intel_qat --only --env <name>
```

## 8. Limits and troubleshooting

| Symptom or limit | What to do |
|---|---|
| Gateway install stops: not enough `qat.intel.com/cy` | Check `kubectl get node -o jsonpath='{.items[*].status.allocatable}'`. Install `intel_qat` first, or lower `gateway_qat_vfs` |
| Gateway pod stays `Pending` during a rollout | The new pod needs its own VFs while the old one runs. Keep at least twice `gateway_qat_vfs` free |
| Envoy exits at start with a `qatmgr` message | `qatmgr` could not start. Check that the image's `qatlib` version matches the Envoy build (see the Dockerfile) and that the VFs are bound to `vfio-pci` |
| No gain | Check the new-connection rate (section 3) and that `validate` reports the patch on every certificate. Keep-alive traffic makes few handshakes |
| OpenShift | Not supported yet |
| Other QAT uses (gateway compression, Keycloak token signing, image pulls, disk encryption) | Not part of this feature. Each needs its own measurements first |
