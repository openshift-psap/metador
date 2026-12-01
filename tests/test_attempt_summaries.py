import csv
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_sweep_engine import config
from sweep import reports
from sweep.engine import Context, collect_outcomes
from sweep.experiment_retry import attempt_summary


class AttemptSummaryTests(unittest.TestCase):
    def test_main_and_report_summaries_preserve_final_outcome_and_retry_history(self):
        first_error = 'First shard failed, storage said "read-only"\nSee attempt logs.'
        cases = (
            ([{"outcome": "complete"}], "complete", 1, False, ""),
            ([{"outcome": "failed", "error": first_error}, {"outcome": "complete"}],
             "complete", 2, True, first_error),
            ([{"outcome": "failed", "error": first_error}, {"outcome": "failed", "error": "second failure"}],
             "failed", 2, True, first_error),
            ([{"outcome": "interrupted", "error": "Coordinator interrupted"}, {"outcome": "complete"}],
             "complete", 2, True, "Coordinator interrupted"),
            (None, "complete", None, None, ""),
        )
        for attempts, outcome, count, retried, reason in cases:
            with self.subTest(attempts=attempts), tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
                root = Path(tmp)
                run = root / "run"
                run.mkdir()
                results = root / "results"
                scenario = results / "1r-4c-128it-32ot"
                scenario.mkdir(parents=True)
                for filename, value in {"outcome.txt": outcome, "artifact-outcome.txt": outcome,
                                        "telemetry-outcome.txt": "disabled", "route-validation.json": "{}"}.items():
                    (scenario / filename).write_text(value)
                if attempts is not None:
                    history = results / ".attempts" / scenario.name
                    history.mkdir(parents=True)
                    (history / "attempts.json").write_text(json.dumps(attempts))
                expected = {"attempt_count": count, "retried": retried, "first_failure_reason": reason}
                self.assertEqual(attempt_summary(scenario), expected)

                rows = collect_outcomes(
                    Context(config(), run),
                    {"sim-short-output": ({"input_tokens": 128, "output_tokens": 32}, [])},
                    {("default", "sim-short-output"): results},
                )
                saved = json.loads((run / "scenario-outcomes.json").read_text())
                self.assertEqual(saved, rows)
                for key, value in expected.items():
                    self.assertEqual(saved[0][key], value)
                self.assertEqual(saved[0]["job_outcome"], outcome)

                # Per-profile report CSV must agree with the overall run CSV/JSON.
                reports.refresh(results)
                for path in (run / "scenario-outcomes.csv", results / "scenario-outcomes.csv"):
                    with path.open(newline="") as stream:
                        row = next(csv.DictReader(stream))
                    self.assertEqual(row["attempt_count"], "" if count is None else str(count))
                    self.assertEqual(row["retried"], "" if retried is None else str(retried))
                    self.assertEqual(row["first_failure_reason"], reason)
                    self.assertEqual(row["job_outcome"], outcome)
