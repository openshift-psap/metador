#!/usr/bin/env python3
"""Blocking Gateway API and streaming checks for simulator and GPU runs."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request


def current_conditions(resource, required):
    generation = resource["metadata"]["generation"]
    conditions = resource.get("status", {}).get("conditions", [])
    return all(
        any(
            c.get("type") == kind
            and c.get("status") == "True"
            and c.get("observedGeneration") == generation
            for c in conditions
        )
        for kind in required
    )


def read_stream(response, started, min_chunks=2):
    arrivals, usage, done, model = [], None, False, None
    for raw in response:
        if not raw.startswith(b"data:"):
            continue
        data = raw[5:].strip()
        if data == b"[DONE]":
            done = True
            break
        item = json.loads(data)
        if item.get("error"):
            raise RuntimeError(str(item["error"]))
        model = item.get("model", model)
        if item.get("usage"):
            usage = item["usage"]
        for choice in item.get("choices", []):
            delta = choice.get("delta", {})
            if any(delta.get(field) for field in ("content", "reasoning", "reasoning_content")):
                arrivals.append(time.monotonic())
    if not done or len(arrivals) < min_chunks:
        raise RuntimeError("Incomplete SSE response or insufficient content chunks")
    return {
        "ttft_ms": (arrivals[0] - started) * 1000,
        "itl_ms": statistics.median(
            (b - a) * 1000 for a, b in zip(arrivals, arrivals[1:])
        )
        if len(arrivals) > 1
        else None,
        "content_chunks": len(arrivals),
        "usage": usage,
        "model": model,
    }


def stream_probe(args):
    def scheduling_count():
        with urllib.request.urlopen(args.epp_metrics_target, timeout=20) as response:
            text = response.read().decode()
        return sum(
            float(line.split()[-1])
            for line in text.splitlines()
            if line.startswith("llm_d_epp_scheduler_attempts_total")
        )

    before = scheduling_count() if args.epp_metrics_target else None

    def request_one(_):
        body = {
            "model": args.model,
            "messages": [{"role": "user", "content": "test " * args.input_tokens}],
            "max_tokens": args.output_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        real_backend = getattr(args, "real_backend", False)
        if not real_backend:
            body["ignore_eos"] = True
        request = urllib.request.Request(
            args.target.rstrip("/") + "/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "X-Gateway-Model-Name": getattr(args, "gateway_model", args.model),
            },
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                sample = (
                    read_stream(response, started, min_chunks=1)
                    if real_backend
                    else read_stream(response, started)
                )
        except urllib.error.HTTPError as error:
            response_body = error.read().decode("utf-8", errors="replace").strip()
            detail = response_body or error.reason
            raise RuntimeError(
                f"HTTP {error.code} from {request.full_url}: {detail}"
            ) from error
        count = (sample["usage"] or {}).get(
            "completion_tokens", sample["content_chunks"]
        )
        if not real_backend and count != args.output_tokens:
            raise RuntimeError(
                f"Expected {args.output_tokens} output tokens, received {count}"
            )
        if sample["model"] != args.model:
            raise RuntimeError(f"Unexpected response model: {sample['model']}")
        return sample

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        samples = list(pool.map(request_one, range(args.requests)))
    after = scheduling_count() if args.epp_metrics_target else None
    if before is not None and after - before < args.requests:
        raise RuntimeError(
            "Streaming response did not produce the expected EPP scheduling activity"
        )
    return {
        "requests": len(samples),
        "epp_scheduling_delta": None if before is None else after - before,
        "ttft_ms": statistics.median(x["ttft_ms"] for x in samples),
        "itl_ms": statistics.median(
            x["itl_ms"] for x in samples if x["itl_ms"] is not None
        )
        if any(x["itl_ms"] is not None for x in samples)
        else None,
        "samples": samples,
    }


def kube(args, *command, input=None):
    return subprocess.check_output(
        ["kubectl", "-n", args.namespace, *command],
        input=input,
        text=True,
        stderr=subprocess.STDOUT,
    )


def check_control_plane(args):
    gateway = json.loads(kube(args, "get", "gateway", args.gateway, "-o", "json"))
    if not current_conditions(gateway, ["Accepted", "Programmed"]):
        raise RuntimeError(
            "Gateway is not Accepted and Programmed for its current generation"
        )
    route = json.loads(kube(args, "get", "httproute", args.route, "-o", "json"))
    parents = [
        p
        for p in route.get("status", {}).get("parents", [])
        if p.get("parentRef", {}).get("name") == args.gateway
        and p.get("parentRef", {}).get("namespace", args.namespace) == args.namespace
    ]
    if not any(
        current_conditions(
            {"metadata": route["metadata"], "status": p}, ["Accepted", "ResolvedRefs"]
        )
        for p in parents
    ):
        raise RuntimeError(
            "HTTPRoute is not Accepted and ResolvedRefs for the selected gateway"
        )
    pool_name = getattr(args, "pool", "sim")
    backends = [
        b
        for rule in route.get("spec", {}).get("rules", [])
        for b in rule.get("backendRefs", [])
    ]
    if not backends or any(
        b.get("kind", "Service") != "InferencePool"
        or b.get("name") != pool_name
        or b.get("namespace", args.namespace) != args.namespace
        for b in backends
    ):
        raise RuntimeError("HTTPRoute must point to the selected InferencePool")
    pool = json.loads(kube(args, "get", "inferencepool", pool_name, "-o", "json"))
    if pool["spec"]["endpointPickerRef"].get("failureMode") != "FailClose":
        raise RuntimeError(
            "FailClose is required so route validation cannot bypass EPP"
        )
    for name in [
        getattr(args, "decode_deployment", "sim-decode"),
        getattr(args, "epp_deployment", "sim-epp"),
    ]:
        deployment = json.loads(kube(args, "get", "deployment", name, "-o", "json"))
        desired = deployment["spec"].get("replicas", 1)
        status = deployment.get("status", {})
        if (
            not desired
            or status.get("observedGeneration", 0)
            < deployment["metadata"]["generation"]
            or status.get("readyReplicas", 0) != desired
        ):
            raise RuntimeError(f"{name} is not fully Ready")
    return {"gateway": gateway, "route": route, "pool": pool}


def remote_probe(args):
    if getattr(args, "local_probe", False):
        # GPU EPP metrics require bearer-token authentication by default. The
        # FailClose control-plane check plus a successful gateway request proves
        # that EPP handled the route without weakening metrics authentication.
        return stream_probe(args)

    epp = getattr(args, "epp_deployment", "sim-epp")
    metrics = (
        args.epp_metrics_target
        or f"http://{epp}.{args.namespace}.svc.cluster.local:9090/metrics"
    )
    script = Path(__file__).read_text()
    extra = ["--epp-metrics-target", metrics] if args.command == "check" else []
    if getattr(args, "real_backend", False):
        extra += ["--real-backend"]
    output = kube(
        args,
        "exec",
        "-i",
        getattr(args, "client_pod", "sim-route-client"),
        "--",
        "python3",
        "-",
        "stream-probe",
        "--target",
        args.target,
        "--model",
        args.model,
        "--input-tokens",
        str(args.input_tokens),
        "--output-tokens",
        str(args.output_tokens),
        "--requests",
        str(args.requests),
        "--concurrency",
        str(args.concurrency),
        *extra,
        input=script,
    )
    return json.loads(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "stream-probe"])
    parser.add_argument("--namespace", default="llm-d-sim")
    parser.add_argument("--gateway", default="llm-d-inference-gateway")
    parser.add_argument("--route", default="sim")
    parser.add_argument("--pool", default="sim")
    parser.add_argument("--decode-deployment", default="sim-decode")
    parser.add_argument("--epp-deployment", default="sim-epp")
    parser.add_argument("--client-pod", default="sim-route-client")
    parser.add_argument(
        "--local-probe",
        action="store_true",
        help="Run the HTTP probe in this process instead of execing into a client pod",
    )
    parser.add_argument(
        "--real-backend",
        action="store_true",
        help="Accept EOS and tokenizer-dependent output length",
    )
    parser.add_argument("--target", required=True)
    parser.add_argument("--model", default="Qwen/Qwen3-0.6B")
    parser.add_argument("--input-tokens", type=int, default=128)
    parser.add_argument("--output-tokens", type=int, default=128)
    parser.add_argument("--requests", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--epp-metrics-target")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    if args.command == "stream-probe":
        print(json.dumps(stream_probe(args)))
        return
    deadline = time.monotonic() + args.timeout
    attempts = []
    result = None
    while True:
        try:
            control = check_control_plane(args)
            result = remote_probe(args)
            result.update(control=control, attempts=attempts, validated_at=time.time())
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(result, indent=2) + "\n")
            print(
                json.dumps(
                    {k: v for k, v in result.items() if k not in ["samples", "control"]}
                )
            )
            return
        except (
            subprocess.CalledProcessError,
            RuntimeError,
            ValueError,
            OSError,
        ) as error:
            attempts.append({"at": time.time(), "error": str(error)})
            print(f"Validation blocked: {error}", file=sys.stderr)
            if time.monotonic() >= deadline:
                if args.output:
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    args.output.write_text(
                        json.dumps(
                            {
                                "failed": True,
                                "attempts": attempts,
                                "measurement": result,
                            },
                            indent=2,
                        )
                        + "\n"
                    )
                raise SystemExit(1)
            time.sleep(10)


if __name__ == "__main__":
    main()
