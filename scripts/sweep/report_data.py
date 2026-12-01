"""Shared current-format report parsing and metric records."""

import re
import math
from pathlib import Path

TEST_NAME_PATTERN = re.compile(
    r"^(?P<replicas>\d+)r-(?P<concurrency>\d+)c-"
    r"(?P<input_tokens>\d+)it-(?P<output_tokens>\d+)ot$"
)


RUN_SUMMARY_TITLE = "Run Summary Info"


FAILURE_TOTAL_COLUMNS = [
    "Input incomplete",
    "Input errors",
    "Output incomplete",
    "Output errors",
]


METRICS = [
    {
        "title": "Mean Requests per Second",
        "table": "Server Throughput Statistics",
        "column": "Requests/s mean",
        "unit": "requests/s",
    },
    {
        "title": "Mean Request Concurrency",
        "table": "Server Throughput Statistics",
        "column": "Concurrency mean",
        "unit": "requests",
    },
    {
        "title": "Input Tokens per Second",
        "table": "Server Throughput Statistics",
        "column": "Input tokens/s",
        "unit": "tokens/s",
    },
    {
        "title": "Output Tokens per Second",
        "table": "Server Throughput Statistics",
        "column": "Output tokens/s",
        "unit": "tokens/s",
    },
    {
        "title": "Total Tokens per Second",
        "table": "Server Throughput Statistics",
        "column": "Total tokens/s",
        "unit": "tokens/s",
    },
    {
        "title": "Request Latency (p95)",
        "table": "Request Latency Statistics",
        "column": "Latency p95 (s)",
        "unit": "seconds",
    },
    {
        "title": "Time to First Token (Median TTFT)",
        "table": "Request Latency Statistics",
        "column": "TTFT median (ms)",
        "unit": "milliseconds",
    },
    {
        "title": "Time to First Token (p95 TTFT)",
        "table": "Request Latency Statistics",
        "column": "TTFT p95 (ms)",
        "unit": "milliseconds",
    },
    {
        "title": "Inter-Token Latency (Median ITL)",
        "table": "Request Latency Statistics",
        "column": "ITL median (ms)",
        "unit": "milliseconds",
    },
    {
        "title": "Inter-Token Latency (p95 ITL)",
        "table": "Request Latency Statistics",
        "column": "ITL p95 (ms)",
        "unit": "milliseconds",
    },
    {
        "title": "Time per Output Token (Median TPOT)",
        "table": "Request Latency Statistics",
        "column": "TPOT median (ms)",
        "unit": "milliseconds",
    },
    {
        "title": "Time per Output Token (p95 TPOT)",
        "table": "Request Latency Statistics",
        "column": "TPOT p95 (ms)",
        "unit": "milliseconds",
    },
    {
        "title": "Total Tokens per Request (Median)",
        "table": "Request Token Statistics",
        "column": "Total/req median",
        "unit": "tokens/request",
    },
    {
        "title": "Total Tokens per Request (p95)",
        "table": "Request Token Statistics",
        "column": "Total/req p95",
        "unit": "tokens/request",
    },
]


def parse_pipe_row(line: str) -> list[str]:
    """Parse one pipe-delimited row from the consolidated text report."""
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def parse_report_tables(report_path: Path) -> dict[str, dict[str, dict[str, str]]]:
    """Return report data indexed by table title and test name."""
    lines = report_path.read_text(encoding="utf-8", errors="replace").splitlines()
    required_titles = [
        RUN_SUMMARY_TITLE,
        *dict.fromkeys(metric["table"] for metric in METRICS),
    ]
    tables: dict[str, dict[str, dict[str, str]]] = {}

    for title in required_titles:
        try:
            title_index = next(
                index for index, line in enumerate(lines) if line.strip() == title
            )
        except StopIteration as error:
            raise ValueError(f"Missing '{title}' table in {report_path}") from error

        pipe_rows: list[list[str]] = []
        for line in lines[title_index + 1 :]:
            stripped = line.strip()
            if stripped.startswith("|"):
                pipe_rows.append(parse_pipe_row(stripped))
            elif pipe_rows and not stripped.startswith("+"):
                break

        if len(pipe_rows) < 2:
            raise ValueError(f"'{title}' has no data rows in {report_path}")

        headers = pipe_rows[0]
        if "Test" not in headers:
            raise ValueError(f"'{title}' does not contain a Test column")

        table_data: dict[str, dict[str, str]] = {}
        for cells in pipe_rows[1:]:
            if len(cells) != len(headers):
                raise ValueError(f"Malformed row in '{title}': {cells}")
            row = dict(zip(headers, cells))
            if row["Test"] in table_data:
                raise ValueError(f"Duplicate test row in '{title}': {row['Test']}")
            table_data[row["Test"]] = row
        tables[title] = table_data

    return tables


def parse_test_name(test_name: str) -> tuple[int, int, int, int]:
    """Extract replica, concurrency, input-token, and output-token counts."""
    match = TEST_NAME_PATTERN.fullmatch(test_name)
    if match is None:
        raise ValueError(
            f"Test name '{test_name}' must match '<replicas>r-<concurrency>c-"
            "<input-tokens>it-<output-tokens>ot'"
        )

    return (
        int(match.group("replicas")),
        int(match.group("concurrency")),
        int(match.group("input_tokens")),
        int(match.group("output_tokens")),
    )


def build_records(
    tables: dict[str, dict[str, dict[str, str]]],
    configuration: str,
) -> list[dict[str, object]]:
    """Join table metrics into one record per test."""
    test_sets = [
        set(tables[RUN_SUMMARY_TITLE]),
        *(set(tables[metric["table"]]) for metric in METRICS),
    ]
    test_names = set.intersection(*test_sets)
    if not test_names:
        raise ValueError("No tests have data in every required table")

    records: list[dict[str, object]] = []
    seen_coordinates: set[tuple[int, int, int, int]] = set()
    for test_name in sorted(test_names):
        replicas, concurrency, input_tokens, output_tokens = parse_test_name(test_name)
        coordinate = (replicas, concurrency, input_tokens, output_tokens)
        if coordinate in seen_coordinates:
            raise ValueError(
                "Multiple tests map to the same replica/concurrency/token coordinate "
                f"{coordinate}"
            )
        seen_coordinates.add(coordinate)

        record: dict[str, object] = {
            "test": test_name,
            "configuration": configuration,
            "replicas": replicas,
            "concurrency": concurrency,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "run_summary": tables[RUN_SUMMARY_TITLE][test_name],
        }
        for index, metric in enumerate(METRICS):
            value = tables[metric["table"]][test_name][metric["column"]]
            try:
                record[f"metric_{index}"] = float(value)
            except ValueError as error:
                raise ValueError(
                    f"Test '{test_name}' has nonnumeric {metric['column']}: {value}"
                ) from error
        if any(not math.isfinite(record[f"metric_{i}"]) for i in range(len(METRICS))):
            raise ValueError(f"Test '{test_name}' has nonfinite metrics")
        records.append(record)

    return sorted(
        records,
        key=lambda row: (
            str(row["configuration"]),
            int(row["input_tokens"]),
            int(row["output_tokens"]),
            int(row["replicas"]),
            int(row["concurrency"]),
        ),
    )
