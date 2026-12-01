# Script cleanup: orchestrator-only workflow

Updated: 2026-10-07. Historical data and generated reports remain. Retired
scripting interfaces, generators and result layouts are not maintained.

## Maintained command interfaces

| Command | Purpose |
|---|---|
| `scripts/verify-serving.py` | Read-only validation of an existing serving deployment using the runtime config |
| `scripts/sweep-orchestrator.py prepare` | Build/push the orchestrator image and render its suspended Kubernetes Job, config, PVC and RBAC bundle |
| `scripts/sweep-orchestrator.py deploy` | Apply a generated bundle while leaving its orchestrator Job suspended |
| `scripts/sweep-orchestrator.py start` | Start the suspended Job from a deployed orchestrator bundle |
| `scripts/sweep-orchestrator.py logs` | Stream logs from the deployed orchestrator Job |
| `scripts/sweep-orchestrator.py status` | Report benchmark state and show logs for failed Jobs |
| `scripts/sweep-orchestrator.py stop` | Suspend the Job from a deployed orchestrator bundle |
| `scripts/sweep-orchestrator.py undeploy` | Delete every resource defined by a generated orchestrator bundle |
| `scripts/run-sweep.py` | Run/resume/status/preview and container startup |
| `scripts/reports.py` | Current-format retrieval, refresh, comparison and optional static plot export |

`run-sweep.py` reads CLI arguments or `SWEEP_CONFIG`, `SWEEP_RUN_DIR` and
`SWEEP_RESUME` directly. The separate environment-entrypoint wrapper is gone.
There are no compatibility wrappers for retired commands.

## Removed in this cleanup

- `generate-phase1-configs.py`: unused planned-workload generator.
- `generate-connection-tests.py`: duplicate matrix generation; the orchestrator
  already generates the selected manifests from runtime config and profiles.
  Committed configs remain as historical configuration data.
- `plot-matched-sim-results.py`: frozen-snapshot interface and fixed matrix.
- `compare-sim-resource-limits.py`: hardcoded simulator paths/matrices and
  independent quality rules.
- Untracked `build-sim-unified-report.py`: historical-only report builder.
  Its generated report was preserved.
- `sweep-entrypoint.py`: startup configuration merged into the canonical runner.
- Independent refresh, consolidation, dashboard and comparison command parsers:
  replaced by the one reporting CLI and internal implementation modules.
- Separate collection and resource-sampling shell scripts: their functions now
  belong to the single internal Job executor.

This follows the earlier removal of standalone backend runners, plugin runner,
background/PID workflows, thin preparation wrappers, duplicate preflight and
retired-layout resume branches.

## Internal implementation

`scripts/sweep/` is the maintained internal package, not another set of public
execution commands. It holds the common engine, config/matrix/authentication,
backend serving/capacity hooks, validators and telemetry queries.
`sweep/benchmark_jobs.sh` owns GuideLLM Jobs and collection.

The `reports.py retrieve` subcommand copies one completed/failed run from its
PVC through a temporary read-only reader, storing `runs/` and `results/` beneath
the configuration file's parent directory and verifying checksums. It is an
internal implementation in `sweep/retrieval.py`, not a new public script or
standalone runner.

Reporting has one shared parser/metric-record implementation in `report_data.py`.
The consolidation, dashboard and comparison rendering modules are called by
`reports.py` and the engine. Current cross-backend and default/no-limits comparison
capabilities remain, including dynamically discovered paired plots and CSV/JSON
exports. Clean statistics consistently exclude request errors/incomplete requests,
failed Jobs, failed telemetry and missing recorded artifacts. See
[reporting instructions](sweep-reporting.md).

GPU capacity and serving validation still require different logic; moving them
into the package does not remove those checks or claim fewer
backends. Raw data, committed workload configs and generated historical reports
were not deleted or rewritten.

## Verification

Unit coverage includes config/Job previews, runtime packaging, lifecycle/resume,
API retries, remote-command flags, report refresh, failed/incomplete/missing-artifact
pair eligibility, unmatched coordinates, duplicate rows and static exports.
The rebuilt image is checked as non-root for all four backend configs and report
refresh/comparison using current-format fixtures.

Cluster-specific validation records are not included in this public snapshot.
