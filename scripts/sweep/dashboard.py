#!/usr/bin/env python3
"""Generate an interactive HTML dashboard from consolidated benchmark results."""

from __future__ import annotations

import csv
import html
import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from .report_data import METRICS, FAILURE_TOTAL_COLUMNS

RUN_SUMMARY_COLUMNS = [
    "Strategy",
    "Start",
    "End",
    "Duration (s)",
    "Warmup (s)",
    "Cooldown (s)",
    "Input complete",
    "Input incomplete",
    "Input errors",
    "Output complete",
    "Output incomplete",
    "Output errors",
]
RESOURCE_COMPONENTS = ("epp", "decode")


def format_number(value: float) -> str:
    """Format a metric value consistently for dashboard tables."""
    return f"{value:,.1f}"


def percentile(values: list[float], percentile_value: float) -> float:
    """Return a linearly interpolated percentile for numeric values."""
    if not values:
        raise ValueError("Cannot calculate a percentile from an empty list")
    ordered = sorted(values)
    position = (len(ordered) - 1) * percentile_value
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def parse_resource_samples(
    report_path: Path, records: list[dict[str, object]]
) -> tuple[list[dict[str, object]], list[str]]:
    """Read per-test pod resource CSV files located beside benchmark logs."""
    required_columns = {
        "timestamp",
        "component",
        "pod",
        "cpu_millicores",
        "memory_mib",
    }
    samples: list[dict[str, object]] = []
    warnings: list[str] = []

    for record in records:
        test_name = str(record["test"])
        csv_path = report_path.parent / test_name / "pod-resource-usage.csv"
        if not csv_path.is_file():
            telemetry = csv_path.with_name("telemetry-outcome.txt")
            if telemetry.is_file() and telemetry.read_text().strip() == "disabled":
                continue
            warnings.append(f"{test_name}: pod-resource-usage.csv is missing")
            continue

        try:
            with csv_path.open(newline="", encoding="utf-8") as csv_file:
                reader = csv.DictReader(csv_file)
                columns = set(reader.fieldnames or [])
                if not required_columns.issubset(columns):
                    missing = ", ".join(sorted(required_columns - columns))
                    raise ValueError(f"missing columns: {missing}")

                file_samples: list[dict[str, object]] = []
                for line_number, row in enumerate(reader, start=2):
                    component = row["component"].strip().lower()
                    if component not in (*RESOURCE_COMPONENTS, "prefill"):
                        continue
                    try:
                        timestamp = datetime.fromisoformat(
                            row["timestamp"].strip().replace("Z", "+00:00")
                        )
                        cpu_millicores = float(row["cpu_millicores"]) if row["cpu_millicores"].strip() else None
                        memory_mib = float(row["memory_mib"]) if row["memory_mib"].strip() else None
                        if timestamp.tzinfo is None:
                            raise ValueError("timestamp must include a timezone")
                        if cpu_millicores is not None and (not math.isfinite(cpu_millicores) or cpu_millicores < 0):
                            raise ValueError(
                                "CPU usage must be a finite nonnegative number"
                            )
                        if memory_mib is not None and (not math.isfinite(memory_mib) or memory_mib < 0):
                            raise ValueError(
                                "memory usage must be a finite nonnegative number"
                            )
                    except ValueError as error:
                        raise ValueError(
                            f"invalid data at line {line_number}: {error}"
                        ) from error
                    file_samples.append(
                        {
                            "test": test_name,
                            "timestamp": timestamp,
                            "component": component,
                            "pod": row["pod"].strip(),
                            "cpu_millicores": cpu_millicores,
                            "memory_mib": memory_mib,
                        }
                    )
                if file_samples:
                    samples.extend(file_samples)
                else:
                    warnings.append(f"{test_name}: resource CSV has no pod samples")
        except (OSError, ValueError) as error:
            warnings.append(f"{test_name}: unable to use resource CSV ({error})")

    return samples, warnings


def build_resource_data(
    samples: list[dict[str, object]],
    records: list[dict[str, object]],
    warnings: list[str],
) -> dict[str, object]:
    """Aggregate pod samples for resource summaries and time-series charts."""
    record_by_test = {str(record["test"]): record for record in records}
    starts: dict[str, datetime] = {}
    grouped: dict[tuple[str, datetime, str], list[dict[str, object]]] = defaultdict(
        list
    )
    components_by_test: dict[str, set[str]] = defaultdict(set)

    for sample in samples:
        test_name = str(sample["test"])
        timestamp = sample["timestamp"]
        component = str(sample["component"])
        if not isinstance(timestamp, datetime):
            raise ValueError("Invalid resource timestamp")
        starts[test_name] = min(starts.get(test_name, timestamp), timestamp)
        grouped[(test_name, timestamp, component)].append(sample)
        components_by_test[test_name].add(component)

    points: list[dict[str, object]] = []
    for sample in sorted(
        samples,
        key=lambda row: (
            str(row["test"]),
            row["timestamp"],
            str(row["component"]),
            str(row["pod"]),
        ),
    ):
        test_name = str(sample["test"])
        timestamp = sample["timestamp"]
        if not isinstance(timestamp, datetime):
            raise ValueError("Invalid resource timestamp")
        points.append(
            {
                "test": test_name,
                "component": sample["component"],
                "pod": sample["pod"],
                "timestamp": timestamp.isoformat(),
                "elapsed_seconds": (timestamp - starts[test_name]).total_seconds(),
                "cpu_millicores": sample["cpu_millicores"],
                "memory_mib": sample["memory_mib"],
            }
        )

    aggregate_points: list[dict[str, object]] = []
    for (test_name, timestamp, component), pod_samples in sorted(
        grouped.items(), key=lambda item: item[0]
    ):
        cpu_values = [sample["cpu_millicores"] for sample in pod_samples]
        memory_values = [sample["memory_mib"] for sample in pod_samples]
        aggregate_points.append(
            {
                "test": test_name,
                "component": component,
                "timestamp": timestamp.isoformat(),
                "elapsed_seconds": (timestamp - starts[test_name]).total_seconds(),
                "cpu_millicores": sum(cpu_values) if all(v is not None for v in cpu_values) else None,
                "memory_mib": sum(memory_values) if all(v is not None for v in memory_values) else None,
                "pod_count": len(pod_samples),
            }
        )

    points_by_test_component: dict[tuple[str, str], list[dict[str, object]]] = (
        defaultdict(list)
    )
    for point in aggregate_points:
        points_by_test_component[(str(point["test"]), str(point["component"]))].append(
            point
        )

    summaries: list[dict[str, object]] = []
    for (test_name, component), component_points in sorted(
        points_by_test_component.items()
    ):
        record = record_by_test[test_name]
        cpu_values = [float(point["cpu_millicores"]) for point in component_points if point["cpu_millicores"] is not None]
        memory_values = [float(point["memory_mib"]) for point in component_points if point["memory_mib"] is not None]
        pod_counts = [float(point["pod_count"]) for point in component_points]
        summary = {
            "test": test_name,
            "configuration": record["configuration"],
            "replicas": record["replicas"],
            "concurrency": record["concurrency"],
            "input_tokens": record["input_tokens"],
            "output_tokens": record["output_tokens"],
            "component": component,
            "samples": len(component_points),
            "mean_pods": sum(pod_counts) / len(pod_counts),
            "cpu_mean": sum(cpu_values) / len(cpu_values) if cpu_values else None,
            "cpu_p95": percentile(cpu_values, 0.95) if cpu_values else None,
            "cpu_max": max(cpu_values) if cpu_values else None,
            "memory_mean": sum(memory_values) / len(memory_values) if memory_values else None,
            "memory_p95": percentile(memory_values, 0.95) if memory_values else None,
            "memory_max": max(memory_values) if memory_values else None,
        }
        summaries.append(summary)

    for record in records:
        test_name = str(record["test"])
        if test_name not in components_by_test:
            continue
        missing_components = set(RESOURCE_COMPONENTS) - components_by_test[test_name]
        if missing_components:
            warnings.append(
                f"{test_name}: no samples for {', '.join(sorted(missing_components))}"
            )

    return {
        "points": points,
        "summaries": summaries,
        "warnings": sorted(set(warnings)),
    }


def build_run_summary_table(records: list[dict[str, object]]) -> str:
    """Build a collapsible run summary table and highlight failed runs."""
    rows: list[str] = []
    has_any_failure = False

    for record in records:
        run_summary = record["run_summary"]
        if not isinstance(run_summary, dict):
            raise ValueError("Invalid Run Summary Info record")

        failed_columns: set[str] = set()
        for column in FAILURE_TOTAL_COLUMNS:
            try:
                if float(run_summary[column]) > 0:
                    failed_columns.add(column)
            except ValueError as error:
                raise ValueError(
                    f"Test '{record['test']}' has nonnumeric '{column}': "
                    f"{run_summary[column]}"
                ) from error
        has_failure = bool(failed_columns)
        has_any_failure = has_any_failure or has_failure

        cells = "".join(
            (
                '<td class="summary-failure-value">'
                f"{html.escape(run_summary[column])}</td>"
                if column in failed_columns
                else f"<td>{html.escape(run_summary[column])}</td>"
            )
            for column in RUN_SUMMARY_COLUMNS
        )
        rows.append(f"<tr><th>{html.escape(str(record['test']))}</th>{cells}</tr>")

    open_attribute = " open" if has_any_failure else ""
    state_text = (
        "Failure values detected — table expanded"
        if has_any_failure
        else "No failure values detected — click to expand"
    )
    return (
        f'<details class="summary-details"{open_attribute}>'
        f'<summary>{state_text}</summary><div class="table-scroll">'
        '<div class="table-metadata"><span class="failure-key">'
        "Nonzero incomplete and error totals are bold red</span></div>"
        '<table class="summary-table"><thead>'
        '<tr><th rowspan="2">Test</th><th rowspan="2">Strategy</th>'
        '<th rowspan="2">Start</th><th rowspan="2">End</th>'
        '<th rowspan="2">Duration (s)</th><th rowspan="2">Warmup (s)</th>'
        '<th rowspan="2">Cooldown (s)</th><th colspan="3">Input Tokens</th>'
        '<th colspan="3">Output Tokens</th></tr>'
        '<tr class="subhead"><th>Complete Tot</th><th>Inc Tot</th>'
        "<th>Err Tot</th><th>Complete Tot</th><th>Inc Tot</th>"
        "<th>Err Tot</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div></details>"
    )


def build_resource_summary_table(resource_data: dict[str, object]) -> str:
    """Build the aggregate CPU and memory table for resource samples."""
    summaries = resource_data["summaries"]
    if not isinstance(summaries, list) or not summaries:
        return (
            '<div class="resource-empty">No pod resource samples were found. '
            "Run a new benchmark with resource sampling enabled.</div>"
        )

    rows: list[str] = []
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        rows.append(
            "<tr>"
            f"<th>{html.escape(str(summary['test']))}</th>"
            f"<td>{html.escape(str(summary['component']).upper())}</td>"
            f"<td>{int(summary['samples']):,}</td>"
            f"<td>{float(summary['mean_pods']):,.1f}</td>"
            "<td>" + (f"{summary['cpu_mean']:,.1f}" if summary['cpu_mean'] is not None else "N/A") + "</td>"
            "<td>" + (f"{summary['cpu_p95']:,.1f}" if summary['cpu_p95'] is not None else "N/A") + "</td>"
            "<td>" + (f"{summary['cpu_max']:,.1f}" if summary['cpu_max'] is not None else "N/A") + "</td>"
            "<td>" + (f"{summary['memory_mean']:,.1f}" if summary['memory_mean'] is not None else "N/A") + "</td>"
            "<td>" + (f"{summary['memory_p95']:,.1f}" if summary['memory_p95'] is not None else "N/A") + "</td>"
            "<td>" + (f"{summary['memory_max']:,.1f}" if summary['memory_max'] is not None else "N/A") + "</td>"
            "</tr>"
        )

    return (
        '<div class="table-scroll resource-table-scroll"><table class="resource-table">'
        "<thead><tr><th>Test</th><th>Component</th><th>Samples</th>"
        '<th>Mean pods</th><th colspan="3">Aggregate CPU (millicores)</th>'
        '<th colspan="3">Aggregate memory (MiB)</th></tr>'
        '<tr class="subhead"><th></th><th></th><th></th><th></th>'
        "<th>Mean</th><th>p95</th><th>Max</th>"
        "<th>Mean</th><th>p95</th><th>Max</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


def build_resource_warnings(resource_data: dict[str, object]) -> str:
    """Build a compact warning panel for missing resource samples."""
    warnings = resource_data["warnings"]
    if not isinstance(warnings, list) or not warnings:
        return (
            '<div class="resource-status resource-status-ok">'
            "Resource sampling coverage is complete.</div>"
        )
    items = "".join(f"<li>{html.escape(str(warning))}</li>" for warning in warnings)
    return (
        '<details class="resource-warnings"><summary>'
        f"{len(warnings)} resource sampling warning(s)</summary><ul>{items}</ul></details>"
    )


def build_metric_table(records: list[dict[str, object]], metric_index: int) -> str:
    """Build a replica-by-concurrency pivot table for one metric."""
    configurations = sorted({str(row["configuration"]) for row in records})
    concurrencies = sorted({int(row["concurrency"]) for row in records})
    token_pairs = sorted(
        {(int(row["input_tokens"]), int(row["output_tokens"])) for row in records}
    )
    lookup = {
        (
            str(row["configuration"]),
            int(row["input_tokens"]),
            int(row["output_tokens"]),
            int(row["replicas"]),
            int(row["concurrency"]),
        ): float(row[f"metric_{metric_index}"])
        for row in records
    }

    header = "".join(f"<th>{concurrency:,}</th>" for concurrency in concurrencies)
    table_groups: list[str] = []
    for input_tokens, output_tokens in token_pairs:
        body: list[str] = []
        for configuration in configurations:
            replicas = sorted(
                {
                    int(row["replicas"])
                    for row in records
                    if row["configuration"] == configuration
                    and row["input_tokens"] == input_tokens
                    and row["output_tokens"] == output_tokens
                }
            )
            for replica in replicas:
                cells = []
                for concurrency in concurrencies:
                    value = lookup.get(
                        (
                            configuration,
                            input_tokens,
                            output_tokens,
                            replica,
                            concurrency,
                        )
                    )
                    cells.append(
                        '<td class="missing">&mdash;</td>'
                        if value is None
                        else f"<td>{format_number(value)}</td>"
                    )
                body.append(
                    "<tr>"
                    f'<td class="configuration">{html.escape(configuration)}</td>'
                    f"<th>{replica}</th>{''.join(cells)}</tr>"
                )
        table_groups.append(
            '<div class="table-group">'
            '<div class="table-metadata">'
            f"<span>Input tokens <strong>{input_tokens:,}</strong></span>"
            f"<span>Output tokens <strong>{output_tokens:,}</strong></span>"
            "</div>"
            "<table>"
            "<thead><tr><th>Configuration</th><th>Replicas</th>"
            f'{header}</tr><tr class="subhead"><th></th><th></th>'
            f'<th colspan="{len(concurrencies)}">Requested concurrency</th></tr></thead>'
            f"<tbody>{''.join(body)}</tbody></table></div>"
        )

    return f'<div class="table-scroll">{"".join(table_groups)}</div>'


def safe_json(value: object) -> str:
    """Serialize JSON safely for embedding inside an HTML script element."""
    return json.dumps(value, separators=(",", ":")).replace("</", "<\\/")


def infer_platform_name(source_path: Path) -> str:
    """Return dashboard branding from backend metadata or historical paths."""
    metadata = source_path.parent / "run-metadata.json"
    if metadata.exists():
        names = {
            "llm-d-sim": "LLM-D SIM",
            "llm-d-gpu": "LLM-D GPU",
            "dynamo-sim": "DYNAMO SIM",
            "dynamo-gpu": "DYNAMO GPU",
        }
        backend = json.loads(metadata.read_text()).get("backend")
        if backend in names:
            return names[backend]
    path_parts = tuple(part.lower() for part in source_path.resolve().parts)
    for index in range(len(path_parts) - 1):
        result_path = path_parts[index : index + 2]
        if result_path == ("results", "dynamo-sim"):
            return "DYNAMOSIM"
        if result_path == ("results", "llm-d-sim"):
            return "LLM-D SIM"
    return "SIM"


def generate_html(
    records: list[dict[str, object]],
    resource_data: dict[str, object],
    source_path: Path,
    output_path: Path,
) -> None:
    """Write the complete interactive dashboard."""
    platform_name = html.escape(infer_platform_name(source_path))
    navigation = (
        '<a href="#run-summary">Run Summary</a>'
        '<a href="#resource-utilization">Resources</a>'
    ) + "".join(
        f'<a href="#metric-{index + 1}">{index + 1}. {html.escape(metric["title"])}</a>'
        for index, metric in enumerate(METRICS)
    )
    summary_section = f"""
<section class="metric-card summary-card" id="run-summary">
  <div class="metric-heading">
    <div><span class="metric-number">00</span><h2>Run Summary Info</h2></div>
  </div>
  <div class="summary-panel">{build_run_summary_table(records)}</div>
</section>
"""
    resource_summaries = resource_data["summaries"]
    if not isinstance(resource_summaries, list):
        raise ValueError("Invalid resource summaries")
    replicas = sorted({int(summary["replicas"]) for summary in resource_summaries})
    replica_options = "".join(
        f'<option value="{replica}">{replica}</option>' for replica in replicas
    )
    selector_disabled = "" if replicas else " disabled"
    resource_section = f"""
<section class="metric-card resource-card" id="resource-utilization">
  <div class="metric-heading">
    <div><span class="metric-number">R</span><h2>Pod Resource Utilization</h2></div>
    <span class="unit">Prometheus range samples · individual pods</span>
  </div>
  <div class="resource-summary-panel">
    {build_resource_warnings(resource_data)}
    {build_resource_summary_table(resource_data)}
  </div>
  <div class="resource-subheading">
    <h3>Resource Time Series</h3>
    <div class="resource-selectors">
      <label>Replicas <select id="resource-replica"{selector_disabled}>{replica_options}</select></label>
      <label>Concurrency <select id="resource-concurrency"{selector_disabled}></select></label>
      <label>Component <select id="resource-component"{selector_disabled}>
        <option value="epp">EPP / frontend</option><option value="decode" selected>Decode</option><option value="prefill">Prefill</option>
      </select></label>
    </div>
  </div>
  <div class="resource-chart-grid">
    <div class="chart-panel"><div class="resource-chart" id="resource-cpu-timeline"></div></div>
    <div class="chart-panel"><div class="resource-chart" id="resource-memory-timeline"></div></div>
  </div>
</section>
"""
    sections = "".join(
        f"""
<section class="metric-card" id="metric-{index + 1}">
  <div class="metric-heading">
    <div><span class="metric-number">{index + 1:02d}</span>
      <h2>{html.escape(metric["title"])}</h2>
    </div>
    <span class="unit">{html.escape(metric["unit"])}</span>
  </div>
  <div class="metric-grid">
    <div class="table-panel">{build_metric_table(records, index)}</div>
    <div class="chart-panel"><div class="chart" id="chart-{index}"></div></div>
  </div>
</section>
"""
        for index, metric in enumerate(METRICS)
    )

    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{platform_name} Benchmark Dashboard</title>
<script src="https://cdn.plot.ly/plotly-2.35.0.min.js"></script>
<style>
:root {{ color-scheme: dark; --bg:#07111f; --panel:#0d1b2c; --panel2:#102238;
  --line:#243a53; --text:#e7eef7; --muted:#91a4ba; --accent:#4fd1c5; }}
* {{ box-sizing:border-box; }}
html {{ scroll-behavior:smooth; }}
body {{ margin:0; background:var(--bg); color:var(--text);
  font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif; }}
.page-header {{ padding:30px clamp(18px,4vw,56px) 18px; border-bottom:1px solid var(--line);
  background:linear-gradient(135deg,#102b46 0%,#07111f 70%); }}
.eyebrow {{ color:var(--accent); font-size:12px; font-weight:700; letter-spacing:.14em;
  text-transform:uppercase; }}
h1 {{ margin:7px 0 8px; font-size:clamp(25px,3vw,40px); line-height:1.12; }}
.page-header p {{ color:var(--muted); margin:0; font-size:14px; }}
.toc {{ position:sticky; top:0; z-index:10; display:flex; gap:8px; overflow-x:auto;
  padding:10px clamp(18px,4vw,56px); background:rgba(7,17,31,.94);
  border-bottom:1px solid var(--line); backdrop-filter:blur(12px); }}
.toc a {{ flex:0 0 auto; color:var(--muted); text-decoration:none; font-size:12px;
  padding:7px 10px; border:1px solid var(--line); border-radius:999px; }}
.toc a:hover {{ color:var(--text); border-color:var(--accent); }}
main {{ padding:22px clamp(18px,4vw,56px) 52px; }}
.metric-card {{ scroll-margin-top:64px; background:var(--panel); border:1px solid var(--line);
  border-radius:14px; margin:0 auto 20px; max-width:1800px; overflow:hidden;
  box-shadow:0 14px 35px rgba(0,0,0,.18); }}
.metric-heading {{ display:flex; align-items:center; justify-content:space-between; gap:16px;
  padding:16px 20px; border-bottom:1px solid var(--line); }}
.metric-heading > div {{ display:flex; align-items:center; gap:11px; }}
.metric-heading h2 {{ display:inline; margin:0; font-size:17px; }}
.metric-number {{ display:inline-grid; place-items:center; width:31px; height:31px;
  background:rgba(79,209,197,.12); color:var(--accent); border-radius:8px;
  font-size:11px; font-weight:800; }}
.unit {{ color:var(--muted); font-size:12px; white-space:nowrap; }}
.metric-grid {{ display:grid; grid-template-columns:minmax(440px,.9fr) minmax(540px,1.1fr);
  min-height:390px; }}
.table-panel,.chart-panel {{ min-width:0; padding:18px; }}
.table-panel {{ display:flex; align-items:center; border-right:1px solid var(--line); }}
.table-scroll {{ width:100%; overflow:auto; }}
.table-group + .table-group {{ margin-top:18px; }}
.table-metadata {{ display:flex; gap:18px; padding:0 2px 9px; color:var(--muted);
  font-size:11px; }}
.table-metadata strong {{ margin-left:4px; color:var(--text); font-size:12px; }}
table {{ width:100%; border-collapse:separate; border-spacing:0; font-variant-numeric:tabular-nums;
  font-size:12px; }}
th,td {{ padding:9px 10px; text-align:right; white-space:nowrap; border-right:1px solid var(--line);
  border-bottom:1px solid var(--line); }}
thead th {{ color:#b9c8d8; background:var(--panel2); font-weight:650; }}
thead tr:first-child th:first-child {{ border-top-left-radius:8px; }}
thead tr:first-child th:last-child {{ border-top-right-radius:8px; }}
tbody tr:hover td,tbody tr:hover th {{ background:rgba(79,209,197,.07); }}
tbody th {{ color:var(--accent); background:#0b1929; }}
.configuration {{ text-align:left; color:var(--muted); }}
.subhead th {{ padding:4px 10px; color:#71869c; font-size:10px; letter-spacing:.04em; }}
.summary-card {{ scroll-margin-top:64px; }}
.summary-panel {{ padding:18px; }}
.summary-details > summary {{ cursor:pointer; color:var(--muted); font-size:12px;
  padding:8px 10px; border:1px solid var(--line); border-radius:8px;
  background:var(--panel2); user-select:none; }}
.summary-details[open] > summary {{ margin-bottom:14px; }}
.summary-table th,.summary-table td {{ text-align:center; }}
.summary-table tbody th {{ text-align:left; }}
.summary-table tbody td.summary-failure-value {{ color:#ef4444; font-weight:800; }}
.failure-key {{ color:#fca5a5; }}
.missing {{ color:#50647a; text-align:center; }}
.chart {{ width:100%; height:350px; }}
.resource-summary-panel {{ padding:18px; border-bottom:1px solid var(--line); }}
.resource-table-scroll {{ max-height:440px; }}
.resource-table tbody th {{ position:sticky; left:0; z-index:1; text-align:left; }}
.resource-table tbody td:nth-child(2) {{ text-align:left; color:var(--accent); font-weight:650; }}
.resource-status,.resource-warnings {{ margin-bottom:14px; padding:10px 12px;
  border:1px solid var(--line); border-radius:8px; color:var(--muted); font-size:12px;
  background:var(--panel2); }}
.resource-status-ok {{ color:#86efac; border-color:rgba(134,239,172,.3); }}
.resource-warnings {{ color:#fbbf24; border-color:rgba(251,191,36,.35); }}
.resource-warnings summary {{ cursor:pointer; }}
.resource-warnings ul {{ margin:10px 0 0; padding-left:20px; color:#fcd34d; }}
.resource-empty {{ padding:22px; text-align:center; color:var(--muted); }}
.resource-subheading {{ display:flex; align-items:center; justify-content:space-between; gap:16px;
  padding:13px 18px; border-bottom:1px solid var(--line); background:rgba(16,34,56,.55); }}
.resource-subheading h3 {{ margin:0; font-size:14px; }}
.resource-subheading span,.resource-subheading label {{ color:var(--muted); font-size:11px; }}
.resource-subheading select {{ margin-left:7px; padding:6px 9px; color:var(--text);
  background:var(--panel); border:1px solid var(--line); border-radius:6px; }}
.resource-selectors {{ display:flex; align-items:center; gap:16px; }}
.resource-chart-grid {{ display:grid; grid-template-columns:repeat(2,minmax(0,1fr));
  border-bottom:0; }}
.resource-chart-grid .chart-panel + .chart-panel {{ border-left:1px solid var(--line); }}
.resource-chart {{ width:100%; height:330px; }}
.footer {{ color:var(--muted); text-align:center; font-size:12px; padding:0 20px 30px; }}
@media (max-width:1100px) {{
  .metric-grid {{ grid-template-columns:1fr; }}
  .table-panel {{ border-right:0; border-bottom:1px solid var(--line); }}
  .resource-chart-grid {{ grid-template-columns:1fr; }}
  .resource-chart-grid .chart-panel + .chart-panel {{ border-left:0; border-top:1px solid var(--line); }}
  .resource-subheading {{ align-items:flex-start; flex-direction:column; }}
}}
</style>
</head>
<body>
<header class="page-header">
  <div class="eyebrow">{platform_name} · GuideLLM</div>
  <h1>{platform_name} Benchmark Scaling Dashboard</h1>
  <p>{len(records)} tests · source: {html.escape(str(source_path))}</p>
</header>
<nav class="toc" aria-label="Metric navigation">{navigation}</nav>
<main>{summary_section}{resource_section}{sections}</main>
<div class="footer">Click legend entries to hide or show replica series. Drag to zoom; double-click to reset.</div>
<script>
const records = {safe_json(records)};
const metrics = {safe_json(METRICS)};
const resourceData = {safe_json(resource_data)};
const colors = ['#4fd1c5','#60a5fa','#f59e0b','#f472b6','#a78bfa','#34d399','#fb7185'];

function renderChart(elementId, metricIndex) {{
  const grouped = new Map();
  for (const row of records) {{
    const key = JSON.stringify([row.configuration,row.input_tokens,row.output_tokens,row.replicas]);
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key).push(row);
  }}
  const replicaValues = [...new Set(records.map(row => row.replicas))].sort((a,b) => a-b);
  const tokenWorkloads = [...new Set(records.map(row => `${{row.input_tokens}}/${{row.output_tokens}}`))];
  const dashStyles = ['solid','dash','dot','dashdot','longdash','longdashdot'];
  const traces = [...grouped.entries()].map(([key, rows]) => {{
    rows.sort((a,b) => a.concurrency-b.concurrency);
    const [configuration, inputTokens, outputTokens, replicas] = JSON.parse(key);
    const replicaIndex = replicaValues.indexOf(replicas);
    const tokenLabel = `${{inputTokens}}in/${{outputTokens}}out`;
    const workloadIndex = tokenWorkloads.indexOf(`${{inputTokens}}/${{outputTokens}}`);
    return {{
      type:'scatter', mode:'lines+markers',
      name:`${{configuration}} · ${{tokenLabel}} · ${{replicas}} replicas`,
      x:rows.map(row => String(row.concurrency)),
      y:rows.map(row => row[`metric_${{metricIndex}}`]),
      customdata:rows.map(row => [row.test,row.concurrency,row.replicas,tokenLabel]),
      line:{{width:2.5,color:colors[replicaIndex % colors.length],
        dash:dashStyles[workloadIndex % dashStyles.length]}},
      marker:{{size:8,color:colors[replicaIndex % colors.length]}},
      hovertemplate:'<b>%{{customdata[0]}}</b><br>Tokens: %{{customdata[3]}}<br>Replicas: %{{customdata[2]}}<br>' +
        'Requested concurrency: %{{customdata[1]:,}}<br>' +
        metrics[metricIndex].title + ': %{{y:,.2f}} ' + metrics[metricIndex].unit + '<extra></extra>'
    }};
  }});
  Plotly.newPlot(elementId,traces,{{
    paper_bgcolor:'rgba(0,0,0,0)', plot_bgcolor:'rgba(0,0,0,0)',
    margin:{{l:72,r:18,t:20,b:62}}, hovermode:'closest',
    font:{{color:'#91a4ba',family:'Inter,system-ui,sans-serif',size:11}},
    legend:{{orientation:'h',x:0,y:1.13,font:{{size:11}}}},
    xaxis:{{title:'Requested concurrency',type:'category',categoryorder:'array',
      categoryarray:[...new Set(records.map(row => row.concurrency))].sort((a,b)=>a-b).map(String),
      gridcolor:'#243a53',linecolor:'#243a53',zeroline:false}},
    yaxis:{{title:metrics[metricIndex].unit,rangemode:'tozero',gridcolor:'#243a53',
      linecolor:'#243a53',zerolinecolor:'#243a53'}},
  }},{{responsive:true,displaylogo:false,scrollZoom:true}});
}}

function resourceLayout(yTitle, xTitle, showLegend=true) {{
  return {{
    paper_bgcolor:'rgba(0,0,0,0)', plot_bgcolor:'rgba(0,0,0,0)',
    margin:{{l:72,r:18,t:34,b:60}}, hovermode:'closest',
    font:{{color:'#91a4ba',family:'Inter,system-ui,sans-serif',size:11}},
    legend:{{orientation:'h',x:0,y:1.16,font:{{size:10}}}}, showlegend:showLegend,
    xaxis:{{title:xTitle,gridcolor:'#243a53',linecolor:'#243a53',zeroline:false}},
    yaxis:{{title:yTitle,rangemode:'tozero',gridcolor:'#243a53',
      linecolor:'#243a53',zerolinecolor:'#243a53'}}
  }};
}}

function renderEmptyResourceChart(elementId, message) {{
  const layout = resourceLayout('', '', false);
  layout.annotations = [{{text:message,showarrow:false,font:{{color:'#91a4ba',size:13}}}}];
  Plotly.newPlot(elementId,[],layout,{{responsive:true,displaylogo:false}});
}}

function renderResourceTimeline() {{
  const replicas = Number(document.getElementById('resource-replica').value);
  const concurrency = Number(document.getElementById('resource-concurrency').value);
  const component = document.getElementById('resource-component').value;
  const selectedTests = [...new Set(resourceData.summaries
    .filter(row => row.replicas === replicas && row.concurrency === concurrency)
    .map(row => row.test))];
  const rows = resourceData.points.filter(row =>
    selectedTests.includes(row.test) && row.component === component);
  if (!rows.length) {{
    renderEmptyResourceChart('resource-cpu-timeline','No CPU samples');
    renderEmptyResourceChart('resource-memory-timeline','No memory samples');
    return;
  }}
  const dashes = ['solid','dash','dot','dashdot'];
  const podSeries = selectedTests.flatMap((test,testIndex) =>
    [...new Set(rows.filter(row => row.test === test).map(row => row.pod))]
      .sort().map(pod => ({{test,testIndex,pod}})));
  const podColor = index => `hsl(${{(index * 137.508) % 360}},72%,62%)`;
  const makeTraces = (field,unit) => podSeries.map((series,index) => {{
      const podRows = rows.filter(row => row.test === series.test && row.pod === series.pod)
        .sort((a,b) => a.elapsed_seconds-b.elapsed_seconds);
      const traceName = selectedTests.length === 1
        ? series.pod : `${{series.test}} · ${{series.pod}}`;
      return {{
        type:'scatter',mode:'lines+markers',name:traceName,
        x:podRows.map(row => row.elapsed_seconds),
        y:podRows.map(row => row[field]),
        customdata:podRows.map(row => [row.test,row.pod,row.timestamp]),
        line:{{width:2.1,color:podColor(index),dash:dashes[series.testIndex % dashes.length]}},
        marker:{{size:4,color:podColor(index)}},
        hovertemplate:'<b>%{{customdata[1]}}</b><br>Test: %{{customdata[0]}}<br>' +
          `<b>${{component.toUpperCase()}}</b><br>Elapsed: %{{x:,.1f}} s<br>` +
          `${{unit}}: %{{y:,.2f}}<br>Timestamp: %{{customdata[2]}}<extra></extra>`
      }};
    }}).filter(trace => trace.x.length);
  Plotly.react('resource-cpu-timeline',makeTraces('cpu_millicores','CPU millicores'),
    resourceLayout('Pod CPU (millicores)','Elapsed benchmark time (seconds)'),
    {{responsive:true,displaylogo:false,scrollZoom:true}});
  Plotly.react('resource-memory-timeline',makeTraces('memory_mib','Memory MiB'),
    resourceLayout('Pod memory (MiB)','Elapsed benchmark time (seconds)'),
    {{responsive:true,displaylogo:false,scrollZoom:true}});
}}

function updateResourceConcurrencyOptions(render=true) {{
  const replicaSelector = document.getElementById('resource-replica');
  const concurrencySelector = document.getElementById('resource-concurrency');
  const replicas = Number(replicaSelector.value);
  const previous = Number(concurrencySelector.value);
  const concurrencies = [...new Set(resourceData.summaries
    .filter(row => row.replicas === replicas)
    .map(row => row.concurrency))].sort((a,b) => a-b);
  concurrencySelector.innerHTML = concurrencies
    .map(value => `<option value="${{value}}">${{value.toLocaleString()}}</option>`).join('');
  if (concurrencies.includes(previous)) concurrencySelector.value = String(previous);
  if (render) renderResourceTimeline();
}}

metrics.forEach((_,index) => renderChart(`chart-${{index}}`,index));
if (resourceData.points.length) {{
  updateResourceConcurrencyOptions(false);
  renderResourceTimeline();
  document.getElementById('resource-replica').addEventListener('change',updateResourceConcurrencyOptions);
  document.getElementById('resource-concurrency').addEventListener('change',renderResourceTimeline);
  document.getElementById('resource-component').addEventListener('change',renderResourceTimeline);
}} else {{
  renderEmptyResourceChart('resource-cpu-timeline','No resource samples');
  renderEmptyResourceChart('resource-memory-timeline','No resource samples');
}}
</script>
</body>
</html>
"""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(document, encoding="utf-8")
