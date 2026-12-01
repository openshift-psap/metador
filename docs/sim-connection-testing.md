# Simulator Connection Testing

Max connection testing for the llm-d inference stack using `llm-d-inference-sim` in random mode. No GPUs required.

## Goal

Find the maximum sustainable concurrency and connection limits of the llm-d control plane (Istio gateway, Envoy, EPP) before running expensive GPU experiments.

**Target**: 8000 total requests per test, concurrency up to 8192 simultaneous connections.

## Architecture

```
AIPerf/GuideLLM (×N instances) → Istio Gateway → Envoy → EPP → inference-sim pods
      (example-cluster)                                          (CPU-only, random mode)
```

## Deployment

See [Deploying llm-d on OpenShift](../llm-d/README.md) for full setup instructions covering prerequisites, router install, model server deployment, and verification.

## Benchmark Profile Overview

| Profile | What | Configs |
|---------|------|---------|
| `sim-streaming` | Streaming responses with 128 input and 128 output tokens | 18 |
| `sim-short-output` | Streaming responses with 128 input and 32 output tokens | 18 |
| `sim-long-output` | Streaming responses with 128 input and 2048 output tokens | 18 |

Each profile runs 8, 16, and 32 replicas at concurrency levels 64, 256, 1024,
2048, 4096, and 8192. Additional profile YAML files are discovered automatically.

Gateway tuning (tuned/max DestinationRules) can be applied reactively if a profile hits 503s.

## Metrics to Watch

### Connection Health
- HTTP 503 rate (upstream connection overflow)
- HTTP 429 rate (sim worker pool exhausted)
- Active connection count vs limit
- Connection pool exhaustion events in Envoy logs

### EPP Performance
- EPP decision latency (p50/p95/p99)
- EPP queue depth
- Scorer evaluation time per routing decision

### Gateway Resources
- Envoy pod CPU and memory
- Upstream connection pool stats (`envoy_cluster_upstream_cx_active`)
- Request retry count

### Throughput
- Achieved req/s vs target
- Successful vs failed request ratio
- Requests completed within timeout

## Interpreting Results

1. **Where does it break?** — Find the concurrency at each replica count where error rate exceeds 1%
2. **What breaks first?** — Gateway (503), EPP (high latency), or sim (429)?
3. **Does gateway tuning help?** — If 503s appear, rerun with tuned/max DestinationRule and compare
4. **Does output length matter?** — Compare short (32 tok) vs long (2048 tok) at same concurrency
5. **Multi-load-gen overhead** — Verify that N instances × M concurrency = N×M effective

## Config Generation

The orchestrator generates selected experiment manifests at runtime from
`configs/benchmark-profiles/` and the config's replicas, concurrency and
request count. The standalone generators have been removed. Committed matrices
remain available as historical configuration data.

Execute profiles through the [config-driven orchestrator](sweep-orchestrator.md).
Select the profile, replicas and concurrency in the runtime YAML, preview with
`run-sweep.py --config ... --run-dir /tmp/preview --dry-run`, then render and launch
the suspended orchestrator Job. The Job executor is internal and is not a second
public execution interface. Current results use the common namespace/configuration/
timestamp/scenario structure.
