# llm-d simulator deployment

Read the [common deployment prerequisites](../README.md) first. This target
deploys the llm-d inference simulator on CPUs behind an Istio Gateway. It does
not download model weights or require GPUs.

The maintained bundle creates namespace `llm-d-sim`, Gateway
`llm-d-inference-gateway`, and Deployment `sim-decode`. The pinned router chart
adds release `sim`, EPP, `InferencePool`, and `HTTPRoute` resources.

## Configure

Simulator behavior is set in
[`kustomize/patch-sim-decode.yaml`](kustomize/patch-sim-decode.yaml). The default
is eight replicas in random mode reporting model `Qwen/Qwen3-0.6B`, with:

```text
TTFT 150ms (30ms standard deviation)
ITL 15ms (3ms standard deviation)
maximum model length 131072
maximum concurrent sequences 256
waiting queue length 4096
load factor 2.5
```

Gateway/EPP selection is configured in [router-values.yaml](router-values.yaml).
The model-server label in those values must continue to match
`llm-d.ai/guide: sim-inference` in the Kustomize bundle.

## Deploy and verify

From the repository root:

```bash
./llm-d/deploy/deployer.sh precheck sim
./llm-d/deploy/deployer.sh deploy sim
```

Deployment implicitly verifies the decode workers, EPP, Istio Gateway,
`HTTPRoute`, `InferencePool`, and `/v1/models`. Run verification again with:

```bash
./llm-d/deploy/deployer.sh verify sim
```

Inspect or scale the simulator directly when preparing a benchmark:

```bash
kubectl get pods,gateway,httproute,inferencepool -n llm-d-sim
kubectl scale deployment/sim-decode -n llm-d-sim --replicas=16
kubectl rollout status deployment/sim-decode -n llm-d-sim --timeout=30m
```

## Remove

```bash
./llm-d/deploy/deployer.sh undeploy sim
```

This removes the Helm release and the dedicated `llm-d-sim` namespace.
