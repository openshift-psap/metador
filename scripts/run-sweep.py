#!/usr/bin/env python3
"""Single foreground orchestrator for configured simulator and GPU sweeps."""

import argparse
import datetime
import fcntl
import json
import os
from pathlib import Path
import sys
import time
from sweep.config import checked_config, execution_plan
from sweep.engine import Context, execute
from sweep.backends import backend_hooks
from sweep.runtime import configure_in_cluster
from contextlib import redirect_stdout, redirect_stderr


def write_run_timing(directory, started, outcome=None):
    """Persist wall-clock timing for the complete orchestrator invocation."""
    now = time.time()
    timing = {
        "started_at": datetime.datetime.fromtimestamp(
            started, datetime.timezone.utc
        ).isoformat().replace("+00:00", "Z"),
        "started_unix_seconds": started,
        "outcome": outcome or "running",
    }
    if outcome is not None:
        event = "completed" if outcome == "complete" else "failed"
        timing[f"{event}_at"] = datetime.datetime.fromtimestamp(
            now, datetime.timezone.utc
        ).isoformat().replace("+00:00", "Z")
        timing[f"{event}_unix_seconds"] = now
        timing["duration_seconds"] = round(now - started, 3)
    temporary = directory / "run-timings.tmp"
    temporary.write_text(json.dumps(timing, indent=2, sort_keys=True) + "\n")
    temporary.replace(directory / "run-timings.json")


def run(config_path, directory, resume=False, dry_run=False):
    config_path = config_path.resolve()
    config = checked_config(config_path)
    plan = execution_plan(config)
    if dry_run:
        print(
            json.dumps(
                {
                    "configuration": config,
                    "plan": plan,
                    "executor": "sweep.engine.execute",
                },
                indent=2,
            )
        )
        return 0
    print(json.dumps({"execution_plan": plan}), flush=True)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "orchestrator.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        checkpoint = directory / "orchestrator-config.json"
        if resume:
            if not checkpoint.exists() or json.loads(checkpoint.read_text()) != config:
                raise ValueError(
                    "Resume requires the original orchestrator configuration"
                )
        elif checkpoint.exists() or (directory / "definition.json").exists():
            raise ValueError("Existing run directory; use --resume or a new directory")
        else:
            temporary = checkpoint.with_suffix(".tmp")
            temporary.write_text(json.dumps(config, indent=2) + "\n")
            temporary.replace(checkpoint)

        run_started = time.time()
        write_run_timing(directory, run_started)

        def update(**values):
            temporary = directory / "orchestrator-status.tmp"
            temporary.write_text(
                json.dumps(
                    dict(values, backend=config["backend"], updated_at=time.time()),
                    indent=2,
                )
                + "\n"
            )
            temporary.replace(directory / "orchestrator-status.json")

        update(phase="running")
        try:
            configure_in_cluster(config["namespace"])
            # Run-local environment avoids leaking platform flags into another run.
            saved = dict(os.environ)
            with (directory / "sweep.log").open("a", buffering=1) as log:
                output = Tee(sys.stdout, log)
                errors = Tee(sys.stderr, log)
                try:
                    for key in (
                        "VALIDATE_DYNAMO",
                        "REQUIRE_DYNAMO_GPU_METRICS",
                        "REQUIRE_GPU_METRICS",
                        "REAL_BACKEND",
                        "HF_TOKEN_SECRET",
                        "DYNAMO_EPP_LIMITS",
                        "DYNAMO_GRAPH_PREFIX",
                        "DYNAMO_EPP_COMPONENT",
                        "EPP_METRICS_PREFIX",
                        "VALIDATE_EPP_DEPLOYMENT",
                    ):
                        os.environ.pop(key, None)
                    with redirect_stdout(output), redirect_stderr(errors):
                        execute(
                            Context(config, directory, resume), backend_hooks(config)
                        )
                finally:
                    os.environ.clear()
                    os.environ.update(saved)
            update(phase="complete", exit_code=0)
            write_run_timing(directory, run_started, "complete")
            return 0
        except BaseException as error:
            update(phase="failed", error=str(error))
            write_run_timing(directory, run_started, "failed")
            raise


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for stream in self.streams:
            stream.write(text)
            stream.flush()
        return len(text)

    def flush(self):
        for stream in self.streams:
            stream.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    configuration = os.environ.get("SWEEP_CONFIG")
    directory = os.environ.get("SWEEP_RUN_DIR")
    parser.add_argument(
        "--config", type=Path, default=configuration, required=not configuration
    )
    parser.add_argument("--run-dir", type=Path, default=directory)
    parser.add_argument(
        "--resume",
        action="store_true",
        default=os.environ.get("SWEEP_RESUME", "false").lower() == "true",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    if args.run_dir is None and (not args.dry_run or args.status):
        parser.error("--run-dir is required unless --dry-run is used")
    if args.status:
        for name in ("orchestrator-status.json", "status.json"):
            path = args.run_dir / name
            print(
                f"{name}: "
                + (path.read_text() if path.exists() else "No status recorded")
            )
        return 0
    return run(args.config, args.run_dir, args.resume, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
