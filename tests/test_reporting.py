import csv
import json
import importlib.util
from pathlib import Path
import shutil
import tempfile
import unittest
from test_sim_validation import ROOT
from sweep import reports
from sweep.report_data import parse_report_tables


class ReportingTests(unittest.TestCase):
    def fixture(self, base, name, scenario_name="8r-64c-128it-128ot"):
        source = ROOT / "results/llm-d-sim/default/20261002-135124/8r-64c-128it-128ot"
        directory = base / name / "20260101-000000"
        directory.mkdir(parents=True)
        scenario = directory / scenario_name
        shutil.copytree(source, scenario)
        for job in json.loads((scenario / "jobs-and-pods.json").read_text())["items"]:
            if job["kind"] == "Job":
                (scenario / (job["metadata"]["name"] + ".json")).write_text("{}")
        reports.refresh(directory)
        return directory

    def test_matched_comparison_exports_clean_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            left = self.fixture(base, "default")
            right = self.fixture(base, "no-limits")
            output = base / "comparison.html"
            summary = reports.compare_results(
                left, right, output, "Default limits", "No limits", plots=True
            )
            self.assertEqual(summary["matched_pairs"], 1)
            self.assertEqual(summary["clean_pairs"], 1)
            self.assertEqual(
                set(summary["median_right_change_percent"].values()), {0.0}
            )
            self.assertIn("Default limits", output.read_text())
            with output.with_suffix(".paired.csv").open() as file:
                rows = list(csv.DictReader(file))
            self.assertEqual(rows[0]["clean_pair"], "True")

    @unittest.skipUnless(
        importlib.util.find_spec("matplotlib"), "optional matplotlib dependency"
    )
    def test_optional_static_plot_exports(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            left = self.fixture(base, "default")
            right = self.fixture(base, "other")
            reports.compare_results(left, right, base / "comparison.html", plots=True)
            for extension in ("png", "svg", "pdf"):
                self.assertTrue(list(base.glob("*." + extension)))

    def test_incomplete_requests_and_failed_jobs_do_not_enter_clean_statistics(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            left = self.fixture(base, "default")
            right = self.fixture(base, "no-limits")
            scenario = right / "8r-64c-128it-128ot"
            log = next(scenario.glob("*.log"))
            lines = log.read_text().splitlines()
            row = reports.con.extract_table_row(log.read_text(), "Run Summary Info", 12)
            for i, line in enumerate(lines):
                if (
                    line.strip().startswith("|")
                    and reports.con.parse_pipe_row(line.strip()) == row
                ):
                    row[7] = "1"
                    lines[i] = "| " + " | ".join(row) + " |"
                    break
            log.write_text("\n".join(lines))
            reports.refresh(right)
            output = base / "comparison.html"
            summary = reports.compare_results(left, right, output)
            self.assertEqual(summary["clean_pairs"], 0)
            self.assertTrue(
                all(v is None for v in summary["median_right_change_percent"].values())
            )
            self.assertIn(
                "request-errors-or-incomplete",
                output.with_suffix(".paired.csv").read_text(),
            )
            (scenario / "outcome.txt").write_text("failed")
            reports.compare_results(left, right, output)
            self.assertIn(
                "job-not-complete", output.with_suffix(".paired.csv").read_text()
            )

    def test_unmatched_coordinates_are_counted_without_mismatching_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            left = self.fixture(base, "default")
            right = self.fixture(base, "other", "8r-256c-128it-128ot")
            summary = reports.compare_results(left, right, base / "comparison.html")
            self.assertEqual(summary["matched_pairs"], 0)
            self.assertEqual(summary["left_unmatched"], 1)
            self.assertEqual(summary["right_unmatched"], 1)

    def test_missing_raw_artifacts_make_pair_ineligible(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            left = self.fixture(base, "default")
            right = self.fixture(base, "other")
            scenario = right / "8r-64c-128it-128ot"
            job = next(
                j
                for j in json.loads((scenario / "jobs-and-pods.json").read_text())[
                    "items"
                ]
                if j["kind"] == "Job"
            )
            (scenario / (job["metadata"]["name"] + ".json")).unlink()
            reports.refresh(right)
            summary = reports.compare_results(left, right, base / "comparison.html")
            self.assertEqual(summary["clean_pairs"], 0)
            self.assertIn(
                "missing-artifacts", (base / "comparison.paired.csv").read_text()
            )

    def test_parser_rejects_duplicate_scenario_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = self.fixture(Path(tmp), "default")
            path = directory / "consolidated-results.txt"
            lines = path.read_text().splitlines()
            for i, line in enumerate(lines):
                if line.startswith("|") and "8r-64c-" in line:
                    lines.insert(i, line)
                    break
            path.write_text("\n".join(lines))
            with self.assertRaisesRegex(ValueError, "Duplicate test row"):
                parse_report_tables(path)
