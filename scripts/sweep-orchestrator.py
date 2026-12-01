#!/usr/bin/env python3
"""Prepare and manage sweep orchestrator Jobs."""

import argparse
import hashlib
from pathlib import Path
import sys
import re
import json
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from urllib.parse import urlsplit
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from sweep.config import checked_config
from sweep.result_artifacts import require_rwx

GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "sweep-orchestrator"
RUN_ID_LABEL = "experiment.psap.redhat.com/orchestrator-run-id"
LOG_RETRY_ATTEMPTS = 60
LOG_RETRY_DELAY_SECONDS = 10


def info(message):
    """Print a green informational status message."""
    print(f"{GREEN}[INFO] {message}{RESET}", flush=True)


def warning(message):
    """Print a yellow warning message."""
    print(f"{YELLOW}[WARNING] {message}{RESET}", file=sys.stderr, flush=True)


def error(message):
    """Print a red error message."""
    print(f"{RED}[ERROR] {message}{RESET}", file=sys.stderr, flush=True)


def yaml_output_path(value):
    """Parse an explicit YAML output filename."""
    path = Path(value)
    if path.suffix.lower() not in (".yaml", ".yml"):
        raise argparse.ArgumentTypeError(
            "--output must include a .yaml or .yml filename"
        )
    return path


def validate_run_id(run_id):
    """Validate the persistent run directory name."""
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,40}[a-z0-9])?", run_id):
        raise ValueError("run-id must be a Kubernetes name of at most 42 characters")


def default_job_name(release, run_id):
    """Build a run-specific Kubernetes Job name within the DNS label limit."""
    value = f"{release}-orchestrator-{run_id}"
    if len(value) <= 63:
        return value
    digest = hashlib.sha256(value.encode()).hexdigest()[:8]
    return value[: 63 - len(digest) - 1].rstrip("-") + "-" + digest


def selected_job_name(config, run_id, requested_name=None):
    """Resolve and validate the orchestrator Job name."""
    name = requested_name or default_job_name(config["release"], run_id)
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        raise ValueError("job-name must be a Kubernetes name of at most 63 characters")
    return name


def ensure_job_absent(config, run_id, requested_name=None, kubeconfig=None):
    """Reject a prepare request whose selected Kubernetes Job already exists."""
    namespace = config["namespace"]
    name = selected_job_name(config, run_id, requested_name)
    existing = kubectl_json(
        "-n",
        namespace,
        "get",
        "job",
        name,
        kubeconfig=kubeconfig,
        allow_not_found=True,
    )
    if existing is not None:
        delete_command = [
            *kubectl_base(kubeconfig),
            "-n",
            namespace,
            "delete",
            "job",
            name,
        ]
        error(
            f"Orchestrator Job {namespace}/{name} already exists. Use a different "
            f"Job name with --job-name, or delete the existing Job with:\n"
            f"{shlex.join(delete_command)}"
        )
        raise ValueError(f"Orchestrator Job already exists: {namespace}/{name}")
    info(f"Orchestrator Job name is available: {namespace}/{name}")
    return name


def kubectl_json(*arguments, kubeconfig=None, allow_not_found=False):
    """Read one Kubernetes resource as JSON using the selected context."""
    command = ["kubectl"]
    if kubeconfig:
        command += ["--kubeconfig", str(kubeconfig)]
    command += [*arguments, "-o", "json"]
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode == 0:
        return json.loads(result.stdout)
    message = result.stderr.strip() or result.stdout.strip()
    if allow_not_found and "NotFound" in message:
        return None
    raise RuntimeError(f"{' '.join(command)} failed: {message}")


def discover_fs_group(namespace, kubeconfig=None):
    """Resolve a namespace group from OpenShift allocation or admitted pods."""
    resource = kubectl_json("get", "namespace", namespace, kubeconfig=kubeconfig)
    annotations = resource.get("metadata", {}).get("annotations", {})
    keys = (
        "openshift.io/sa.scc.supplemental-groups",
        "openshift.io/sa.scc.uid-range",
    )
    for key in keys:
        allocation = annotations.get(key, "").split(",", 1)[0].strip()
        if not allocation:
            continue
        start = allocation.split("/", 1)[0].split("-", 1)[0]
        try:
            value = int(start)
        except ValueError as error:
            raise RuntimeError(
                f"Namespace annotation {key} has an invalid range: {allocation!r}"
            ) from error
        if value < 0:
            raise RuntimeError(f"Namespace annotation {key} has a negative group")
        return value, key

    # Vanilla Kubernetes namespaces do not carry OpenShift allocation
    # annotations. Reuse a non-root identity already admitted in this namespace
    # instead of guessing a cluster-specific group.
    pods = kubectl_json(
        "-n", namespace, "get", "pods", kubeconfig=kubeconfig
    ).get("items", [])
    for pod in pods:
        pod_name = pod.get("metadata", {}).get("name", "unknown")
        for status in pod.get("status", {}).get("containerStatuses", []):
            linux = status.get("user", {}).get("linux", {})
            candidates = [
                *(linux.get("supplementalGroups") or []),
                linux.get("gid"),
                linux.get("uid"),
            ]
            for candidate in candidates:
                if isinstance(candidate, int) and candidate > 0:
                    return candidate, f"admitted pod {pod_name}"
    raise RuntimeError(
        f"Namespace {namespace!r} has neither an OpenShift supplemental-groups "
        "nor UID-range annotation and no admitted pod exposes a non-root group or UID"
    )


def discover_run_as_user(namespace, kubeconfig=None):
    """Resolve an allowed non-root UID from OpenShift or an admitted pod."""
    resource = kubectl_json("get", "namespace", namespace, kubeconfig=kubeconfig)
    annotations = resource.get("metadata", {}).get("annotations", {})
    key = "openshift.io/sa.scc.uid-range"
    allocation = annotations.get(key, "").split(",", 1)[0].strip()
    if allocation:
        start = allocation.split("/", 1)[0].split("-", 1)[0]
        try:
            value = int(start)
        except ValueError as error:
            raise RuntimeError(
                f"Namespace annotation {key} has an invalid range: {allocation!r}"
            ) from error
        if value < 1:
            raise RuntimeError(f"Namespace annotation {key} has no non-root UID")
        return value, key

    pods = kubectl_json(
        "-n", namespace, "get", "pods", kubeconfig=kubeconfig
    ).get("items", [])
    for pod in pods:
        pod_name = pod.get("metadata", {}).get("name", "unknown")
        for status in pod.get("status", {}).get("containerStatuses", []):
            uid = status.get("user", {}).get("linux", {}).get("uid")
            if isinstance(uid, int) and uid > 0:
                return uid, f"admitted pod {pod_name}"
    raise RuntimeError(
        f"Namespace {namespace!r} has no OpenShift UID-range annotation and "
        "no admitted pod exposes a non-root UID"
    )


def discover_storage_class(namespace, stable_name, kubeconfig=None, requested=None, claim_name=None):
    """Reuse the results PVC class, or resolve the cluster's default class."""
    claim_name = claim_name or f"{stable_name}-results"
    pvc = kubectl_json(
        "-n",
        namespace,
        "get",
        "persistentvolumeclaim",
        claim_name,
        kubeconfig=kubeconfig,
        allow_not_found=True,
    )
    if pvc is not None:
        require_rwx(pvc, f"{namespace}/{claim_name}")
        existing = pvc.get("spec", {}).get("storageClassName") or None
        if requested is not None and existing != requested:
            raise ValueError(f"Existing results PVC uses StorageClass {existing!r}, not {requested!r}")
        return existing, "existing PVC"

    if requested is not None:
        kubectl_json("get", "storageclass", requested, kubeconfig=kubeconfig)
        return requested, "configuration (must support RWX)"

    classes = kubectl_json("get", "storageclass", kubeconfig=kubeconfig).get(
        "items", []
    )
    defaults = [
        item
        for item in classes
        if any(
            item.get("metadata", {}).get("annotations", {}).get(key) == "true"
            for key in (
                "storageclass.kubernetes.io/is-default-class",
                "storageclass.beta.kubernetes.io/is-default-class",
            )
        )
    ]
    if not defaults:
        available = ", ".join(
            sorted(item.get("metadata", {}).get("name", "") for item in classes)
        )
        raise RuntimeError(
            "No default StorageClass is configured"
            + (f"; available classes: {available}" if available else "")
        )
    # Kubernetes chooses the newest class when multiple classes are marked default.
    selected = max(
        defaults,
        key=lambda item: item.get("metadata", {}).get("creationTimestamp", ""),
    )
    return selected["metadata"]["name"], "cluster default"


def run_directory_exists(
    config, run_id, fallback_image, fs_group, run_as_user, kubeconfig=None
):
    """Check the existing results PVC for metadata/runs/<run-id>."""
    namespace = config["namespace"]
    claim = config.get("results_pvc") or f"{config['release']}-orchestrator-results"
    pvc = kubectl_json(
        "-n",
        namespace,
        "get",
        "persistentvolumeclaim",
        claim,
        kubeconfig=kubeconfig,
        allow_not_found=True,
    )
    if pvc is None:
        info(
            f"Results PVC {namespace}/{claim} does not exist; deployment will "
            f"create it. Run ID {run_id!r} is available."
        )
        return False
    if pvc.get("status", {}).get("phase") != "Bound":
        raise RuntimeError(f"Results PVC is not Bound: {namespace}/{claim}")

    pods = kubectl_json(
        "-n", namespace, "get", "pods", kubeconfig=kubeconfig
    ).get("items", [])
    mounted_pods = [
        pod
        for pod in pods
        if any(
            volume.get("persistentVolumeClaim", {}).get("claimName") == claim
            for volume in pod.get("spec", {}).get("volumes", [])
        )
    ]
    prior_image = pvc.get("metadata", {}).get("annotations", {}).get(
        "experiment.psap.redhat.com/orchestrator-image"
    )
    if not prior_image:
        prior_image = next(
            (
                container.get("image")
                for pod in mounted_pods
                for container in pod.get("spec", {}).get("containers", [])
                if container.get("name") == "orchestrator" and container.get("image")
            ),
            None,
        )
    inspection_image = prior_image or fallback_image

    pod_name = "sweep-run-id-check-" + uuid.uuid4().hex[:12]
    pod_spec = {
        "restartPolicy": "Never",
        "activeDeadlineSeconds": 300,
        "automountServiceAccountToken": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": run_as_user,
            "fsGroup": fs_group,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": "inspector",
                "image": inspection_image,
                "imagePullPolicy": "Always",
                "command": [
                    "python3",
                    "-c",
                    "import time; time.sleep(300)",
                ],
                "env": [{"name": "SWEEP_RUN_ID", "value": run_id}],
                "resources": {
                    "requests": {"cpu": "10m", "memory": "32Mi"},
                    "limits": {"cpu": "100m", "memory": "128Mi"},
                },
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                },
                "volumeMounts": [
                    {"name": "results", "mountPath": "/storage", "readOnly": True}
                ],
            }
        ],
        "volumes": [
            {
                "name": "results",
                "persistentVolumeClaim": {"claimName": claim, "readOnly": True},
            }
        ],
    }
    mounted_node = next(
        (
            pod.get("spec", {}).get("nodeName")
            for pod in mounted_pods
            if pod.get("spec", {}).get("nodeName")
        ),
        None,
    )
    if mounted_node:
        pod_spec["nodeSelector"] = {"kubernetes.io/hostname": mounted_node}
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod_name, "namespace": namespace},
        "spec": pod_spec,
    }
    kubectl = kubectl_base(kubeconfig)
    created = False
    try:
        created = True
        subprocess.run(
            [*kubectl, "create", "-f", "-"],
            input=json.dumps(manifest),
            text=True,
            cwd=ROOT,
            check=True,
        )
        subprocess.run(
            [
                *kubectl,
                "-n",
                namespace,
                "wait",
                "--for=condition=Ready",
                f"pod/{pod_name}",
                "--timeout=120s",
            ],
            cwd=ROOT,
            check=True,
        )
        result = subprocess.run(
            [
                *kubectl,
                "-n",
                namespace,
                "exec",
                pod_name,
                "--",
                "python3",
                "-c",
                (
                    "import os; from pathlib import Path; "
                    "path = Path('/storage/metadata/runs') / "
                    "os.environ['SWEEP_RUN_ID']; "
                    "print('exists' if path.is_dir() else 'missing')"
                ),
            ],
            cwd=ROOT,
            check=True,
            text=True,
            capture_output=True,
        )
        state = result.stdout.strip()
        if state not in ("exists", "missing"):
            raise RuntimeError(
                f"Unexpected run directory inspection result: {state!r}"
            )
        if state == "missing":
            info(
                f"Run directory metadata/runs/{run_id} is not present on results "
                f"PVC {namespace}/{claim}. Run ID {run_id!r} is available."
            )
        return state == "exists"
    finally:
        if created:
            subprocess.run(
                [
                    *kubectl,
                    "-n",
                    namespace,
                    "delete",
                    "pod",
                    pod_name,
                    "--ignore-not-found",
                    "--wait=false",
                ],
                cwd=ROOT,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def discover_monitoring_ca(config, kubeconfig=None):
    """Read a public monitoring CA that must be copied across namespaces."""
    monitoring = config.get("monitoring")
    if not monitoring:
        return None
    source_namespace = monitoring.get("ca_configmap_namespace", config["namespace"])
    if source_namespace == config["namespace"]:
        return None
    configmap = kubectl_json(
        "-n",
        source_namespace,
        "get",
        "configmap",
        monitoring["ca_configmap"],
        kubeconfig=kubeconfig,
    )
    certificate = configmap.get("data", {}).get("ca.crt", "").strip()
    if not certificate:
        raise RuntimeError(
            f"ConfigMap {source_namespace}/{monitoring['ca_configmap']} "
            "does not contain a non-empty ca.crt"
        )
    return certificate + "\n"


def discover_cluster_settings(config, kubeconfig=None, enable_monitoring=False):
    """Discover storage and security settings needed by the generated pods."""
    namespace = config["namespace"]
    stable = f"{config['release']}-orchestrator"
    info(f"Discovering fsGroup for namespace {namespace}...")
    fs_group, fs_source = discover_fs_group(namespace, kubeconfig)
    info(f"Discovered fsGroup: {fs_group} ({fs_source})")
    info(f"Discovering runAsUser for namespace {namespace}...")
    if "run_as_user" in config:
        run_as_user = config["run_as_user"]
        if type(run_as_user) is not int or run_as_user < 1:
            raise ValueError("run_as_user must be a positive non-root UID")
        user_source = "configuration"
    else:
        run_as_user, user_source = discover_run_as_user(namespace, kubeconfig)
    info(f"Discovered runAsUser: {run_as_user} ({user_source})")
    info(f"Discovering StorageClass for namespace {namespace}...")
    storage_class, storage_source = discover_storage_class(
        namespace, stable, kubeconfig, requested=config.get("results_storage_class"),
        claim_name=config.get("results_pvc"),
    )
    info(
        f"Discovered StorageClass: {storage_class or '<none>'} "
        f"({storage_source})"
    )
    monitoring_ca = (
        discover_monitoring_ca(config, kubeconfig) if enable_monitoring else None
    )
    if monitoring_ca:
        monitoring = config["monitoring"]
        info(
            "Discovered monitoring CA: "
            f"{monitoring['ca_configmap_namespace']}/{monitoring['ca_configmap']}"
        )
    return fs_group, run_as_user, storage_class, monitoring_ca


def image_repository(image):
    """Remove a tag while preserving an optional registry port."""
    last_slash = image.rfind("/")
    last_colon = image.rfind(":")
    return image[:last_colon] if last_colon > last_slash else image


def container_engine():
    """Prefer Docker, falling back to Podman when Docker is not installed."""
    for engine in ("docker", "podman"):
        if shutil.which(engine):
            info(f"Selected container engine: {engine}")
            return engine
    raise RuntimeError("No container engine found on PATH. Install Docker or Podman and log in to the target registry.")


def push_image(image, engine=None):
    """Push an image and return the registry manifest digest."""
    engine = engine or container_engine()
    help_result = subprocess.run(
        [engine, "push", "--help"], text=True, capture_output=True, check=True
    )
    if "--digestfile" in help_result.stdout + help_result.stderr:
        with tempfile.TemporaryDirectory() as directory:
            digest_file = Path(directory) / "digest"
            command = [
                engine,
                "push",
                "--digestfile",
                str(digest_file),
                image,
            ]
            print("+", shlex.join(command), flush=True)
            subprocess.run(command, cwd=ROOT, check=True)
            digest = digest_file.read_text().strip()
    else:
        command = [engine, "push", image]
        print("+", shlex.join(command), flush=True)
        result = subprocess.run(
            command, cwd=ROOT, check=True, text=True, capture_output=True
        )
        if result.stdout:
            print(result.stdout, end="", flush=True)
        if result.stderr:
            print(result.stderr, end="", file=sys.stderr, flush=True)
        match = re.search(
            r"\bdigest:\s*(sha256:[0-9a-f]{64})\b",
            result.stdout + result.stderr,
        )
        if not match:
            raise RuntimeError("Image push did not report a registry digest")
        digest = match.group(1)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError(f"Image push returned an invalid digest: {digest!r}")
    return digest


def build_and_push(image, platform="linux/amd64"):
    """Build and push the orchestrator image, returning an immutable reference."""
    if "@" in image:
        raise ValueError(
            "--image must be a writable tag, not a digest, because it is built and pushed"
        )
    engine = container_engine()
    command = [
        engine,
        "build",
        "--platform",
        platform,
        "--file",
        "orchestrator/Dockerfile",
        "--tag",
        image,
        ".",
    ]
    print("+", shlex.join(command), flush=True)
    subprocess.run(command, cwd=ROOT, check=True)
    info(f"Built orchestrator image: {image}")
    digest = push_image(image, engine=engine)
    info(f"Pushed orchestrator image: {image} ({digest})")
    reference = f"{image_repository(image)}@{digest}"
    info(f"Pinned orchestrator image: {reference}")
    return reference


def render(
    config,
    image,
    run_id,
    fs_group,
    resume=False,
    job_name=None,
    storage_class=None,
    run_as_user=None,
    monitoring_ca=None,
    enable_monitoring=False,
):
    validate_run_id(run_id)
    namespace = config["namespace"]
    name = selected_job_name(config, run_id, job_name)
    if fs_group < 0:
        raise ValueError("fs-group must be nonnegative")
    monitoring = config.get("monitoring") if enable_monitoring else None
    if monitoring is not None:
        if not isinstance(monitoring, dict):
            raise ValueError("monitoring must be a mapping")
        url = urlsplit(monitoring.get("url", ""))
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("monitoring.url must be an HTTPS endpoint without credentials or query")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", monitoring.get("ca_configmap", "")):
            raise ValueError("monitoring.ca_configmap must name an existing namespace ConfigMap with ca.crt")
        source_namespace = monitoring.get("ca_configmap_namespace", namespace)
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", source_namespace):
            raise ValueError("monitoring.ca_configmap_namespace must be a valid namespace")
        if source_namespace != namespace and not monitoring_ca:
            raise ValueError("monitoring CA data is required when copying across namespaces")
    template = ROOT / "orchestrator"
    resources = [
        obj
        for obj in yaml.safe_load_all((template / "resources.yaml").read_text())
        if obj["metadata"]["name"] != "sim-orchestrator-config"
    ]
    # Stable storage and service account across replacement Jobs during resume.
    stable = f"{config['release']}-orchestrator"
    results_claim = config.get("results_pvc") or f"{stable}-results"
    replacements = {
        "sim-orchestrator": stable,
        "sim-orchestrator-results": results_claim,
        "sim-orchestrator-service-ca": f"{stable}-service-ca",
        "llm-d-sim-orchestrator-nodes": f"{namespace}-{stable}-capacity",
        "llm-d-sim-orchestrator-monitoring": f"{namespace}-{stable}-monitoring",
    }
    for obj in resources:
        obj["metadata"]["name"] = replacements[obj["metadata"]["name"]]
        if "namespace" in obj["metadata"]:
            obj["metadata"]["namespace"] = namespace
        for subject in obj.get("subjects", []):
            subject.update(name=stable, namespace=namespace)
        if "roleRef" in obj:
            obj["roleRef"]["name"] = replacements.get(
                obj["roleRef"]["name"], obj["roleRef"]["name"]
            )
        if obj["kind"] == "PersistentVolumeClaim":
            obj["metadata"].setdefault("annotations", {})[
                "experiment.psap.redhat.com/orchestrator-image"
            ] = image
            selected_class = storage_class or config.get("results_storage_class")
            if selected_class:
                obj["spec"]["storageClassName"] = selected_class
            else:
                obj["spec"].pop("storageClassName", None)
        if obj["kind"] == "Role":
            if config.get("backend") in ("dynamo-sim", "dynamo-gpu"):
                obj["rules"].append(
                    {
                        "apiGroups": ["nvidia.com"],
                        "resources": ["dynamographdeployments"],
                        "verbs": ["get", "list", "watch", "patch"],
                    }
                )
            obj["rules"].append(
                {
                    "apiGroups": [""],
                    "resources": ["persistentvolumeclaims"],
                    "verbs": ["get"],
                }
            )
        if obj["kind"] == "ClusterRole":
            # Capacity calculation must account for workloads in other namespaces.
            obj["rules"] = [
                {
                    "apiGroups": [""],
                    "resources": ["nodes", "namespaces"],
                    "verbs": ["get", "list", "watch"],
                },
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]},
            ]
    resources.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name + "-config", "namespace": namespace},
            "data": {
                "run.yaml": yaml.safe_dump(
                    {
                        **config,
                        "backend": config.get("backend", "llm-d-gpu"),
                        "monitoring_enabled": enable_monitoring,
                    }
                )
            },
        }
    )
    job = yaml.safe_load((template / "job.yaml").read_text())
    job["metadata"].update(name=name, namespace=namespace)
    run_labels = {
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
        RUN_ID_LABEL: run_id,
    }
    job["metadata"].setdefault("labels", {}).update(run_labels)
    job["spec"]["template"].setdefault("metadata", {}).setdefault(
        "labels", {}
    ).update(run_labels)
    pod = job["spec"]["template"]["spec"]
    pod["serviceAccountName"] = stable
    pod.pop("affinity", None)
    pod.get("nodeSelector", {}).pop("kubernetes.io/hostname", None)
    if not pod.get("nodeSelector"):
        pod.pop("nodeSelector", None)
    pod["securityContext"]["fsGroup"] = fs_group
    effective_run_as_user = config.get("run_as_user", run_as_user)
    if type(effective_run_as_user) is not int or effective_run_as_user < 1:
        raise ValueError("run_as_user must be a positive non-root UID")
    pod["securityContext"]["runAsUser"] = effective_run_as_user
    container = pod["containers"][0]
    container["image"] = image
    result_root = f"/workspace/results/{namespace}"
    artifact_root = f"/workspace/artifacts/{namespace}"
    values = {
        "SWEEP_RUN_DIR": f"{artifact_root}/runs/{run_id}",
        "SWEEP_CONFIG": "/var/run/sweep-config/run.yaml",
        "SWEEP_RESUME": str(resume).lower(),
        "MONITORING_ENABLED": str(enable_monitoring).lower(),
        "RESULTS_PVC": results_claim,
        "RESULTS_PVC_ROOT": result_root,
        "RESULTS_PVC_SUBPATH": "results",
        "RESULTS_FS_GROUP": str(fs_group),
        "SWEEP_RUN_AS_USER": str(effective_run_as_user),
        "SWEEP_ORCHESTRATOR_RUN_ID": run_id,
    }
    container["env"] = [
        env
        for env in container["env"]
        if enable_monitoring and env["name"].startswith("PROMETHEUS_")
    ]
    container["env"] += [{"name": key, "value": value} for key, value in values.items()]
    container["volumeMounts"][0]["mountPath"] = result_root
    container["volumeMounts"][1]["mountPath"] = artifact_root

    pod["initContainers"][0]["image"] = image
    pod["volumes"][0]["persistentVolumeClaim"]["claimName"] = results_claim
    pod["volumes"][1]["configMap"]["name"] = f"{stable}-service-ca"
    next(v for v in pod["volumes"] if v["name"] == "run-config")["configMap"][
        "name"
    ] = name + "-config"
    resources.append(job)
    if not enable_monitoring:
        resources = [
            obj
            for obj in resources
            if obj["metadata"]["name"]
            not in (f"{stable}-service-ca", f"{namespace}-{stable}-monitoring")
        ]
        container["volumeMounts"] = [
            mount
            for mount in container["volumeMounts"]
            if mount["name"] != "service-ca"
        ]
        pod["volumes"] = [
            volume for volume in pod["volumes"] if volume["name"] != "service-ca"
        ]
    elif monitoring is not None:
        # Custom HTTPS monitoring uses an existing CA, not OpenShift injection/RBAC.
        resources = [obj for obj in resources if obj["metadata"]["name"] not in (
            f"{stable}-service-ca", f"{namespace}-{stable}-monitoring"
        )]
        next(v for v in pod["volumes"] if v["name"] == "service-ca")["configMap"] = {
            "name": monitoring["ca_configmap"],
            "items": [{"key": "ca.crt", "path": "service-ca.crt"}],
        }
        if monitoring_ca:
            resources.append(
                {
                    "apiVersion": "v1",
                    "kind": "ConfigMap",
                    "metadata": {
                        "name": monitoring["ca_configmap"],
                        "namespace": namespace,
                    },
                    "data": {"ca.crt": monitoring_ca},
                }
            )
        overrides = {
            "PROMETHEUS_URL": monitoring["url"],
            "PROMETHEUS_TOKEN_FILE": monitoring.get("token_file", ""),
            "PROMETHEUS_CA_FILE": "/var/run/service-ca/service-ca.crt",
        }
        for env in container["env"]:
            if env["name"] in overrides:
                env["value"] = overrides[env["name"]]
    return resources


def run_prepare(args):
    """Build, push and render a suspended orchestrator Job bundle."""
    validate_run_id(args.run_id)
    config = checked_config(args.config)
    job_name = ensure_job_absent(
        config, args.run_id, args.job_name, args.kubeconfig
    )
    fs_group, run_as_user, storage_class, monitoring_ca = discover_cluster_settings(
        config, args.kubeconfig, args.enable_monitoring
    )
    info(f"Checking results PVC for run directory: {args.run_id}")
    exists = run_directory_exists(
        config,
        args.run_id,
        args.image,
        fs_group,
        run_as_user,
        args.kubeconfig,
    )
    if exists and not args.resume:
        warning(
            f"Run ID {args.run_id!r} already exists on the results PVC. "
            "Use a different --run-id for a new run, or add --resume to "
            "continue the existing run."
        )
        raise ValueError("Refusing to overwrite an existing orchestrator run")
    if args.resume and not exists:
        raise ValueError(
            f"Cannot resume run ID {args.run_id!r}: its directory does not exist "
            "on the results PVC"
        )
    if exists:
        info(f"Found existing run directory for resume: {args.run_id}")
    pinned_image = build_and_push(args.image, args.platform)
    objects = render(
        config,
        pinned_image,
        args.run_id,
        fs_group,
        resume=args.resume,
        job_name=job_name,
        storage_class=storage_class,
        run_as_user=run_as_user,
        monitoring_ca=monitoring_ca,
        enable_monitoring=args.enable_monitoring,
    )
    if args.output is None:
        output_file = args.config.parent / "orchestrator" / "sweep-job.yaml"
    else:
        output_file = args.output
    if output_file.exists() and output_file.is_dir():
        raise ValueError(f"Output path is a directory: {output_file}")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(yaml.safe_dump_all(objects, sort_keys=False))
    print(
        f"{GREEN}Deploy and start the following manifest file to run the "
        f"benchmark for this configuration: {output_file}{RESET}"
    )
    return output_file


def orchestrator_manifest_resources(manifest):
    """Return all resources and the single Job from a generated bundle."""
    if not manifest.is_file():
        raise ValueError(f"Manifest file does not exist: {manifest}")
    resources = [
        resource
        for resource in yaml.safe_load_all(manifest.read_text())
        if resource is not None
    ]
    jobs = [resource for resource in resources if resource.get("kind") == "Job"]
    if len(jobs) != 1:
        raise ValueError(
            "The orchestrator manifest must contain exactly one Kubernetes Job"
        )
    return resources, jobs[0]


def orchestrator_job_identity(manifest):
    """Return the namespace and Job name from a generated bundle."""
    _, job = orchestrator_manifest_resources(manifest)
    metadata = job.get("metadata", {})
    job_name = metadata.get("name")
    namespace = metadata.get("namespace")
    if not job_name or not namespace:
        raise ValueError("The orchestrator Job must define metadata.name and namespace")
    return namespace, job_name


def kubectl_base(kubeconfig):
    """Build a kubectl command prefix with an optional kubeconfig."""
    command = ["kubectl"]
    if kubeconfig:
        command += ["--kubeconfig", str(kubeconfig)]
    return command


def run_deploy(args):
    """Apply shared resources and create, but never mutate, the suspended Job."""
    resources, job = orchestrator_manifest_resources(args.manifest)
    namespace, job_name = orchestrator_job_identity(args.manifest)
    kubectl = kubectl_base(args.kubeconfig)
    existing = kubectl_json(
        "-n",
        namespace,
        "get",
        "job",
        job_name,
        kubeconfig=args.kubeconfig,
        allow_not_found=True,
    )
    if existing is not None:
        raise ValueError(
            f"Orchestrator Job {namespace}/{job_name} already exists and cannot "
            "be updated because Job pod templates are immutable. Undeploy the "
            "existing manifest or prepare this run with a different --job-name."
        )
    shared = [resource for resource in resources if resource.get("kind") != "Job"]
    if shared:
        subprocess.run(
            [*kubectl, "apply", "-f", "-"],
            input=yaml.safe_dump_all(shared, sort_keys=False),
            text=True,
            cwd=ROOT,
            check=True,
        )
    subprocess.run(
        [*kubectl, "create", "-f", "-"],
        input=yaml.safe_dump(job, sort_keys=False),
        text=True,
        cwd=ROOT,
        check=True,
    )
    info(f"Deployed orchestrator manifest: {args.manifest}")


def run_start(args):
    """Unsuspend the orchestrator Job in a deployed bundle."""
    namespace, job_name = orchestrator_job_identity(args.manifest)
    kubectl = kubectl_base(args.kubeconfig)
    start_command = [
        *kubectl,
        "-n",
        namespace,
        "patch",
        "job",
        job_name,
        "--type=merge",
        "-p",
        '{"spec":{"suspend":false}}',
    ]
    subprocess.run(start_command, cwd=ROOT, check=True)
    info(f"Started benchmark Job: {namespace}/{job_name}")


def run_logs(args):
    """Wait for the orchestrator container, then stream its logs."""
    namespace, job_name = orchestrator_job_identity(args.manifest)
    kubectl = kubectl_base(args.kubeconfig)
    logs_command = [
        *kubectl,
        "-n",
        namespace,
        "logs",
        "-f",
        f"job/{job_name}",
        "--container",
        "orchestrator",
    ]
    info(f"Streaming benchmark Job logs: {namespace}/{job_name}")
    transient_markers = (
        "podinitializing",
        "containercreating",
        "waiting to start",
        "no pods found",
        "unable to retrieve container logs",
        "tls handshake timeout",
        "unexpected eof",
        "connection reset",
        "service unavailable",
        "i/o timeout",
    )
    for attempt in range(1, LOG_RETRY_ATTEMPTS + 1):
        result = subprocess.run(
            logs_command,
            cwd=ROOT,
            text=True,
            stderr=subprocess.PIPE,
        )
        if result.returncode == 0:
            if result.stderr:
                print(result.stderr, end="", file=sys.stderr, flush=True)
            return
        message = (result.stderr or "").strip()
        lowered = message.lower()
        transient = any(marker in lowered for marker in transient_markers) or (
            "pods \"" in lowered and "not found" in lowered
        )
        if transient and attempt < LOG_RETRY_ATTEMPTS:
            warning(
                f"Orchestrator container is not ready "
                f"(attempt {attempt}/{LOG_RETRY_ATTEMPTS}): {message}. "
                f"Retrying in {LOG_RETRY_DELAY_SECONDS} seconds."
            )
            time.sleep(LOG_RETRY_DELAY_SECONDS)
            continue
        if message:
            print(message, file=sys.stderr, flush=True)
        raise subprocess.CalledProcessError(
            result.returncode,
            logs_command,
            stderr=result.stderr,
        )


def job_state(job):
    """Map Kubernetes Job conditions to the public benchmark state."""
    conditions = {
        condition.get("type")
        for condition in job.get("status", {}).get("conditions", [])
        if condition.get("status") == "True"
    }
    if conditions & {"Complete", "SuccessCriteriaMet"}:
        return "completed"
    if conditions & {"Failed", "FailureTarget"}:
        return "Errored"
    return "in-progress"


def run_status(args):
    """Report benchmark state and print logs for terminal Jobs."""
    namespace, job_name = orchestrator_job_identity(args.manifest)
    kubectl = kubectl_base(args.kubeconfig)
    status_command = [
        *kubectl,
        "-n",
        namespace,
        "get",
        "job",
        job_name,
        "-o",
        "json",
    ]
    result = subprocess.run(
        status_command,
        cwd=ROOT,
        check=True,
        text=True,
        capture_output=True,
    )
    job = json.loads(result.stdout)
    state = job_state(job)
    status = job.get("status", {})
    info(
        f"Benchmark Job status: {state} "
        f"(namespace={namespace}, job={job_name}, "
        f"active={status.get('active', 0)}, "
        f"succeeded={status.get('succeeded', 0)}, "
        f"failed={status.get('failed', 0)})"
    )
    if state == "completed":
        logs_cli = [
            sys.executable,
            str(Path(__file__).resolve()),
            "logs",
            "--manifest",
            str(args.manifest.resolve()),
        ]
        if args.kubeconfig:
            logs_cli += ["--kubeconfig", str(args.kubeconfig.resolve())]
        print()
        info(f"Run for more details: {shlex.join(logs_cli)}")
    if state == "Errored":
        logs_command = [
            *kubectl,
            "-n",
            namespace,
            "logs",
            f"job/{job_name}",
        ]
        subprocess.run(logs_command, cwd=ROOT, check=True)
    return state


def run_stop(args):
    """Suspend the orchestrator Job in a deployed bundle."""
    namespace, job_name = orchestrator_job_identity(args.manifest)
    kubectl = kubectl_base(args.kubeconfig)
    stop_command = [
        *kubectl,
        "-n",
        namespace,
        "patch",
        "job",
        job_name,
        "--type=merge",
        "-p",
        '{"spec":{"suspend":true}}',
    ]
    subprocess.run(stop_command, cwd=ROOT, check=True)
    info(f"Stopped benchmark Job: {namespace}/{job_name}")


def run_undeploy(args):
    """Delete all run-scoped Jobs, then every resource in the bundle."""
    _, job = orchestrator_manifest_resources(args.manifest)
    namespace, _ = orchestrator_job_identity(args.manifest)
    labels = job.get("metadata", {}).get("labels", {})
    run_id = labels.get(RUN_ID_LABEL)
    if labels.get(MANAGED_BY_LABEL) != MANAGED_BY_VALUE or not run_id:
        raise ValueError(
            "Orchestrator manifest does not contain the run-scoped cleanup labels; "
            "regenerate it with the prepare command"
        )
    kubectl = kubectl_base(args.kubeconfig)
    selector = (
        f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE},{RUN_ID_LABEL}={run_id}"
    )
    subprocess.run(
        [
            *kubectl,
            "-n",
            namespace,
            "delete",
            "jobs",
            "--selector",
            selector,
            "--ignore-not-found",
            "--cascade=foreground",
            "--wait=true",
        ],
        cwd=ROOT,
        check=True,
    )
    delete_command = [
        *kubectl,
        "delete",
        "-f",
        str(args.manifest),
        "--ignore-not-found",
    ]
    subprocess.run(delete_command, cwd=ROOT, check=True)
    info(f"Undeployed all resources in manifest: {args.manifest}")


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser(
        "prepare",
        help="Build and push the image, then render a suspended Job bundle",
    )
    prepare.add_argument("--config", type=Path, required=True)
    prepare.add_argument(
        "--image",
        required=True,
        help="Writable image tag to build, push, and use for the orchestrator Job",
    )
    prepare.add_argument("--run-id", required=True)
    prepare.add_argument("--job-name")
    prepare.add_argument(
        "--platform",
        default="linux/amd64",
        help="Target image platform (default: linux/amd64 for cluster nodes)",
    )
    prepare.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to discover namespace identity and StorageClass settings",
    )
    prepare.add_argument("--resume", action="store_true")
    prepare.add_argument(
        "--enable-monitoring",
        action="store_true",
        help="Enable Prometheus preflight queries and telemetry collection",
    )
    prepare.add_argument(
        "--output",
        type=yaml_output_path,
        help=(
            "Output YAML filename (default: "
            "<config-parent>/orchestrator/sweep-job.yaml)"
        ),
    )
    prepare.set_defaults(handler=run_prepare)

    deploy = commands.add_parser(
        "deploy",
        help="Apply a generated orchestrator manifest",
    )
    deploy.add_argument(
        "--manifest",
        type=yaml_output_path,
        required=True,
        help="Generated sweep-job.yaml manifest",
    )
    deploy.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to deploy the manifest",
    )
    deploy.set_defaults(handler=run_deploy)

    start = commands.add_parser(
        "start",
        help="Start the suspended Job from a deployed orchestrator manifest",
    )
    start.add_argument(
        "--manifest",
        type=yaml_output_path,
        required=True,
        help="Deployed sweep-job.yaml manifest",
    )
    start.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to start the orchestrator Job",
    )
    start.set_defaults(handler=run_start)

    logs = commands.add_parser(
        "logs",
        help="Stream logs from the deployed orchestrator Job",
    )
    logs.add_argument(
        "--manifest",
        type=yaml_output_path,
        required=True,
        help="Deployed sweep-job.yaml manifest",
    )
    logs.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to stream the orchestrator Job logs",
    )
    logs.set_defaults(handler=run_logs)

    status = commands.add_parser(
        "status",
        help="Report benchmark state and show logs for terminal Jobs",
    )
    status.add_argument(
        "--manifest",
        type=yaml_output_path,
        required=True,
        help="Deployed sweep-job.yaml manifest",
    )
    status.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to inspect the orchestrator Job",
    )
    status.set_defaults(handler=run_status)

    stop = commands.add_parser(
        "stop",
        help="Suspend the Job from a deployed orchestrator manifest",
    )
    stop.add_argument(
        "--manifest",
        type=yaml_output_path,
        required=True,
        help="Deployed sweep-job.yaml manifest",
    )
    stop.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to suspend the orchestrator Job",
    )
    stop.set_defaults(handler=run_stop)

    undeploy = commands.add_parser(
        "undeploy",
        help="Delete every resource in a generated orchestrator manifest",
    )
    undeploy.add_argument(
        "--manifest",
        type=yaml_output_path,
        required=True,
        help="Deployed sweep-job.yaml manifest",
    )
    undeploy.add_argument(
        "--kubeconfig",
        type=Path,
        required=True,
        help="Kubeconfig used to delete the orchestrator resources",
    )
    undeploy.set_defaults(handler=run_undeploy)
    return parser


def main():
    args = build_parser().parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
