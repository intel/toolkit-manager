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

`install platform` (or any layer above) then installs the `cpu-pinning-operator` chart from Intel's Helm repository, `https://intel.github.io/helm-charts` (`cpu_pinning_operator_version`, default `1.0.0`). The kubelet stays on `cpuManagerPolicy: none`, as with `nri-balloons`. To install, upgrade or re-apply the operator on its own:

```bash
./toolkit_manager.sh install cpu_pinning_operator --env <name>
./toolkit_manager.sh validate cpu_pinning_operator --env <name>
```

Each install first applies the CRDs of the chart version it installs, the operator's and the bundled plugin's, because Helm creates CRDs on install but never upgrades them. After an upgrade that changed the release, it restarts the balloons plugin once the operator has written the new per-node policies: a running plugin does not fully take a changed policy. Install and `validate` also check that the plugin reports `Success` on every node's `BalloonsPolicy`; `BalloonsClusterConfig/cluster` turns `Ready` even when the plugin rejected one.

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

With `siblings` the reserved pool is the set of hyperthread siblings, all of them (120 CPUs on a 120-core node), so no CPU count applies. For the counts, the operator keeps each node's reservation between 4 CPUs and 25% of its physical cores, and rounds it up to a multiple of the node's NUMA count (both policies do: on a 6-NUMA node `minimal` / `observability` / `full` reserve 12 / 18 / 24). The two policies choose different CPUs, though: `nri-balloons` reserves sibling pairs, the operator one thread per core. The node's label `cpu-pinning-operator.intel.com/reserved-cpus` shows the count applied, and its `BalloonsPolicy` (`node.<node>`, `spec.reservedResources`) the CPUs.

**Changing the split under running models:** a new `nri_deployment_profile` or `nri_reserved_cpu_list` changes how the CPUs are split, between physical cores and hyperthreads and in the reserved size. The plugin then moves pinned models onto the new layout, often onto fewer physical cores, without restarting them, so their vLLM thread binding no longer matches. The install therefore refuses that change while pinned pods run. Undeploy the models (`./model-manager undeploy <name>`), re-run `install`, and deploy them again. To change it anyway, set `cpu_pinning_operator_allow_repin: true`, then redeploy the models.

## Settings

| Variable | Default | |
|---|---|---|
| `cpu_pinning_operator_version` | `1.0.0` | Chart version (`intel/cpu-pinning-operator`), which also sets the image |
| `cpu_pinning_operator_containers` | `["main", "kserve-container"]` | Container names to pin (globs allowed) |
| `cpu_pinning_operator_namespaces` | `["llm-inference"]` | Namespaces the webhook watches |
| `cpu_pinning_operator_pct_enabled` | `false` | Intel® Priority Core Turbo, see below |
| `cpu_pinning_operator_allow_repin` | `false` | Change the CPU split (`nri_deployment_profile`, `nri_reserved_cpu_list`) while models are pinned; redeploy them afterwards |
| `cpu_pinning_operator_webhook_failure_policy` | `Ignore` | `Fail`: no model pod starts while the operator is down, instead of starting unpinned (see Limitations) |
| `cpu_pinning_operator_extra_values` | `{}` | Any other [chart value](https://github.com/intel/cpu-pinning-operator/blob/main/deploy/cpu-pinning-operator/values.yaml), merged last |

For example, to refuse a model pod that does not fit instead of only warning about it:

```yaml
cpu_pinning_operator_extra_values:
  balloonPinningPolicy:
    capacityCheck:
      mode: enforce
```

## Intel® Priority Core Turbo

Off by default, as in the operator's chart. When on, the operator gives every policy two CPU classes, applied through Intel® Speed Select Technology – Core Power (SST-CP):

- `gpu-hp` (high priority) for GPU pods' cores (`balloon-device`)
- `cpu-lp` (low priority) for CPU model balloons

The reserved pool gets no class. PCT needs a Xeon® processor with SST-TF (Turbo Frequency), SST enabled in the BIOS and the kernel's `isst_if` driver providing `/dev/isst_interface`. Without the SST interface the plugin logs `pct: SST not supported on this host; ignoring PCT fields in cpuClasses` and pins as usual. With the interface but no SST-TF it rejects the node's whole policy (`config update failed: ... TFEnable ... mbox command failed`) and keeps its bootstrap config, which reserves only CPU 0. The install then stops at the policy check; turn PCT off on such nodes.

To apply the classes, the balloons plugin runs **privileged** with the host's `/dev` mounted (the `allowPCT` chart value). On OpenShift it then gets the `privileged` SCC. With `cpu_pinning_operator_pct_enabled: false` the plugin is a hostPath-only, unprivileged pod.

On a node with SST, CPU model balloons are low priority, so on a CPU-only inference node they can run at a lower turbo frequency than platform pods. Measure tokens per second with PCT on and off before relying on it for CPU inference.

## See what is pinned

With `observability_enabled` (the default) the chart's Grafana dashboards are installed:

- **CPU Pinning — cluster**: free and pinned cores per node and NUMA node, from the recording rule `cpu_pinning:cpu_free:per_numa` (raw `cpu_pinning_cpu_assignment` where the rule is not installed).
- **CPU Pinning — machine: `<node>`**: one per node, a map of every core and the pod pinned to it.

The same counts come from Prometheus directly, for example free cores per NUMA node:

```promql
cpu_pinning:cpu_free:per_numa
```

## Limitations

- `model-manager` runs no placement pre-flight under this policy, so the operator's capacity check (`warn` by default) is the only one. A model-manager older than this policy logs `Invalid MM_CPU_POLICY='cpu-pinning-operator'` and deploys as `best-effort`; the webhook still pins the pod.
- A pod created before a node is provisioned is admitted unpinned or denied (`enforcePinning`), so the install waits until `BalloonsClusterConfig/cluster` is `Ready`.
- While the operator is down, its webhook lets model pods in unpinned (`failurePolicy: Ignore`). They run in the reserved pool, which with `siblings` is the hyperthread siblings of the models' cores, and nothing re-pins them when the operator is back: recreate them (`./model-manager deploy <name>` again, or delete the pods). Set `cpu_pinning_operator_webhook_failure_policy: Fail` to keep them from starting instead until the operator is back; that applies only to the namespaces in `cpu_pinning_operator_namespaces`.
- `nri_reserved_cpu_list` keeps only its size: the operator chooses which CPUs.
- On OpenShift, `BalloonsClusterConfig` shows `CPUManagerCompatible=Unknown`. The operator reads the kubelet configuration from the kubeadm `kube-system/kubelet-config` ConfigMap, which OpenShift does not have. The kubelet runs `cpuManagerPolicy: none` there too, so pinning is not affected.

Troubleshooting, architecture and every chart value: the operator's [documentation](https://github.com/intel/cpu-pinning-operator/tree/main/docs).
