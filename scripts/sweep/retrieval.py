"""Retrieve one current-format run without changing its serving deployment."""

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

# This source runs in the reader pod. It needs only Python's standard library.
ARCHIVE_SOURCE = r"""
import hashlib, io, json, re, sys, tarfile, time
from pathlib import Path
namespace, run_id, *output_paths = sys.argv[1:]
root = Path('/source')
run = root / 'metadata' / 'runs' / run_id
config = json.loads((run / 'orchestrator-config.json').read_text())
layout = json.loads((run / 'results-layout.json').read_text())
if config['namespace'] != namespace or layout.get('format') != 'dynamo-v1':
    raise ValueError('Run namespace or shared layout does not match')
timestamp = layout['timestamp']
if not re.fullmatch(r'\d{8}-\d{6}', timestamp):
    raise ValueError('Invalid result timestamp')
selected = [(run, f'runs/{run_id}')]
missing = []
profiles = config['profiles']
if isinstance(profiles, list):
    profiles = {name: {} for name in profiles}
variants = dict.fromkeys(v for options in profiles.values()
                         for v in options.get('variants', config['variants']))
for variant in variants:
    if variant not in ('default', 'no-limits'):
        raise ValueError('Invalid variant')
    for profile, options in profiles.items():
        if variant not in options.get('variants', config['variants']):
            continue
        workload = profile.removeprefix('sim-')
        if workload not in ('streaming', 'short-output', 'long-output', 'long-input'):
            raise ValueError('Invalid profile')
        configuration = variant + ('' if workload == 'streaming' else '-' + workload)
        source = root / 'results' / configuration / timestamp
        destination = f'results/{configuration}/{timestamp}'
        if source.is_dir():
            selected.append((source, destination))
        else:
            missing.append(destination)
files = []
for source, destination in selected:
    if source.is_symlink():
        raise ValueError('Symlink source is not supported')
    for path in sorted(source.rglob('*')):
        if path.is_symlink():
            raise ValueError('Symlinks are not supported: ' + str(path))
        if not path.is_file():
            if not path.is_dir():
                raise ValueError('Unsupported source entry: ' + str(path))
            continue
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        files.append((path, dict(path=destination + '/' + path.relative_to(source).as_posix(),
                                size=path.stat().st_size, sha256=digest.hexdigest())))
manifest = dict(format='sweep-retrieval-v1', namespace=namespace, run_id=run_id,
                timestamp=timestamp, missing_results=missing, files=[record for _, record in files])
output = Path(output_paths[0]).open('wb') if output_paths else sys.stdout.buffer
with tarfile.open(fileobj=output, mode='w|') as archive:
    content = json.dumps(manifest).encode()
    info = tarfile.TarInfo('retrieval-manifest.json')
    info.size = len(content)
    archive.addfile(info, io.BytesIO(content))
    for path, record in files:
        archive.add(path, arcname=record['path'], recursive=False)
if output_paths:
    output.close()
    Path(output_paths[0] + '.ready').touch()
    time.sleep(1800)
"""

REMOTE_ARCHIVE = "/transfer/results.tar"
TRANSFER_CHUNK_BYTES = 4 * 1024 * 1024
COMMAND_TIMEOUT_SECONDS = 120
READER_READY_DEADLINE_SECONDS = 30 * 60
READER_POLL_SECONDS = 10


def progress(message):
    print(f"[retrieve] {message}", file=sys.stderr, flush=True)


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def exec_prefix(client, kubeconfig, namespace, pod):
    """Build the remote command prefix used for small reader-pod operations."""
    return [
        client,
        "--kubeconfig",
        str(kubeconfig.resolve()),
        "--request-timeout=30s",
        "-n",
        namespace,
        "exec",
        pod,
        "--",
    ]


def remote_archive_size(client, kubeconfig, namespace, pod):
    """Read the completed in-pod archive size."""
    result = subprocess.run(
        [
            *exec_prefix(client, kubeconfig, namespace, pod),
            "python3",
            "-c",
            (
                "from pathlib import Path; "
                f"print(Path({REMOTE_ARCHIVE!r}).stat().st_size)"
            ),
        ],
        check=True,
        timeout=120,
        text=True,
        capture_output=True,
    )
    try:
        size = int(result.stdout.strip())
    except ValueError as error:
        raise RuntimeError(f"Reader returned an invalid archive size: {result.stdout!r}") from error
    if size <= 0:
        raise RuntimeError("Reader produced an empty archive")
    return size


def stream_archive(
    client, kubeconfig, namespace, pod, archive, size, attempts=4
):
    """Download a prepared archive in independently retryable bounded chunks."""
    chunk = archive.with_suffix(".chunk")
    archive.unlink(missing_ok=True)
    next_progress = 0
    try:
        with archive.open("wb") as destination:
            for offset in range(0, size, TRANSFER_CHUNK_BYTES):
                length = min(TRANSFER_CHUNK_BYTES, size - offset)
                command = [
                    *exec_prefix(client, kubeconfig, namespace, pod),
                    "python3",
                    "-c",
                    (
                        "import sys; f=open(sys.argv[1], 'rb'); "
                        "f.seek(int(sys.argv[2])); "
                        "sys.stdout.buffer.write(f.read(int(sys.argv[3])))"
                    ),
                    REMOTE_ARCHIVE,
                    str(offset),
                    str(length),
                ]
                for attempt in range(1, attempts + 1):
                    chunk.unlink(missing_ok=True)
                    result = None
                    try:
                        with chunk.open("wb") as output:
                            result = subprocess.run(
                                command,
                                stdout=output,
                                stderr=subprocess.PIPE,
                                check=False,
                                timeout=120,
                            )
                        valid = result.returncode == 0 and chunk.stat().st_size == length
                    except subprocess.TimeoutExpired:
                        valid = False
                    if valid:
                        with chunk.open("rb") as source:
                            shutil.copyfileobj(source, destination)
                        downloaded = offset + length
                        percent = downloaded * 100 // size
                        if percent >= next_progress or downloaded == size:
                            progress(
                                f"Downloading archive: {percent}% "
                                f"({downloaded:,}/{size:,} bytes)"
                            )
                            next_progress = min(100, (percent // 5 + 1) * 5)
                        break
                    chunk.unlink(missing_ok=True)
                    if attempt == attempts:
                        detail = (
                            result.stderr.decode(errors="replace").strip()
                            if result is not None and result.stderr
                            else "remote command timed out or returned a partial chunk"
                        )
                        detail = detail[-2000:]
                        raise RuntimeError(
                            f"Archive chunk at offset {offset} failed after "
                            f"{attempts} attempts: {detail}"
                        )
                    delay = min(2 ** (attempt - 1), 8)
                    print(
                        f"Archive chunk at offset {offset} was interrupted "
                        f"(attempt {attempt}/{attempts}); retrying in {delay} seconds...",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(delay)
    finally:
        chunk.unlink(missing_ok=True)
    if archive.stat().st_size != size:
        raise RuntimeError("Downloaded archive size does not match the reader archive")


def wait_for_reader(command, namespace, name):
    """Poll reader readiness while reporting archive preparation progress."""
    started = time.monotonic()
    while True:
        pod = json.loads(
            command(
                "-n",
                namespace,
                "get",
                "pod",
                name,
                "-o",
                "json",
                capture_output=True,
                text=True,
            ).stdout
        )
        status = pod.get("status", {})
        phase = status.get("phase", "Unknown")
        conditions = status.get("conditions", [])
        if any(
            condition.get("type") == "Ready"
            and condition.get("status") == "True"
            for condition in conditions
        ):
            progress("Reader archive is ready for download")
            return
        container_status = next(
            (
                item
                for item in status.get("containerStatuses", [])
                if item.get("name") == "reader"
            ),
            {},
        )
        state = container_status.get("state", {})
        if "waiting" in state:
            detail = state["waiting"].get("reason", "Waiting")
        elif "running" in state:
            detail = "Preparing archive"
        elif "terminated" in state:
            detail = state["terminated"].get("reason", "Terminated")
        else:
            detail = "Scheduling"
        elapsed = int(time.monotonic() - started)
        progress(f"Reader pod: phase={phase}, state={detail}, elapsed={elapsed}s")
        if phase in ("Failed", "Succeeded") or "terminated" in state:
            message = state.get("terminated", {}).get("message", "")
            raise RuntimeError(
                f"Reader pod terminated before producing the archive: {detail}"
                + (f": {message}" if message else "")
            )
        if elapsed >= READER_READY_DEADLINE_SECONDS:
            raise RuntimeError(
                "Reader pod did not prepare the archive within 30 minutes"
            )
        time.sleep(READER_POLL_SECONDS)


def verify_archive(archive_path, staging, namespace, run_id):
    """Extract only manifest-listed regular files and verify every checksum."""
    with tarfile.open(archive_path) as archive:
        members = archive.getmembers()
        if (
            not members
            or members[0].name != "retrieval-manifest.json"
            or not members[0].isfile()
        ):
            raise ValueError("Missing retrieval manifest")
        manifest = json.load(archive.extractfile(members[0]))
        if (
            manifest.get("format"),
            manifest.get("namespace"),
            manifest.get("run_id"),
        ) != ("sweep-retrieval-v1", namespace, run_id):
            raise ValueError("Retrieval manifest does not match requested run")
        if not re.fullmatch(r"\d{8}-\d{6}", manifest.get("timestamp", "")):
            raise ValueError("Invalid result timestamp")
        records = manifest["files"]
        expected = {record["path"]: record for record in records}
        if len(expected) != len(records):
            raise ValueError("Duplicate manifest paths")
        seen = set()
        for member in members[1:]:
            path = PurePosixPath(member.name)
            artifact = path.parts[:2] == ("runs", run_id)
            result = (
                len(path.parts) >= 4
                and path.parts[0] == "results"
                and re.fullmatch(
                    r"(default|no-limits)(-(short-output|long-output|long-input))?",
                    path.parts[1],
                )
                and path.parts[2] == manifest["timestamp"]
            )
            if (
                path.is_absolute()
                or ".." in path.parts
                or not (artifact or result)
                or not member.isfile()
                or member.name not in expected
                or member.name in seen
            ):
                raise ValueError("Unsafe or unexpected archive member: " + member.name)
            record = expected[member.name]
            if member.size != record["size"]:
                raise ValueError("File size mismatch: " + member.name)
            target = staging / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            if digest(target) != record["sha256"]:
                raise ValueError("Checksum mismatch: " + member.name)
            seen.add(member.name)
        if seen != set(expected):
            raise ValueError("Archive does not contain every manifest file")
    return manifest


def install_verified(staging, destination, manifest):
    """Reject conflicting local data before installing any verified files."""
    destination = destination.resolve()
    for record in manifest["files"]:
        target = destination / record["path"]
        if not target.resolve().is_relative_to(destination):
            raise ValueError("Destination escapes through a symlink: " + record["path"])
        if target.exists() and (
            not target.is_file() or digest(target) != record["sha256"]
        ):
            raise ValueError(
                "Local file differs; use a fresh destination: " + str(target)
            )
    for record in manifest["files"]:
        target = destination / record["path"]
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staging / record["path"], target)


def terminal(job):
    return any(
        c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
        for c in job.get("status", {}).get("conditions", [])
    )


def source_job(jobs, namespace, run_id):
    matches = []
    expected = f"/workspace/artifacts/{namespace}/runs/{run_id}"
    for job in jobs:
        containers = job["spec"]["template"]["spec"]["containers"]
        for container in containers:
            env = {item["name"]: item.get("value") for item in container.get("env", [])}
            if env.get("SWEEP_RUN_DIR") == expected:
                matches.append((job, container, env))
    if not matches:
        raise ValueError("No retained orchestrator Job found for the requested run")
    if any(not terminal(job) for job, _, _ in matches):
        raise ValueError(
            "Run has an active/suspended coordinator; wait for it to terminate before retrieval"
        )
    return max(matches, key=lambda item: item[0]["metadata"]["creationTimestamp"])


def reader_manifest(namespace, name, run_id, job, container, env, node):
    spec = job["spec"]["template"]["spec"]
    volume = next(
        v
        for v in spec["volumes"]
        if v.get("persistentVolumeClaim", {}).get("claimName") == env["RESULTS_PVC"]
    )
    return dict(
        apiVersion="v1",
        kind="Pod",
        metadata=dict(
            name=name, namespace=namespace, labels={"app": "sweep-results-reader"}
        ),
        spec=dict(
            restartPolicy="Never",
            activeDeadlineSeconds=3600,
            automountServiceAccountToken=False,
            serviceAccountName=spec["serviceAccountName"],
            nodeSelector={"kubernetes.io/hostname": node},
            tolerations=spec.get("tolerations", []),
            securityContext=dict(
                fsGroup=spec["securityContext"]["fsGroup"],
                seccompProfile={"type": "RuntimeDefault"},
            ),
            containers=[
                dict(
                    name="reader",
                    image=container["image"],
                    command=[
                        "python3",
                        "-c",
                        ARCHIVE_SOURCE,
                        namespace,
                        run_id,
                        REMOTE_ARCHIVE,
                    ],
                    readinessProbe={
                        "exec": {
                            "command": [
                                "python3",
                                "-c",
                                (
                                    "from pathlib import Path; "
                                    "raise SystemExit(not "
                                    f"Path({(REMOTE_ARCHIVE + '.ready')!r}).is_file())"
                                ),
                            ]
                        },
                        "periodSeconds": 2,
                        "timeoutSeconds": 1,
                        "failureThreshold": 900,
                    },
                    resources=dict(
                        requests=dict(cpu="100m", memory="128Mi"),
                        limits=dict(cpu="1", memory="512Mi"),
                    ),
                    securityContext=dict(
                        allowPrivilegeEscalation=False, capabilities={"drop": ["ALL"]}
                    ),
                    volumeMounts=[
                        dict(name="results", mountPath="/source", readOnly=True),
                        dict(name="transfer", mountPath="/transfer"),
                    ],
                )
            ],
            volumes=[
                dict(
                    name="results",
                    persistentVolumeClaim=dict(
                        claimName=volume["persistentVolumeClaim"]["claimName"],
                        readOnly=True,
                    ),
                ),
                dict(name="transfer", emptyDir={}),
            ],
        ),
    )


def retrieve(kubeconfig, namespace, run_id, destination):
    for value in (namespace, run_id):
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", value) or len(value) > 253:
            raise ValueError("Namespace/run ID must be a single safe path component")
    if not kubeconfig.is_file():
        raise ValueError("Kubeconfig file does not exist")
    client = shutil.which("oc") or shutil.which("kubectl")
    if not client:
        raise ValueError("Install oc or kubectl to retrieve cluster results")
    prefix = [
        client,
        "--kubeconfig",
        str(kubeconfig.resolve()),
    ]

    def command(*args, **kwargs):
        timeout = kwargs.pop("timeout", COMMAND_TIMEOUT_SECONDS)
        request_timeout = "0" if "wait" in args else "30s"
        argv = [*prefix, f"--request-timeout={request_timeout}", *args]
        return subprocess.run(argv, check=True, timeout=timeout, **kwargs)

    context = command(
        "config", "current-context", capture_output=True, text=True
    ).stdout.strip()
    progress(f"Using Kubernetes context {context!r}")
    progress(f"Locating terminal run {run_id!r} in namespace {namespace!r}")
    command("get", "namespace", namespace, stdout=subprocess.DEVNULL)
    jobs = json.loads(
        command(
            "-n", namespace, "get", "jobs", "-o", "json", capture_output=True, text=True
        ).stdout
    )["items"]
    job, container, env = source_job(jobs, namespace, run_id)
    pvc = json.loads(
        command(
            "-n",
            namespace,
            "get",
            "pvc",
            env["RESULTS_PVC"],
            "-o",
            "json",
            capture_output=True,
            text=True,
        ).stdout
    )
    if pvc.get("status", {}).get("phase") != "Bound":
        raise ValueError("Result PVC is not bound")
    progress(f"Using result PVC {env['RESULTS_PVC']!r}")
    pods = json.loads(
        command(
            "-n",
            namespace,
            "get",
            "pods",
            "-l",
            "job-name=" + job["metadata"]["name"],
            "-o",
            "json",
            capture_output=True,
            text=True,
        ).stdout
    )["items"]
    node = next(
        (p["spec"].get("nodeName") for p in pods if p["spec"].get("nodeName")), None
    )
    if not node:
        raise ValueError("No retained coordinator pod placement found")
    name = "sweep-reader-" + uuid.uuid4().hex[:12]
    reader = reader_manifest(namespace, name, run_id, job, container, env, node)
    progress(f"Reader will run on node {node!r}")
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".sweep-retrieval-", dir=destination
    ) as tmp:
        temporary = Path(tmp)
        created = False
        try:
            created = True  # Also clean up if create times out after server acceptance.
            command(
                "create",
                "-f",
                "-",
                input=json.dumps(reader),
                text=True,
                stdout=subprocess.DEVNULL,
            )
            progress(f"Created reader pod {name!r}; preparing the archive")
            wait_for_reader(command, namespace, name)
            archive = temporary / "results.tar"
            size = remote_archive_size(client, kubeconfig, namespace, name)
            progress(f"Remote archive size: {size:,} bytes")
            stream_archive(client, kubeconfig, namespace, name, archive, size)
            staging = temporary / "verified"
            progress("Verifying archive manifest and file checksums")
            manifest = verify_archive(archive, staging, namespace, run_id)
            progress(f"Installing {len(manifest['files'])} verified files")
            install_verified(staging, destination, manifest)
            manifest.update(
                pvc=env["RESULTS_PVC"],
                job=job["metadata"]["name"],
                image=container["image"],
            )
            metadata = destination / "runs" / run_id
            metadata.mkdir(parents=True, exist_ok=True)
            record = metadata / "retrieval-manifest.json"
            if record.is_symlink():
                raise ValueError("Retrieval manifest destination is a symlink")
            record.write_text(json.dumps(manifest, indent=2) + "\n")
            progress(f"Retrieval completed in {destination.resolve()}")
            return dict(
                namespace=namespace,
                run_id=run_id,
                pvc=env["RESULTS_PVC"],
                files=len(manifest["files"]),
                bytes=sum(f["size"] for f in manifest["files"]),
                timestamp=manifest["timestamp"],
                destination=str(destination.resolve()),
                missing_results=manifest["missing_results"],
            )
        finally:
            if created:
                progress(f"Removing reader pod {name!r}")
                command(
                    "-n",
                    namespace,
                    "delete",
                    "pod",
                    name,
                    "--ignore-not-found",
                    "--wait=false",
                    stdout=subprocess.DEVNULL,
                )
