# llm-d GPU deployment

Read the [common deployment prerequisites](../README.md) first. This target runs
vLLM decode workers on NVIDIA GPUs behind the llm-d EPP and an Istio Gateway.

The bundle creates the namespace configured by `NAMESPACE` in
`base/config.yaml` (default `llm-d-gpu`), an RWX model-cache PVC, a model
pre-download Job, Deployment `gpu-decode`, and Gateway
`gpu-inference-gateway`. The pinned router chart adds release `gpu`, EPP,
`InferencePool`, and `HTTPRoute` resources.

The Kustomize layout mirrors the Dynamo GPU deployment: `base/` contains shared
infrastructure, `overlays/aggregated/` contains the vLLM worker, and the root
`kustomization.yaml` selects aggregated mode by default. Continue applying the
root `llm-d/deploy/gpu` directory.

## Configure storage and model serving

Review [base/config.yaml](base/config.yaml) before running precheck. It defaults to the
`shared-vast` StorageClass; replace it if the target cluster uses another class
that supports `ReadWriteMany`:

```yaml
MODEL_CACHE_STORAGE_CLASS: shared-vast
```

The deployer reads `NAMESPACE` and `MODEL_NAME` from this file, so its Helm and
`kubectl` operations follow a customized GPU namespace automatically.

The same file controls the model, runtime image, PVC capacity, context length,
GPU count, CPU, memory, and ephemeral storage. Defaults serve
`Qwen/Qwen3-0.6B` with one GPU per decode pod. Router/Gateway behavior is configured in
[router-values.yaml](router-values.yaml).

For a gated model, put a Hugging Face token in
[base/hf-token-secret.yaml](base/hf-token-secret.yaml). Do not commit a real token. The
empty secret works for public models.

The `llm-d-model-download` Job downloads weights into `llm-d-model-cache` before
the deployer installs the router. Every decode replica mounts that PVC and waits
for a model-specific completion marker, preventing partial model reads. The
claim must be RWX when replicas can run on different nodes.

## Deploy and verify

From the repository root:

```bash
./llm-d/deploy/deployer.sh precheck gpu
./llm-d/deploy/deployer.sh deploy gpu
```

The first model download may take a considerable amount of time. Deployment
then verifies the PVC, decode worker, EPP, Istio Gateway, route resources, and
`/v1/models`. Run verification independently with:

```bash
./llm-d/deploy/deployer.sh verify gpu
```

Inspect and scale the decode workers with:

```bash
kubectl get pods,pvc,jobs,gateway,httproute,inferencepool -n llm-d-gpu
kubectl scale deployment/gpu-decode -n llm-d-gpu --replicas=8
kubectl rollout status deployment/gpu-decode -n llm-d-gpu --timeout=30m
```

Each additional replica requests the GPU, CPU, and memory configured in
`base/config.yaml`, while reusing the downloaded model on the shared PVC.

## Remove

```bash
./llm-d/deploy/deployer.sh undeploy gpu
```

This deletes the configured GPU namespace, including its PVC. If the StorageClass uses
the `Retain` reclaim policy, an administrator must remove or recover the retained
PersistentVolume separately.

For benchmark execution after deployment, follow the
[sweep orchestrator guide](../../../docs/sweep-orchestrator.md) with an llm-d GPU
runtime config whose namespace, Helm release, model, and cache PVC match this
deployment.
