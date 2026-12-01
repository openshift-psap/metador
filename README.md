# Inference Pool Throughput Scaling comparison of **dynamo-vs-llm-d** on **H100s**

Throughput scaling for heterogeneous workload profiles using the
**Qwen/Qwen3-0.6B** model, **TP=1**, and the maximum feasible replica count on
the selected GPU workers with **vLLM v0.30.0** from **llm-d v0.10.0**.


## Summary

The [pre-publication history](HISTORY.md) records the source commits included in
this squashed public snapshot.

This project compares the scaling behavior of **llm-d** and **NVIDIA Dynamo**
in two environments: GPU-free simulators for control-plane stress testing and
real GPU clusters for end-to-end model-serving throughput and latency testing.
It provides:

- Simulator deployment manifests for [llm-d](llm-d/README.md) and
  [Dynamo](dynamo/deploy/sim/README.md).
- Config-driven smoke tests and scaling sweeps across selected replicas,
  concurrency levels and workload profiles.
- An automated GuideLLM runner that scales each platform, executes the selected
  experiment manifests, collects logs, and restores the deployment afterward.
- Experiment configurations for comparing llm-d and Dynamo scaling with real
  models on GPU clusters, including aggregate and prefill/decode topologies.
- Tools to consolidate all scenario results and generate an interactive HTML
  dashboard for replica, concurrency, throughput, token, and latency comparisons.

The simulator workflow does not require GPUs and helps identify control-plane
bottlenecks before running the more expensive real-GPU comparison. Start with
the appropriate platform deployment guide, then follow the benchmark and
analysis commands below.

## Run experiments

All four backends run through one [config-driven orchestrator](docs/sweep-orchestrator.md).
Start with `configs/sweeps/<backend>.smoke.yaml` for bounded Qwen3-0.6B checks,
or a sweep config for scaling experiments. Use `mode: smoke` or `mode: sweep`.

```bash
python3 scripts/run-sweep.py --config /path/run.yaml --dry-run
```

Deploy serving stacks using their platform instructions, validate them with
`verify-serving.py`, then render a suspended Kubernetes Job with
`sweep-orchestrator.py prepare`. The preparation command builds
`orchestrator/Dockerfile`, pushes the supplied image tag, and uses that tag in
the generated Job. The runtime container reads
`SWEEP_CONFIG` and executes in the foreground with persistent checkpoints/results.
The shared workflow covers deployment prerequisites, image building, launch,
monitoring and replacement-Job resume. Run backends sequentially on constrained
clusters. Standalone experiment runners and legacy resume formats are removed.

Platform preparation details: [llm-d simulator](llm-d/README.md),
[llm-d GPU](llm-d/deploy/gpu/README.md), [Dynamo simulator](dynamo/README.md),
[Dynamo GPU](dynamo/deploy/gpu/README.md).

Retrieved data is stored beside the sweep configuration under
`results/<configuration>/<timestamp>/<scenario>/` and `runs/<run-id>/`.
The maintained reporting pipeline consolidates logs, resource samples and
outcomes into current-format dashboards and comparisons. Historical data and
already-generated reports remain; scripting for retired formats is not maintained.
Use [reporting instructions](docs/sweep-reporting.md) to retrieve runs from the
cluster with checksum verification, refresh reports and produce paired
comparisons. The [script inventory](docs/sweep-script-audit.md) lists the four
maintained public commands.
