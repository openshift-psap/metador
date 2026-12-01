# llm-d deployments

This directory contains the maintained llm-d serving environments used by the
scaling experiments:

- [Simulator deployment](deploy/sim/README.md): CPU-only synthetic inference.
- [GPU deployment](deploy/gpu/README.md): vLLM serving with a shared model cache.

Both environments use the llm-d Endpoint Picker, an `InferencePool`, an
`HTTPRoute`, and an Istio-managed Gateway. Common prerequisites and deployer
commands are documented in [deploy/README.md](deploy/README.md).

Pinned component versions are recorded in [versions.yaml](versions.yaml).
After serving is installed, use the
[sweep orchestrator](../docs/sweep-orchestrator.md) to run benchmarks and the
[reporting workflow](../docs/sweep-reporting.md) to retrieve and compare runs.
