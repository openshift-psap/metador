# Dynamo GPU deployment

This bundle deploys Dynamo on NVIDIA GPUs behind an Istio Gateway and the
Gateway API Inference Extension (GAIE). The deployment uses the `dynamo-gpu`
namespace and `DynamoGraphDeployment` name.

The deployment uses an aggregated topology in which each worker performs
prefill and decode.

Each worker requests one NVIDIA GPU. The operator creates the worker
Deployments, Services, and `dynamo-gpu-pool` `InferencePool`. A shared RWX PVC
stores the model so workers do not download it independently.

## Prerequisites

Install the Dynamo Platform, Gateway API/GAIE, and Istio by following the
[Dynamo Platform guide](../README.md). Also ensure that:

- `kubectl` is connected to the intended cluster and `curl` is installed.
- NVIDIA GPU nodes and the GPU Operator are available.
- The cluster has enough allocatable GPUs for the selected topology.
- A `ReadWriteMany` StorageClass is accessible from every GPU node.
- The configured Dynamo images are accessible from the cluster.

The deployment helper uses the active `kubectl` context. Set `KUBECONFIG` or
select the correct context before running it.

## Configure

Edit [`base/config.yaml`](base/config.yaml) and review:

- `NAMESPACE`: deployment namespace; the default is `dynamo-gpu`.
- `RUNTIME_IMAGE`: Dynamo vLLM runtime image.
- `EPP_IMAGE`: Dynamo Frontend/EPP image.
- `MODEL_NAME`: model downloaded and served by the workers.
- `MODEL_CACHE_STORAGE_CLASS`: cluster RWX StorageClass.
- `MODEL_CACHE_SIZE`: storage reserved for the model cache.
- `DECODE_GPU_COUNT`: GPUs requested per decode worker.
- `DECODE_CPU`: decode CPU request.
- `DECODE_MEMORY_REQUEST` / `DECODE_MEMORY_LIMIT`: decode memory sizing.
- `DECODE_EPHEMERAL_STORAGE_REQUEST` / `DECODE_EPHEMERAL_STORAGE_LIMIT`:
  decode ephemeral-storage sizing.

Keep the runtime and EPP images aligned with the installed Dynamo Platform
version. The default model is `Qwen/Qwen3-0.6B`.

The manifests create the namespace and `hf-token-secret`. Public models need
no token. For a gated model, set `HF_TOKEN` in
[`base/hf-token-secret.yaml`](base/hf-token-secret.yaml) before deployment.
Never commit a real token.

The model must fit on a single GPU with the current runtime arguments. If it
requires tensor parallelism, add the appropriate runtime argument and keep it
aligned with `DECODE_GPU_COUNT`.

[`kustomization.yaml`](kustomization.yaml) deploys the aggregated overlay:

```yaml
resources:
  - overlays/aggregated
```

## Precheck

Run the non-mutating prerequisite checks before deployment:

```bash
./dynamo/deploy/deployer.sh precheck gpu
```

The command checks cluster connectivity, required local commands, RBAC,
operator and API availability, Gateway API/GAIE and Istio, image configuration,
GPU capacity, the RWX storage configuration, and unresolved manifest values.
Fix every reported error before deploying.

## Deploy

Deploy from the repository root:

```bash
./dynamo/deploy/deployer.sh deploy gpu
```

`deploy` performs these actions:

1. Renders and applies the selected Kustomize topology.
2. Creates the namespace configured by `NAMESPACE` and its supporting resources.
3. Waits for `dynamo-model-download` to populate the shared model-cache PVC.
4. Waits for graph pods, Gateway, HTTPRoute, and InferencePool readiness.
5. Discovers the Istio Gateway Service and verifies `/v1/models` through a
   temporary local port-forward.

Prechecks are not run implicitly. Run `precheck gpu` first.

If the namespace already exists, `deploy` displays its resources and asks
whether to remove and reinstall it or skip deployment. Reinstalling deletes the
entire namespace, including the model-cache PVC.

## Verify

Deployment already includes verification. Run it again without reapplying
resources when needed:

```bash
./dynamo/deploy/deployer.sh verify gpu
```

Verification checks the graph, bound model-cache PVC, graph pods, programmed
Gateway, accepted HTTPRoute, resolved InferencePool, ready Gateway Service
endpoint, and OpenAI-compatible `/v1/models` response. It prints a resource
summary when successful.

For additional troubleshooting:

```bash
kubectl get dynamographdeployment,pvc,jobs,deployments,pods,services \
  -n dynamo-gpu
kubectl get gateway,httproute,inferencepool,envoyfilter -n dynamo-gpu
kubectl get events -n dynamo-gpu --field-selector type=Warning \
  --sort-by='.lastTimestamp'
kubectl logs -n dynamo-gpu <pod-name> --all-containers
```

## Run benchmarks

Use the [shared sweep orchestrator](../../../docs/sweep-orchestrator.md) with a
configuration containing `backend: dynamo-gpu`. The serving deployment must be
running and must match the configuration's namespace, release, model, and
image. The orchestrator scales the graph's `decode` component; it does not
install the serving deployment.

## Undeploy

Remove the deployment and verify cleanup:

```bash
./dynamo/deploy/deployer.sh undeploy gpu
```

The command deletes the selected Kustomize resources and the `dynamo-gpu`
namespace, including the model-cache PVC, and waits for namespace deletion. It
reports a retained PersistentVolume when the StorageClass reclaim policy keeps
it. If the namespace does not exist, the command exits successfully.
