# Dynamo Platform deployment

Install and verify the shared Dynamo Platform before deploying either the
[Dynamo simulator](sim/README.md) or the
[production-scale benchmark environment](gpu/README.md). The platform
provides the Dynamo operator and the `DynamoGraphDeployment` custom resource
used by both environments.

## Prerequisites

- A Kubernetes or OpenShift cluster accessible with `kubectl`.
- Helm 3.8 or later.
- Cluster-admin privileges to install cluster-scoped CRDs, RBAC, and admission
  webhooks.
- Gateway API and Gateway API Inference Extension (GAIE) CRDs.
- An Istio installation that provides the `istio` `GatewayClass` with
  inference-extension support.

Follow NVIDIA's
[Gateway API Inference Extension installation](https://docs.nvidia.com/dynamo/kubernetes/installation/gateway-api-inference-extension)
if the Gateway API or GAIE resources and the `istio` `GatewayClass` are absent.

## Install the Dynamo Platform

The deployment manifests and default images in this repository use Dynamo
Platform 1.5.1:

```bash
export DYNAMO_VERSION=1.5.1
export DYNAMO_PLATFORM_NAMESPACE=dynamo-system

helm upgrade --install dynamo-platform \
  "https://helm.ngc.nvidia.com/nvidia/ai-dynamo/charts/dynamo-platform-${DYNAMO_VERSION}.tgz" \
  --namespace "$DYNAMO_PLATFORM_NAMESPACE" \
  --create-namespace \
  --set dynamo-operator.dynamo.serviceMesh.enabled=true \
  --set dynamo-operator.dynamo.serviceMesh.provider=istio \
  --set dynamo-operator.dynamo.serviceMesh.istio.tlsMode=SIMPLE \
  --set dynamo-operator.dynamo.serviceMesh.istio.insecureSkipVerify=true \
  --wait \
  --timeout=10m
```

`tlsMode=SIMPLE` makes the operator-generated Istio `DestinationRule` originate
TLS from the Gateway to each EPP. The simulator and production EPP manifests
set `DYN_SECURE_SERVING=true` to match. The EPP uses a self-signed serving
certificate, so this configuration skips certificate verification while still
encrypting Gateway-to-EPP traffic.

## Verify the installation

Verify the Helm release, operator workloads, required APIs, and Istio
`GatewayClass`:

```bash
helm status dynamo-platform --namespace "$DYNAMO_PLATFORM_NAMESPACE"
kubectl get deployments,pods --namespace "$DYNAMO_PLATFORM_NAMESPACE"
kubectl wait --for=condition=Established \
  crd/dynamographdeployments.nvidia.com \
  --timeout=2m
kubectl api-resources --api-group=nvidia.com | grep DynamoGraphDeployment
kubectl api-resources | grep -E 'gateways|httproutes|inferencepools'
kubectl get gatewayclass istio
```

Confirm that the CRD serves the `nvidia.com/v1beta1` API required by the
manifests:

```bash
kubectl get crd dynamographdeployments.nvidia.com \
  -o jsonpath='{range .spec.versions[?(@.served)]}{.name}{"\n"}{end}'
```

The output must include `v1beta1`. You can also run the repository's shared
precheck for the environment you intend to deploy:

```bash
./dynamo/deploy/deployer.sh precheck sim
# Or: ./dynamo/deploy/deployer.sh precheck gpu
```

## Remove the Dynamo Platform

Remove all simulator and production `DynamoGraphDeployment` resources before
uninstalling the platform. Then uninstall its Helm release:

```bash
helm uninstall dynamo-platform --namespace "$DYNAMO_PLATFORM_NAMESPACE"
```

Deleting a CRD also deletes every custom resource of that kind across the
cluster. Remove the Dynamo CRDs only after confirming that no other Dynamo
installation or deployment uses them:

```bash
kubectl delete crd \
  dynamocomponentdeployments.nvidia.com \
  dynamographdeploymentrequests.nvidia.com \
  dynamographdeployments.nvidia.com \
  dynamographdeploymentscalingadapters.nvidia.com \
  dynamomodels.nvidia.com \
  dynamoworkermetadatas.nvidia.com
```

If `dynamo-system` is dedicated to this installation and is no longer needed,
delete it after Helm cleanup completes:

```bash
kubectl delete namespace "$DYNAMO_PLATFORM_NAMESPACE"
```
