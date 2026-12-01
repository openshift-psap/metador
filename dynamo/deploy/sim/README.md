# Dynamo simulator deployment

This bundle deploys Dynamo simulator workers behind an Istio Gateway and the
Gateway API Inference Extension (GAIE). It uses the `dynamo-sim` namespace and
an aggregated topology with a native Dynamo EPP and direct-mode Frontend
sidecars. Each worker simulates prefill and decode together.

## Prerequisites

Install the Dynamo Platform, Gateway API/GAIE, and Istio by following the
[Dynamo Platform guide](../README.md). The configured planner image must be
accessible from the cluster and contain the `dynamo.mocker` Python module.

The deployment helper requires `kubectl`, `curl`, appropriate cluster RBAC, and
the active `kubectl` context to point to the intended cluster. Set `KUBECONFIG`
or select the correct context before running it.

## Configure

Edit [`config.yaml`](config.yaml) and review:

- `NAMESPACE`: deployment namespace; the default is `dynamo-sim`.
- `PLANNER_IMAGE`: image used by the simulated workers and Frontend sidecars.
- `EPP_IMAGE`: Dynamo Frontend/EPP image.
- `MODEL_NAME`: model ID advertised by the simulator and Gateway route.

Keep the planner and EPP images aligned with the installed Dynamo Platform
version. The default model is `Qwen/Qwen3-0.6B`.

The manifests create the namespace and `hf-token-secret`. Authentication is
not needed for the default simulated model. If the configured image or model
requires a Hugging Face token, set `HF_TOKEN` in
[`hf-token-secret.yaml`](hf-token-secret.yaml) before deployment. Never commit
a real token.

[`kustomization.yaml`](kustomization.yaml) uses these deployment resources:

```yaml
resources:
  - namespace.yaml
  - config.yaml
  - hf-token-secret.yaml
  - gateway.yaml
  - sim-agg.yaml
  - http-route-agg.yaml
  - epp-authority-agg.yaml
```

The graph is named `dynamo-sim`.

### OpenShift security context

The worker pod templates leave the pod `securityContext` empty so OpenShift can
assign a UID and group from the namespace's `restricted-v2` SCC range. They do
not set `hostUsers: false`, because the planner image performs group setup that
fails inside a Linux user namespace. The simulator does not require `anyuid` or
`privileged` SCC access.

## Precheck

Run the non-mutating prerequisite checks before deployment:

```bash
./dynamo/deploy/deployer.sh precheck sim
```

The command checks cluster connectivity, required local commands, RBAC,
operator and API availability, Gateway API/GAIE and Istio, configured images,
and unresolved manifest values. Fix every reported error before deploying.

## Deploy

Deploy from the repository root:

```bash
./dynamo/deploy/deployer.sh deploy sim
```

`deploy` renders and applies the selected topology, waits for graph pods and
Gateway resources, and verifies `/v1/models` through a temporary local
port-forward. Prechecks are not run implicitly, so run `precheck sim` first.

If the namespace already exists, `deploy` displays its resources and asks
whether to remove and reinstall it or skip deployment. Reinstalling deletes the
entire namespace.

## Verify

Deployment already includes verification. Run it again without reapplying
resources when needed:

```bash
./dynamo/deploy/deployer.sh verify sim
```

Verification checks the selected graph, graph pods, programmed Gateway,
accepted HTTPRoute, resolved InferencePool, ready Gateway Service endpoint, and
OpenAI-compatible `/v1/models` response. It prints a resource summary when
successful.

For additional troubleshooting, inspect the graph and its resources:

```bash
export GRAPH_NAME=dynamo-sim

kubectl describe dynamographdeployment "$GRAPH_NAME" -n dynamo-sim
kubectl get pods,deployments,services -n dynamo-sim
kubectl get gateway,httproute,inferencepool,envoyfilter -n dynamo-sim
kubectl get events -n dynamo-sim --field-selector type=Warning \
  --sort-by='.lastTimestamp'
kubectl logs -n dynamo-sim <pod-name> --all-containers
```

## Run benchmarks

Use the [shared sweep orchestrator](../../../docs/sweep-orchestrator.md) with a
configuration containing `backend: dynamo-sim`. The serving deployment must be
running and match the configuration's namespace, release, model, and image. The
orchestrator scales the selected graph's `decode` component; it does not install
the simulator deployment.

## Undeploy

Remove the simulator and verify cleanup:

```bash
./dynamo/deploy/deployer.sh undeploy sim
```

The command deletes the selected Kustomize resources and the `dynamo-sim`
namespace, then waits for namespace deletion. If the namespace does not exist,
it exits successfully. Platform cleanup is documented separately in the
[Dynamo Platform guide](../README.md).
