"""Validate completed GuideLLM artifacts on shared storage and derive metrics."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import time


def require_rwx(pvc, claim):
    """Reject incompatible claims without attempting an immutable PVC update."""
    if "ReadWriteMany" not in pvc.get("spec", {}).get("accessModes", []):
        raise ValueError(
            f"Results PVC {claim} must support ReadWriteMany (RWX). "
            "Keep the existing claim/data and set results_pvc to a new RWX results claim."
        )


def extract_metrics(raw, destination):
    """Parse one complete result once, preserving its original bytes."""
    with raw.open() as source:
        document = json.load(source)
    benchmarks = document.get("benchmarks") if isinstance(document, dict) else None
    if not isinstance(benchmarks, list) or not benchmarks:
        raise ValueError("GuideLLM result has no benchmark entry")
    metrics = benchmarks[0].get("metrics") if isinstance(benchmarks[0], dict) else None
    if not isinstance(metrics, dict) or "request_totals" not in metrics:
        raise ValueError("GuideLLM benchmark has no valid metrics object")
    if "benchmarks" in metrics:
        raise ValueError("GuideLLM metrics object contains a benchmark envelope")
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    try:
        with temporary.open("w") as output:
            json.dump(metrics, output, separators=(",", ":"))
            output.write("\n")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_json(path, document):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n")
    temporary.replace(path)


def pod_lifetimes(items, job_name):
    """Measure pod creation through GuideLLM termination, including startup."""
    timings = []
    for pod in items:
        if pod.get("kind") != "Pod":
            continue
        metadata = pod.get("metadata", {})
        labels = metadata.get("labels", {})
        if labels.get("batch.kubernetes.io/job-name", labels.get("job-name")) != job_name:
            continue
        created = metadata.get("creationTimestamp")
        finished = next((
            status.get("state", {}).get("terminated", {}).get("finishedAt")
            for status in pod.get("status", {}).get("containerStatuses", [])
            if status.get("name") == "guidellm"
        ), None)
        duration = None
        if created and finished:
            duration = round((datetime.fromisoformat(finished.replace("Z", "+00:00"))
                              - datetime.fromisoformat(created.replace("Z", "+00:00"))).total_seconds(), 3)
        timings.append({
            "pod": metadata["name"], "created_at": created,
            "finished_at": finished, "duration_seconds": duration,
        })
    return timings


def collect(scenario, jobs):
    """Collect only terminal Jobs; keep Job and artifact outcomes independent."""
    started = time.monotonic()
    records = []
    for job in jobs["items"]:
        if job.get("kind") != "Job":
            continue
        name = job["metadata"]["name"]
        conditions = job.get("status", {}).get("conditions", [])
        terminal = any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True" for c in conditions)
        raw = scenario / "raw" / f"{name}.json"
        destination = scenario / f"{name}.json"
        record = {"job": name, "raw": str(raw.relative_to(scenario)), "metrics": destination.name}
        record["pod_lifetimes"] = pod_lifetimes(jobs["items"], name)
        extraction_started = time.monotonic()
        try:
            if not terminal:
                raise ValueError("Job has not reached a terminal condition; result will not be read")
            if not raw.is_file() or not raw.stat().st_size:
                raise ValueError("GuideLLM raw result is missing or empty")
            extract_metrics(raw, destination)
            record.update(status="complete", raw_bytes=raw.stat().st_size, metrics_bytes=destination.stat().st_size)
        except (OSError, ValueError) as error:
            record.update(status="failed", error=str(error))
        record["duration_seconds"] = round(time.monotonic() - extraction_started, 3)
        records.append(record)
    status = "complete" if records and all(r["status"] == "complete" for r in records) else "failed"
    report = {
        "status": status,
        "duration_seconds": round(time.monotonic() - started, 3),
        "jobs": records,
    }
    atomic_json(scenario / "result-artifacts.json", report)
    outcome = scenario / "artifact-outcome.txt"
    temporary = outcome.with_suffix(".tmp")
    temporary.write_text(status + "\n")
    temporary.replace(outcome)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", type=Path)
    parser.add_argument("jobs", type=Path)
    args = parser.parse_args()
    report = collect(args.scenario, json.loads(args.jobs.read_text()))
    print(json.dumps(report))
    return 0 if report["status"] == "complete" else 1


if __name__ == "__main__":
    raise SystemExit(main())
