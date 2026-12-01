"""Configuration and backend dispatch for the single sweep orchestrator."""

import importlib
import importlib.util
import re
import yaml

from . import ROOT

PROFILES = ("sim-streaming", "sim-short-output", "sim-long-output", "sim-long-input")


def benchmark_duration(config, profile):
    """Resolve a profile override, falling back to the sweep-wide duration."""
    return profile_options(config, profile).get(
        "benchmark_duration_seconds", config.get("benchmark_duration_seconds", 300)
    )


def profile_options(config, profile):
    profiles = config.get("profiles", {})
    return profiles.get(profile, {}) if isinstance(profiles, dict) else {}


def profile_variants(config, profile):
    return profile_options(config, profile).get(
        "variants", config.get("variants", ["default", "no-limits"])
    )


def sweep_variants(config):
    return list(dict.fromkeys(
        variant for profile in config["profiles"]
        for variant in profile_variants(config, profile)
    ))


def validate_variants(variants):
    if (
        not isinstance(variants, list) or not variants
        or any(v not in ("default", "no-limits") for v in variants)
        or len(set(variants)) != len(variants)
    ):
        raise ValueError("variants must select default and/or no-limits without duplicates")


def normalize_profiles(config, smoke=False):
    profiles = config.setdefault(
        "profiles", {name: {} for name in (("sim-short-output",) if smoke else PROFILES)}
    )
    # Retain the old names-only syntax as shorthand, but store one canonical form.
    if isinstance(profiles, list):
        if any(not isinstance(name, str) or name not in PROFILES for name in profiles) or len(set(profiles)) != len(profiles):
            raise ValueError("profiles must select unique supported workloads")
        profiles = config["profiles"] = {name: {} for name in profiles}
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("profiles must be a nonempty mapping of profile names to overrides")
    for name, options in profiles.items():
        if name not in PROFILES or not isinstance(options, dict):
            raise ValueError("profiles must map supported profile names to dictionaries")
        unknown = set(options) - {"benchmark_duration_seconds", "variants"}
        if unknown:
            raise ValueError(f"Unsupported overrides for {name}: {sorted(unknown, key=str)}")
        if "benchmark_duration_seconds" in options:
            duration = options["benchmark_duration_seconds"]
            if type(duration) is not int or duration < 1:
                raise ValueError(f"{name}: benchmark_duration_seconds must be a positive integer")
        if "variants" in options:
            validate_variants(options["variants"])


def load_script(name):
    if "-" not in name:
        return importlib.import_module("sweep." + name)
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), ROOT / "scripts" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def apply_run_mode(config):
    """Normalize explicit smoke defaults and reject accidentally broad workloads."""
    if "requests_per_scenario" in config:
        raise ValueError("requests_per_scenario is unsupported; use benchmark_duration_seconds for time-based tests")
    if "profile_durations_seconds" in config:
        raise ValueError("Move profile_durations_seconds into profiles.<name>.benchmark_duration_seconds")
    mode = config.get("mode", "sweep")
    if mode not in ("smoke", "sweep"):
        raise ValueError("mode must be smoke or sweep")
    normalize_profiles(config, smoke=mode == "smoke")
    config.setdefault("variants", ["default"] if mode == "smoke" else ["default", "no-limits"])
    validate_variants(config["variants"])
    if mode == "sweep":
        return config
    backend = config.get("backend")
    config.setdefault("replicas", [1])
    config.setdefault("concurrencies", [64] if backend == "llm-d-sim" else [4])
    config.setdefault("variants", ["default"])
    config.setdefault("benchmark_duration_seconds", 30)
    config.setdefault("rollout_timeout_seconds", 600)
    config.setdefault("model", "Qwen/Qwen3-0.6B")
    config.setdefault("hf_secret", None)
    for key in ("replicas", "concurrencies", "variants"):
        if not isinstance(config[key], list) or len(config[key]) != 1:
            raise ValueError(f"Smoke mode requires exactly one {key} value")
    expected_replicas = [1]
    if config["replicas"] != expected_replicas:
        raise ValueError(f"Smoke mode requires replicas {expected_replicas}")
    maximum_concurrency = 64 if backend == "llm-d-sim" else 16
    if (
        type(config["concurrencies"][0]) is not int
        or not 1 <= config["concurrencies"][0] <= maximum_concurrency
    ):
        raise ValueError(
            f"Smoke concurrency must be between 1 and {maximum_concurrency}"
        )
    if list(config["profiles"]) != ["sim-short-output"]:
        raise ValueError("Smoke mode requires sim-short-output")
    if len(profile_variants(config, "sim-short-output")) != 1:
        raise ValueError("Smoke mode requires exactly one effective resource variant")
    duration = config["benchmark_duration_seconds"]
    if (
        type(duration) is not int or not 1 <= duration <= 60
        or not 1 <= benchmark_duration(config, "sim-short-output") <= 60
    ):
        raise ValueError("Smoke mode requires 1–60 benchmark seconds")
    return config


def execution_plan(config):
    count = len(config["replicas"]) * len(config["concurrencies"]) * sum(
        len(profile_variants(config, name)) for name in config["profiles"]
    )
    return {
        "backend": config["backend"],
        "mode": config.get("mode", "sweep"),
        "model": config.get("model", "Qwen/Qwen3-0.6B"),
        "scenarios": count,
        "benchmark_duration_seconds": config.get("benchmark_duration_seconds", 300),
        "replicas": config["replicas"],
        "concurrencies": config["concurrencies"],
        "profiles": {
            name: {"benchmark_duration_seconds": benchmark_duration(config, name),
                   "variants": profile_variants(config, name)}
            for name in config["profiles"]
        },
        "variants": config["variants"],
    }


def checked_config(path):
    config = yaml.safe_load(path.read_text())
    if not isinstance(config, dict):
        raise ValueError("Sweep configuration must be a mapping")
    if "routing" in config:
        raise ValueError("routing is unsupported; configure epp_component instead")
    if config.get("backend") not in (
        "llm-d-sim",
        "llm-d-gpu",
        "dynamo-sim",
        "dynamo-gpu",
    ):
        raise ValueError(
            "backend must be llm-d-sim, llm-d-gpu, dynamo-sim or dynamo-gpu"
        )
    config = apply_run_mode(config)
    if config["backend"] == "llm-d-gpu":
        config = load_script("backend_llmd_gpu").checked_config(path)
    elif config["backend"] in ("dynamo-sim", "dynamo-gpu"):
        config = load_script("backend_dynamo").checked_config(path)
    else:
        config.setdefault("namespace", "llm-d-sim")
        config.setdefault("release", "sim")
        config.setdefault("epp_component", "epp")
        config.setdefault("router_node", None)
        if "loadgen_node" in config:
            raise ValueError(
                "loadgen_node is no longer supported; GuideLLM placement is automatic"
            )
        if "node_selector" in config:
            raise ValueError("node_selector is unsupported")
        for key in ("router_node",):
            if config[key] is not None and (
                not isinstance(config[key], str) or not config[key]
            ):
                raise ValueError(f"{key} must be null or a nonempty node name")
        if config["namespace"] != "llm-d-sim" or config["release"] != "sim":
            raise ValueError(
                "The simulator adapter uses the prepared llm-d-sim/sim stack"
            )
        if not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
            config["epp_component"],
        ):
            raise ValueError("Invalid epp_component")
        config.setdefault("replicas", [8, 16, 32])
        config.setdefault("concurrencies", [64, 256, 1024, 2048, 4096, 8192])
        config.setdefault("profiles", list(PROFILES))
        if config.get("mode", "sweep") == "sweep":
            for name in ("replicas", "concurrencies"):
                if not config[name] or any(
                    type(value) is not int or value < 1
                    for value in config[name]
                ):
                    raise ValueError(f"{name} must contain positive integers")
                config[name] = sorted(set(config[name]))
        if (
            not config["profiles"]
            or len(set(config["profiles"])) != len(config["profiles"])
            or any(p not in PROFILES for p in config["profiles"])
        ):
            raise ValueError("profiles must select unique supported workloads")
    config.setdefault("benchmark_duration_seconds", 300)
    if type(config["benchmark_duration_seconds"]) is not int or config["benchmark_duration_seconds"] < 1:
        raise ValueError("benchmark_duration_seconds must be a positive integer")
    config["job_timeout_seconds"] = 2 * config["benchmark_duration_seconds"]
    config.setdefault("variants", ["default", "no-limits"])
    if (
        not config["variants"]
        or len(set(config["variants"])) != len(config["variants"])
        or any(v not in ("default", "no-limits") for v in config["variants"])
    ):
        raise ValueError(
            "variants must select default and/or no-limits without duplicates"
        )
    config.setdefault("tokenizer_model", config.get("model", "Qwen/Qwen3-0.6B"))
    if not isinstance(config["tokenizer_model"], str) or not config["tokenizer_model"].strip():
        raise ValueError("tokenizer_model must be a nonempty model/tokenizer identifier")
    config.setdefault("guidellm_allow_worker_colocation", False)
    if type(config["guidellm_allow_worker_colocation"]) is not bool or (
        config["guidellm_allow_worker_colocation"] and config["backend"] not in ("llm-d-sim", "dynamo-sim")
    ):
        raise ValueError("guidellm_allow_worker_colocation must be boolean and is only supported for CPU simulator backends")
    config.setdefault("guidellm_exclude_nodes", [])
    if not isinstance(config["guidellm_exclude_nodes"], list) or any(
        not isinstance(node, str)
        or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?", node)
        for node in config["guidellm_exclude_nodes"]
    ):
        raise ValueError("guidellm_exclude_nodes must be a list of node hostnames")
    config.setdefault("api_retry_attempts", 5)
    config.setdefault("results_storage_class", None)
    config.setdefault("results_pvc", None)
    results_pvc = config["results_pvc"]
    if results_pvc is not None and (
        not isinstance(results_pvc, str)
        or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?", results_pvc)
        or ".." in results_pvc
    ):
        raise ValueError("results_pvc must be null or a valid PVC name")
    storage_class = config["results_storage_class"]
    if storage_class is not None and (
        not isinstance(storage_class, str)
        or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?", storage_class)
        or ".." in storage_class
    ):
        raise ValueError("results_storage_class must be null or a valid StorageClass name")
    if (
        type(config["api_retry_attempts"]) is not int
        or not 1 <= config["api_retry_attempts"] <= 10
    ):
        raise ValueError("api_retry_attempts must be between 1 and 10")
    return config
