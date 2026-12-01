#!/usr/bin/env python3
"""Refresh common simulator reports and separate Job/request/artifact outcomes."""

import csv
import json
import os

from . import consolidate as con, dashboard
from .report_data import build_records, parse_report_tables
from .experiment_retry import attempt_summary


def refresh(directory):
    if os.environ.get("SWEEP_BACKEND"):
        metadata = {
            "backend": os.environ["SWEEP_BACKEND"],
            "configuration": directory.parent.name,
            "timestamp": directory.name,
        }
        path = directory / "run-metadata.json"
        if path.exists() and json.loads(path.read_text()) != metadata:
            raise ValueError("Result directory belongs to a different backend or run")
        atomic_json(path, metadata)
    rows = []
    for outcome in sorted(directory.glob("*r-*c-*it-*ot/outcome.txt")):
        scenario = outcome.parent
        jobs_file = scenario / "jobs-and-pods.json"
        jobs = (
            [
                x
                for x in json.loads(jobs_file.read_text()).get("items", [])
                if x["kind"] == "Job"
            ]
            if jobs_file.exists()
            else []
        )
        logs = list(scenario.glob("*.log"))
        errors = 0
        summaries = 0
        for log in logs:
            row = con.extract_table_row(
                log.read_text(errors="replace"), "Run Summary Info", 12
            )
            if row:
                summaries += 1
                errors += sum(float(row[i]) for i in [7, 8, 10, 11])
        raw = [scenario / (x["metadata"]["name"] + ".json") for x in jobs]
        missing = [p.name for p in raw if not p.exists() or not p.stat().st_size]
        log_missing = [
            x["metadata"]["name"]
            for x in jobs
            if not any(
                p.name.startswith(x["metadata"]["name"] + "-") and p.stat().st_size
                for p in logs
            )
        ]
        request_status = (
            "errors"
            if errors
            else (
                "no-summary"
                if summaries != len(jobs) or not jobs
                else "no-errors-in-summary"
            )
        )
        artifact = {
            "expected_jobs": len(jobs),
            "nonempty_logs": sum(p.stat().st_size > 0 for p in logs),
            "missing_job_logs": log_missing,
            "missing_raw_json": missing,
            "request_status": request_status,
            "error_or_incomplete_tokens": errors,
        }
        collection = scenario / "result-artifacts.json"
        if collection.exists():
            collected = json.loads(collection.read_text())
            artifact["artifact_outcome"] = collected["status"]
            artifact["artifact_errors"] = [entry for entry in collected["jobs"] if entry["status"] != "complete"]
            artifact["missing_metrics_json"] = missing
            artifact["missing_raw_json"] = [
                entry["raw"] for entry in collected["jobs"]
                if not (scenario / entry["raw"]).is_file() or not (scenario / entry["raw"]).stat().st_size
            ]
        atomic_json(scenario / "artifact-status.json", artifact)
        telemetry = scenario / "telemetry-outcome.txt"
        rows.append(
            {
                "scenario": scenario.name,
                **attempt_summary(scenario),
                "job_outcome": outcome.read_text().strip(),
                "request_status": request_status,
                "artifact_outcome": artifact.get("artifact_outcome", "unrecorded"),
                "error_or_incomplete_tokens": errors,
                "telemetry_outcome": telemetry.read_text().strip()
                if telemetry.exists()
                else "missing",
                "missing_raw_json": len(artifact["missing_raw_json"]),
                "missing_metrics_json": len(artifact.get("missing_metrics_json", [])),
                "missing_logs": len(log_missing),
            }
        )
    with (directory / ".scenario-outcomes.tmp").open("w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "scenario",
                "attempt_count",
                "retried",
                "first_failure_reason",
                "job_outcome",
                "request_status",
                "artifact_outcome",
                "error_or_incomplete_tokens",
                "telemetry_outcome",
                "missing_raw_json",
                "missing_metrics_json",
                "missing_logs",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)
    (directory / ".scenario-outcomes.tmp").replace(directory / "scenario-outcomes.csv")
    temporary = directory / ".consolidated-results.tmp"
    html = directory / ".benchmark-dashboard.tmp"
    try:
        log_count, warnings, failures = con.consolidate(directory, temporary)
        records = build_records(parse_report_tables(temporary), directory.parent.name)
        samples, resource_warnings = dashboard.parse_resource_samples(
            temporary, records
        )
        resource_data = dashboard.build_resource_data(
            samples, records, resource_warnings
        )
        dashboard.generate_html(
            records, resource_data, directory / "consolidated-results.txt", html
        )
        temporary.replace(directory / "consolidated-results.txt")
        html.replace(directory / "benchmark-dashboard.html")
        atomic_json(
            directory / "report-status.json",
            {
                "status": "generated",
                "records": len(records),
                "logs": log_count,
                "warnings": warnings,
                "failure_markers": failures,
            },
        )
    except ValueError as error:
        # The first scenario may time out before producing any metric tables.
        atomic_json(
            directory / "report-status.json",
            {
                "status": "no-comparable-results",
                "reason": str(error),
                "recorded_scenarios": len(rows),
            },
        )
    finally:
        temporary.unlink(missing_ok=True)
        html.unlink(missing_ok=True)


def atomic_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def report_path(path):
    return path / "consolidated-results.txt" if path.is_dir() else path


def comparison_records(path, platform):
    from .comparison import build_records

    records = build_records(path, platform)
    for record in records:
        scenario = path.parent / record["test"]
        outcome = scenario / "outcome.txt"
        record["job_outcome"] = (
            outcome.read_text().strip() if outcome.exists() else "unrecorded"
        )
        errors = sum(
            float(record["run_summary"][column])
            for column in (
                "Input errors",
                "Output errors",
                "Input incomplete",
                "Output incomplete",
            )
        )
        record["error_or_incomplete_tokens"] = errors
        reasons = []
        if errors:
            reasons.append("request-errors-or-incomplete")
        if record["job_outcome"] not in ("complete", "unrecorded"):
            reasons.append("job-not-complete")
        telemetry = scenario / "telemetry-outcome.txt"
        if telemetry.exists() and telemetry.read_text().strip() not in (
            "complete",
            "disabled",
        ):
            reasons.append("telemetry-not-complete")
        artifact = scenario / "artifact-status.json"
        if artifact.exists():
            status = json.loads(artifact.read_text())
            if status.get("missing_raw_json") or status.get("missing_metrics_json") or status.get("missing_job_logs"):
                reasons.append("missing-artifacts")
            if status.get("artifact_outcome", "complete") != "complete":
                reasons.append("invalid-artifacts")
        record["quality_reasons"] = reasons
    return records


def compare_results(
    left, right, output, left_label="Dynamo", right_label="LLM-D", plots=False
):
    """Compare current reports, pairing identical replica/concurrency/token coordinates."""
    import re
    import statistics
    from . import comparison
    from .report_data import METRICS

    if left_label == right_label or any(
        not re.fullmatch(r"[A-Za-z0-9 _-]{1,40}", label)
        for label in (left_label, right_label)
    ):
        raise ValueError(
            "Use distinct report labels containing letters, digits, spaces, underscores or hyphens"
        )
    left, right = report_path(left), report_path(right)
    records = {
        side: comparison_records(path, side)
        for side, path in [("DYNAMO", left), ("LLM-D", right)]
    }
    coordinate = lambda record: (
        record["replicas"],
        record["concurrency"],
        record["input_tokens"],
        record["output_tokens"],
    )
    indexed = {side: {coordinate(r): r for r in rows} for side, rows in records.items()}
    keys = sorted(set(indexed["DYNAMO"]) & set(indexed["LLM-D"]))
    pairs = []
    for key in keys:
        a, b = indexed["DYNAMO"][key], indexed["LLM-D"][key]
        pairs.append(
            {
                "coordinate": key,
                "left": a,
                "right": b,
                "clean": not a["quality_reasons"] and not b["quality_reasons"],
            }
        )
    # Partial/failed Jobs are retained in the export, but cannot appear as completed plotted runs.
    plotted = [
        r
        for pair in pairs
        if all(
            pair[s]["job_outcome"] in ("complete", "unrecorded")
            for s in ("left", "right")
        )
        for r in (pair["left"], pair["right"])
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    comparison.generate_html(plotted, left, right, output)
    summary = {
        "matched_pairs": len(pairs),
        "clean_pairs": sum(pair["clean"] for pair in pairs),
        "left_unmatched": len(records["DYNAMO"]) - len(pairs),
        "right_unmatched": len(records["LLM-D"]) - len(pairs),
        "left_label": left_label,
        "right_label": right_label,
        "median_right_change_percent": {},
    }
    for index, metric in enumerate(METRICS):
        ratios = [
            p["right"][f"metric_{index}"] / p["left"][f"metric_{index}"]
            for p in pairs
            if p["clean"] and p["left"][f"metric_{index}"] > 0
        ]
        summary["median_right_change_percent"][metric["title"]] = (
            (statistics.median(ratios) - 1) * 100 if ratios else None
        )
    note = f"<p>{summary['matched_pairs']} corresponding pairs; {summary['clean_pairs']} clean. Unmatched or failed Jobs are excluded from charts. Percentage summaries exclude request errors, incomplete requests, failed telemetry and missing artifacts. Sources without outcome markers are identified as unrecorded in the exports.</p>"
    document = output.read_text()
    document = document.replace("<body>", "<body>" + note, 1)
    labels = {
        "DYNAMOSIM": left_label,
        "LLM-D SIM": right_label,
        "DYNAMO": left_label,
        "Dynamo": left_label,
        "LLM-D": right_label,
    }
    document = re.sub(
        r"DYNAMOSIM|LLM-D SIM|DYNAMO|Dynamo|LLM-D",
        lambda match: labels[match.group()],
        document,
    )
    output.write_text(document)
    atomic_json(output.with_suffix(".summary.json"), summary)
    fields = [
        "scenario",
        "replicas",
        "concurrency",
        "input_tokens",
        "output_tokens",
        "left_outcome",
        "right_outcome",
        "clean_pair",
        "left_quality",
        "right_quality",
    ] + [f"{side}_{i}" for i in range(len(METRICS)) for side in ("left", "right")]
    with output.with_suffix(".paired.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for pair in pairs:
            a, b = pair["left"], pair["right"]
            row = {
                "scenario": a["test"],
                **{
                    k: a[k]
                    for k in (
                        "replicas",
                        "concurrency",
                        "input_tokens",
                        "output_tokens",
                    )
                },
                "left_outcome": a["job_outcome"],
                "right_outcome": b["job_outcome"],
                "clean_pair": pair["clean"],
                "left_quality": ",".join(a["quality_reasons"]),
                "right_quality": ",".join(b["quality_reasons"]),
            }
            row.update(
                {
                    f"{side}_{i}": pair[side][f"metric_{i}"]
                    for i in range(len(METRICS))
                    for side in ("left", "right")
                }
            )
            writer.writerow(row)
    if plots:
        export_plots(pairs, output, left_label, right_label)
    return summary


def export_plots(pairs, output, left_label, right_label):
    """Optional PNG/SVG/PDF export without fixed paths or replica/concurrency matrices."""
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/sweep-matplotlib")
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.backends.backend_pdf import PdfPages
    except ImportError as error:
        raise ValueError(
            "Static plots require matplotlib; install requirements-reporting.txt"
        ) from error
    from .report_data import METRICS

    indices = [
        next(i for i, m in enumerate(METRICS) if m["column"] == column)
        for column in ("Requests/s mean", "TTFT median (ms)", "ITL median (ms)")
    ]
    plotted = [
        p
        for p in pairs
        if all(
            p[s]["job_outcome"] in ("complete", "unrecorded") for s in ("left", "right")
        )
    ]
    with PdfPages(output.with_suffix(".pdf")) as pdf:
        for input_tokens, output_tokens in sorted(
            {tuple(p["coordinate"][2:]) for p in plotted}
        ):
            subset = [
                p
                for p in plotted
                if tuple(p["coordinate"][2:]) == (input_tokens, output_tokens)
            ]
            replicas = sorted({p["coordinate"][0] for p in subset})
            concurrencies = sorted({p["coordinate"][1] for p in subset})
            fig, axes = plt.subplots(
                3,
                len(replicas),
                figsize=(max(5, 5 * len(replicas)), 10),
                squeeze=False,
                layout="constrained",
            )
            for j, replica in enumerate(replicas):
                points = {
                    p["coordinate"][1]: p
                    for p in subset
                    if p["coordinate"][0] == replica
                }
                for k, index in enumerate(indices):
                    ax = axes[k, j]
                    for side, label, color in [
                        ("left", left_label, "#2764a5"),
                        ("right", right_label, "#d66b13"),
                    ]:
                        ax.plot(
                            concurrencies,
                            [
                                points[c][side][f"metric_{index}"]
                                if c in points
                                else float("nan")
                                for c in concurrencies
                            ],
                            "o-",
                            color=color,
                            label=label,
                        )
                        dirty = [
                            c for c, p in points.items() if p[side]["quality_reasons"]
                        ]
                        ax.scatter(
                            dirty,
                            [points[c][side][f"metric_{index}"] for c in dirty],
                            marker="x",
                            color="#b01932",
                            s=80,
                        )
                    ax.set_xscale("log", base=2)
                    ax.set_xticks(concurrencies, labels=[str(c) for c in concurrencies])
                    ax.grid(alpha=0.2)
                    ax.set_ylabel(METRICS[index]["title"])
                    ax.set_title(f"{replica} replicas")
                    if k == 2:
                        ax.set_xlabel("Configured concurrency")
            axes[0, 0].legend()
            fig.suptitle(
                f"{input_tokens} input / {output_tokens} output tokens; red crosses mark quality issues"
            )
            stem = output.with_suffix("").with_name(
                output.stem + f"-{input_tokens}it-{output_tokens}ot"
            )
            for extension in ("png", "svg"):
                fig.savefig(str(stem) + "." + extension, dpi=160)
            pdf.savefig(fig)
            plt.close(fig)
