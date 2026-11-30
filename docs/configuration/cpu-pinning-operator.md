# CPU Pinning Operator

[← Docs index](../README.md)

`kubernetes_cpu_policy: cpu-pinning-operator` pins model servers to their own NUMA-local cores with the [CPU Pinning Operator](https://github.com/intel/cpu-pinning-operator) instead of the `nri_cpu_balloons` role. Both run the same NRI balloons plugin. The difference is who decides the pinning:

| | `nri-balloons` | `cpu-pinning-operator` |
|---|---|---|
| Per-node `BalloonsPolicy` | written by the installer at install and `add-node` | written by the operator, kept in step with every node it sees |
| Model pod annotation | added by `model-manager` | added by the operator's admission webhook |
| Plugin namespace | `kube-system` | `cpu-pinning-operator-system` |
| GPU model pods | not pinned | pinned to dedicated cores (`balloon-device`) |
| Dashboards | — | Grafana per-core map per node, plus a cluster overview |

Unlike the other policies, this one also applies when `kubernetes_accelerator` is not `cpu`.

## Enable it

In `env/<name>/global_config.yaml`, before `install platform`:

```yaml
kubernetes_cpu_policy: "cpu-pinning-operator"
```

`install platform` (or any layer above) then installs the chart from a checkout of the operator's release tag (`cpu_pinning_operator_version`, default `v1.0.0`) into `.cpu-pinning-operator/`. The kubelet stays on `cpuManagerPolicy: none`, as with `nri-balloons`. To install or re-apply the operator on its own:

```bash
./toolkit_manager.sh install cpu_pinning_operator --env <name>
./toolkit_manager.sh validate cpu_pinning_operator --env <name>
```

**Switching from `nri-balloons`:** undeploy the models and run `./toolkit_manager.sh teardown nri_cpu_balloons` while the policy is still `nri-balloons`. Then change the policy, install, and deploy the models again. The install stops while the `nri_cpu_balloons` plugin still runs, because two balloons plugins on one node fight over the same cores. To switch back, do the reverse with `teardown cpu_pinning_operator`.

## What gets pinned

The operator pins model-manager's serving containers in `llm-inference`: `main` (vLLM, `LLMInferenceService`) and `kserve-container` (OVMS, `InferenceService`). It reads the number of NUMA nodes from `--tensor-parallel-size`, or from the pod annotation `cpu-pinning-operator.intel.com/tp`. `model-manager deploy` needs no change. Check a model:

```bash
POD=$(kubectl -n llm-inference get pod -l app.kubernetes.io/name=qwen3-0-6b -o name | head -1)
kubectl -n llm-inference get $POD -o jsonpath='{.metadata.annotations}' | tr , '\n' | grep balloon
kubectl -n llm-inference exec $POD -c main -- grep Cpus_allowed_list /proc/self/status
```

**GPU models** (`vllm-cuda`, `vllm-xpu`) are pinned too. model-manager gives the pod a CPU limit equal to its request, in whole cores, and the operator puts any pod that requests a device (`nvidia.com/gpu`, `gpu.intel.com/xe`) in its `balloon-device` type. Those cores are dedicated, but they are not steered to the GPU's NUMA node. That needs the kubelet's alpha `KubeletPodResourcesGet` feature gate, which the installer does not turn on (upstream advises against it).

## Reserved CPUs

Every pod that is not pinned runs on the reserved pool. It is sized by the same settings as `nri-balloons` ([Reserved CPU sizing](nri-cpu-balloons.md#3-reserved-cpu-sizing)), so switching policy keeps the split:

| Setting | Operator gets |
|---|---|
| `nri_deployment_profile: siblings` (default) | physical cores for models; every hyperthread sibling reserved |
| `minimal` / `standard` / `observability` / `full` | 8 / 12 / 16 / 20 CPUs reserved; models may get hyperthreads |
| `nri_reserved_cpu_list: "0-3,64-67"` | that many CPUs reserved (8). The operator picks the CPU IDs. |

The operator keeps each node's reservation between 4 CPUs and 25% of its physical cores.

## Settings

| Variable | Default | |
|---|---|---|
| `cpu_pinning_operator_version` | `v1.0.0` | Release tag of the chart and image |
| `cpu_pinning_operator_containers` | `["main", "kserve-container"]` | Container names to pin (globs allowed) |
| `cpu_pinning_operator_namespaces` | `["llm-inference"]` | Namespaces the webhook watches |
| `cpu_pinning_operator_pct_enabled` | `true` | Intel® Priority Core Turbo, see below |
| `cpu_pinning_operator_extra_values` | `{}` | Any other [chart value](https://github.com/intel/cpu-pinning-operator/blob/main/deploy/cpu-pinning-operator/values.yaml), merged last |

For example, to refuse a model pod that does not fit instead of only warning about it:

```yaml
cpu_pinning_operator_extra_values:
  balloonPinningPolicy:
    capacityCheck:
      mode: enforce
```

## Intel® Priority Core Turbo

On by default. The operator gives every policy two CPU classes, applied through Intel® Speed Select Technology – Core Power (SST-CP):

- `gpu-hp` (high priority) for GPU pods' cores (`balloon-device`)
- `cpu-lp` (low priority) for CPU model balloons

The reserved pool gets no class. PCT takes effect only on Xeon® processors that support it, with SST enabled in the BIOS and the kernel's `isst_if` driver providing `/dev/isst_interface`. Elsewhere the plugin logs `pct: SST not supported on this host; ignoring PCT fields in cpuClasses` and pins as usual.

To apply the classes, the balloons plugin runs **privileged** with the host's `/dev` mounted (the `allowPCT` chart value). On OpenShift it then gets the `privileged` SCC. Turn it off with `cpu_pinning_operator_pct_enabled: false`, which returns the plugin to a hostPath-only, unprivileged pod.

On a node with SST, CPU model balloons are low priority, so on a CPU-only inference node they can run at a lower turbo frequency than platform pods. Measure tokens per second with PCT on and off before relying on it for CPU inference.

## Limitations

- `model-manager` runs no placement pre-flight under this policy, so the operator's capacity check (`warn` by default) is the only one. A model-manager older than this policy logs `Invalid MM_CPU_POLICY='cpu-pinning-operator'` and deploys as `best-effort`; the webhook still pins the pod.
- A pod created before a node is provisioned is admitted unpinned or denied (`enforcePinning`), so the install waits until `BalloonsClusterConfig/cluster` is `Ready`.
- `nri_reserved_cpu_list` keeps only its size: the operator chooses which CPUs.
- Helm does not upgrade CRDs. If a new operator release changes its CRDs, apply them from the new checkout first.

Troubleshooting, architecture and every chart value: the operator's [documentation](https://github.com/intel/cpu-pinning-operator/tree/main/docs).
