# CPU Pinning Operator

[← Docs index](../README.md)

`kubernetes_cpu_policy: cpu-pinning-operator` pins model servers to their own NUMA-local cores with the [CPU Pinning Operator](https://github.com/intel/cpu-pinning-operator) instead of the `nri_cpu_balloons` role. Both run the same NRI balloons plugin. The difference is who decides the pinning:

| | `nri-balloons` | `cpu-pinning-operator` |
|---|---|---|
| Per-node `BalloonsPolicy` | written by the installer at install and `add-node` | written by the operator, kept in step with every node it sees |
| Model pod annotation | added by `model-manager` | added by the operator's admission webhook |
| Plugin namespace | `kube-system` | `cpu-pinning-operator-system` |
| Dashboards | — | Grafana per-core map per node, plus a cluster overview |

Pinning only applies with `kubernetes_accelerator: cpu`.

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

By default the hyperthread siblings of the pinned cores form the reserved pool that every other pod runs on. This is the same split as `nri-balloons`' default `siblings` profile.

## Settings

| Variable | Default | |
|---|---|---|
| `cpu_pinning_operator_version` | `v1.0.0` | Release tag of the chart and image |
| `cpu_pinning_operator_containers` | `["main", "kserve-container"]` | Container names to pin (globs allowed) |
| `cpu_pinning_operator_namespaces` | `["llm-inference"]` | Namespaces the webhook watches |
| `cpu_pinning_operator_ht_sibling_policy` | `reserved` | `exclude`: siblings stay idle and the reserved pool is a fixed 12 CPUs |
| `cpu_pinning_operator_extra_values` | `{}` | Any other [chart value](https://github.com/intel/cpu-pinning-operator/blob/main/deploy/cpu-pinning-operator/values.yaml), merged last |

For example, to refuse a model pod that does not fit instead of only warning about it:

```yaml
cpu_pinning_operator_extra_values:
  balloonPinningPolicy:
    capacityCheck:
      mode: enforce
```

## Limitations

- `model-manager` runs no placement pre-flight under this policy, so the operator's capacity check (`warn` by default) is the only one. A model-manager older than this policy logs `Invalid MM_CPU_POLICY='cpu-pinning-operator'` and deploys as `best-effort`; the webhook still pins the pod.
- A pod created before a node is provisioned is admitted unpinned or denied (`enforcePinning`), so the install waits until `BalloonsClusterConfig/cluster` is `Ready`.
- Helm does not upgrade CRDs. If a new operator release changes its CRDs, apply them from the new checkout first.

Troubleshooting, architecture and every chart value: the operator's [documentation](https://github.com/intel/cpu-pinning-operator/tree/main/docs).
