# Current-format reporting

Use one command for all four backends.

## Retrieve a completed or failed run from the cluster

The configuration and run ID identify the retained orchestrator Job and its
result PVC, including a replacement Job used for resume. The namespace is read
from the configuration. Retrieved run metadata and results are stored beneath
the configuration file's parent directory:

```bash
python3 scripts/reports.py retrieve \
  --config /path/to/run.yaml --kubeconfig /path/to/kubeconfig \
  --run-id <run-id>
```

For the latest Dynamo validation on `example-cluster`:

```bash
python3 scripts/reports.py retrieve \
  --config /path/to/dynamo-sim-run.yaml \
  --kubeconfig /path/to/kubeconfig \
  --run-id cleanup-dynamo-sim-c339f59
python3 scripts/reports.py retrieve \
  --config /path/to/dynamo-gpu-run.yaml \
  --kubeconfig /path/to/kubeconfig \
  --run-id metrics-dynamo-gpu-7528f98
```

Retrieval discovers the image, service account, volume group and original
coordinator node from cluster resources. It creates a temporary reader pod on
that node with a read-only PVC mount and no mounted API token, copies only the
selected run's metadata and timestamp directories, then deletes the reader.
The retained coordinator Jobs/pods and Bound PVC must still exist. Local `oc`
or `kubectl` and cluster permission to create/read/exec/delete reader pods are
required. Serving resources and the PVC are not changed.

For a configuration at `/path/to/experiment/run.yaml`, the local structure is:

```text
/path/to/experiment/results/<configuration>/<timestamp>/<scenario>/
/path/to/experiment/runs/<run-id>/
```

Every downloaded file is verified by size and SHA-256 before installation.
The reader pod first creates the retrieval archive on temporary pod storage.
The client then downloads it in bounded chunks and independently retries an
interrupted chunk. This handles transient proxy `unexpected EOF` failures
without restarting the complete transfer or installing incomplete data.
A `retrieval-manifest.json` in the local run artifact directory records source
Job/image/PVC, all file hashes and result directories missing from partial runs.
Repeated retrieval skips identical files. Different local files cause an error
before installation; choose a fresh destination to keep both versions. An active
or suspended coordinator is rejected to avoid copying files while they change.
Interrupted downloads use temporary local staging and clean up the reader in
`finally`; a pod deadline also bounds its lifetime if the client disconnects.
Retrieval preserves raw reports without regenerating them or declaring benchmark
success. Use the following refresh command when regeneration is intended.

## Refresh and compare

Refresh a current run directory:

```bash
python3 scripts/reports.py refresh \
  --results-dir results/llm-d-sim/default-short-output/<timestamp>
```

This writes artifact/request quality summaries, consolidated text tables,
scenario outcomes and `benchmark-dashboard.html` in place. The orchestrator
invokes the same implementation during execution and after partial failures.

Compare corresponding runs across backends, or default versus no-limits:

```bash
python3 scripts/reports.py compare \
  --left results/dynamo-sim/default-short-output/<timestamp> \
  --right results/llm-d-sim/default-short-output/<timestamp> \
  --left-label Dynamo --right-label llm-d \
  --output artifacts/comparison/short-output.html

python3 scripts/reports.py compare \
  --left results/llm-d-sim/default-short-output/<timestamp> \
  --right results/llm-d-sim/no-limits-short-output/<timestamp> \
  --left-label 'Default limits' --right-label 'No limits' \
  --output artifacts/comparison/limits.html
```

Inputs can also be paths to `consolidated-results.txt`. The shared parser joins
identical replica/concurrency/input-token/output-token coordinates. Unmatched
runs are counted, not paired with a different workload or concurrency. Failed
Jobs are excluded from charts; paired CSV exports retain their available metrics
and quality reasons. Completed runs with request/telemetry/artifact issues are
flagged. Percentage-change summaries use only clean pairs, including checks for
incomplete requests as well as errors. Existing source reports without outcome
markers are labeled `unrecorded` in exports and assessed from their request
summaries; no retired directory-layout fallback is maintained.

Each comparison produces HTML, `<name>.paired.csv` and `<name>.summary.json`.
Positive throughput changes mean higher throughput; negative latency changes
mean lower latency. Statistics from sharded runs retain the consolidation rules:
throughput is summed, while latency percentiles are averages of shard statistics,
not pooled request percentiles.

For shareable PNG/SVG/PDF plots, install the optional dependency and add `--plots`:

```bash
python3 -m pip install -r requirements-reporting.txt
python3 scripts/reports.py compare --left /path/run-a --right /path/run-b \
  --output artifacts/comparison/report.html --plots
```

Plots discover replica and concurrency values from matching runs. They show
throughput, median TTFT and median ITL, with red crosses for quality issues.
The runtime image generates the interactive reports without matplotlib.
Historical generated reports/data remain available; frozen-snapshot builders,
fixed-matrix exporters and separate consolidation/dashboard commands were removed.

## Resource metric availability

Successful empty Prometheus results are not telemetry failures. Raw series keep
their original gaps; `telemetry-availability.json` identifies absent metric
families. Resource CSVs use empty cells for absent CPU/memory samples, and
dashboards use JSON nulls, chart gaps and N/A summaries. Available values remain
usable; absent values are never replaced with zero. Query/API failures still
produce failed telemetry outcomes and comparison quality flags. An empty resource
CSV can have only its header when neither metric has samples.
