# Deploying llm-d

The manifests in this directory provide two isolated Gateway-mode environments:

| Target | Namespace | Helm release | Workload |
|---|---|---|---|
| `sim` | `llm-d-sim` | `sim` | CPU-only inference simulator |
| `gpu` | `llm-d-gpu` by default; configurable in `gpu/base/config.yaml` | `gpu` | vLLM with NVIDIA GPUs and an RWX model cache |

The deployer uses the current `kubectl` context. It does not install cluster-wide
dependencies. The cluster must already provide:

- Kubernetes/OpenShift access through `kubectl`
- Helm 3 and `curl`
- Gateway API `Gateway` and `HTTPRoute` CRDs
- Gateway API Inference Extension `InferencePool` CRD
- Istio with a `GatewayClass` named `istio`
- access to `ghcr.io` and the OCI chart registry
- NVIDIA GPU resources and an RWX StorageClass for the `gpu` target

Run all prerequisite checks before deploying:

```bash
./llm-d/deploy/deployer.sh precheck sim
./llm-d/deploy/deployer.sh precheck gpu
```

The deploy command intentionally does not run precheck. It applies the target's
Kustomize bundle, installs the pinned llm-d router chart, and verifies the
workloads and `/v1/models` through a local Gateway port-forward:

```bash
./llm-d/deploy/deployer.sh deploy sim
./llm-d/deploy/deployer.sh verify sim
./llm-d/deploy/deployer.sh undeploy sim
```

Replace `sim` with `gpu` for the GPU environment. If the target namespace
already exists, `deploy` asks whether to remove and reinstall it or skip. Both
`undeploy` and reinstall delete the dedicated namespace and everything in it.

See the target-specific configuration and operational instructions:

- [Simulator](sim/README.md)
- [GPU](gpu/README.md)

Component versions are centralized in [../versions.yaml](../versions.yaml).
