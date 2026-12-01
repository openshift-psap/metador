"""Shared in-cluster authentication for all sweep backends."""

import json
import os
from pathlib import Path


def configure_in_cluster(namespace):
    """Use tokenFile so kubectl rereads the rotating service-account token."""
    account = Path("/var/run/secrets/kubernetes.io/serviceaccount")
    server = f"https://{os.environ['KUBERNETES_SERVICE_HOST']}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": "cluster",
                "cluster": {
                    "server": server,
                    "certificate-authority": str(account / "ca.crt"),
                },
            }
        ],
        "users": [{"name": "runner", "user": {"tokenFile": str(account / "token")}}],
        "contexts": [
            {
                "name": "runner",
                "context": {
                    "cluster": "cluster",
                    "user": "runner",
                    "namespace": namespace,
                },
            }
        ],
        "current-context": "runner",
    }
    path = Path("/tmp/gpu-orchestrator-kubeconfig.json")
    path.write_text(json.dumps(config))
    os.environ["KUBECONFIG"] = str(path)
    os.environ.setdefault(
        "PROMETHEUS_URL", "https://thanos-querier.openshift-monitoring.svc:9091"
    )
    os.environ.setdefault("PROMETHEUS_TOKEN_FILE", str(account / "token"))
    os.environ.setdefault("PROMETHEUS_CA_FILE", "/var/run/service-ca/service-ca.crt")
