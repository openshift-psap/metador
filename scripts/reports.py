#!/usr/bin/env python3
"""Retrieve, refresh or compare current shared-format benchmark results."""

import argparse
import json
from pathlib import Path
from sweep.config import checked_config
from sweep.reports import compare_results, refresh
from sweep.retrieval import retrieve
import subprocess
import tarfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    update = commands.add_parser(
        "refresh", help="Generate quality summaries, consolidated tables and dashboard"
    )
    update.add_argument("--results-dir", type=Path, required=True)
    compare = commands.add_parser(
        "compare", help="Compare matching runs across backends or resource variants"
    )
    compare.add_argument("--left", type=Path, required=True)
    compare.add_argument("--right", type=Path, required=True)
    compare.add_argument("--left-label", default="Dynamo")
    compare.add_argument("--right-label", default="LLM-D")
    compare.add_argument("--output", type=Path, required=True)
    compare.add_argument(
        "--plots",
        action="store_true",
        help="Also export PNG/SVG/PDF plots (requires matplotlib)",
    )
    download = commands.add_parser(
        "retrieve", help="Copy and verify one terminal run from its result PVC"
    )
    download.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Sweep configuration; runs and results are stored beside this file",
    )
    download.add_argument("--kubeconfig", type=Path, required=True)
    download.add_argument("--run-id", required=True)
    args = parser.parse_args()
    try:
        if args.command == "refresh":
            if not args.results_dir.is_dir():
                raise ValueError("Results directory does not exist")
            refresh(args.results_dir)
        elif args.command == "retrieve":
            config_path = args.config.resolve()
            config = checked_config(config_path)
            print(
                json.dumps(
                    retrieve(
                        args.kubeconfig,
                        config["namespace"],
                        args.run_id,
                        config_path.parent,
                    ),
                    indent=2,
                )
            )
        else:
            print(
                json.dumps(
                    compare_results(
                        args.left,
                        args.right,
                        args.output,
                        args.left_label,
                        args.right_label,
                        args.plots,
                    ),
                    indent=2,
                )
            )
    except (
        ValueError,
        OSError,
        KeyError,
        RuntimeError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        parser.exit(1, f"{error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
