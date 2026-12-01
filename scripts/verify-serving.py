#!/usr/bin/env python3
"""Validate an existing serving deployment without changing cluster resources."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import sys
import time
from urllib.parse import urlsplit
import urllib.request
from sweep.backends import backend_hooks
from sweep.config import checked_config
from sweep.engine import Context, atomic_json
from sweep.helpers import experiments
from sweep import sim_validation


def fetch_served_model(target, configured_model):
    """Fetch the OpenAI-compatible served model ID through the local forward."""
    url = target.rstrip("/") + "/v1/models"
    request = urllib.request.Request(
        url,
        headers={"X-Gateway-Model-Name": configured_model},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    models = [
        item.get("id")
        for item in payload.get("data", [])
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    ]
    if configured_model in models:
        return configured_model
    if len(models) == 1:
        return models[0]
    if not models:
        raise RuntimeError(f"No model IDs returned by {url}")
    raise RuntimeError(
        f"Configured model {configured_model!r} is not served; available models: "
        + ", ".join(models)
    )


@contextmanager
def port_forward(namespace, target, timeout=30):
    """Forward a configured Kubernetes Service to an ephemeral localhost port."""
    parsed = urlsplit(target)
    service = parsed.hostname.split(".", 1)[0]
    remote_port = parsed.port or 80
    command = [
        "kubectl",
        "--request-timeout=30s",
        "-n",
        namespace,
        "port-forward",
        "--address=127.0.0.1",
        f"service/{service}",
        f":{remote_port}",
    ]
    print("+", " ".join(command), flush=True)
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=os.environ.copy(),
    )
    output = []
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                remaining = process.stdout.read()
                if remaining:
                    output.append(remaining)
                raise RuntimeError(
                    "kubectl port-forward exited before becoming ready: "
                    + "".join(output).strip()
                )
            events = selector.select(
                timeout=max(0, min(1, deadline - time.monotonic()))
            )
            if not events:
                continue
            line = process.stdout.readline()
            if line:
                output.append(line)
                print(line, end="", flush=True)
                match = re.search(r"Forwarding from 127\.0\.0\.1:(\d+)\b", line)
                if match:
                    local_port = int(match.group(1))
                    yield f"http://127.0.0.1:{local_port}", service, remote_port
                    return
        raise RuntimeError(
            "Timed out waiting for kubectl port-forward: " + "".join(output).strip()
        )
    finally:
        selector.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def validate_dynamo_deployment(ctx, profile, output_dir):
    """Validate Dynamo readiness, then probe HTTP through a local port-forward."""
    config = ctx.config
    readiness = output_dir / "deployment-readiness.json"
    ctx.command(
        [
            sys.executable,
            "-m",
            "sweep.dynamo_validation",
            "--namespace",
            config["namespace"],
            "--graph-deployment",
            config["release"],
            "--model",
            config["model"],
            "--input-tokens",
            profile["input_tokens"],
            "--output-tokens",
            profile["output_tokens"],
            "--skip-http-probe",
            "--output",
            readiness,
        ]
    )
    if not readiness.is_file():
        raise RuntimeError("Dynamo readiness validation did not produce its result file")
    with port_forward(config["namespace"], config["target"]) as (
        local_target,
        service,
        remote_port,
    ):
        served_model = fetch_served_model(local_target, config["model"])
        atomic_json(
            output_dir / "model-discovery.json",
            {
                "configured_model": config["model"],
                "served_model": served_model,
                "port_forward_service": service,
                "port_forward_remote_port": remote_port,
            },
        )
        print(
            f"Discovered served model {served_model!r} through service/{service}",
            flush=True,
        )
        arguments = argparse.Namespace(
            target=local_target,
            model=served_model,
            gateway_model=config["model"],
            input_tokens=profile["input_tokens"],
            output_tokens=profile["output_tokens"],
            requests=1,
            concurrency=1,
            epp_metrics_target=None,
            real_backend=config["backend"] == "dynamo-gpu",
        )
        probe = sim_validation.stream_probe(arguments)
    result = json.loads(readiness.read_text())
    result.update(
        validation="Dynamo deployment readiness and local port-forward HTTP streaming",
        port_forward_service=service,
        port_forward_remote_port=remote_port,
        configured_model=config["model"],
        served_model=served_model,
        http_probe=probe,
    )
    validation = output_dir / "deployment-validation.json"
    atomic_json(validation, result)
    return validation


def validate_deployment(config, ctx, output_dir):
    """Run the same backend and route checks used before a sweep starts."""
    hooks = backend_hooks(config)
    hooks.prepare(ctx)
    matrix = experiments(ctx.config)
    profile_name = next(iter(ctx.config["profiles"]))
    profile = matrix[profile_name][0]
    if ctx.config["backend"].startswith("dynamo-"):
        validation = validate_dynamo_deployment(ctx, profile, output_dir)
    else:
        validation = output_dir / "deployment-validation.json"
        hooks.validate(ctx, profile, validation)
    if not validation.is_file():
        raise RuntimeError("Deployment validation did not produce its result file")
    summary = {
        "backend": ctx.config["backend"],
        "namespace": ctx.config["namespace"],
        "release": ctx.config["release"],
        "model": ctx.config["model"],
        "profile": profile_name,
        "validation": str(validation),
        "cluster_resources_changed": False,
    }
    atomic_json(output_dir / "validation-summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--output-dir",
        type=Path,
        help=(
            "Output directory (defaults to the validation subdirectory beneath "
            "the config file's parent directory)"
        ),
    )
    parser.add_argument("--kubeconfig")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config_path = args.config.resolve()
    config = checked_config(config_path)
    output_dir = args.output_dir or config_path.parent / "validation"
    if not args.dry_run and not args.kubeconfig:
        parser.error("--kubeconfig is required for deployment validation")
    if args.kubeconfig:
        os.environ["KUBECONFIG"] = args.kubeconfig
    if args.dry_run:
        print(
            json.dumps(
                {
                    "backend": config["backend"],
                    "namespace": config["namespace"],
                    "release": config["release"],
                    "model": config["model"],
                    "validation_only": True,
                    "cluster_resources_changed": False,
                    "benchmarks_launched": False,
                },
                indent=2,
            )
        )
        return
    output_dir.mkdir(parents=True, exist_ok=True)
    ctx = Context(config, output_dir)
    ctx.command(["kubectl", "config", "current-context"])
    ctx.command(["kubectl", "get", "namespace", config["namespace"]])
    ctx.assert_idle()
    summary = validate_deployment(config, ctx, output_dir)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
