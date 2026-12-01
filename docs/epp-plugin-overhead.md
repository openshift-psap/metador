# EPP Plugin & Data Producer Overhead

Research notes on EPP plugin architecture, computational costs, and data producer dependencies in llm-d v0.8.1 / Router v0.9.0.

Historical research for the versions above. Current run configuration uses llm-d v0.10.0; see [component versions](../llm-d/versions.yaml).
**Date**: 2026-08-20
**Source**: `vendor/llm-d/docs/architecture/core/router/epp/`, `vendor/llm-d/docs/architecture/advanced/`, guide values files

---

## Plugin Cost Tiers

### Cheap — O(1) cached attribute reads (<0.1ms per decision)

| Scorer | Data Source | Notes |
|--------|------------|-------|
| `queue-depth-scorer` | metrics scraping | Reads pre-scraped queue depth |
| `kv-cache-utilization-scorer` | metrics scraping | Reads KV cache memory % |
| `running-requests-size-scorer` | metrics scraping | In-flight request count |
| `token-load-scorer` | `inflight-load-producer` | Tracks in-flight tokens from ext-proc stream |
| `no-hit-lru-scorer` | prefix producer output | Spreads cold requests (zero cache hits) evenly |
| `lora-affinity-scorer` | metrics scraping | LoRA adapter locality |
| `session-affinity-scorer` | in-memory map | Per-replica state — breaks in active-active |

### Expensive — O(n_blocks × n_endpoints) per decision

| Scorer | Cost | Why |
|--------|------|-----|
| `prefix-cache-scorer` (approx) | O(n_blocks × n_endpoints) | Hash chain + LRU lookup per endpoint. Sweep A: **129.9ms/decision at 32 pods, 99.7% of scheduler time** |
| `prefix-cache-scorer` (precise) | O(n_blocks) | Same block scanning but reads from converged ZMQ index. Compatible with active-active multi-EPP |
| `latency-scorer` | O(n_endpoints) | XGBoost inference per pod. Requires training + prediction server sidecars |

---

## Data Producers

| Producer | Hot-path? | Network call? | Dependencies |
|----------|-----------|---------------|-------------|
| `approx-prefix-cache-producer` | Yes — per request | No | None |
| `precise-prefix-cache-producer` | Yes — per request | No (reads ZMQ-fed index) | `token-producer`, ZMQ on model servers |
| `token-producer` | Yes — per request | **Yes — HTTP to render svc** | Render sidecar or shared render Service |
| `predicted-latency-producer` | Yes — per request | Yes — gRPC to XGBoost | Training + prediction server sidecars |
| `inflight-load-producer` | Yes — per request | No | None |

### Background Data Sources

| Source | Mechanism | Cost |
|--------|-----------|------|
| `metrics-data-source` | Polls each pod's `/metrics` endpoint | ~7.5 cores idle per 100 pods |
| `endpoint-notification-source` | K8s watch on endpoint lifecycle | Negligible |

---

## Key Tuning Knob: `maxPrefixBlocksToMatch`

Controls prefix scorer depth — directly trades CPU for cache-hit precision.

Reference data (100 pods, Qwen3-8B sim, from docs):

| maxPrefixBlocks | Req/s | Peak CPU | Scheduler P50 |
|-----------------|-------|----------|---------------|
| 256 | 5.0 | 1.2 cores | 0.10ms |
| 6250 | 5.0 | 3.8 cores | 0.10ms |
| 256 | 98.7 | 35.2 cores | 0.14ms |
| 6250 | 98.8 | 46.5 cores | 0.20ms |

Our Sweep A default (likely 256 blocks) still hit 129ms/decision at 32 pods × 4096c — the O(n_endpoints) scanning dominates at high concurrency regardless of block depth.

---

## Overhead Model

Plugins compose **additively** — each scorer runs sequentially in the scoring phase. Adding more scorers increases per-decision latency linearly.

The critical split:
- **Cached-attribute scorers** (queue, kv-cache, running-requests): <0.1ms each regardless of pod count
- **Prefix-cache scorer**: 129.9ms at 32 pods × 4096c — dominates everything
- Adding cheap scorers to an expensive one barely changes total cost
- Removing prefix-cache scorer should reduce decision time by ~99%

---

## Guide Plugin Configs

| Guide | Scorers | Weights | Producer Overhead |
|-------|---------|---------|-------------------|
| **optimized-baseline** | queue + kv-cache + prefix + no-hit-lru | 2+2+3+2 | approx-prefix (in-memory) |
| **precise-prefix-cache** | queue + kv-cache + prefix + no-hit-lru | 2+2+3+2 | token-producer (HTTP) + ZMQ |
| **agentic-serving** | token-load only | 1 | inflight-load (bookkeeping) |
| **predicted-latency** | latency-scorer only | 1 | approx-prefix + XGBoost gRPC |
| **flow-control** | queue + kv-cache + prefix | 2+2+3 | approx-prefix + flow control queuing |

---

## Experiment Plan: Plugin Variation Testing

Test on example-cluster using sim at 32r. Rerun Sweep A concurrency ladder (64→4096c) with each config to isolate EPP overhead per plugin combination.

### Config 1: Cheap-only (load-aware)

Queue + kv-cache + running-requests. No prefix overhead. Tests pure EPP throughput ceiling.

```yaml
plugins:
- type: queue-scorer
- type: kv-cache-utilization-scorer
- type: running-requests-size-scorer
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: queue-scorer
    weight: 2
  - pluginRef: kv-cache-utilization-scorer
    weight: 2
  - pluginRef: running-requests-size-scorer
    weight: 1
```

### Config 2: Agentic (lightest)

Token-load scorer only. Minimal EPP overhead — if throughput matches round-robin, EPP overhead is proven negligible.

```yaml
plugins:
- type: token-load-scorer
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: token-load-scorer
    weight: 1
```

### Config 3: Prefix with tuned depth

Default optimized-baseline but with `maxPrefixBlocksToMatch` variations (128/256/512/1024) to find sweet spot.

```yaml
plugins:
- type: queue-scorer
- type: kv-cache-utilization-scorer
- type: prefix-cache-scorer
  config:
    maxPrefixBlocksToMatch: 128  # vary: 128/256/512/1024
- type: no-hit-lru-scorer
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: queue-scorer
    weight: 2
  - pluginRef: kv-cache-utilization-scorer
    weight: 2
  - pluginRef: prefix-cache-scorer
    weight: 3
  - pluginRef: no-hit-lru-scorer
    weight: 2
```

### Config 4: Current default (baseline)

Our existing config — queue(2) + kv-cache(2) + prefix(3). Already tested in Sweep A.

### Expected Outcome

| Config | Expected Decision Latency | Expected Max Concurrency |
|--------|--------------------------|--------------------------|
| Cheap-only | <1ms | >>4096c (EPP won't be bottleneck) |
| Agentic | <1ms | >>4096c |
| Prefix depth=128 | ~50-60ms at 32 pods | ~3000-4000c |
| Prefix depth=256 (default) | ~130ms at 32 pods | ~2000c (confirmed by Sweep A) |
| Prefix depth=1024 | ~200-300ms at 32 pods | ~1000c |
