# Multi-EPP Replica Scaling

Research notes on EPP (Endpoint Picker) horizontal scaling support in llm-d v0.8.1 / Router v0.9.0.

Historical research for the versions above. Current run configuration uses llm-d v0.10.0; see [component versions](../llm-d/versions.yaml).
**Date**: 2026-08-19
**Source**: `vendor/llm-d/docs/operations/router.md`, `docs/architecture/core/router/epp/`, `docs/architecture/advanced/kv-management/kv-indexer.md`

---

## Two Scaling Modes

### Active-Passive (Default)

When `router.epp.replicas > 1`, the helm chart **automatically** adds `--ha-enable-leader-election`. One leader handles all traffic via a Kubernetes Lease; others are warm standbys. No throughput increase — HA failover only.

### Active-Active

Explicitly disable leader election for horizontal throughput scaling:

```yaml
router:
  epp:
    replicas: 3
    flags:
      ha-enable-leader-election: false
```

Documented scaling factors:

| Replicas | Scaling Factor |
|----------|----------------|
| 1 | 1.0x |
| 2 | 2.0x |
| 3 | 2.7x |
| 4 | 3.5x |

Sub-linear above 3 replicas — likely contention on shared backend model server resources and K8s Service LB overhead.

---

## Plugin Compatibility

| Plugin | Active-Active Safe? | Why |
|--------|:-------------------:|-----|
| `queue-scorer` | Yes | Queries model servers dynamically |
| `kv-cache-utilization-scorer` | Yes | Queries model servers dynamically |
| `running-requests-size-scorer` | Yes | Queries model servers dynamically |
| `prefix-cache-scorer` (approximate) | **No** | Builds local prefix tree from request traffic — replicas see different request subsets, cache hit rates degrade |
| `precise-prefix-cache-scorer` | Yes | Uses pod-discovery ZMQ mode — each replica subscribes to every model server's KV-event stream and converges independently |
| `session-affinity-scorer` | **Partial** | Per-replica in-memory — may route same session to different backends unless gateway pins clients to specific EPP replicas |

---

## Architecture Details

### No Shared State (Default)

Each EPP replica operates independently. No inter-replica communication beyond standard K8s Service load balancing.

**Pod-discovery mode** (for precise prefix cache): Each replica independently subscribes to every model server's ZMQ socket and converges to the same index:

```
EPP Replica 1 --ZMQ--> Model Server A (binds :5557)
EPP Replica 2 --ZMQ--> Model Server A (binds :5557)
EPP Replica 1 --ZMQ--> Model Server B (binds :5557)
EPP Replica 2 --ZMQ--> Model Server B (binds :5557)
```

Optional Redis/Valkey backend available for strong consistency across replicas — "rarely necessary" per docs.

### Flow Control Queues

In-memory only, **not shared** across replicas, **lost on restart**. Clients receive HTTP 500 during graceful EPP shutdown or hard connection drop on crash. Plan PodDisruptionBudgets accordingly.

### Proxy (Envoy) Scales Separately

Envoy sidecar can be decoupled into its own horizontally-scalable Deployment:

```yaml
router:
  proxy:
    mode: service
    replicas: 3
```

### No HPA for EPP

EPP replica count is static (set via helm values). HPA/KEDA support exists only for model server replicas, using EPP-exported metrics (`llm_d_epp_flow_control_queue_size`, `inference_objective_running_requests`).

---

## Resource Sizing (from docs)

| Metric | Guidance |
|--------|----------|
| CPU per req/s | ~0.5-1.0 core for large agentic workloads |
| Peak CPU | 35-46 cores at 100 req/s with 100k input tokens |
| Memory | 4-6 GiB at 50-100 req/s (1k output tokens) |
| Memory (long output) | Can exceed 20 GiB for 5k+ output tokens |
| Idle overhead | ~7.5 cores per 100 model-serving pods (Prometheus scraping) |

---

## Relevance to Our Experiments

### Sweep A Finding

Single EPP replica with `prefix-cache-scorer` saturated at ~2048 concurrent requests. The scorer consumed **99.7% of scheduler decision time** (129.9ms/decision across 32 pods). Queue and kv-cache-utilization scorers were negligible (<0.1ms each).

### Phase 2 Multi-EPP Testing Options

1. **Load-aware only (simple)**: Drop `prefix-cache-scorer`, keep `queue-scorer` + `kv-cache-utilization-scorer`. Run active-active with 2/4 EPP replicas. Tests pure EPP throughput scaling without prefix routing overhead.

2. **Precise prefix cache (full)**: Switch to `precise-prefix-cache-scorer` with pod-discovery ZMQ mode. Preserves prefix-aware routing in active-active. More complex setup — requires ZMQ sidecar on each model server pod and render service deployment.

3. **Both**: Test option 1 first to establish multi-EPP scaling baseline, then option 2 to measure prefix-cache-aware scaling.

### Router Values for Active-Active

```yaml
# llm-d/deploy/sim/router-values-active-active.yaml
router:
  epp:
    replicas: 2  # or 4
    flags:
      ha-enable-leader-election: false
    pluginsConfigFile: "sim-plugins.yaml"
    pluginsCustomConfig:
      sim-plugins.yaml: |
        apiVersion: llm-d.ai/v1alpha1
        kind: EndpointPickerConfig
        plugins:
        - type: queue-scorer
        - type: kv-cache-utilization-scorer
        schedulingProfiles:
        - name: default
          plugins:
          - pluginRef: queue-scorer
            weight: 2
          - pluginRef: kv-cache-utilization-scorer
            weight: 2
```
