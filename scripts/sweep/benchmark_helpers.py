"""Internal Python operations used by benchmark_jobs.sh, not a public runner."""

import argparse
import datetime
import json
from pathlib import Path, PurePosixPath
import sys
import time
import uuid


def transient_api_error(stderr_file):
    text = Path(stderr_file).read_text().lower()
    return any(term in text for term in (
        "timeout", "timed out", "connection refused", "connection reset",
        "connection lost", "service unavailable", "unexpected eof",
        "no endpoints available",
    ))


def validate_results_path(directory, root):
    Path(directory).resolve().relative_to(Path(root).resolve())


def results_subpath(directory, root, prefix):
    relative = Path(directory).resolve().relative_to(Path(root).resolve())
    prefix = PurePosixPath(prefix)
    if prefix.is_absolute() or ".." in prefix.parts:
        raise ValueError("Results PVC subpath must be relative without parent traversal")
    return str(prefix / relative.as_posix())


def run_id():
    return uuid.uuid4().hex[:10]


def record_telemetry_window(output, start, end):
    path = Path(output).with_name("telemetry-window.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"start": int(start), "end": int(end)}) + "\n")


def parse_config(experiment_path, profiles_dir):
    import yaml

    experiment_path, profiles_dir = Path(experiment_path), Path(profiles_dir)
    experiment = yaml.safe_load(experiment_path.read_text(encoding="utf-8"))
    spec = experiment["spec"]
    profile_name = spec["benchmark_profile"]
    profile = None
    for profile_path in sorted(profiles_dir.glob("*.yaml")):
        candidate = yaml.safe_load(profile_path.read_text(encoding="utf-8"))
        if candidate.get("metadata", {}).get("name") == profile_name:
            profile = candidate
            break
    if profile is None:
        raise SystemExit(
            f"BenchmarkProfile {profile_name!r}, referenced by {experiment_path}, "
            f"was not found in {profiles_dir}"
        )
    params = profile["spec"]["params"]
    instances = spec["load_generation"]["instances"]
    duration = spec["execution"]["duration_seconds"]
    if type(duration) is not int or duration < 1:
        raise ValueError("Experiment duration_seconds must be a positive integer")
    values = (
        experiment["metadata"]["name"],
        spec["overrides"]["scale"]["replicas"],
        spec["load_generation"]["total_concurrency"],
        spec["load_generation"]["concurrency_per_instance"],
        instances,
        duration,
        profile_name,
        duration,
        str(params["mode"] == "streaming").lower(),
        params["input_tokens"],
        params["output_tokens"],
    )
    return "|".join(map(str, values))


def record_timing_event(output, section, event):
    path = Path(output)
    now = time.time()
    data = json.loads(path.read_text()) if path.exists() else {}
    record = data.setdefault(section, {})
    record[f"{event}_at"] = datetime.datetime.fromtimestamp(
        now, datetime.timezone.utc
    ).isoformat().replace("+00:00", "Z")
    record[f"{event}_unix_seconds"] = now
    if event in ("completed", "failed") and "started_unix_seconds" in record:
        record["duration_seconds"] = round(now - record["started_unix_seconds"], 3)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def matches_selector(selector, labels):
    if any(labels.get(key) != value for key, value in selector.get("matchLabels", {}).items()):
        return False
    for expression in selector.get("matchExpressions", []):
        key, operator = expression["key"], expression["operator"]
        values = expression.get("values", [])
        if operator == "In" and labels.get(key) not in values:
            return False
        if operator == "NotIn" and labels.get(key) in values:
            return False
        if operator == "Exists" and key not in labels:
            return False
        if operator == "DoesNotExist" and key in labels:
            return False
    return True


def load_placement_inputs(deployments_path, pods_path):
    deployments = {
        item["metadata"]["name"]: item
        for item in json.loads(Path(deployments_path).read_text())["items"]
    }
    return deployments, json.loads(Path(pods_path).read_text())["items"]


def build_guidellm_affinity(deployments_path, pods_path, decode, epp, run_id, excluded_nodes="[]", allow_worker_colocation="false"):
    if allow_worker_colocation not in ("true", "false"):
        raise ValueError("allow_worker_colocation must be true or false")
    deployments, pods = load_placement_inputs(deployments_path, pods_path)
    excluded = set(json.loads(excluded_nodes))
    for name in (decode, epp):
        selector = deployments[name]["spec"]["selector"]
        nodes = {
            pod.get("spec", {}).get("nodeName")
            for pod in pods
            if matches_selector(selector, pod.get("metadata", {}).get("labels", {}))
            and pod.get("spec", {}).get("nodeName")
            and pod.get("status", {}).get("phase") not in ("Failed", "Succeeded")
        }
        if not nodes:
            raise SystemExit(f"No scheduled pods found for serving Deployment {name!r}")
        if name == epp or allow_worker_colocation != "true":
            excluded.update(nodes)
    return guidellm_exclusion_affinity(json.dumps(sorted(excluded)), run_id)


def guidellm_exclusion_affinity(excluded_nodes, run_id):
    excluded = set(json.loads(excluded_nodes))
    if not excluded:
        return {}
    return {
        "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [{
                    "matchExpressions": [{
                        "key": "kubernetes.io/hostname",
                        "operator": "NotIn",
                        "values": sorted(excluded),
                    }]
                }]
            }
        },
        "podAntiAffinity": {
            "preferredDuringSchedulingIgnoredDuringExecution": [{
                "weight": 100,
                "podAffinityTerm": {
                    "topologyKey": "kubernetes.io/hostname",
                    "labelSelector": {"matchLabels": {
                        "experiment.psap.redhat.com/orchestrator-run-id": run_id,
                        "experiment.psap.redhat.com/scheduling-role": "loadgen",
                    }},
                },
            }]
        },
    }


def non_ready_pods(document, deployment):
    names = []
    for pod in document["items"]:
        name = pod["metadata"]["name"]
        if not name.startswith(f"{deployment}-"):
            continue
        ready = any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in pod.get("status", {}).get("conditions", [])
        )
        if not ready:
            names.append(name)
    return names


def decode_component_index(document):
    for index, component in enumerate(document["spec"]["components"]):
        if component.get("name", "").lower() == "decode":
            return index
    raise SystemExit("decode component not found in DynamoGraphDeployment")


def job_counts(document):
    items = document["items"]
    succeeded = sum(any(c.get("type") == "Complete" and c.get("status") == "True"
                        for c in job.get("status", {}).get("conditions", [])) for job in items)
    failed = sum(any(c.get("type") == "Failed" and c.get("status") == "True"
                     for c in job.get("status", {}).get("conditions", [])) for job in items)
    return len(items), succeeded, failed


def record_pod_placement(
    deployments_path, pods_path, decode, epp, experiment, run_id, orchestrator_run_id, output
):
    deployments, pods = load_placement_inputs(deployments_path, pods_path)
    decode_selector = deployments[decode]["spec"]["selector"]
    epp_selector = deployments[epp]["spec"]["selector"]
    records = []
    for pod in pods:
        metadata = pod.get("metadata", {})
        labels = metadata.get("labels", {})
        containers = [c.get("name") for c in pod.get("spec", {}).get("containers", [])]
        role = None
        if "guidellm" in containers and labels.get("experiment") == experiment and labels.get("run-id") == run_id:
            role = "guidellm"
        elif (
            "orchestrator" in containers
            and labels.get("experiment.psap.redhat.com/orchestrator-run-id") == orchestrator_run_id
        ):
            role = "orchestrator"
        elif matches_selector(decode_selector, labels):
            role = "decode"
        elif matches_selector(epp_selector, labels):
            role = "epp"
        if role is None:
            continue
        ready = any(
            condition.get("type") == "Ready" and condition.get("status") == "True"
            for condition in pod.get("status", {}).get("conditions", [])
        )
        records.append({
            "role": role,
            "pod": metadata.get("name"),
            "uid": metadata.get("uid"),
            "node": pod.get("spec", {}).get("nodeName"),
            "node_selector": pod.get("spec", {}).get("nodeSelector", {}),
            "phase": pod.get("status", {}).get("phase"),
            "ready": ready,
            "pod_ip": pod.get("status", {}).get("podIP"),
            "host_ip": pod.get("status", {}).get("hostIP"),
            "containers": containers,
            "start_time": pod.get("status", {}).get("startTime"),
        })
    document = {
        "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "namespace": pods[0].get("metadata", {}).get("namespace") if pods else None,
        "experiment": experiment,
        "pods": sorted(records, key=lambda item: (item["role"], item["pod"] or "")),
    }
    Path(output).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")


def update_active_scenario(status_file, name, results_dir):
    path = Path(status_file)
    data = json.loads(path.read_text())
    data.update(active_scenario=name, scenario_results=results_dir, updated_at=time.time())
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def main():
    operations = {
        "transient-api-error": transient_api_error,
        "validate-results-path": validate_results_path,
        "results-subpath": results_subpath,
        "run-id": run_id,
        "telemetry-window": record_telemetry_window,
        "parse-config": parse_config,
        "record-timing": record_timing_event,
        "guidellm-affinity": build_guidellm_affinity,
        "guidellm-exclusion-affinity": guidellm_exclusion_affinity,
        "pod-placement": record_pod_placement,
        "active-scenario": update_active_scenario,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=[*operations, "not-ready-pods", "decode-component-index", "job-counts", "deployment-selector", "active-jobs"])
    parser.add_argument("arguments", nargs="*")
    args = parser.parse_args()
    if args.operation == "deployment-selector":
        selector = json.load(sys.stdin)["spec"]["selector"]
        terms = [f"{key}={value}" for key, value in selector.get("matchLabels", {}).items()]
        for expression in selector.get("matchExpressions", []):
            key, operator = expression["key"], expression["operator"]
            if operator in ("In", "NotIn"):
                terms.append(f"{key} {'in' if operator == 'In' else 'notin'} ({','.join(expression['values'])})")
            else:
                terms.append(("!" if operator == "DoesNotExist" else "") + key)
        if not terms:
            raise ValueError("Refusing an empty serving-pod selector")
        print(",".join(terms))
    elif args.operation == "active-jobs":
        for job in json.load(sys.stdin)["items"]:
            if not any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
                       for c in job.get("status", {}).get("conditions", [])):
                print(job["metadata"]["name"])
    elif args.operation == "not-ready-pods":
        for name in non_ready_pods(json.load(sys.stdin), *args.arguments):
            print(name)
    elif args.operation == "decode-component-index":
        print(decode_component_index(json.load(sys.stdin)))
    elif args.operation == "job-counts":
        print(*job_counts(json.load(sys.stdin)))
    else:
        result = operations[args.operation](*args.arguments)
        if args.operation == "transient-api-error":
            raise SystemExit(0 if result else 1)
        if isinstance(result, dict):
            print(json.dumps(result, separators=(",", ":")))
        elif result is not None:
            print(result)


if __name__ == "__main__":
    main()
