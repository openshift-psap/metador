#!/usr/bin/env python3
"""Validate a prepared Dynamo routing component and streaming response."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import time
from .config import load_script


def validate(args):
    def kube(*argv):
        return json.loads(
            subprocess.check_output(["kubectl", "-n", args.namespace, *argv], text=True)
        )

    graph = kube("get", "dynamographdeployment", args.graph_deployment, "-o", "json")
    components = graph["spec"]["components"]
    epp_component = os.environ.get("DYNAMO_EPP_COMPONENT")
    if not any(
        c["type"] == "epp"
        and (epp_component is None or c["name"] == epp_component)
        for c in components
    ) or not any(
        c["name"] == "decode" for c in components
    ):
        raise RuntimeError(
            "Dynamo graph requires the configured EPP and decode components"
        )
    deployments = kube(
        "get",
        "deployments",
        "-l",
        f"nvidia.com/dynamo-graph-deployment-name={args.graph_deployment}",
        "-o",
        "json",
    )["items"]
    if not deployments:
        raise RuntimeError("No Dynamo deployments found for the graph")
    wanted = json.loads(os.environ.get("DYNAMO_EPP_LIMITS", "{}"))
    for deployment in deployments:
        spec, status = deployment["spec"], deployment.get("status", {})
        if (
            not spec.get("replicas")
            or status.get("observedGeneration", 0)
            < deployment["metadata"].get("generation", 1)
            or status.get("readyReplicas", 0) != spec["replicas"]
        ):
            raise RuntimeError(
                f"Dynamo deployment is not ready: {deployment['metadata']['name']}"
            )
    for deployment in deployments:
        component = (
            deployment["metadata"].get("labels", {}).get("nvidia.com/dynamo-component")
        )
        if component in wanted:
            selector = ",".join(
                f"{key}={value}"
                for key, value in deployment["spec"]["selector"]["matchLabels"].items()
            )
            pods = kube("get", "pods", "-l", selector, "-o", "json")["items"]
            pods = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
            if not pods:
                raise RuntimeError("No live Dynamo EPP pods")
            for pod in pods:
                for container in pod["spec"]["containers"]:
                    if (
                        container["name"] in wanted[component]
                        and container.get("resources", {}).get("limits", {})
                        != wanted[component][container["name"]]
                    ):
                        raise RuntimeError("Admission changed Dynamo EPP limits")
    skip_http_probe = getattr(args, "skip_http_probe", False)
    if skip_http_probe:
        result = {"http_probe_skipped": True}
    else:
        if not args.target:
            raise ValueError("--target is required unless --skip-http-probe is used")
        args.epp_metrics_target = None
        args.requests = args.concurrency = 1
        args.real_backend = os.environ.get("REAL_BACKEND", "false") == "true"
        result = load_script("sim_validation").stream_probe(args)
    result.update(
        validated_at=time.time(),
        graph_deployment=args.graph_deployment,
        validation=(
            "Dynamo deployment readiness"
            if skip_http_probe
            else "Dynamo Gateway HTTP streaming"
        ),
        deployments=[d["metadata"]["name"] for d in deployments],
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--graph-deployment", required=True)
    parser.add_argument("--target")
    parser.add_argument("--skip-http-probe", action="store_true")
    parser.add_argument("--model", required=True)
    parser.add_argument("--input-tokens", type=int, required=True)
    parser.add_argument("--output-tokens", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    if not args.skip_http_probe and not args.target:
        parser.error("--target is required unless --skip-http-probe is used")
    deadline = time.monotonic() + args.timeout
    attempts = []
    while True:
        try:
            result = validate(args)
            result["attempts"] = attempts
            args.output.write_text(json.dumps(result, indent=2) + "\n")
            return
        except (
            subprocess.CalledProcessError,
            RuntimeError,
            ValueError,
            OSError,
        ) as error:
            attempts.append({"error": str(error), "at": time.time()})
            if time.monotonic() >= deadline:
                args.output.write_text(
                    json.dumps({"failed": True, "attempts": attempts}) + "\n"
                )
                raise SystemExit(1)
            time.sleep(5)


if __name__ == "__main__":
    main()
