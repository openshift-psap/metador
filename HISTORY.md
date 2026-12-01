# Pre-publication commit history

This record preserves every commit reachable from the merged source main, including merge commits.
Source revision: `daba94384793f79c12c1687c99e92956fc17d423`.

Entries are oldest ancestry first; dates may overlap across branches. Internal cluster names
are replaced with example names. Message bodies, emails, and private merge-request references
are omitted. Original IDs are provenance references, not Git objects in this public repository.
Historical artifacts mentioned below may be excluded from the public snapshot.
The export contains committed merged-source files only, with publication scrubbing.

| Original commit | Date | Subject |
|---|---|---|
| `f6f2474` | 2026-08-03 | Initial commit: inferencepool scaling experiment configs and docs |
| `dc60c22` | 2026-08-03 | Add simulator connection testing configs for max concurrency sweeps |
| `183ef61` | 2026-08-06 | Add simulator connection testing section to README |
| `99ae993` | 2026-08-06 | Trim sim connection tests from 4 sweeps (66 configs) to 2 sweeps (20 configs) |
| `f8c6a08` | 2026-08-06 | Add sim sweep runner script and fix helmfile labels |
| `5a794da` | 2026-08-06 | Add Sweep A report with EPP and service LB baseline results |
| `a421c1c` | 2026-08-06 | Add high concurrency results (4096-16384c) to sweep A report |
| `f7ebd1b` | 2026-08-06 | Add EPP bottleneck isolation analysis to sweep A report |
| `5233294` | 2026-08-19 | Add OpenShift setup guide and upgrade to llm-d v0.8.1 |
| `6e1bb48` | 2026-08-19 | Add multi-EPP scaling research notes |
| `6fdf529` | 2026-08-20 | Add Sweep B results and fix sweep script for v0.8.1 |
| `170fd17` | 2026-08-20 | Add EPP plugin overhead research and experiment plan |
| `af94d83` | 2026-08-20 | Add remaining Sweep B results (8r-256c-short + long OOM log) |
| `2b30a0f` | 2026-08-21 | Complete Sweep B: add 8r-256c-long result (8/8 tests done) |
| `645c602` | 2026-08-21 | Add EPP plugin overhead test results and scaling analysis |
| `1cccfd2` | 2026-09-03 | PR contains following changes: |
| `e527291` | 2026-09-21 | Merge branch 'dynamo-manifests' into 'main' |
| `371fbf1` | 2026-09-21 | Use same compute resources for dynamo-sim containers as llm-d containers |
| `9db8ec7` | 2026-09-30 | Merge branch 'dynamo-prod' into 'main' |
| `1fc865f` | 2026-10-01 | Add calibrated simulator and real GPU sweeps on llm-d v0.10.0 |
| `0294db6` | 2026-10-02 | Merge branch 'gpu-runs' into 'main' |
| `253671c` | 2026-10-05 | Run calibrated simulator sweeps in Kubernetes and capture matched Dynamo comparisons |
| `404855c` | 2026-10-06 | Replace partial llm-d results with completed Dynamo-compatible runs and limits comparisons |
| `9b85a1d` | 2026-10-06 | Generate common Dynamo-style simulator results at runtime |
| `0991307` | 2026-10-06 | Merge branch 'llmd-sim-kube-orchestrator-status' into 'main' |
| `663058d` | 2026-10-06 | Qualify orchestrator base images for noninteractive Podman builds |
| `f4dc82f` | 2026-10-06 | Merge branch 'llmd-sim-kube-orchestrator-status' into 'main' |
| `f0f19a2` | 2026-10-06 | Run GPU sweeps through the persistent Kubernetes orchestrator |
| `015718e` | 2026-10-06 | Unify llm-d and Dynamo simulator and GPU sweep orchestration |
| `243d496` | 2026-10-06 | Document script redundancy and phased cleanup plan |
| `d2ceb12` | 2026-10-07 | Separate simulator and load-generator placement without hostname pins |
| `4fb77c9` | 2026-10-07 | Bound simulator smoke traffic and quote benchmark run labels |
| `a524c5c` | 2026-10-07 | Make Hugging Face token secrets explicitly optional for GPU runs |
| `165e5bb` | 2026-10-07 | Add config-driven bounded smoke mode for all four backends |
| `c840da5` | 2026-10-07 | Refresh script retirement review after shared smoke mode |
| `ac4523e` | 2026-10-07 | Remove redundant orchestrator compatibility wrappers |
| `ff36ebe` | 2026-10-07 | Plan cleanup around current shared results format only |
| `a8fa079` | 2026-10-07 | Consolidate four backends under one sweep lifecycle |
| `91ede6f` | 2026-10-07 | Keep API timeout flags outside remote commands and skip inactive logs |
| `1cee748` | 2026-10-07 | Document sequential four-backend smoke validation and coverage |
| `d11ab07` | 2026-10-07 | Record reproducible smoke configs and verified backend outcomes |
| `c339f59` | 2026-10-07 | Consolidate orchestrator scripts and shared reporting interfaces |
| `7528f98` | 2026-10-07 | Wait for fresh telemetry and preserve unavailable metric samples |
| `feb5f44` | 2026-10-07 | Document config-driven smoke preparation launch and reporting |
| `d8ed929` | 2026-10-07 | Retrieve verified run results through the shared reporting CLI |
| `d52a7a7` | 2026-10-07 | Archive retrieved Dynamo simulator and GPU smoke validation results |
| `22768df` | 2026-10-07 | Merge branch 'llmd-gpu-kube-orchestrator' into 'main' |
| `7bcf720` | 2026-10-05 | Add Gateway support to dynamo prod and simulator |
| `5edb2ad` | 2026-10-08 | Merge branch 'dynamo-updates' into 'main' |
| `8c0f9e4` | 2026-10-09 | feat: prepare example-cluster smoke configs with custom monitoring trust |
| `25c85ca` | 2026-10-09 | Merge branch 'feat/example-cluster-llmd-smoke-monitoring' into 'main' |
| `65b083b` | 2026-10-08 | Fix deployer verification check |
| `6086be5` | 2026-10-12 | Merge branch 'fixes' into 'main' |
| `7e3feeb` | 2026-10-08 | Rename dynamo-prod to dynamo-gpu and cleanup the README |
| `7487ee2` | 2026-10-12 | Merge branch 'fixes' into 'main' |
| `f5b9c97` | 2026-10-12 | Remove results directory |
| `731416d` | 2026-10-13 | Merge branch 'delete-results' into 'main' |
| `624554c` | 2026-10-12 | llm-d deployment restructuring and fixes. |
| `dd3d2e9` | 2026-10-13 | Merge branch 'llmd-fixes' into 'main' |
| `75af91e` | 2026-10-13 | Remove dependency on gpu-route-client pod for llm-d backend and use direct http probe |
| `ba8d2d7` | 2026-10-15 | Merge branch 'benchmark-fixes' into 'main' |
| `ce317fc` | 2026-10-16 | Write GuideLLM results directly to RWX storage |
| `1261a9b` | 2026-10-16 | Merge branch 'feat/rwx-guidellm-results' into 'main' |
| `d45236e` | 2026-10-17 | feat(sweep)!: retry time-based experiments as a whole |
| `f454097` | 2026-10-17 | feat(sweep): include retry history in outcome summaries |
| `6b5fba1` | 2026-10-21 | fix(sweep): retry twice and continue on exhaustion |
| `8f2544b` | 2026-11-07 | fix(sweep): harden Qwen campaign execution |
| `0c142c8` | 2026-11-08 | feat(sweep): enable shared-host Dynamo CPU tests |
| `daba943` | 2026-12-01 | Merge experiment-retry into main |
