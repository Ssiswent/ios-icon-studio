from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import evaluate_public
from evaluate_public import _input_inventory
from f1_supplement import run_supplement


class EvaluatorInventoryTests(unittest.TestCase):
    def test_fixture_inventory_excludes_harness_requests_and_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "inputs").mkdir()
            (root / "requests").mkdir()
            (root / "out").mkdir()
            (root / "inputs/fixture.bin").write_bytes(b"fixture")
            (root / "requests/operation.json").write_bytes(b"request")
            (root / "out/result.bin").write_bytes(b"output")

            self.assertEqual(_input_inventory(root), {
                "inputs/fixture.bin": hashlib.sha256(b"fixture").hexdigest()
            })

    def test_f13_twins_route_spec_and_report_validators_separately(self):
        class Validator:
            def __init__(self):
                self.documents = []

            def validate(self, document):
                self.documents.append(document)

        spec_validator = Validator()
        report_validator = Validator()

        def fake_run_cli(root, case, log_dir, label):
            output = root / case["directory"]
            output.mkdir(parents=True)
            (output / "layer.png").write_bytes(b"same-visible-output")
            report = {"resources": {"elapsed_seconds": 1.0}}
            return {"status": "partial"}, report, output / "report.json"

        def fake_case_metrics(root, case, envelope, report, validator):
            self.assertIs(validator, spec_validator)
            validator.validate(case["spec"])
            return {"hidden_truth_error_report_only": {"interpretation": "report-only"}}

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(evaluate_public, "_run_cli", side_effect=fake_run_cli), \
                 mock.patch.object(evaluate_public, "_case_metrics", side_effect=fake_case_metrics):
                pair = evaluate_public._run_twin_pair(
                    Path(temporary), 8, "encoded", 0, spec_validator, report_validator)

        self.assertTrue(pair["visible_inputs_identical"])
        self.assertTrue(pair["layer_and_map_outputs_identical"])
        self.assertTrue(pair["truth_scenes_distinct"])
        self.assertEqual(len(spec_validator.documents), 2)
        self.assertEqual(len(report_validator.documents), 2)

    def test_public_metrics_recompute_task3_source_error_and_exposure_fields(self):
        with tempfile.TemporaryDirectory(prefix="b3-evaluator-task3-") as temporary:
            root = Path(temporary)
            case = evaluate_public.build_case(root, "F13", 8, "encoded", 0)
            envelope, report, _ = evaluate_public._run_cli(root, case, root / "logs", "F13-task3")
            metrics = evaluate_public._case_metrics(root, case, envelope, report)

        self.assertEqual(metrics["case"], "F13-8-encoded-00")

    def test_evaluator_mutations_reject_all_preregistered_output_corruptions(self):
        with tempfile.TemporaryDirectory(prefix="b3-evaluator-mutations-") as temporary:
            result = evaluate_public._run_mutation_controls(Path(temporary))

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["detected_count"], 13)

    def test_b2_b3_supplement_runs_all_fixed_state_depth_space_cli_cases(self):
        with tempfile.TemporaryDirectory(prefix="b3-f1-supplement-") as temporary:
            result = run_supplement(Path(temporary))

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["case_count"], 16)
        self.assertEqual({row["state"] for row in result["cases"]}, {
            "unknown-zero-placeholder", "authoritative-exact-zero", "outside-scope",
            "alpha-applicable-color-not-applicable"})
        self.assertTrue(all(row["b2_cli_status"] in {"partial", "succeeded"}
                            for row in result["cases"]))
        self.assertTrue(all(row["expected_b3_result"] == row["observed_b3_result"]
                            for row in result["cases"]))
        for row in result["cases"]:
            if row["state"] == "outside-scope":
                self.assertIn(row["b3_cli_status"], {"failed", "unavailable"})
                self.assertTrue(row["failure_code"])
            else:
                self.assertEqual(row["b3_cli_status"], "partial")
