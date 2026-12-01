#!/usr/bin/env python3
"""Consolidate GuideLLM result tables from per-test log files."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
NATURAL_PART = re.compile(r"(\d+)")
TEST_DIRECTORY_PATTERN = re.compile(r"^\d+r-\d+c-\d+it-\d+ot$")
PYTHON_FAILURE_PATTERN = re.compile(
    r"(?:"
    r"Traceback \(most recent call last\):"
    r"|\b[A-Za-z_][\w.]*(?:Error|Exception|Warning)\s*:"
    r"|\b(?:error|exception|warning)\b"
    r")",
    re.IGNORECASE,
)

TABLE_COLUMNS = {
    "Run Summary Info": [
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
    ],
    "Request Token Statistics": [
        "Strategy",
        "Input/req median",
        "Input/req p95",
        "Output/req median",
        "Output/req p95",
        "Total/req median",
        "Total/req p95",
        "Stream iterations median",
        "Stream iterations p95",
        "Output/iteration median",
        "Output/iteration p95",
    ],
    "Request Latency Statistics": [
        "Strategy",
        "Latency median (s)",
        "Latency p95 (s)",
        "TTFT median (ms)",
        "TTFT p95 (ms)",
        "TTFOT median (ms)",
        "TTFOT p95 (ms)",
        "ITL median (ms)",
        "ITL p95 (ms)",
        "TPOT median (ms)",
        "TPOT p95 (ms)",
    ],
    "Server Throughput Statistics": [
        "Strategy",
        "Concurrency median",
        "Concurrency mean",
        "Requests/s mean",
        "Input tokens/s",
        "Output tokens/s",
        "Total tokens/s",
    ],
}


def natural_key(value: str) -> list[object]:
    """Return a key that sorts embedded numbers numerically."""
    return [
        int(part) if part.isdigit() else part.lower()
        for part in NATURAL_PART.split(value)
    ]


def parse_pipe_row(line: str) -> list[str]:
    """Parse one GuideLLM pipe-delimited table row."""
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def extract_table_row(text: str, title: str, expected_columns: int) -> list[str] | None:
    """Extract the first data row following a GuideLLM table title."""
    lines = ANSI_ESCAPE.sub("", text).splitlines()

    for title_index, line in enumerate(lines):
        if title not in line:
            continue

        for candidate in lines[title_index + 1 :]:
            stripped = candidate.strip()
            if not stripped:
                continue
            if not stripped.startswith("|"):
                break

            cells = parse_pipe_row(stripped)
            if all(re.fullmatch(r"[-=]+", cell) for cell in cells):
                continue
            if len(cells) == expected_columns and cells[0].lower() not in {
                "benchmark",
                "strategy",
                "",
            }:
                return cells

    return None


def contains_possible_failure(text: str) -> bool:
    """Check after the first 46 log lines for failure markers."""
    lines = ANSI_ESCAPE.sub("", text).splitlines()
    for line in lines[46:]:
        if line.lstrip().startswith("|"):
            continue
        if PYTHON_FAILURE_PATTERN.search(line):
            return True
    return False


def render_table(headers: list[str], rows: list[list[str]]) -> str:
    """Render rows as a plain-text table."""
    widths = [len(header) for header in headers]
    for row in rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))

    separator = "+-" + "-+-".join("-" * width for width in widths) + "-+"

    def render_row(row: list[str]) -> str:
        return (
            "| "
            + " | ".join(value.ljust(widths[index]) for index, value in enumerate(row))
            + " |"
        )

    return "\n".join(
        [separator, render_row(headers), separator]
        + [render_row(row) for row in rows]
        + [separator]
    )


def find_logs(results_dir: Path) -> list[tuple[str, Path]]:
    """Find log files one directory below the results directory."""
    logs: list[tuple[str, Path]] = []
    subdirectories = sorted(
        (path for path in results_dir.iterdir() if path.is_dir() and path.name != ".attempts"),
        key=lambda path: natural_key(path.name),
    )

    invalid_subdirectories = [
        path.name
        for path in subdirectories
        if TEST_DIRECTORY_PATTERN.fullmatch(path.name) is None
    ]
    if invalid_subdirectories:
        invalid_list = "\n  ".join(invalid_subdirectories)
        raise ValueError(
            "Invalid result subdirectory name(s); expected "
            "'<replicas>r-<concurrency>c-<input>it-<output>ot':\n"
            f"  {invalid_list}"
        )

    for subdirectory in subdirectories:
        for log_path in sorted(subdirectory.glob("*.log"), key=lambda path: path.name):
            logs.append((subdirectory.name, log_path))

    return logs


def decimal_places(value: str) -> int:
    """Return the number of decimal places used by a numeric string."""
    return max(0, -Decimal(value).as_tuple().exponent)


def aggregate_numbers(values: list[str], operation: str) -> str:
    """Sum, average, or find the maximum of numeric table cells."""
    try:
        numbers = [Decimal(value) for value in values]
    except InvalidOperation as error:
        raise ValueError(f"Cannot aggregate nonnumeric values: {values}") from error

    if operation == "sum":
        result = sum(numbers, Decimal(0))
    elif operation == "average":
        result = sum(numbers, Decimal(0)) / len(numbers)
    elif operation == "max":
        result = max(numbers)
    else:
        raise ValueError(f"Unknown aggregation operation: {operation}")

    places = max(decimal_places(value) for value in values)
    return f"{result:.{places}f}"


def aggregate_table_rows(title: str, rows: list[list[str]]) -> list[str]:
    """Combine rows emitted by parallel load generators for one test."""
    if len(rows) == 1:
        return rows[0]

    strategies = list(dict.fromkeys(row[0] for row in rows))
    strategy = strategies[0] if len(strategies) == 1 else ",".join(strategies)

    if title == "Run Summary Info":
        # Start/end describe the overall wall-clock window. Durations are not
        # additive because the load generators run concurrently, while request
        # and token counters are additive.
        return [
            strategy,
            min(row[1] for row in rows),
            max(row[2] for row in rows),
            aggregate_numbers([row[3] for row in rows], "max"),
            aggregate_numbers([row[4] for row in rows], "max"),
            aggregate_numbers([row[5] for row in rows], "max"),
            *[
                aggregate_numbers([row[index] for row in rows], "sum")
                for index in range(6, len(rows[0]))
            ],
        ]

    if title in {"Request Token Statistics", "Request Latency Statistics"}:
        # Per-request distribution statistics cannot be added. Their exact
        # combined percentiles require raw requests, so use the mean across
        # load generators as the most useful approximation.
        return [
            strategy,
            *[
                aggregate_numbers([row[index] for row in rows], "average")
                for index in range(1, len(rows[0]))
            ],
        ]

    # Concurrency and throughput from parallel load generators are additive.
    return [
        strategy,
        *[
            aggregate_numbers([row[index] for row in rows], "sum")
            for index in range(1, len(rows[0]))
        ],
    ]


def consolidate(
    results_dir: Path, output_path: Path
) -> tuple[int, list[str], list[str]]:
    """Parse logs and write the consolidated report."""
    logs = find_logs(results_dir)
    if not logs:
        raise ValueError(f"No log files found under {results_dir}")

    rows_by_table: dict[str, list[list[str]]] = {title: [] for title in TABLE_COLUMNS}
    warnings: list[str] = []
    failures: list[str] = []

    logs_by_test: dict[str, list[Path]] = {}
    for test_name, log_path in logs:
        logs_by_test.setdefault(test_name, []).append(log_path)

    for test_name, test_logs in logs_by_test.items():
        extracted_by_table: dict[str, list[list[str]]] = {
            title: [] for title in TABLE_COLUMNS
        }
        for log_path in test_logs:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            if contains_possible_failure(text):
                failures.append(
                    f"{log_path}: this log file contains possible test failure scenarios"
                )
            for title, columns in TABLE_COLUMNS.items():
                row = extract_table_row(text, title, len(columns))
                if row is None:
                    warnings.append(f"{log_path}: missing or malformed '{title}' table")
                    continue
                extracted_by_table[title].append(row)

        for title, extracted_rows in extracted_by_table.items():
            if extracted_rows:
                rows_by_table[title].append(
                    [test_name, *aggregate_table_rows(title, extracted_rows)]
                )

    report_parts = [
        "GuideLLM Consolidated Benchmark Results",
        f"Source directory: {results_dir}",
        (
            "Multiple logs per test: counters, concurrency, and throughput are summed; "
            "duration uses the maximum; per-request medians and p95 values are averaged."
        ),
    ]
    for title, columns in TABLE_COLUMNS.items():
        rows = rows_by_table[title]
        report_parts.extend(["", title, render_table(["Test", *columns], rows)])

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(report_parts) + "\n", encoding="utf-8")
    return len(logs), warnings, failures
