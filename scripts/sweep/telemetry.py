#!/usr/bin/env python3
"""Collect per-pod CPU and memory samples with Prometheus range queries."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Prometheus or Thanos base URL")
    parser.add_argument("--namespace", required=True)
    parser.add_argument(
        "--insecure", action="store_true", help="disable TLS verification"
    )
    parser.add_argument(
        "--check", action="store_true", help="verify API access and exit"
    )
    parser.add_argument("--decode-deployment")
    parser.add_argument("--epp-pod-prefix")
    parser.add_argument("--start", type=float)
    parser.add_argument("--end", type=float)
    parser.add_argument("--step", default="15s")
    parser.add_argument("--rate-window", default="1m")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    if not args.check:
        required = {
            "--decode-deployment": args.decode_deployment,
            "--epp-pod-prefix": args.epp_pod_prefix,
            "--start": args.start,
            "--end": args.end,
            "--output": args.output,
        }
        missing = [option for option, value in required.items() if value is None]
        if missing:
            parser.error(f"required unless --check is used: {', '.join(missing)}")
        if args.end < args.start:
            parser.error("--end must be greater than or equal to --start")
    return args


def api_request(
    base_url: str,
    endpoint: str,
    parameters: dict[str, str],
    insecure: bool,
) -> dict[str, object]:
    """POST a form-encoded Prometheus API request and validate its envelope."""
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/v1/{endpoint}",
        data=urllib.parse.urlencode(parameters).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    token_file = os.environ.get("PROMETHEUS_TOKEN_FILE")
    token = (
        Path(token_file).read_text().strip()
        if token_file
        else os.environ.get("PROMETHEUS_TOKEN", "")
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")

    context = (
        ssl._create_unverified_context()
        if insecure
        else ssl.create_default_context(cafile=os.environ.get("PROMETHEUS_CA_FILE"))
    )
    try:
        with urllib.request.urlopen(request, context=context, timeout=90) as response:
            payload = json.load(response)
    except (OSError, urllib.error.HTTPError, urllib.error.URLError) as error:
        raise RuntimeError(f"Prometheus request failed: {error}") from error

    if payload.get("status") != "success":
        error_type = payload.get("errorType", "unknown")
        message = payload.get("error", "unknown Prometheus API error")
        raise RuntimeError(f"Prometheus {error_type}: {message}")
    for warning in payload.get("warnings", []):
        print(f"Prometheus warning: {warning}", file=sys.stderr)
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("Prometheus response does not contain a data object")
    return data


def gpu_query(metric: str, namespace: str) -> str:
    """DCGM workload labels may be renamed by Prometheus honorLabels=false."""
    ns = json.dumps(namespace)
    return f"{metric}{{namespace={ns}}} or {metric}{{exported_namespace={ns}}}"


def pod_regex(args: argparse.Namespace) -> str:
    """Build the pod-name filter for EPP and decode components."""

    def escape_prefix(value: str) -> str:
        # Python escapes hyphens for character classes, but Go/RE2 rejects \-
        # outside a character class. Kubernetes names only need the other
        # regular-expression metacharacters escaped here.
        return re.escape(value).replace(r"\-", "-")

    prefixes = (
        f"{escape_prefix(args.epp_pod_prefix)}-.*",
        ".*-epp-.*",
        f"{escape_prefix(args.decode_deployment)}-.*",
        ".*-inference-gateway-istio-.*",
        "sim-(streaming|short-output|long-output|long-input)-.*",
    )
    if os.environ.get("DYNAMO_GRAPH_PREFIX"):
        prefixes += (f"{escape_prefix(os.environ['DYNAMO_GRAPH_PREFIX'])}-prefill-.*",)
    return f"({'|'.join(prefixes)})"


def range_query(args: argparse.Namespace, query: str) -> list[dict[str, object]]:
    data = api_request(
        args.url,
        "query_range",
        {
            "query": query,
            "start": str(args.start),
            "end": str(args.end),
            "step": args.step,
        },
        args.insecure,
    )
    if data.get("resultType") != "matrix":
        raise RuntimeError(
            f"Expected a matrix response, received {data.get('resultType')!r}"
        )
    result = data.get("result")
    if not isinstance(result, list):
        raise RuntimeError("Prometheus matrix response does not contain a result list")
    return result


def extract_values(
    series: list[dict[str, object]],
) -> dict[tuple[float, str], float]:
    """Index matrix samples by timestamp and pod."""
    values: dict[tuple[float, str], float] = {}
    for item in series:
        metric = item.get("metric")
        samples = item.get("values")
        if not isinstance(metric, dict) or not isinstance(samples, list):
            continue
        pod = metric.get("pod")
        if not isinstance(pod, str) or not pod:
            continue
        for sample in samples:
            if not isinstance(sample, list) or len(sample) != 2:
                continue
            timestamp = float(sample[0])
            value = float(sample[1])
            if not math.isfinite(timestamp) or not math.isfinite(value):
                continue
            values[(timestamp, pod)] = value
    return values


def component_for_pod(args: argparse.Namespace, pod: str) -> str | None:
    if re.search(r"-inference-gateway-istio-", pod):
        return "gateway"
    if re.match(r"sim-(streaming|short-output|long-output|long-input)-", pod):
        return "load-generator"
    if os.environ.get("DYNAMO_GRAPH_PREFIX") and pod.startswith(
        os.environ["DYNAMO_GRAPH_PREFIX"] + "-prefill-"
    ):
        return "prefill"
    if pod.startswith(f"{args.decode_deployment}-"):
        return "decode"
    if pod.startswith(f"{args.epp_pod_prefix}-") or re.search(r"(^|-)epp(-|$)", pod):
        return "epp"
    return None


def write_results(
    args: argparse.Namespace,
    cpu_values: dict[tuple[float, str], float],
    memory_values: dict[tuple[float, str], float],
) -> int:
    """Preserve either metric; an empty CSV cell denotes an absent sample."""
    common_keys = sorted(set(cpu_values) | set(memory_values))
    rows: list[tuple[str, str, str, float, float]] = []
    for timestamp, pod in common_keys:
        component = component_for_pod(args, pod)
        if component is None:
            continue
        timestamp_text = datetime.fromtimestamp(timestamp, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        rows.append(
            (
                timestamp_text,
                component,
                pod,
                cpu_values.get((timestamp, pod)),
                memory_values.get((timestamp, pod)),
            )
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline="",
            encoding="utf-8",
            dir=args.output.parent,
            prefix=f".{args.output.name}.",
            delete=False,
        ) as output_file:
            temporary_path = Path(output_file.name)
            writer = csv.writer(output_file)
            writer.writerow(
                ["timestamp", "component", "pod", "cpu_millicores", "memory_mib"]
            )
            for row in rows:
                writer.writerow((*row[:3], "" if row[3] is None else f"{row[3]:.6f}", "" if row[4] is None else f"{row[4]:.6f}"))
        os.replace(temporary_path, args.output)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
    return len(rows)


def main() -> int:
    args = parse_args()
    try:
        if args.check:
            namespace = json.dumps(args.namespace)
            data = api_request(
                args.url,
                "query",
                {
                    "query": f"count(container_memory_working_set_bytes{{namespace={namespace}}})"
                },
                args.insecure,
            )
            if not data.get("result"):
                print(f"Container memory metrics not available for {args.namespace!r}", file=sys.stderr)
            return 0

        selector = (
            f"namespace={json.dumps(args.namespace)},pod=~{json.dumps(pod_regex(args))},"
            'container!="",container!="POD"'
        )
        cpu_query = (
            f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{selector}}}"
            f"[{args.rate_window}])) * 1000"
        )
        memory_query = f"sum by (pod) (container_memory_working_set_bytes{{{selector}}}) / 1024 / 1024"
        cpu_values = extract_values(range_query(args, cpu_query))
        memory_values = extract_values(range_query(args, memory_query))
        row_count = write_results(args, cpu_values, memory_values)
        namespace = json.dumps(args.namespace)
        selector = f'namespace={namespace},container!="",container!="POD"'
        epp_regex = re.escape(args.epp_pod_prefix).replace(r"\-", "-") + "-.*"
        queries = {
            "container_cpu": f"rate(container_cpu_usage_seconds_total{{{selector}}}[1m])",
            "container_memory": f"container_memory_working_set_bytes{{{selector}}}",
            "cpu_throttled_seconds": f"rate(container_cpu_cfs_throttled_seconds_total{{{selector}}}[1m])",
            "cpu_throttled_periods": f"rate(container_cpu_cfs_throttled_periods_total{{{selector}}}[1m])",
            "restarts": f"kube_pod_container_status_restarts_total{{namespace={namespace}}}",
            "oom": f'kube_pod_container_status_last_terminated_reason{{namespace={namespace},reason="OOMKilled"}}',
            "node_cpu": 'sum by(instance) (rate(node_cpu_seconds_total{mode!="idle"}[1m]))',
            "node_memory_available": "node_memory_MemAvailable_bytes",
            "epp_metrics": f'{{namespace={namespace},__name__=~"llm_d_epp_.*",pod=~{json.dumps(epp_regex)}}}',
            "gpu_utilization": gpu_query("DCGM_FI_DEV_GPU_UTIL", args.namespace),
            "gpu_memory_used": gpu_query("DCGM_FI_DEV_FB_USED", args.namespace),
            "gpu_memory_free": gpu_query("DCGM_FI_DEV_FB_FREE", args.namespace),
            "gpu_xid_errors": gpu_query("DCGM_FI_DEV_XID_ERRORS", args.namespace),
            "dynamo_metrics": f'{{namespace={namespace},__name__=~"dynamo_.*"}}',
            "vllm_metrics": f'{{namespace={namespace},__name__=~"vllm:.*"}}',
            "envoy_metrics": f'{{namespace={namespace},__name__=~"envoy_.*(rq|cx|error|active).*"}}',
        }
        extended = {name: range_query(args, query) for name, query in queries.items()}
        args.output.with_name("extended-telemetry.json").write_text(
            json.dumps(extended) + "\n"
        )
        availability = {name: "available" if series else "not_available" for name, series in extended.items()}
        availability.update(cpu="available" if cpu_values else "not_available", memory="available" if memory_values else "not_available")
        args.output.with_name("telemetry-availability.json").write_text(json.dumps(availability, indent=2) + "\n")
        print(f"  Collected {row_count} Prometheus resource samples into {args.output}")
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Prometheus resource collection failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
