"""The single sweep lifecycle and internal benchmark Job executor."""

import csv
import json
import os
import subprocess
import sys
import time
import yaml
from .result_paths import initialize_layout, result_path
from .helpers import experiments
from .config import load_script, profile_variants, sweep_variants
from .result_artifacts import require_rwx
from .experiment_retry import ExperimentFailed, attempt_summary, run_experiment

from . import ROOT


def atomic_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


class Context:
    def __init__(self, config, directory, resume=False):
        self.config, self.directory, self.resume = config, directory, resume
        self.status = {"backend": config["backend"]}

    def update(self, **fields):
        self.status.update(fields, updated_at=time.time())
        atomic_json(self.directory / "status.json", self.status)
        atomic_json(self.directory / "orchestrator-status.json", self.status)

    def command(self, argv, *, capture=False, input=None, check=True):
        argv = list(map(str, argv))
        child_environment = {
            **os.environ,
            "PYTHONPATH": str(ROOT / "scripts")
            + os.pathsep
            + os.environ.get("PYTHONPATH", ""),
        }
        if argv[0] in ("oc", "kubectl") and not any(
            a.startswith("--request-timeout") for a in argv
        ):
            argv.insert(
                1,
                "--request-timeout=0"
                if "rollout" in argv or "wait" in argv
                else "--request-timeout=30s",
            )
        if argv[0] == "bash" and not capture and input is None:
            with subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=child_environment,
            ) as process:
                for line in process.stdout:
                    print(line, end="", flush=True)
                code = process.wait()
                if code and check:
                    raise subprocess.CalledProcessError(code, argv)
                return code
        attempts = (
            self.config.get("api_retry_attempts", 5)
            if argv[0] in ("oc", "kubectl")
            else 1
        )
        # Kubernetes mutations here are idempotent apply/patch/scale. Job creation
        # and polling are handled by the executor with run-specific identities.
        for attempt in range(attempts):
            print("+", " ".join(argv), flush=True)
            process = subprocess.run(
                argv,
                input=input,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_environment,
            )
            if process.returncode == 0:
                if process.stderr:
                    print(process.stderr, end="", flush=True)
                if not capture and process.stdout:
                    print(process.stdout, end="", flush=True)
                return process.stdout if capture else 0
            transient = any(
                term in process.stderr.lower()
                for term in (
                    "timeout",
                    "timed out",
                    "connection refused",
                    "connection reset",
                    "connection lost",
                    "service unavailable",
                    "unexpected eof",
                    "no endpoints available",
                )
            )
            if transient and attempt + 1 < attempts:
                print(
                    f"API temporarily unavailable; retry {attempt + 1}/{attempts - 1}",
                    flush=True,
                )
                time.sleep(min(2**attempt, 16))
                continue
            if process.stdout:
                print(process.stdout, end="", flush=True)
            if process.stderr:
                print(process.stderr, end="", flush=True)
            if check:
                raise subprocess.CalledProcessError(
                    process.returncode,
                    argv,
                    output=process.stdout,
                    stderr=process.stderr,
                )
            return process.stdout if capture else process.returncode

    def kube(self, *argv, **kwargs):
        return self.command(
            ["kubectl", "-n", self.config["namespace"], *argv], **kwargs
        )

    def apply(self, objects):
        self.kube(
            "apply",
            "-f",
            "-",
            input=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}),
        )

    def snapshot(self, name):
        resources = "deployments,pods,services,configmaps,events,jobs"
        if self.config["backend"].startswith("llm-d-"):
            resources += ",gateways,httproutes,inferencepools"
        else:
            resources += ",dynamographdeployments"
        (self.directory / f"{name}.yaml").write_text(
            self.kube("get", resources, "-o", "yaml", capture=True)
        )

    def checkpoint(self, name, value):
        path = self.directory / name
        if self.resume:
            if not path.exists():
                raise ValueError(f"Current backend checkpoint required: {name}")
            if json.loads(path.read_text()) != value:
                raise ValueError(f"Resume changed backend checkpoint: {name}")
        else:
            atomic_json(path, value)

    def preflight(self):
        self.kube("get", "namespace", self.config["namespace"])
        required = [
            ("create", "jobs"),
            ("patch", "jobs"),
            ("delete", "jobs"),
            ("patch", "deployments"),
            ("create", "pods/exec"),
            ("get", "pods/log"),
        ]
        if self.config["backend"].startswith("dynamo-"):
            required.append(("patch", "dynamographdeployments.nvidia.com"))
        else:
            required.extend(
                [
                    ("patch", "gateways.gateway.networking.k8s.io"),
                    ("patch", "inferencepools.inference.networking.k8s.io"),
                ]
            )
        for verb, resource in required:
            if (
                self.kube("auth", "can-i", verb, resource, capture=True).strip()
                != "yes"
            ):
                raise RuntimeError(f"Service account cannot {verb} {resource}")
        volume = ROOT / "results" / self.config["namespace"]
        if not os.environ.get("RESULTS_PVC") or not volume.is_dir():
            raise RuntimeError("Mounted results PVC is required for orchestration")
        claim = os.environ["RESULTS_PVC"]
        pvc = json.loads(self.kube("get", "persistentvolumeclaim", claim, "-o", "json", capture=True))
        require_rwx(pvc, f"{self.config['namespace']}/{claim}")
        probe = volume / ".orchestrator-preflight"
        try:
            probe.write_text("storage check")
            if probe.read_text() != "storage check":
                raise RuntimeError("Results storage verification failed")
        finally:
            probe.unlink(missing_ok=True)

    def assert_idle(self):
        jobs = json.loads(
            self.kube("get", "jobs", "-l", "app=sim-sweep", "-o", "json", capture=True)
        )["items"]
        if any(
            not any(
                c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                for c in job.get("status", {}).get("conditions", [])
            )
            for job in jobs
        ):
            raise RuntimeError(
                "Existing benchmark Jobs are active; refusing overlapping load"
            )

    def monitoring(self, queries):
        prom = load_script("telemetry")
        checks = {}
        pending = dict(queries)
        deadline = time.monotonic() + 120
        while pending:
            for name, query in list(pending.items()):
                data = prom.api_request(
                    os.environ["PROMETHEUS_URL"], "query", {"query": query}, False
                )
                checks[name] = {**data, "availability": "available" if data.get("result") else "not_available"}
                if data.get("result"):
                    del pending[name]
            atomic_json(self.directory / "monitoring-preflight.json", checks)
            if not pending or time.monotonic() >= deadline:
                break
            print("Waiting for Prometheus samples: " + ", ".join(pending), flush=True)
            time.sleep(min(10, max(0, deadline - time.monotonic())))
        if pending:
            print("Prometheus samples not available; continuing: " + ", ".join(pending), flush=True)

    def execute_jobs(self, stage, results, arguments):
        os.environ["GUIDELLM_ALLOW_WORKER_COLOCATION"] = str(
            self.config.get("guidellm_allow_worker_colocation", False)
            and self.config["backend"] in ("llm-d-sim", "dynamo-sim")
        ).lower()
        os.environ["GUIDELLM_EXCLUDE_NODES"] = json.dumps(self.config.get("guidellm_exclude_nodes", []))
        os.environ["SIM_RESULTS_TIMESTAMP"] = results.name
        os.environ["CALIBRATED_STATUS_FILE"] = str(self.directory / "status.json")
        self.command(
            [
                "bash",
                ROOT / "scripts/sweep/benchmark_jobs.sh",
                "--experiments-dir",
                stage,
                "--name",
                results.parent.name,
                "--namespace",
                self.config["namespace"],
                "--model-name",
                self.config.get("model", "Qwen/Qwen3-0.6B"),
                "--dynamo-graph-deployment",
                self.config["release"],
                "--job-timeout-seconds",
                self.config.get("job_timeout_seconds", 1800),
                "--rollout-timeout-seconds",
                self.config.get("rollout_timeout_seconds", 600),
                *arguments,
            ]
        )


def collect_outcomes(ctx, matrix, paths):
    rows = []
    for (variant, name), results in paths.items():
        profile = matrix[name][0]
        for replica in ctx.config["replicas"]:
            for concurrency in ctx.config["concurrencies"]:
                scenario = (
                    results
                    / f"{replica}r-{concurrency}c-{profile['input_tokens']}it-{profile['output_tokens']}ot"
                )
                read = lambda name: (
                    (scenario / name).read_text().strip()
                    if (scenario / name).exists()
                    else "missing"
                )
                route = scenario / "route-validation.json"
                valid = route.exists() and not json.loads(route.read_text()).get(
                    "failed", False
                )
                rows.append(
                    {
                        "variant": variant,
                        "profile": name,
                        "scenario": scenario.name,
                        **attempt_summary(scenario),
                        "job_outcome": read("outcome.txt"),
                        "artifact_outcome": read("artifact-outcome.txt"),
                        "telemetry_outcome": read("telemetry-outcome.txt"),
                        "route_validated": valid,
                        "results": str(scenario),
                    }
                )
    atomic_json(ctx.directory / "scenario-outcomes.json", rows)
    with (ctx.directory / "scenario-outcomes.csv").open("w", newline="") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=[
                "variant",
                "profile",
                "scenario",
                "attempt_count",
                "retried",
                "first_failure_reason",
                "job_outcome",
                "artifact_outcome",
                "telemetry_outcome",
                "route_validated",
                "results",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)
    return rows


def execute(ctx, hooks):
    paths, matrix = {}, {}
    failed_experiments = []
    try:
        ctx.update(phase="preparing")
        ctx.preflight()
        ctx.assert_idle()
        initialize_layout(ctx.directory, resume=ctx.resume)
        # A failed first initialization can resume without pretending its backend
        # checkpoints are complete. Once prepared, backend pins are mandatory.
        prepared = ctx.directory / "backend-prepared.json"
        resuming = ctx.resume
        ctx.resume = resuming and prepared.exists()
        try:
            hooks.prepare(ctx)
        finally:
            ctx.resume = resuming
        atomic_json(prepared, {"backend": ctx.config["backend"]})
        matrix = experiments(ctx.config)
        monitoring_enabled = os.environ.get(
            "MONITORING_ENABLED",
            str(ctx.config.get("monitoring_enabled", True)),
        ).lower() == "true"
        if monitoring_enabled:
            hooks.monitoring(ctx)
        os.environ.update(
            SWEEP_BACKEND=ctx.config["backend"],
            SKIP_RECORDED_SCENARIOS=str(ctx.resume).lower(),
            API_RETRY_ATTEMPTS=str(ctx.config.get("api_retry_attempts", 5)),
            MONITORING_ENABLED=str(monitoring_enabled).lower(),
        )
        for variant in sweep_variants(ctx.config):
            hooks.variant(ctx, variant)
            for name, (profile, rows) in matrix.items():
                if variant not in profile_variants(ctx.config, name):
                    continue
                results = result_path(
                    ROOT, ctx.config["namespace"], ctx.directory, variant, name
                )
                paths[(variant, name)] = results
                done = ctx.directory / f"{variant}-{name}-complete.json"
                if ctx.resume and done.exists():
                    recorded = collect_outcomes(
                        ctx, {name: matrix[name]}, {(variant, name): results}
                    )
                    if len(recorded) == len(rows) and all(
                        r["job_outcome"] == "complete"
                        and r["artifact_outcome"] == "complete"
                        and r["telemetry_outcome"] in ("complete", "disabled")
                        and r["route_validated"]
                        for r in recorded
                    ):
                        continue
                ctx.update(phase="running", variant=variant, profile=name)
                ctx.snapshot(f"{variant}-{name}-deployment")
                profile_failed = False
                try:
                    for filename, obj in rows:
                        stage = ctx.directory / "experiments" / f"{variant}-{name}" / filename.removesuffix(".yaml")
                        stage.mkdir(parents=True, exist_ok=True)
                        (stage / filename).write_text(yaml.safe_dump(obj))
                        scale = obj["spec"]["overrides"]["scale"]["replicas"]
                        concurrency = obj["spec"]["load_generation"]["total_concurrency"]
                        scenario_name = f"{scale}r-{concurrency}c-{profile['input_tokens']}it-{profile['output_tokens']}ot"
                        try:
                            run_experiment(ctx, hooks, stage, results, name, profile, scenario_name)
                        except ExperimentFailed as error:
                            profile_failed = True
                            failed_experiments.append(f"{variant}/{name}: {error}")
                            print(f"{error}; continuing to the next experiment", flush=True)
                            try:
                                load_script("reports").refresh(results)
                            except Exception as report_error:
                                print(f"Partial report refresh failed: {report_error}", flush=True)
                finally:
                    # Keep the original benchmark error if report refresh also fails.
                    benchmark_failed = sys.exc_info()[0] is not None
                    collect_outcomes(ctx, matrix, paths)
                    if results.exists() and benchmark_failed:
                        try:
                            load_script("reports").refresh(results)
                        except Exception as error:
                            print(f"Partial report refresh failed: {error}", flush=True)
                if not profile_failed:
                    atomic_json(done, {"results": str(results)})
        for name in matrix:
            if set(profile_variants(ctx.config, name)) == {"default", "no-limits"}:
                ctx.command(
                    [
                        sys.executable,
                        ROOT / "scripts/reports.py",
                        "compare",
                        "--left",
                        paths[("default", name)] / "consolidated-results.txt",
                        "--right",
                        paths[("no-limits", name)] / "consolidated-results.txt",
                        "--left-label",
                        f"{ctx.config['backend']} default",
                        "--right-label",
                        f"{ctx.config['backend']} no limits",
                        "--output",
                        ctx.directory / f"{name}-resource-comparison.html",
                    ]
                )
        outcomes = collect_outcomes(ctx, matrix, paths)
        expected = sum(
            len(rows) * len(profile_variants(ctx.config, name))
            for name, (_, rows) in matrix.items()
        )
        if failed_experiments:
            raise RuntimeError(
                "Sweep finished with exhausted experiments: " + ", ".join(failed_experiments)
            )
        if len(outcomes) != expected or any(
            r["job_outcome"] != "complete"
            or r["artifact_outcome"] != "complete"
            or r["telemetry_outcome"] not in ("complete", "disabled")
            or not r["route_validated"]
            for r in outcomes
        ):
            raise RuntimeError("Missing/failed benchmark, artifact, route or telemetry outcomes")
        ctx.update(phase="complete", active_scenario=None)
    except BaseException as error:
        ctx.update(phase="failed", error=str(error))
        try:
            ctx.snapshot("failure")
        except Exception:
            pass
        raise
