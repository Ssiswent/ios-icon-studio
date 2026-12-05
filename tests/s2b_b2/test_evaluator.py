from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from independent_fixtures import anchored_fade_case_data, generated_shape, opaque_source, write_bytes

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
import evaluate_development as evaluator


class EvaluatorContractTests(unittest.TestCase):
    def make_contract_fixture(self, root: Path):
        base_dir = root / "out"
        base_dir.mkdir()
        expected_inputs = {}
        input_records = {}
        for name in ("source", "trimap", "object_map", "spec"):
            reference = write_bytes(root, f"inputs/{name}.bin", f"{name}-fixture".encode())
            expected_inputs[name] = reference
            path = root / reference["path"]
            input_records[name] = {**reference, "bytes": path.stat().st_size}
        output_names = ("layer.png", "alpha-interval.png", "alpha-provenance.png", "color-provenance.png",
                        "applicability.png", "uncertainty.png", "reason.png")
        output_records = []
        for name in output_names:
            content = f"retained-{name}".encode()
            (base_dir / name).write_bytes(content)
            output_records.append({"path": name, "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)})
        codes = {"none": 0, "outside-scope": 1, "unidentifiable": 2, "model-residual": 3,
                 "uncertainty-exceeded": 4, "insufficient-support": 5, "ill-conditioned": 6,
                 "holdout-residual": 7, "gamut-violation": 8, "underdetermined": 9}
        counts = {"scope_pixels": 1, "outside_scope_pixels": 0, "eligible_unknown_pixels": 1,
                  "resolved_alpha_pixels": 1, "resolved_color_pixels": 1, "unknown_alpha_pixels": 0,
                  "unknown_color_pixels": 0, "alpha_only_pixels": 0, "resolved_unknown_pixels": 1,
                  "abstained_unknown_pixels": 0}
        report = {"schema": "ios-icon-studio-layer-extraction-report-1.0", "operation": "image.layer-extract.v1",
                  "status": "succeeded", "object": {"id": "contract"}, "numeric_space": "encoded",
                  "native_depth": 8, "counts": counts, "reason_codes": codes,
                  "uncertainty_encoding": {"finite_max_code": 253, "unknown_or_unbounded": 254, "saturation": 255},
                  "reason_counts": {name: int(name == "none") for name in codes}, "inputs": input_records,
                  "outputs": output_records}
        report_bytes = json.dumps(report, sort_keys=True).encode()
        (base_dir / "report.json").write_bytes(report_bytes)
        report_artifact = {"path": "report.json", "sha256": hashlib.sha256(report_bytes).hexdigest(), "bytes": len(report_bytes)}
        response = {"operation": "image.layer-extract.v1", "status": "succeeded", "directory": "out", "counts": counts,
                    "artifacts": [{**record, "path": f"out/{record['path']}"} for record in output_records]
                    + [{**report_artifact, "path": "out/report.json"}]}
        arrays = {"layer": bytes((10, 20, 30, 128)), "intervals": bytes((127, 128, 129)),
                  "alpha_prov": bytes((170, 170, 170)), "color_prov": bytes((170, 170, 170)),
                  "applicability": bytes((7, 7, 7)), "uncertainty": bytes((1, 1, 1)), "reason": bytes(3)}
        data = {"width": 1, "height": 1, "depth": 8, "trimap": [128], "family": "contract", "space": "encoded"}
        return root, base_dir, data, response, report, expected_inputs, arrays

    def test_artifact_contract_accepts_independently_consistent_fixture(self):
        with tempfile.TemporaryDirectory(prefix="b2-evaluator-contract-") as directory:
            fixture = self.make_contract_fixture(Path(directory))
            self.assertEqual(evaluator._artifact_contract_findings(*fixture), [])

    def test_artifact_contract_rejects_bad_map_output_and_interval(self):
        with tempfile.TemporaryDirectory(prefix="b2-evaluator-negative-") as directory:
            fixture = self.make_contract_fixture(Path(directory))
            root, base_dir, data, response, report, expected_inputs, arrays = fixture
            bad_map = dict(arrays, applicability=bytes(3))
            self.assertTrue(any("provenance claims" in item or "color marked not-applicable" in item
                                for item in evaluator._artifact_contract_findings(
                                    root, base_dir, data, response, report, expected_inputs, bad_map)))
            bad_output = dict(arrays, layer=bytes((10, 20, 30, 0)))
            self.assertTrue(any("zero-alpha output contains hidden RGB" in item
                                for item in evaluator._artifact_contract_findings(
                                    root, base_dir, data, response, report, expected_inputs, bad_output)))
            bad_interval = dict(arrays, intervals=bytes((130, 128, 129)))
            self.assertTrue(any("alpha interval is not ordered" in item
                                for item in evaluator._artifact_contract_findings(
                                    root, base_dir, data, response, report, expected_inputs, bad_interval)))
            alpha_only = dict(arrays, color_prov=bytes(3))
            self.assertTrue(any("alpha-only output claims finite color uncertainty" in item
                                for item in evaluator._artifact_contract_findings(
                                    root, base_dir, data, response, report, expected_inputs, alpha_only)))
            bad_report = dict(report, uncertainty_encoding={"finite_max_code": 253,
                                                           "unknown_or_unbounded": 255, "saturation": 255})
            self.assertTrue(any("does not distinguish finite saturation" in item
                                for item in evaluator._artifact_contract_findings(
                                    root, base_dir, data, response, bad_report, expected_inputs, arrays)))

            exact_zero_data = dict(data, source_pixels=[(0, 0, 0)])
            exact_zero_counts = dict(report["counts"], resolved_color_pixels=0, zero_alpha_color_not_applicable_pixels=1)
            exact_zero_report = dict(report, status="succeeded", counts=exact_zero_counts)
            exact_zero_response = dict(response, status="succeeded", counts=exact_zero_counts)
            exact_zero_arrays = {
                "layer": bytes(4), "intervals": bytes(3), "alpha_prov": bytes((170, 170, 170)),
                "color_prov": bytes(3), "applicability": bytes((3, 3, 3)),
                "uncertainty": bytes(3), "reason": bytes(3),
            }
            self.assertFalse(evaluator._artifact_contract_findings(
                root, base_dir, exact_zero_data, exact_zero_response, exact_zero_report, expected_inputs, exact_zero_arrays))
            wrong_zero_uncertainty = dict(exact_zero_arrays, uncertainty=bytes((0, 254, 254)))
            self.assertTrue(any("exact-zero output does not report zero" in item
                                for item in evaluator._artifact_contract_findings(
                                    root, base_dir, exact_zero_data, exact_zero_response, exact_zero_report,
                                    expected_inputs, wrong_zero_uncertainty)))

    def test_artifact_contract_rejects_rehashed_count_and_input_substitution(self):
        with tempfile.TemporaryDirectory(prefix="b2-evaluator-integrity-") as directory:
            root, base_dir, data, response, report, expected_inputs, arrays = self.make_contract_fixture(Path(directory))
            bad_report = dict(report, counts=dict(report["counts"], resolved_alpha_pixels=0))
            bad_response = dict(response, counts=bad_report["counts"])
            self.assertTrue(any("resolved_alpha_pixels" in item for item in evaluator._artifact_contract_findings(
                root, base_dir, data, bad_response, bad_report, expected_inputs, arrays)))
            tampered_inputs = dict(expected_inputs)
            tampered_inputs["source"] = dict(expected_inputs["source"], sha256="0" * 64)
            self.assertTrue(any("source" in item for item in evaluator._artifact_contract_findings(
                root, base_dir, data, response, report, tampered_inputs, arrays)))
            (base_dir / "layer.png").write_bytes(b"tampered output")
            self.assertTrue(any("output hash" in item for item in evaluator._artifact_contract_findings(
                root, base_dir, data, response, report, expected_inputs, arrays)))
            bad_status = dict(response, status="partial")
            self.assertTrue(any("status mismatch" in item for item in evaluator._artifact_contract_findings(
                root, base_dir, data, bad_status, report, expected_inputs, arrays)))

    def test_zero_denominators_never_pass_ratio_gates(self):
        self.assertFalse(evaluator._passes_ratio(0, 0, 0.0))
        self.assertFalse(evaluator._passes_ratio(0, 4, 0.95))
        self.assertTrue(evaluator._passes_ratio(19, 20, 0.95))

    def test_undefined_denominators_only_list_applicable_metrics(self):
        rows = [{"family": "F02-disc-edge", "method": "known-fb-projection", "depth": 8,
                 "space": "encoded", "instance": 0, "evaluation_scope": "positive",
                 "scored_eligible_unknown_band": 4, "scored_resolved_unknown_band": 4,
                 "color_evaluation": {"eligible_pixels": 4, "resolved_pixels": 4},
                 "heldout_background": {"eligible_pixels": 0, "resolved_pixels": 0}},
                {"family": "F06-radial-fade", "method": "local-trusted-projection", "depth": 8,
                 "space": "encoded", "instance": 0,
                 "evaluation_scope": "unsupported-local-no-opaque-foreground-anchors; expected abstention",
                 "scored_eligible_unknown_band": 0, "scored_resolved_unknown_band": 0,
                 "color_evaluation": {"eligible_pixels": 0, "resolved_pixels": 0},
                 "heldout_background": {"eligible_pixels": 0, "resolved_pixels": 0}}]
        entries = evaluator._undefined_denominator_entries(rows)
        self.assertEqual([(entry["family"], entry["metric"]) for entry in entries],
                         [("F06-radial-fade", "alpha-accuracy")])

    def test_saturated_uncertainty_uses_authoritative_report_value(self):
        self.assertEqual(evaluator._uncertainty_bound(253, 0.41), 0.253)
        self.assertIsNone(evaluator._uncertainty_bound(254, 0.41))
        self.assertEqual(evaluator._uncertainty_bound(255, 0.41), 0.41)
        self.assertIsNone(evaluator._uncertainty_bound(255, None))

    def test_out_of_band_interval_and_inferred_denominators_include_every_output(self):
        bad_interval = evaluator._alpha_interval_observation(5, 10, 9, 11, 8)
        self.assertFalse(bad_interval["truth_contained"])
        summary = evaluator._inferred_alpha_summary([
            {"truth_contained": True, "absolute_error": 0.01, "alpha_band": True, "radius_violation": False},
            {"truth_contained": False, "absolute_error": 0.20, "alpha_band": False, "radius_violation": True},
        ])
        self.assertEqual(summary["sample_count"], 2)
        self.assertEqual(summary["out_of_band_count"], 1)
        self.assertEqual(summary["interval_calibration"], 0.5)
        self.assertEqual(summary["gross_error_fraction"], 0.5)
        self.assertEqual(summary["radius_violations"], 1)

    def test_inferred_summary_keeps_in_band_and_out_of_band_outputs_in_same_denominator(self):
        summary = evaluator._inferred_alpha_summary([
            {"truth_contained": True, "absolute_error": 0.01, "alpha_band": True, "radius_violation": False},
            {"truth_contained": False, "absolute_error": 0.11, "alpha_band": False, "radius_violation": True},
            {"truth_contained": True, "absolute_error": 0.02, "alpha_band": True, "radius_violation": False},
        ])
        self.assertEqual(summary["sample_count"], 3)
        self.assertEqual(summary["interval_calibration"], 2 / 3)
        self.assertEqual(summary["gross_error_fraction"], 1 / 3)
        self.assertEqual(summary["out_of_band_count"], 1)

    def test_counterfactual_background_bounds_reject_mutations_and_unknown_p(self):
        data = {"depth": 8, "family": "F02-disc-edge", "space": "encoded", "instance": 1,
                "alpha_codes": [128], "foreground_colors": [(230, 20, 20)],
                "background_colors": [(30, 120, 180)]}
        known = evaluator._counterfactual_background_metrics(
            data, 0, "known-fb-projection", 128, (230, 20, 20), (127, 128, 129), 0, {})
        self.assertEqual(known["bound_violations"], 0)
        wrong_known_alpha = evaluator._counterfactual_background_metrics(
            data, 0, "known-fb-projection", 160, (230, 20, 20), (160, 160, 160), 0, {})
        self.assertGreater(wrong_known_alpha["bound_violations"], 0)

        supplied = evaluator._counterfactual_background_metrics(
            data, 0, "supplied-alpha", 128, (255, 0, 0), (128, 128, 128), 10,
            {"maximum_premultiplied_radius": 0.01})
        self.assertGreater(supplied["bound_violations"], 0)
        unknown_p = evaluator._counterfactual_background_metrics(
            data, 0, "supplied-alpha", 128, (255, 0, 0), (128, 128, 128), 254,
            {"maximum_premultiplied_radius": 0.5})
        self.assertTrue(unknown_p["bound_unknown"])
        self.assertEqual(unknown_p["bound_sample_count"], 0)
        saturated_p = evaluator._counterfactual_background_metrics(
            data, 0, "supplied-alpha", 128, (255, 0, 0), (128, 128, 128), 255,
            {"maximum_premultiplied_radius": 0.5})
        self.assertEqual(saturated_p["bound_violations"], 0)
        wrong_saturated_bound = evaluator._counterfactual_background_metrics(
            data, 0, "supplied-alpha", 128, (255, 0, 0), (128, 128, 128), 255,
            {"maximum_premultiplied_radius": 0.01})
        self.assertGreater(wrong_saturated_bound["bound_violations"], 0)

    def test_unsupported_cases_are_counted_separately_from_strata(self):
        rows = [{"family": "F06-radial-fade", "method": "local-trusted-projection", "depth": depth,
                 "space": space, "instance": instance, "evaluation_scope": "unsupported-local-no-anchors; expected abstention"}
                for depth in (8, 16) for space in ("encoded", "linear-srgb") for instance in range(8)]
        strata = evaluator._unsupported_strata(rows)
        self.assertEqual(len(rows), 32)
        self.assertEqual(len(strata), 4)
        self.assertTrue(all(item["case_count"] == 8 for item in strata))

    def test_expected_underdetermined_known_fb_case_is_not_a_positive_bound_stratum(self):
        self.assertFalse(evaluator._positive_known_case("F05b-background-only", 0, "encoded"))
        self.assertTrue(evaluator._positive_known_case("F02-disc-edge", 0, "encoded"))
        self.assertFalse(evaluator._positive_known_case("F10-space-mismatch", 1, "encoded"))
        self.assertTrue(evaluator._positive_known_case("F10-space-mismatch", 1, "linear-srgb"))

    def test_anchored_fade_supplements_have_independent_local_support(self):
        for family in ("F06a-anchored-linear-fade", "F06b-anchored-radial-fade"):
            data = anchored_fade_case_data(family, 16, "linear-srgb")
            unknown = [index for index, tri in enumerate(data["trimap"]) if tri == 128]
            eligible = [index for index in unknown if evaluator._local_support_eligible(data, index, "linear-srgb")]
            self.assertGreater(len(unknown), 0)
            self.assertGreater(len(set(data["alpha_codes"][index] for index in unknown)), 1)
            self.assertGreater(len(eligible), 0)

    def test_positive_alpha_only_case_cannot_pass_empty_color_evaluation(self):
        self.assertTrue(evaluator._requires_color_evaluation(
            "known-fb-projection", "F02-disc-edge", {1, 2}, set()))
        self.assertTrue(evaluator._requires_color_evaluation(
            "local-trusted-projection", "F07-affine-colors", {1}, set()))
        self.assertFalse(evaluator._requires_color_evaluation(
            "local-trusted-projection", "F08-textured-colors", {1}, set()))

    def test_known_fb_eligibility_uses_independent_contrast_and_serialized_radius(self):
        background = (20, 100, 200)
        foreground = (220, 10, 20)
        composite = opaque_source(background, foreground, Fraction(1, 2), 8, "encoded")
        data = {"depth": 8, "family": "F02-disc-edge", "source_pixels": [composite],
                "foreground_colors": [foreground], "background_colors": [background]}
        self.assertGreaterEqual(evaluator._truth_contrast(data, 0, "encoded"), 0.4)
        self.assertIsNotNone(evaluator._independent_known_interval(data, 0, "encoded"))
        low_foreground = (30, 100, 200)
        low_data = dict(data, foreground_colors=[low_foreground],
                        source_pixels=[opaque_source(background, low_foreground, Fraction(1, 2), 8, "encoded")])
        self.assertLess(evaluator._truth_contrast(low_data, 0, "encoded"), 0.4)
        self.assertIsNone(evaluator._independent_known_interval(low_data, 0, "encoded"))

    def test_local_eligibility_requires_independent_support_and_contrast(self):
        data = evaluator._case_data("F02-disc-edge", 0, 8, "encoded")
        data["instance"] = 0
        eligible = [index for index, value in enumerate(data["trimap"])
                    if value == 128 and evaluator._local_support_eligible(data, index, "encoded")]
        self.assertGreater(len(eligible), 0)
        no_support = dict(data, trimap=[128] * len(data["trimap"]))
        self.assertFalse(evaluator._local_support_eligible(no_support, eligible[0], "encoded"))
        no_contrast = dict(data, foreground_colors=[data["background_colors"][index]
                                                    for index in range(len(data["background_colors"]))])
        self.assertFalse(evaluator._local_support_eligible(no_contrast, eligible[0], "encoded"))

    def test_f06_fixture_has_subopaque_full_coverage_interior(self):
        width = height = 48
        coverage = generated_shape("F06-radial-fade", 0, width, height)
        data = evaluator._case_data("F06-radial-fade", 0, 8, "encoded")
        full_coverage = [index for index, amount in enumerate(coverage) if amount == 1]
        interior_codes = {data["alpha_codes"][index] for index in full_coverage}
        self.assertGreater(len(full_coverage), 0)
        self.assertGreater(len(interior_codes), 1)
        self.assertTrue(all(0 < code < 255 for code in interior_codes))


if __name__ == "__main__":
    unittest.main()
