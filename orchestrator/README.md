# Config-driven simulator orchestration

Use the [shared four-backend workflow](../docs/sweep-orchestrator.md).
There is one execution interface, `run-sweep.py`, which also starts the container
directly using `SWEEP_CONFIG` and `SWEEP_RUN_DIR`. The shared guide includes
configuration fields, preparation, image building, Job launch, status and resume.

Copy `configs/sweeps/llm-d-sim.smoke.yaml` for smoke checks. The simulator minimum
matrix is eight replicas/concurrency 64, with one short-output/default-limit
scenario and at most 16 benchmark requests. It uses the timing configured on the
existing simulator deployment and sends benchmark traffic through the gateway.

After deploying the serving stack separately, validate it before execution:

```bash
python3 scripts/verify-serving.py --config /path/sim.yaml \
  --output-dir artifacts/llm-d-sim/validation/run-001 --kubeconfig /path/kubeconfig
```

The command validates the existing resources and route without applying
manifests or installing a Helm release.

Preview with `run-sweep.py --dry-run`, then run
`sweep-orchestrator.py prepare` with a writable image tag. It builds the image
from `orchestrator/Dockerfile`, pushes it, and renders the suspended bundle with
the immutable registry digest returned by the push. Builds target `linux/amd64`
by default, including from ARM64
development machines. Prometheus monitoring is opt-in through
`--enable-monitoring`. The shared workflow documents launch and replacement-Job resume. Built-in
preflight checks service-account permissions and mounted results storage; there
is no separate copied preflight Job or script.

The coordinator and single-container GuideLLM Jobs share an RWX results PVC.
Set `results_storage_class` to an RWX-capable class if the default is unsuitable;
existing RWO claims are rejected, not modified. GuideLLM writes raw JSON directly
to a scenario-scoped `raw/` directory. After Job completion, the coordinator
parses it once and writes compact metrics separately, preserving raw results.
No exporter sidecar, completion scan, or log-based result transfer is used. Required node
affinity keeps GuideLLM off decode and EPP nodes, while preferred pod
anti-affinity permits spreading parallel load generators across eligible nodes.
Artifacts, checkpoints and reports survive coordinator replacement. Do not launch
another backend until the current coordinator and benchmark Jobs are terminal.
Old standalone runner entrypoints and retired result/checkpoint layouts are not
supported by new images; historical data and generated reports remain intact.
