"""Bounded whole-experiment attempts; canonical results contain only the last attempt."""

import json
import time

from .benchmark_helpers import record_timing_event
from .config import benchmark_duration


class ExperimentFailed(RuntimeError):
    """An experiment exhausted its budget; the sweep may continue safely."""


def attempt_summary(scenario):
    """Expose retry history without replacing the final benchmark outcome."""
    journal = scenario.parent / ".attempts" / scenario.name / "attempts.json"
    if not journal.exists():
        # Older results do not provide enough evidence to infer retry history.
        return {"attempt_count": None, "retried": None, "first_failure_reason": ""}
    attempts = json.loads(journal.read_text())
    return {
        "attempt_count": len(attempts),
        "retried": len(attempts) > 1,
        "first_failure_reason": next(
            (attempt.get("error", "") for attempt in attempts
             if attempt.get("outcome") in ("failed", "interrupted")),
            "",
        ),
    }


def successful(scenario):
    def read(name):
        path = scenario / name
        return path.read_text().strip() if path.exists() else "missing"

    try:
        route = json.loads((scenario / "route-validation.json").read_text())
        return (
            read("outcome.txt") == "complete"
            and read("artifact-outcome.txt") == "complete"
            and read("telemetry-outcome.txt") in ("complete", "disabled")
            and not route.get("failed", False)
        )
    except (OSError, ValueError):
        return False


def run_experiment(ctx, hooks, stage, results, name, profile, scenario_name):
    from .engine import atomic_json

    scenario = results / scenario_name
    history = results / ".attempts" / scenario_name
    history.mkdir(parents=True, exist_ok=True)
    journal = history / "attempts.json"
    attempts = json.loads(journal.read_text()) if journal.exists() else []
    timing = history / "timings.json"
    if not attempts:
        record_timing_event(timing, "experiment_pipeline", "started")
    elif successful(scenario) and attempts[-1]["outcome"] == "complete":
        return
    elif attempts[-1]["outcome"] == "running":
        attempts[-1].update(
            outcome="interrupted",
            error="Coordinator interrupted before attempt completion",
        )
        atomic_json(journal, attempts)

    last_error = attempts[-1].get("error", "unknown failure") if attempts else "unknown failure"
    for number in range(len(attempts) + 1, 3):
        if list(results.glob("cleanup-failed-*")):
            record_timing_event(timing, "experiment_pipeline", "failed")
            raise RuntimeError("Previous attempt cleanup failed; refusing overlapping load")
        ctx.assert_idle()
        if scenario.exists():
            scenario.rename(history / f"attempt-{number - 1}")
        scenario.mkdir(parents=True)
        duration = benchmark_duration(ctx.config, name)
        attempt = {
            "attempt": number,
            "benchmark_duration_seconds": duration,
            "benchmark_timeout_seconds": duration * (2 if number == 1 else 4),
            "started_at": time.time(),
            "outcome": "running",
        }
        attempts.append(attempt)
        atomic_json(journal, attempts)
        ctx.update(attempt=number, active_scenario=scenario_name)
        # Persist before starting so interruption/resume cannot grant extra attempts.
        try:
            hooks.profile(ctx, name, profile)
            ctx.execute_jobs(
                stage, results,
                [*hooks.job_arguments(ctx), "--job-timeout-seconds",
                 str(attempt["benchmark_timeout_seconds"])],
            )
            hooks.validate(ctx, profile, scenario / "restored-route-validation.json")
            restored = json.loads((scenario / "restored-route-validation.json").read_text())
            if restored.get("failed", False):
                raise RuntimeError("Restored route validation failed")
            if not successful(scenario):
                raise RuntimeError(
                    "Missing/failed benchmark, artifact, route or telemetry outcomes: "
                    + scenario_name
                )
            from .engine import load_script
            load_script("reports").refresh(results)
            report = json.loads((results / "report-status.json").read_text())
            if report.get("status") != "generated" or not (
                results / "benchmark-dashboard.html"
            ).is_file():
                raise RuntimeError("Benchmark report was not generated")
            attempt["outcome"] = "complete"
        except Exception as error:
            last_error = error
            attempt.update(outcome="failed", error=str(error))
            print(
                f"Experiment {scenario_name}, attempt {number}/2 failed: {error}",
                flush=True,
            )
        finally:
            attempt["completed_at"] = time.time()
            attempt["duration_seconds"] = attempt["completed_at"] - attempt["started_at"]
            atomic_json(journal, attempts)
            atomic_json(scenario / "attempt.json", attempt)
        if attempt["outcome"] == "complete":
            record_timing_event(timing, "experiment_pipeline", "completed")
            return
    record_timing_event(timing, "experiment_pipeline", "failed")
    if list(results.glob("cleanup-failed-*")):
        raise RuntimeError("Previous attempt cleanup failed; refusing overlapping load")
    ctx.assert_idle()
    raise ExperimentFailed(
        f"Experiment {scenario_name} exhausted its retry budget "
        f"(initial attempt + one retry): {last_error}"
    )
