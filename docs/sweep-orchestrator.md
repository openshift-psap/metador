# One orchestrator workflow for all four backends

New experiments use one YAML configuration and one suspended Kubernetes Job.
Set `backend` to one of:

| Backend | Serving stack | Pre-load validation |
|---|---|---|
| `llm-d-sim` | Prepared llm-d simulator | Gateway/HTTPRoute, EPP activity and streaming |
| `llm-d-gpu` | Prepared llm-d vLLM GPU stack | Gateway/HTTPRoute, EPP activity, streaming with EOS; GPU capacity; telemetry availability |
| `dynamo-sim` | Prepared Dynamo mocker graph | Graph/deployment readiness and Gateway HTTP streaming |
| `dynamo-gpu` | Prepared Dynamo vLLM graph | Graph/deployment readiness and Gateway HTTP streaming with EOS; GPU capacity; telemetry availability |

Aggregated versus disaggregated serving is a property of the prepared Dynamo
graph, rather than another orchestrator mode. Both have a component named
`decode`; the sweep changes its replica count. Prefill counts remain fixed and
continue to consume GPU capacity. Benchmark traffic enters through the prepared
Istio Gateway and HTTPRoute; the native EPP remains the routing and metrics
component rather than the OpenAI HTTP endpoint.

## Prepare a runtime configuration

Run commands from the repository root. Install local dependencies with
`python3 -m pip install -r requirement.txt`. Use an explicit kubeconfig for the
target cluster; do not rely on whichever context happens to be current.
Copy a smoke template to a run-specific file, for example:

```bash
mkdir -p artifacts/my-smoke
cp configs/sweeps/dynamo-sim.smoke.yaml artifacts/my-smoke/run.yaml
```

Edit that file before previewing or preparing. There are four `backend` values,
while `mode: smoke` and `mode: sweep` select workload size, not the backend.

| Backend | Deployment-specific settings to fill |
|---|---|
| `llm-d-sim` | Optional `router_node` pins EPP and the Istio Gateway; the supported `llm-d-sim/sim` namespace/release; `epp_component` identifies the EPP Deployment suffix |
| `llm-d-gpu` | Namespace, release, `model_cache_pvc` and workload settings have template-aligned defaults; optional `router_node` pins routing workloads, while GPU resources and scheduling are read from the existing decode Deployment |
| `dynamo-sim` | Namespace/release and Gateway `target`; optional `router_node` pins EPP and the Istio Gateway, and `epp_component` defaults to `epp` |
| `dynamo-gpu` | Isolated namespace/release, Gateway `target`, `epp_component` and the existing `model_cache_pvc`; optional `router_node` pins routing workloads |

When `router_node` is null or omitted, Kubernetes selects the routing nodes.
`router_node` pins the EPP and Istio Gateway for all four backends. GuideLLM
placement is automatic and `loadgen_node` is no longer supported. The
orchestrator waits for both routing Deployments to roll out, then verifies that
every live EPP and gateway pod is scheduled on the requested hostname.

To temporarily exclude nodes from GuideLLM placement, set
`guidellm_exclude_nodes` in the run YAML (default: `[]`). These hostnames are
merged with the serving-node exclusions using required node affinity; existing
preferred spreading between load generators remains in place. Only GuideLLM
placement changes, not the coordinator or serving workloads. If insufficient
eligible resources remain, load generators stay Pending rather than using an
excluded node. For the currently identified Kermit RWX-risk nodes:

```yaml
guidellm_exclude_nodes:
  - g1238bc
  - g12463e
  - g124daa
  - g134dfa
  - gc37d06
  - gf2a19e
```

This is a scheduling workaround, not a storage repair. Remove or update the list
after storage verification. It applies to newly created Jobs; it does not move
existing pods or change immutable Job templates.

For CPU-only **llm-d-sim and dynamo-sim**, `guidellm_allow_worker_colocation: true` explicitly
allows clients on decode-worker hosts, retaining live EPP/manual node exclusions
and missing-serving-pod checks. It defaults to false and is rejected for
GPU backends. Worker-side anti-affinity must also permit clients; this flag
does not rewrite serving manifests or relax resource requests/limits. Record the
changed contention conditions and verify peak client capacity before launch.

The Dynamo GPU smoke template's namespace/release are placeholders for your
prepared graph: use a dedicated smoke graph rather than repurposing a production
model. Smoke mode defaults to Qwen/Qwen3-0.6B but accepts any configured model.
GuideLLM defaults to the configured model's tokenizer for every backend,
including simulators; it does not fall back to GPT-2. Set `tokenizer_model`
explicitly only when the model uses a separate tokenizer repository or its served
name is an alias rather than a Hugging Face model ID. Gated/private tokenizer
repositories still require the appropriate Hugging Face credentials.
Deploy the selected serving stack separately by following its platform guide.
The runtime config must match the deployed namespace, release, image and model.
GPU graphs also need suitable node placement, GPU resources, model cache and
runtime arguments. The orchestrator does not install or rewrite serving stacks.

Copy a configuration from `configs/sweeps/`, fill any deployment-specific
placeholders, and select `replicas`, `concurrencies`, `profiles` and `variants`.
The llm-d simulator uses the `llm-d-sim/sim` stack and supported
replica/concurrency choices. All backends generate selected workload manifests
at runtime. GPU sweep replica selection can use `[max]` to resolve schedulable decode capacity.

Preview without cluster access or result writes:

```bash
python3 scripts/run-sweep.py --config /path/to/run.yaml --dry-run
```

`--run-dir` is not required for `--dry-run` because previewing does not create
locks, checkpoints, logs or results. It remains required for normal execution,
`--resume` and `--status`; those operations use it as the persistent run identity
and artifact directory. `SWEEP_RUN_DIR` can provide the same value when running
inside the generated orchestrator Job.

## Validate the existing serving stack

After deploying llm-d or Dynamo separately, validate that it satisfies the
benchmark requirements:

```bash
python3 scripts/verify-serving.py --config /path/run.yaml \
  --kubeconfig /path/kubeconfig
```

This command is read-only with respect to cluster resources: it does not apply
manifests, install Helm releases or launch benchmarks. It checks the configured
namespace and release, prepared images and model, required components, capacity
and storage where applicable, resource readiness, routing, and a live streaming
request. By default, it writes all validation evidence into the `validation/`
subdirectory beneath the config file's parent directory. Use
`--output-dir artifacts/validation/run-001` to select a different directory. Start the
frontend/router and at least one worker before validation, including when reusing
a graph previously scaled to zero. For Dynamo, the command verifies Kubernetes
readiness first, then creates a temporary local `kubectl port-forward` to the
configured target Service, discovers the served model through `/v1/models`, and
uses that model ID for the streaming probe. The forward is removed when
validation finishes or fails.

Preparation automatically selects Docker when it is on `PATH`, otherwise Podman.
Install one of them and log in to the target registry with the selected engine
(`docker login` or `podman login`) before preparing the bundle. The selected
engine is printed and used for both build and push; build, daemon, authentication,
or push failures stop preparation rather than silently switching engines. The
preparation command builds `orchestrator/Dockerfile` from the repository root,
targets `linux/amd64` by default so ARM64 development machines produce an image
for the cluster nodes, pushes the supplied writable image tag, resolves the
registry digest, and pins that immutable digest in the Job and storage init
container. Override the target only when the cluster uses another architecture
with `--platform`. If either operation fails, it does not write the bundle.
Generate the Job bundle for any backend:

```bash
python3 scripts/sweep-orchestrator.py prepare --config /path/to/run.yaml \
  --image quay.io/example/sweep-orchestrator:<tag> \
  --run-id run-001 --job-name sweep-run-001 \
  --kubeconfig /path/to/kubeconfig

python3 scripts/sweep-orchestrator.py deploy \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/to/kubeconfig
python3 scripts/sweep-orchestrator.py start \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/to/kubeconfig
python3 scripts/sweep-orchestrator.py logs \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/to/kubeconfig
```

A unique `--run-id` identifies each experiment. The default Job name is
`<release>-orchestrator-<run-id>` (with a deterministic suffix if Kubernetes'
63-character limit requires truncation); use `--job-name` to select another
name. By default, the generated `sweep-job.yaml` bundle is written beneath an
`orchestrator/` directory next to the configuration file. To override it,
`--output` must include an explicit `.yaml` or `.yml` filename, such as
`--output /tmp/custom-job.yaml`.
The command discovers `fsGroup` and `runAsUser` from the namespace's
OpenShift allocations, falling back to a non-root identity from an already
admitted pod for standard Kubernetes. It reuses the existing results PVC's
StorageClass or selects `results_storage_class` from the run YAML, falling back
to the cluster's newest default StorageClass, and prints all three values.
Discovery fails safely when no usable identity exists or there is no selected/default
StorageClass. Namespaces, model-cache storage and
required secrets must already exist.

**Results storage must support ReadWriteMany (RWX) for all four backends.**
If the default class is not RWX-capable, set the run configuration explicitly:

```yaml
results_storage_class: your-rwx-storage-class
# Optional: use a fresh claim without replacing an existing RWO claim.
results_pvc: experiment-results-rwx
```

New results claims request RWX. Preparation and runtime preflight reject existing
RWO claims without updating or deleting them. Keep historical claims and select
a fresh `results_pvc` when moving from the former exporter-based workflow.
The default claim name remains `<release>-orchestrator-results`.
Use the original image/configuration to resume
old runs; new images/config checkpoints are not interchangeable with them.
An existing claim's StorageClass cannot be changed by this setting. Verify the
selected provisioner's RWX support and namespace UID/fsGroup write permissions;
the presence of a StorageClass alone does not prove RWX capability.
Before inspecting storage or building the image, `prepare` checks whether the
selected Job name already exists. If it does, preparation stops and prints an
exact `kubectl delete job` command; either run that command or prepare with a
different `--job-name`.
Preparation does not deploy anything. The `deploy` subcommand applies the shared
resources and creates the suspended Job separately; it never attempts to mutate
an existing Job because its pod template is immutable. If the Job name already
exists, undeploy its original manifest or prepare with another `--job-name`.
The separate `start` subcommand unsuspends the
deployed Job so the benchmark starts. The `logs` subcommand streams that Job's
logs to the console until the stream ends or is interrupted.

When the results PVC already exists, `prepare` uses a short-lived, read-only
inspector pod to check `metadata/runs/<run-id>` before building or pushing the
image. It prefers the pinned orchestrator image recorded on the PVC or used by
its existing pod, and deletes the inspector after the check. An existing
directory is rejected for a new run with guidance to choose another `--run-id`
or add `--resume`; conversely, `--resume` requires that directory to exist. A
missing PVC is expected for the first run and is created later when the generated
bundle is deployed.

Prometheus monitoring is disabled by default. Add `--enable-monitoring` to the
preparation command to run monitoring preflight queries and collect per-scenario
resource telemetry. When disabled, the bundle omits Prometheus environment
variables, CA mounts and monitoring RBAC, and scenario telemetry outcomes are
recorded as `disabled`.

When monitoring is enabled and hosted in another namespace, set
`monitoring.ca_configmap_namespace`. Preparation reads the public `ca.crt` from
that namespace and creates a copy in the orchestrator namespace as part of the
bundle.

The generated service account has namespace resource permissions, read access
to nodes/namespaces and cluster-wide pod listings for GPU capacity. Monitoring
enabled with the OpenShift default also adds `cluster-monitoring-view`. Dynamo
bundles allow graph inspection and patching. No secret-reading or
Helm-installation permissions are granted.

The image starts `run-sweep.py` directly, which reads `SWEEP_CONFIG`, `SWEEP_RUN_DIR` and
`SWEEP_RESUME`. `run-sweep.py` owns the process lock, immutable configuration
checkpoint, persistent log and common status. Backend modules retain deployment checks and capacity hooks.
The shared engine owns all stage iteration, outcomes, snapshots and reporting. All backends use the shared GuideLLM runner,
resource sampler, result collector and report generators. For GPU deployments,
`target` is the in-cluster Istio Gateway HTTP origin. For Dynamo,
`epp_component` identifies the DGD EPP component whose limits and pod metrics
are tracked. For llm-d, the EPP Deployment is resolved as
`<release>-<epp_component>`. Legacy `frontend_component` configurations and DGD
components with `type: frontend` are not supported. Start a new run rather than
resuming a checkpoint created by the former frontend-based adapter.

The coordinator and GuideLLM pods mount the same RWX results PVC. Each GuideLLM
Job has only the GuideLLM container, with its unchanged upstream entrypoint.
It writes directly into a scenario-scoped `raw/` PVC subpath. Shard filenames
include the generated Job/run identity, so concurrent shards do not overwrite
one another. There is no exporter sidecar or log-based JSON transfer.
Inside the coordinator container and PVC, results use the common structure:

```
results/<namespace>/<configuration>/<timestamp>/<scenario>/
  raw/<job-name>.json     # Original GuideLLM output, including request details
  <job-name>.json         # Derived compact metrics for existing consumers
  result-artifacts.json  # Validation, sizes, extraction timings, pod lifetimes
  artifact-outcome.txt
artifacts/<namespace>/runs/<run-id>/
```

Only after Jobs reach a terminal Kubernetes condition does the coordinator read
each raw JSON file once, validate its benchmark/metrics structure, and atomically
publish the compact `benchmarks[0].metrics` object separately. Successful Jobs
with missing or invalid results fail artifact validation, not the recorded Job
outcome. Failed Jobs may still retain useful partial/raw artifacts. No completion
marker, size-stability polling, or byte-by-byte structural scan is required.
The coordinator requests and is limited to 16 GiB of memory and processes shards sequentially;
larger result files still need an appropriately sized processing budget.

Each scenario also stores `timings.json` with decode setup, benchmark, artifact collection, and total
experiment durations, plus `pod-placement.json` with decode, EPP, GuideLLM, and
orchestrator pod/node assignments. Benchmark-stage duration ends when Jobs finish;
artifact processing is timed separately, so pod completion is not confused with
report readiness. `result-artifacts.json` also records each pod's creation timestamp,
GuideLLM termination timestamp, and elapsed lifetime (including startup, not just
GuideLLM's measured request window). Raw data is retained without automatic deletion, including
after pod cleanup. Plan PVC capacity and retention accordingly: retrieval includes
these full files and can be substantially larger than compact-metrics-only runs.
The run directory stores
`run-timings.json` with the start, completion or failure time, outcome, and
wall-clock duration of the entire sweep invocation across all experiments.
Reports refresh after each recorded
scenario. Job outcomes, request errors/incomplete tokens, invalid/missing artifacts and
telemetry outcomes remain separate. Disaggregated Dynamo records prefill
resource samples alongside decode/EPP samples. GPU telemetry queries
are backend-specific: llm-d collects vLLM/EPP/Envoy series, while Dynamo
collects namespace-attributed DCGM series. Missing successful query results
are recorded as unavailable, not benchmark failures; see Monitoring below.

For `no-limits`, llm-d removes gateway/EPP limits together; Dynamo removes
the configured EPP component limits. Backend and load-generator
limits remain in place. Dynamo's `default` routing-component limits are captured
from the freshly prepared graph and
saved in its checkpoint. Admission-added limits are checked before traffic.
`dynamo-checkpoint.json` pins topology, worker resources, images, arguments and
default routing-component limits. Dynamo GPU streaming accepts EOS; simulator streaming checks the requested
output length. Simulator runs use only their normal gateway benchmark path.

## Completion, results and resume

Check Job conditions independently from serving pod readiness:

```bash
oc --kubeconfig /path/kubeconfig -n <namespace> get job sweep-run-001
oc --kubeconfig /path/kubeconfig -n <namespace> logs job/sweep-run-001 --tail=40
oc --kubeconfig /path/kubeconfig -n <namespace> wait \
  --for=condition=complete job/sweep-run-001 --timeout=10m
```

A wait timeout does not cancel a Job. Inspect logs and Failed conditions before
resuming. ConfigMaps contain the launch config; editing the local file after
launch does not change the running Job. Completed coordinators cannot be exec'd;
read logs, or retrieve the persisted files with the reporting command:

```bash
python3 scripts/reports.py retrieve --kubeconfig /path/kubeconfig \
  --config /path/to/run.yaml --run-id run-001
```

It discovers the PVC and creates/deletes a temporary read-only reader pod,
verifies file checksums and preserves the `results/` and `artifacts/` trees.
Report commands operate on those downloaded current-format directories:
see [reporting](sweep-reporting.md).

Successful runs restore the selected serving replicas; they do not scale serving
to zero. Release smoke resources after verifying artifacts using administrator
credentials, keeping results PVCs. Wait for terminal coordinator and benchmark
Jobs before launching the next backend.

To resume, inspect active benchmark Jobs, then generate a replacement bundle
using the same configuration, image, run ID, storage class and group, adding
`--resume --job-name <new-job-name>`. Apply it with `deploy`, then explicitly
unsuspend its Job with `start`.
For example, keep `run-001` and change only the coordinator Job name:

```bash
python3 scripts/sweep-orchestrator.py prepare --config /path/to/run.yaml \
  --image quay.io/example/sweep-orchestrator:<same-writable-tag> \
  --run-id run-001 --job-name sweep-run-001-resume --resume \
  --kubeconfig /path/kubeconfig
python3 scripts/sweep-orchestrator.py deploy \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/kubeconfig
python3 scripts/sweep-orchestrator.py start \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/kubeconfig
```

The common checkpoint rejects a changed backend or matrix. Read the deployed
Job status with:

```bash
python3 scripts/sweep-orchestrator.py status \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/kubeconfig
```

It reports `in-progress` while the Job is nonterminal, `completed` after a
successful Job, or `Errored` after Job failure. The errored state also prints
the Job logs. Completed Jobs do not print logs automatically; they print a green
`[INFO]` message containing the exact, copy-pasteable `logs` command. The state
is printed as a green `[INFO]` message with the namespace, Job name and
active/succeeded/failed counters. Detailed status can be read inside the
coordinator with:

```bash
python3 scripts/run-sweep.py --config /var/run/sweep-config/run.yaml \
  --run-dir /workspace/artifacts/<namespace>/runs/<run-id> --status
```

`orchestrator-status.json` reports process completion/failure; `status.json`
retains backend detail; and `run-timings.json` records the total sweep duration.
The workflow continues when the laptop disconnects.
Only current shared-layout checkpoints can resume. Retired standalone runners,
legacy entrypoint environment variables and old checkpoint layouts are unsupported.
Historical data stays; no migration or historical-regeneration code is maintained.

To suspend an active orchestrator Job, use the same manifest and kubeconfig:

```bash
python3 scripts/sweep-orchestrator.py stop \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/kubeconfig
```

Suspending the Job stops its active pods. Use `start` with the same manifest to
unsuspend it again; use the documented resume workflow when a replacement Job is
required.

To remove the orchestrator Job after it finishes or fails:

```bash
python3 scripts/sweep-orchestrator.py undeploy \
  --manifest /path/to/orchestrator/sweep-job.yaml \
  --kubeconfig /path/kubeconfig
```

The coordinator and every GuideLLM Job carry the same managed-by and
orchestrator-run-ID labels. `undeploy` first deletes all Jobs matching those
run-scoped labels with foreground cascading so their pods are also removed. It
then deletes every resource in the manifest, including RBAC resources,
ConfigMaps and the results PVC. Retrieve required benchmark artifacts before
running it because deleting the PVC can permanently remove stored results.

## Simulator placement and sequential validation

Launch validation backends sequentially on resource-constrained clusters. Wait
for the current coordinator and benchmark Jobs to terminate before launching
another backend. Failed runs also require checking for leftover benchmark Jobs.

For every backend, GuideLLM Jobs use required node affinity to exclude every
node currently hosting a decode or EPP pod. Preferred pod anti-affinity spreads
parallel GuideLLM pods across the remaining nodes when capacity permits. Each
GuideLLM pod requests and limits 16 CPUs and 32 GiB of memory. Insufficient
eligible capacity leaves GuideLLM pods Pending instead of colocating them with
serving pods. The coordinator remains constrained only by the result PVC's
topology. Use a rebuilt orchestrator image before launching this policy.

For a smoke test, explicitly select one replica count, one concurrency, one
profile, one variant (`variants: [default]` or `variants: [no-limits]`) and
`benchmark_duration_seconds: 30`. For llm-d
simulator, use supported choices such as `replicas: [8]` and
`concurrencies: [64]`; GPU/Dynamo can use `replicas: [1]` and
`concurrencies: [4]`. Preview the configuration before launch. This is one
benchmark scenario, not a full sweep.

## Runtime configuration and smoke mode

### Time-based execution and whole-experiment retry

Set `benchmark_duration_seconds` to a positive integer (default **300**, or **30**
in smoke mode). Every GuideLLM shard runs for this duration using `max_duration`;
there is no request-count stopping constraint. `requests_per_scenario` is now
rejected: migrate existing run YAMLs to `benchmark_duration_seconds`.
`job_timeout_seconds` in a run YAML no longer overrides the deadline policy.

Select profiles using a dictionary of dictionaries. Only duration and resource
variants can be overridden per profile:

```yaml
benchmark_duration_seconds: 300  # Fallback for profiles without an override.
variants: [default, no-limits]
profiles:
  sim-streaming: {}  # Inherits both sweep defaults.
  sim-short-output:
    variants: [default]
  sim-long-output:
    benchmark_duration_seconds: 600
    variants: [no-limits]
  sim-long-input:
    benchmark_duration_seconds: 900
```

Streaming and short-output run for 300 seconds here; long-output runs for 600,
and long-input for 900. Each profile's initial/retry deadlines are **2×/4× its
own duration**. A profile's `variants` list replaces, rather than extends, the
sweep default. Only selected profile/variant pairs run or appear in retrieval;
resource comparisons are generated only for profiles selecting both variants.
Other per-profile keys are rejected. Duration must be positive integer seconds,
and variants must be a nonempty, duplicate-free selection of `default` and/or
`no-limits`. Smoke mode's effective duration remains capped at 60 seconds with
one effective variant. The execution plan displays effective settings for every
selected profile; resume requires the same settings as the original run.

Names-only profile lists remain accepted as shorthand and are normalized to
`{profile: {}}`. Replace the previous `profile_durations_seconds` mapping with
`profiles.<name>.benchmark_duration_seconds`; the separate mapping is rejected.

One experiment is one **profile × replica count × concurrency** combination,
within its resource variant. A failed required component (serving setup, route
validation, any load-generator shard, artifact collection, enabled telemetry, or
report generation) permits **one immediate whole-experiment retry** (two
attempts total), with no
backoff. The entire load-generator set is recreated; individual components are
not restarted independently. Transient Kubernetes API transport retries remain
separate from experiment retries. A failed rollout no longer deletes/retries
individual serving pods.

For duration **D**, each GuideLLM Job gets `activeDeadlineSeconds: 2D` on the first
attempt and **4D** on retry, with `backoffLimit: 0`. Both attempts still benchmark
for **D**. Serving bringup is outside this deadline and uses
`rollout_timeout_seconds`. Scale-down waits for the old serving pods to disappear
before fresh replicas are brought up; warm replicas are never reused.
When a shard fails, active sibling Jobs get an immediate deadline, preserving
their terminal objects/logs for collection. Run-specific Jobs are cleaned up
before retry; cleanup failure blocks further attempts to avoid overlapping load.
After both attempts fail, the failure is recorded and the sweep continues
to the next experiment with its own independent retry budget. The sweep reports
an overall failed status after processing the remaining experiments if any
exhausted their attempts. Cleanup failures or active benchmark Jobs still stop
the sweep immediately to prevent overlapping load.

The normal scenario directory contains only the final attempt. On retry, its
previous contents move to `.attempts/<scenario>/attempt-1/`; the attempt journal
and full combination timing are `.attempts/<scenario>/attempts.json` and
`timings.json`. The journal is persisted before work starts, so resuming cannot
grant a third attempt. Resume skips successful experiments, continues exhausted
ones without executing them again, and uses only the remaining budget for
interrupted or partially attempted experiments. Existing two-failure journals
are exhausted. Histories from the earlier three-attempt policy are preserved
without granting further attempts; successful third-attempt results remain valid.
Reports exclude `.attempts` from metric aggregation;
retrieval includes these diagnostic files alongside final reports and raw JSON.

The overall `scenario-outcomes.json`/`.csv` and per-profile report
`scenario-outcomes.csv` include `attempt_count`, `retried`, and
`first_failure_reason`. A successful retry keeps its final successful outcome
while exposing the earlier failure. Exhausted retries retain the final failure
and first failure reason. For older results without an attempt journal, retry
metadata is unknown (`null` in JSON, empty CSV fields), not assumed to be a
first-attempt success.

Timing has three levels: scenario `timings.json` records serving setup, benchmark
Job lifetime and artifact extraction; `.attempts/<scenario>/timings.json` measures
the full combination including failed attempts, lifecycle cleanup and reporting;
run metadata `run-timings.json` measures the full sweep invocation, including
bringup and final report generation. Attempt journals also record individual
attempt elapsed times and their benchmark deadlines.

All four backends use a runtime YAML file. Use `--config /path/run.yaml` for the
CLI; the container entrypoint reads `SWEEP_CONFIG=/path/run.yaml` and
`SWEEP_RUN_DIR=/workspace/artifacts/...`. The Job generator embeds the selected
file in a mounted ConfigMap, so changing run settings does not require rebuilding
the image. Updating runner code does require a rebuilt image.

Set `mode: smoke` to enforce one benchmark scenario, short-output, one resource
variant, and at most 60 benchmark seconds. The model defaults to
Qwen/Qwen3-0.6B but may be overridden. The resource variant defaults to
`default`, but may be set to `no-limits`. Other smoke defaults are 30 seconds,
one GPU/Dynamo replica with concurrency 4, or one llm-d simulator replica with
concurrency 64. Broader matrices, `max` replicas and multiple variants are
rejected before launch. GPU/Dynamo smoke concurrency is capped at 16. Serving
stacks must be prepared with the configured model; smoke mode does not install
or alter a serving graph.

The startup log and `--dry-run` show the effective execution plan. Missing `mode`
retains historical sweep behavior for compatibility; use explicit `mode: sweep`
for full runs. Resume checks include the normalized smoke configuration.

Start with `configs/sweeps/<backend>.smoke.yaml`, fill the deployment-specific
node/storage fields, then preview and render the Job:

```bash
python3 scripts/run-sweep.py --config /path/run.yaml --dry-run
python3 scripts/sweep-orchestrator.py prepare --config /path/run.yaml \
  --image quay.io/example/sweep-orchestrator:<updated-tag> \
  --run-id smoke-001 --kubeconfig /path/kubeconfig
```

Run backends sequentially on this cluster. The preparation command builds and
pushes its image but does not apply Kubernetes resources or launch cluster tests.

Legacy `prepare-gpu-orchestrator.py`, `prepare-sim-orchestrator-context.py` and
`sim-orchestrator-entrypoint.py` have been removed. Use the canonical preparation
and entrypoint commands above. Previously published pinned images retain their
original scripts; the removed filenames are unavailable in new builds.

The single engine performs backend-aware permission/storage preflight, bounded API
retries, preparation checks, variant/profile iteration,
per-stage route validation, Job execution, report refresh and final outcome checks.
`benchmark_jobs.sh` is its internal executor, preserving run-specific identities,
per-scenario route checks, sharding, telemetry and persisted metrics JSON. Backend
modules have no execution CLI, background process, PID file or independent lock.

Cluster-specific validation records are not included in this public snapshot.

The public script inventory is [four scripts](sweep-script-audit.md). Internal
helpers live in `scripts/sweep/`; use [the reporting CLI](sweep-reporting.md) for
refresh, matched comparisons and static exports.

## Monitoring and missing metrics

Monitoring preflight waits up to 120 seconds for freshly scraped samples, polling
every 10 seconds. Empty successful Prometheus results are recorded as
`not_available` and do not block a benchmark. API/authentication/query errors
still fail collection. Per-stage `telemetry-availability.json` records available
and absent series; CPU/memory CSV cells are empty for missing samples, and
dashboards use null/N/A rather than zero. Raw extended Prometheus series remain
unchanged, including gaps. Missing optional GPU or serving metrics are also
nonfatal. A complete telemetry collection outcome means queries succeeded, not
that every metric existed.
