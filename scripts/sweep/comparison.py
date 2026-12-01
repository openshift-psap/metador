#!/usr/bin/env python3
"""Generate an interactive LLM-D versus Dynamo benchmark dashboard."""

from __future__ import annotations

import html
import json
from pathlib import Path
from .report_data import (
    METRICS,
    FAILURE_TOTAL_COLUMNS,
    parse_report_tables,
    build_records as shared_records,
)

PLATFORM_ORDER = {"LLM-D": 0, "DYNAMO": 1}
RUN_SUMMARY_COLUMNS = [
    "Strategy",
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


def configuration_name(report_path: Path) -> str:
    """Infer the run name from <name>/<timestamp>/consolidated-results.txt."""
    if len(report_path.parents) < 2:
        return report_path.parent.name
    return report_path.parent.parent.name


def build_records(report_path, platform):
    records = shared_records(
        parse_report_tables(report_path), configuration_name(report_path)
    )
    return [{**record, "platform": platform} for record in records]


def format_number(value: float) -> str:
    """Format a metric value consistently for tables."""
    return f"{value:,.1f}"


def build_run_summary_table(records: list[dict[str, object]]) -> str:
    """Build the paired Dynamo/LLM-D run summary table."""
    coordinates = sorted(
        {
            (
                int(row["replicas"]),
                int(row["concurrency"]),
                int(row["input_tokens"]),
                int(row["output_tokens"]),
            )
            for row in records
        }
    )
    lookup = {
        (
            str(row["platform"]),
            int(row["replicas"]),
            int(row["concurrency"]),
            int(row["input_tokens"]),
            int(row["output_tokens"]),
        ): row
        for row in records
    }

    def summary(record: dict[str, object] | None) -> dict[str, str] | None:
        if record is None:
            return None
        value = record["run_summary"]
        if not isinstance(value, dict):
            raise TypeError("Invalid Run Summary Info record")
        return value

    def paired_cell(
        dynamo_summary: dict[str, str] | None,
        llmd_summary: dict[str, str] | None,
        column: str,
        dynamo_failures: set[str],
        llmd_failures: set[str],
    ) -> str:
        dynamo_value = (
            "&mdash;" if dynamo_summary is None else html.escape(dynamo_summary[column])
        )
        llmd_value = (
            "&mdash;" if llmd_summary is None else html.escape(llmd_summary[column])
        )
        dynamo_class = "dynamo-value"
        llmd_class = "llmd-value"
        if column in dynamo_failures:
            dynamo_class += " summary-failure-value"
        if column in llmd_failures:
            llmd_class += " summary-failure-value"
        return (
            '<td class="comparison-value">'
            f'<span class="{dynamo_class}">{dynamo_value}</span>'
            '<span class="value-separator">/</span>'
            f'<span class="{llmd_class}">{llmd_value}</span></td>'
        )

    def find_failures(platform_summary: dict[str, str] | None) -> set[str]:
        """Return incomplete and error columns whose values exceed zero."""
        failures: set[str] = set()
        if platform_summary is None:
            return failures
        for column in FAILURE_TOTAL_COLUMNS:
            try:
                if float(platform_summary[column]) > 0:
                    failures.add(column)
            except ValueError as error:
                raise ValueError(
                    f"Run summary has nonnumeric '{column}': {platform_summary[column]}"
                ) from error
        return failures

    rows: list[str] = []
    has_any_failure = False
    for replicas, concurrency, input_tokens, output_tokens in coordinates:
        dynamo_summary = summary(
            lookup.get(("DYNAMO", replicas, concurrency, input_tokens, output_tokens))
        )
        llmd_summary = summary(
            lookup.get(("LLM-D", replicas, concurrency, input_tokens, output_tokens))
        )
        dynamo_failures = find_failures(dynamo_summary)
        llmd_failures = find_failures(llmd_summary)
        has_failure = bool(dynamo_failures or llmd_failures)
        has_any_failure = has_any_failure or has_failure

        test_name = f"{replicas}r-{concurrency}c-{input_tokens}it-{output_tokens}ot"
        cells = "".join(
            paired_cell(
                dynamo_summary,
                llmd_summary,
                column,
                dynamo_failures,
                llmd_failures,
            )
            for column in RUN_SUMMARY_COLUMNS
        )
        rows.append(f"<tr><th>{test_name}</th>{cells}</tr>")

    open_attribute = " open" if has_any_failure else ""
    state_text = (
        "Failure values detected — table expanded"
        if has_any_failure
        else "No failure values detected — click to expand"
    )
    return (
        f'<details class="summary-details"{open_attribute}>'
        f"<summary>{state_text}</summary>"
        '<div class="table-scroll"><div class="table-metadata">'
        '<span>Values <strong><span class="dynamo-value">Dynamo</span>'
        '<span class="value-separator">/</span>'
        '<span class="llmd-value">LLM-D</span></strong></span>'
        '<span class="failure-key">Nonzero incomplete and error totals are bold red</span>'
        '</div><table class="summary-table"><thead>'
        '<tr><th rowspan="2">Test</th><th rowspan="2">Strategy</th>'
        '<th rowspan="2">Duration (s)</th><th rowspan="2">Warmup (s)</th>'
        '<th rowspan="2">Cooldown (s)</th><th colspan="3">Input Tokens</th>'
        '<th colspan="3">Output Tokens</th></tr>'
        '<tr class="subhead"><th>Complete Tot</th><th>Inc Tot</th>'
        "<th>Err Tot</th><th>Complete Tot</th><th>Inc Tot</th>"
        "<th>Err Tot</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div></details>"
    )


def build_metric_table(records: list[dict[str, object]], metric_index: int) -> str:
    """Build a platform comparison pivot table for one metric."""
    concurrencies = sorted({int(row["concurrency"]) for row in records})
    configurations = {
        platform: sorted(
            {
                str(row["configuration"])
                for row in records
                if row["platform"] == platform
            }
        )
        for platform in PLATFORM_ORDER
    }
    token_pairs = sorted(
        {(int(row["input_tokens"]), int(row["output_tokens"])) for row in records}
    )
    lookup = {
        (
            str(row["platform"]),
            int(row["input_tokens"]),
            int(row["output_tokens"]),
            int(row["replicas"]),
            int(row["concurrency"]),
        ): float(row[f"metric_{metric_index}"])
        for row in records
    }
    header = "".join(f"<th>{concurrency:,}</th>" for concurrency in concurrencies)
    groups: list[str] = []

    for input_tokens, output_tokens in token_pairs:
        replicas = sorted(
            {
                int(row["replicas"])
                for row in records
                if row["input_tokens"] == input_tokens
                and row["output_tokens"] == output_tokens
            }
        )
        body: list[str] = []
        for replica in replicas:
            cells = []
            for concurrency in concurrencies:
                dynamo_value = lookup.get(
                    (
                        "DYNAMO",
                        input_tokens,
                        output_tokens,
                        replica,
                        concurrency,
                    )
                )
                llmd_value = lookup.get(
                    (
                        "LLM-D",
                        input_tokens,
                        output_tokens,
                        replica,
                        concurrency,
                    )
                )
                dynamo_text = (
                    "&mdash;" if dynamo_value is None else format_number(dynamo_value)
                )
                llmd_text = (
                    "&mdash;" if llmd_value is None else format_number(llmd_value)
                )
                cells.append(
                    '<td class="comparison-value">'
                    f'<span class="dynamo-value">{dynamo_text}</span>'
                    '<span class="value-separator">/</span>'
                    f'<span class="llmd-value">{llmd_text}</span></td>'
                )
            body.append(f"<tr><th>{replica}</th>{''.join(cells)}</tr>")
        dynamo_configuration = html.escape(", ".join(configurations["DYNAMO"]))
        llmd_configuration = html.escape(", ".join(configurations["LLM-D"]))
        groups.append(
            '<div class="table-group">'
            '<div class="table-metadata">'
            f"<span>Input tokens <strong>{input_tokens:,}</strong></span>"
            f"<span>Output tokens <strong>{output_tokens:,}</strong></span>"
            "<span>Values <strong>"
            '<span class="dynamo-value">Dynamo</span>'
            '<span class="value-separator">/</span>'
            '<span class="llmd-value">LLM-D</span></strong></span>'
            f"<span>Dynamo config <strong>{dynamo_configuration}</strong></span>"
            f"<span>LLM-D config <strong>{llmd_configuration}</strong></span>"
            "</div><table>"
            "<thead><tr><th>Replicas</th>"
            f'{header}</tr><tr class="subhead"><th></th>'
            f'<th colspan="{len(concurrencies)}">Requested concurrency</th></tr></thead>'
            f"<tbody>{''.join(body)}</tbody></table></div>"
        )
    return f'<div class="table-scroll">{"".join(groups)}</div>'


def safe_json(value: object) -> str:
    """Serialize JSON safely for embedding in an HTML script element."""
    return json.dumps(value, separators=(",", ":")).replace("</", "<\\/")


def generate_html(
    records: list[dict[str, object]],
    dynamo_path: Path,
    llmd_path: Path,
    output_path: Path,
) -> None:
    """Write the interactive comparison dashboard."""
    navigation = '<a href="#run-summary">Run Summary</a>' + "".join(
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
    <div class="chart-panel">
      <div class="replica-controls" id="replica-controls-{index}"></div>
      <div class="chart" id="chart-{index}"></div>
    </div>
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
<title>DYNAMOSIM vs LLM-D SIM Benchmark Comparison</title>
<script src="https://cdn.plot.ly/plotly-2.35.0.min.js"></script>
<style>
:root {{ color-scheme:dark; --bg:#07111f; --panel:#0d1b2c; --panel2:#102238;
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
.page-header p {{ color:var(--muted); margin:4px 0 0; font-size:13px; }}
.line-key {{ display:flex; gap:18px; margin-top:12px; color:var(--muted); font-size:12px; }}
.line-sample {{ display:inline-block; width:28px; margin-right:6px; vertical-align:middle;
  border-top:3px solid var(--accent); }}
.line-sample.dashed {{ border-top-style:dashed; }}
.toc {{ position:sticky; top:0; z-index:10; display:flex; gap:8px; overflow-x:auto;
  padding:10px clamp(18px,4vw,56px); background:rgba(7,17,31,.94);
  border-bottom:1px solid var(--line); backdrop-filter:blur(12px); }}
.toc a {{ flex:0 0 auto; color:var(--muted); text-decoration:none; font-size:12px;
  padding:7px 10px; border:1px solid var(--line); border-radius:999px; }}
.toc a:hover {{ color:var(--text); border-color:var(--accent); }}
main {{ padding:22px clamp(18px,4vw,56px) 52px; }}
.metric-card {{ scroll-margin-top:64px; background:var(--panel); border:1px solid var(--line);
  border-radius:14px; margin:0 auto 20px; max-width:1900px; overflow:hidden; }}
.metric-heading {{ display:flex; align-items:center; justify-content:space-between; gap:16px;
  padding:16px 20px; border-bottom:1px solid var(--line); }}
.metric-heading > div {{ display:flex; align-items:center; gap:11px; }}
.metric-heading h2 {{ display:inline; margin:0; font-size:17px; }}
.metric-number {{ display:inline-grid; place-items:center; width:31px; height:31px;
  background:rgba(79,209,197,.12); color:var(--accent); border-radius:8px;
  font-size:11px; font-weight:800; }}
.unit {{ color:var(--muted); font-size:12px; white-space:nowrap; }}
.metric-grid {{ display:grid; grid-template-columns:minmax(560px,1fr) minmax(600px,1.1fr);
  min-height:420px; }}
.table-panel,.chart-panel {{ min-width:0; padding:18px; }}
.table-panel {{ display:flex; align-items:center; border-right:1px solid var(--line); }}
.table-scroll {{ width:100%; overflow:auto; }}
.table-group + .table-group {{ margin-top:18px; }}
.table-metadata {{ display:flex; flex-wrap:wrap; gap:8px 18px; padding:0 2px 9px; color:var(--muted);
  font-size:11px; }}
.table-metadata strong {{ margin-left:4px; color:var(--text); font-size:12px; }}
table {{ width:100%; border-collapse:separate; border-spacing:0; font-variant-numeric:tabular-nums;
  font-size:12px; }}
th,td {{ padding:9px 10px; text-align:right; white-space:nowrap; border-right:1px solid var(--line);
  border-bottom:1px solid var(--line); }}
thead th {{ color:#b9c8d8; background:var(--panel2); font-weight:650; }}
tbody tr:hover td,tbody tr:hover th {{ background:rgba(79,209,197,.07); }}
tbody th {{ color:var(--accent); background:#0b1929; }}
.comparison-value {{ text-align:center; }}
.dynamo-value {{ color:#f59e0b; }}
.llmd-value {{ color:#60a5fa; }}
.table-metadata .dynamo-value {{ color:#f59e0b; }}
.table-metadata .llmd-value {{ color:#60a5fa; }}
.value-separator {{ padding:0 5px; color:var(--muted); }}
.subhead th {{ padding:4px 10px; color:#71869c; font-size:10px; }}
.summary-card {{ scroll-margin-top:64px; }}
.summary-panel {{ padding:18px; }}
.summary-details > summary {{ cursor:pointer; color:var(--muted); font-size:12px;
  padding:8px 10px; border:1px solid var(--line); border-radius:8px;
  background:var(--panel2); user-select:none; }}
.summary-details[open] > summary {{ margin-bottom:14px; }}
.summary-table th,.summary-table td {{ text-align:center; }}
.summary-table tbody th {{ text-align:left; }}
.summary-table tbody .summary-failure-value {{ color:#ef4444; font-weight:800; }}
.failure-key {{ color:#fca5a5; }}
.missing {{ color:#50647a; text-align:center; }}
.replica-controls {{ display:flex; flex-wrap:wrap; gap:8px; min-height:30px; margin-bottom:4px; }}
.replica-control {{ display:flex; align-items:center; gap:5px; padding:5px 9px;
  border:1px solid var(--line); border-radius:999px; color:var(--muted); font-size:11px;
  cursor:pointer; user-select:none; }}
.replica-control input {{ accent-color:var(--accent); }}
.chart {{ width:100%; height:365px; }}
.footer {{ color:var(--muted); text-align:center; font-size:12px; padding:0 20px 30px; }}
@media (max-width:1200px) {{
  .metric-grid {{ grid-template-columns:1fr; }}
  .table-panel {{ border-right:0; border-bottom:1px solid var(--line); }}
}}
</style>
</head>
<body>
<header class="page-header">
  <div class="eyebrow">DYNAMOSIM · LLM-D SIM · GuideLLM</div>
  <h1>Benchmark Scaling Comparison</h1>
  <p>Dynamo: {html.escape(str(dynamo_path))}</p>
  <p>LLM-D: {html.escape(str(llmd_path))}</p>
  <div class="line-key"><span><i class="line-sample"></i>LLM-D solid</span>
    <span><i class="line-sample dashed"></i>Dynamo dashed</span></div>
</header>
<nav class="toc" aria-label="Metric navigation">{navigation}</nav>
<main>{summary_section}{sections}</main>
<div class="footer">Replica controls hide or show both platform lines for that replica.</div>
<script>
const records = {safe_json(records)};
const metrics = {safe_json(METRICS)};
const colors = ['#4fd1c5','#60a5fa','#f59e0b','#f472b6','#a78bfa','#34d399','#fb7185'];

function renderChart(elementId, controlsId, metricIndex) {{
  const grouped = new Map();
  for (const row of records) {{
    const key = JSON.stringify([row.platform,row.configuration,row.input_tokens,
      row.output_tokens,row.replicas]);
    if (!grouped.has(key)) grouped.set(key, []);
    grouped.get(key).push(row);
  }}
  const replicas = [...new Set(records.map(row => row.replicas))].sort((a,b) => a-b);
  const traces = [...grouped.entries()].map(([key, rows]) => {{
    rows.sort((a,b) => a.concurrency-b.concurrency);
    const [platform, configuration, inputTokens, outputTokens, replica] = JSON.parse(key);
    const replicaIndex = replicas.indexOf(replica);
    const tokenLabel = `${{inputTokens}}in/${{outputTokens}}out`;
    return {{
      type:'scatter', mode:'lines+markers',
      name:`${{platform}} · ${{replica}} replicas · ${{tokenLabel}}`,
      legendgroup:`${{platform}}-${{replica}}-${{tokenLabel}}`,
      x:rows.map(row => String(row.concurrency)),
      y:rows.map(row => row[`metric_${{metricIndex}}`]),
      customdata:rows.map(row => [row.test,row.concurrency,row.replicas,tokenLabel,
        platform,configuration]),
      line:{{width:2.5,color:colors[replicaIndex % colors.length],
        dash:platform === 'LLM-D' ? 'solid' : 'dash'}},
      marker:{{size:8,color:rows.map(row => row.quality_reasons?.length ? '#ef4444' : colors[replicaIndex % colors.length]),
        symbol:rows.map(row => row.quality_reasons?.length ? 'x' : (platform === 'LLM-D' ? 'circle' : 'diamond-open'))}},
      meta:{{replica}},
      hovertemplate:'<b>%{{customdata[4]}} · %{{customdata[0]}}</b><br>' +
        'Configuration: %{{customdata[5]}}<br>Tokens: %{{customdata[3]}}<br>' +
        'Replicas: %{{customdata[2]}}<br>Requested concurrency: %{{customdata[1]:,}}<br>' +
        metrics[metricIndex].title + ': %{{y:,.2f}} ' +
        metrics[metricIndex].unit + '<extra></extra>'
    }};
  }});
  Plotly.newPlot(elementId,traces,{{
    paper_bgcolor:'rgba(0,0,0,0)', plot_bgcolor:'rgba(0,0,0,0)',
    margin:{{l:72,r:18,t:20,b:62}}, hovermode:'closest',
    font:{{color:'#91a4ba',family:'Inter,system-ui,sans-serif',size:11}},
    legend:{{orientation:'h',x:0,y:1.16,font:{{size:10}}}},
    xaxis:{{title:'Requested concurrency',type:'category',categoryorder:'array',
      categoryarray:[...new Set(records.map(row => row.concurrency))]
        .sort((a,b)=>a-b).map(String),gridcolor:'#243a53',linecolor:'#243a53'}},
    yaxis:{{title:metrics[metricIndex].unit,rangemode:'tozero',gridcolor:'#243a53',
      linecolor:'#243a53',zerolinecolor:'#243a53'}}
  }},{{responsive:true,displaylogo:false,scrollZoom:true}});

  const controls = document.getElementById(controlsId);
  for (const replica of replicas) {{
    const label = document.createElement('label');
    label.className = 'replica-control';
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.checked = true;
    checkbox.addEventListener('change', () => {{
      const indices = traces.map((trace,index) => trace.meta.replica === replica ? index : -1)
        .filter(index => index >= 0);
      Plotly.restyle(elementId,{{visible:checkbox.checked}},indices);
    }});
    label.append(checkbox,`${{replica}} replicas`);
    controls.appendChild(label);
  }}
}}
metrics.forEach((_,index) => renderChart(`chart-${{index}}`,`replica-controls-${{index}}`,index));
</script>
</body>
</html>
"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(document, encoding="utf-8")
