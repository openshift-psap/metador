"""Common Dynamo-style simulator result naming and checkpoint paths."""

import datetime
import json
import re


def configuration_name(variant, profile):
    if variant not in ("default", "no-limits"):
        raise ValueError(f"Unknown resource variant: {variant}")
    workload = profile.removeprefix("sim-")
    if workload not in ("streaming", "short-output", "long-output", "long-input"):
        raise ValueError(f"Unknown workload: {profile}")
    return variant + ("" if workload == "streaming" else "-" + workload)


def initialize_layout(directory, resume=False):
    record = directory / "results-layout.json"
    if record.exists():
        layout = json.loads(record.read_text())
        if layout.get("format") != "dynamo-v1" or not re.fullmatch(
            r"\d{8}-\d{6}", layout.get("timestamp", "")
        ):
            raise ValueError("Unsupported results layout checkpoint")
        return layout
    if resume:
        raise ValueError("Current shared-layout checkpoint required for resume")
    timestamp = (
        directory.name
        if re.fullmatch(r"\d{8}-\d{6}", directory.name)
        else datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    layout = {"format": "dynamo-v1", "timestamp": timestamp}
    temporary = record.with_suffix(".tmp")
    temporary.write_text(json.dumps(layout, indent=2) + "\n")
    temporary.replace(record)
    return layout


def result_path(root, namespace, directory, variant, profile):
    record = directory / "results-layout.json"
    if not record.exists():
        raise ValueError("Current shared-layout checkpoint required")
    layout = initialize_layout(directory)
    return (
        root
        / "results"
        / namespace
        / configuration_name(variant, profile)
        / layout["timestamp"]
    )
