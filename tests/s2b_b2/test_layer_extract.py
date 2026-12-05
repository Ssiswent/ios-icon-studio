from __future__ import annotations

import json
import importlib.util
import math
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

from independent_fixtures import SRGB, json_bytes, opaque_source, pixel_bytes, png_bytes, read_filter0, round_half_up, srgb_decode, write_bytes, write_json


ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "ios-icon-studio"
sys.path.insert(0, str(SKILL / "scripts"))

from icon_studio.extract import layer_extract_operation
import icon_studio.extract as extract_module
from icon_studio.safeio import StudioError


class ExtractionFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ios-icon-studio-b2-")
        self.root = Path(self.temp.name)
        (self.root / "out").mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def source(self, relative: str, rows: list[list[tuple[int, int, int]]], depth: int = 8) -> dict:
        height, width = len(rows), len(rows[0])
        samples = b"".join(pixel_bytes(pixel, depth) for row in rows for pixel in row)
        return write_bytes(self.root, relative, png_bytes(width, height, depth, 2, samples, SRGB))

    def aligned_color(self, relative: str, pixels: list[tuple[int, int, int]], width: int, height: int, depth: int = 8) -> dict:
        return write_bytes(self.root, relative, png_bytes(width, height, depth, 2,
                                                          b"".join(pixel_bytes(pixel, depth) for pixel in pixels), SRGB))

    def trimap(self, relative: str, values: list[int], width: int, height: int) -> dict:
        samples = b"".join(bytes((value, value, value)) for value in values)
        return write_bytes(self.root, relative, png_bytes(width, height, 8, 2, samples))

    def alpha_map(self, relative: str, values: list[int], width: int, height: int, depth: int = 8) -> dict:
        samples = b"".join(pixel_bytes((value, value, value), depth) for value in values)
        return write_bytes(self.root, relative, png_bytes(width, height, depth, 2, samples))

    def object_map(self, source: dict, width: int, height: int, object_id: str = "object") -> dict:
        item = {"id": object_id, "semantic_role": "synthetic object", "authority": "user-confirmed",
                "authority_reference": "independent fixture declaration", "alpha_class": "mixed", "occludes": [],
                "support_mask": None, "expected_components": None, "expected_holes": None, "expected_features": [],
                "opaque_union": None, "contamination_reference": None}
        doc = {"schema": "ios-icon-studio-object-map-1.0", "canvas": {"width": width, "height": height},
               "source": source, "registration": {"kind": "integer-translation", "dx": 0, "dy": 0},
               "comparison": {"kind": "sample-codes", "max_channel_delta": 0}, "objects": [item], "protected_regions": []}
        return write_json(self.root, "inputs/object-map.json", doc)

    def spec(self, source: dict, trimap: dict, width: int, height: int, method: str, parameters: dict,
             *, depth: int = 8, space: str = "encoded", object_id: str = "object") -> dict:
        object_map = self.object_map(source, width, height, object_id)
        document = {"schema": "ios-icon-studio-layer-extraction-spec-1.0", "object_map": object_map,
                    "object_id": object_id, "trimap": trimap, "numeric_space": space,
                    "space_authority": "user-confirmed", "method": method, "parameters": parameters}
        return write_json(self.root, "inputs/extraction-spec.json", document)

    def run_extract(self, spec: dict, directory: str = "out/extract") -> dict:
        return layer_extract_operation(self.root, {"spec": spec, "directory": directory})

    def read_output(self, directory: str, name: str):
        return read_filter0((self.root / directory / name).read_bytes())

    def report(self, directory: str = "out/extract") -> dict:
        return json.loads((self.root / directory / "report.json").read_text(encoding="utf-8"))

    def independent_local_interval(self, composite, foreground, background, foreground_error, background_error, depth, space):
        maximum = (1 << depth) - 1
        candidate_alphas = [sample / 20000 for sample in range(20001)]
        feasible = []
        for alpha in candidate_alphas:
            all_channels_feasible = True
            for channel, c_code in enumerate(composite):
                low_code, high_code = max(0, 2 * c_code - 1), min(2 * maximum, 2 * c_code + 1)
                c_low, c_high = low_code / (2 * maximum), high_code / (2 * maximum)
                if space == "linear-srgb":
                    c_low, c_high = srgb_decode(c_low), srgb_decode(c_high)
                f_low = max(0.0, foreground[channel] - foreground_error[channel])
                f_high = min(1.0, foreground[channel] + foreground_error[channel])
                b_low = max(0.0, background[channel] - background_error[channel])
                b_high = min(1.0, background[channel] + background_error[channel])
                mixtures = [alpha * f + (1 - alpha) * b
                            for f in (f_low, f_high) for b in (b_low, b_high)]
                if min(mixtures) > c_high + 1e-12 or max(mixtures) < c_low - 1e-12:
                    all_channels_feasible = False
                    break
            if all_channels_feasible:
                feasible.append(alpha)
        return (min(feasible), max(feasible)) if feasible else None

    def test_known_foreground_background_projection_preserves_samples_and_reports_bounds(self):
        foreground, background = (240, 30, 10), (20, 120, 220)
        alpha = Fraction(128, 255)
        source_pixels = [background, opaque_source(background, foreground, alpha, 8, "encoded"), foreground]
        source = self.source("inputs/source.png", [source_pixels])
        trimap = self.trimap("inputs/trimap.png", [0, 128, 255], 3, 1)
        spec = self.spec(source, trimap, 3, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(foreground)},
            "background": {"kind": "solid", "samples": list(background)},
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "succeeded")
        header, layer, chunks = self.read_output("out/extract", "layer.png")
        self.assertEqual(header, {"width": 3, "height": 1, "depth": 8, "color_type": 6,
                                  "compression": 0, "filter": 0, "interlace": 0})
        self.assertEqual(layer[:4], bytes((0, 0, 0, 0)))
        self.assertEqual(layer[4:8], bytes((*foreground, 128)))
        self.assertEqual(layer[8:12], bytes((*foreground, 255)))
        self.assertIn((b"sRGB", b"\x00"), chunks)
        self.assertNotIn(b"sBIT", [name for name, _ in chunks])
        self.assertNotIn(b"tRNS", [name for name, _ in chunks])

        _, intervals, _ = self.read_output("out/extract", "alpha-interval.png")
        low, estimate, high = intervals[3:6]
        self.assertLessEqual(low / 255, float(alpha) + 1e-6)
        self.assertGreaterEqual(high / 255, float(alpha) - 1e-6)
        self.assertEqual(estimate, 128)
        _, provenance, _ = self.read_output("out/extract", "color-provenance.png")
        self.assertEqual(provenance, bytes((0, 0, 0, 170, 170, 170, 255, 255, 255)))
        _, applicability, _ = self.read_output("out/extract", "applicability.png")
        self.assertEqual(applicability, bytes((3, 3, 3, 7, 7, 7, 7, 7, 7)))
        report = self.report()
        self.assertEqual(report["method"], "known-fb-projection")
        self.assertEqual(report["object"]["id"], "object")
        self.assertEqual(report["counts"]["eligible_unknown_pixels"], 1)
        self.assertEqual(report["counts"]["resolved_unknown_pixels"], 1)
        self.assertEqual(report["owner_visual_acceptance"], "not-evaluated")
        self.assertEqual(report["native_compile"], "not-run")
        if importlib.util.find_spec("jsonschema"):
            from jsonschema import Draft202012Validator
            spec_schema = json.loads((SKILL / "references/layer-extraction-spec-v1.schema.json").read_text(encoding="utf-8"))
            report_schema = json.loads((SKILL / "references/layer-extraction-report-v1.schema.json").read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(spec_schema)
            Draft202012Validator.check_schema(report_schema)
            Draft202012Validator(spec_schema).validate(json.loads((self.root / "inputs/extraction-spec.json").read_text()))
            Draft202012Validator(report_schema).validate(report)
            invalid = dict(report, native_compile="passed")
            self.assertFalse(Draft202012Validator(report_schema).is_valid(invalid))

    def test_known_fb_abstains_when_serialized_interval_exceeds_radius_gate(self):
        source = self.source("inputs/source.png", [[(5, 5, 5)]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [25, 25, 25]},
            "background": {"kind": "solid", "samples": [0, 0, 0]},
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer, bytes(4))
        _, reason, _ = self.read_output("out/extract", "reason.png")
        self.assertEqual(reason, bytes((4, 4, 4)))
        report = self.report()
        self.assertEqual(report["counts"]["resolved_unknown_pixels"], 0)
        self.assertEqual(report["counts"]["abstained_unknown_pixels"], 1)

    def test_local_interval_matches_independent_oracle_for_overlap_and_both_slope_signs(self):
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space):
                    background_codes = (round_half_up(Fraction(45, 100) * maximum),
                                        round_half_up(Fraction(12, 100) * maximum),
                                        round_half_up(Fraction(88, 100) * maximum))
                    foreground_codes = (round_half_up(Fraction(62, 100) * maximum),
                                        round_half_up(Fraction(88, 100) * maximum),
                                        round_half_up(Fraction(12, 100) * maximum))
                    composite = tuple(opaque_source(background_codes, foreground_codes, Fraction(43, 100), depth, space))
                    work = (lambda code: srgb_decode(code / maximum)) if space == "linear-srgb" else (lambda code: code / maximum)
                    foreground = tuple(work(code) for code in foreground_codes)
                    background = tuple(work(code) for code in background_codes)
                    f_error = (0.2, 0.02, 0.02)
                    b_error = (0.2, 0.02, 0.02)
                    expected = self.independent_local_interval(composite, foreground, background, f_error, b_error, depth, space)
                    actual = extract_module._local_alpha_interval(composite, foreground, background, f_error, b_error, depth, space)
                    self.assertIsNotNone(expected)
                    self.assertIsInstance(actual, tuple)
                    self.assertAlmostEqual(actual[0], expected[0], delta=0.00006)
                    self.assertAlmostEqual(actual[1], expected[1], delta=0.00006)

    def test_local_interval_rejects_impossible_overlapping_equal_channel_even_when_other_channels_are_informative(self):
        depth = 8
        composite = (230, 128, 128)
        foreground = (0.5, 0.9, 0.1)
        background = (0.5, 0.1, 0.9)
        f_error = (0.1, 0.01, 0.01)
        b_error = (0.1, 0.01, 0.01)

        expected = self.independent_local_interval(composite, foreground, background, f_error, b_error, depth, "encoded")
        actual = extract_module._local_alpha_interval(composite, foreground, background, f_error, b_error, depth, "encoded")

        self.assertIsNone(expected)
        self.assertEqual(actual, "model-residual")

    def test_known_fb_zero_alpha_never_publishes_hidden_rgb(self):
        source = self.source("inputs/source.png", [[(0, 0, 0)]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [255, 255, 255]},
            "background": {"kind": "solid", "samples": [0, 0, 0]},
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer, bytes(4))
        _, applicability, _ = self.read_output("out/extract", "applicability.png")
        self.assertEqual(applicability, bytes((7, 7, 7)))
        _, color_provenance, _ = self.read_output("out/extract", "color-provenance.png")
        self.assertEqual(color_provenance, bytes(3))
        report = self.report()
        self.assertEqual(report["counts"]["alpha_only_pixels"], 1)
        self.assertEqual(report["counts"]["unknown_color_pixels"], 1)

    def test_geometry_prior_requires_permission_and_preserves_uncertain_zero_as_alpha_only(self):
        background, foreground = (40, 90, 180), (230, 20, 30)
        source_pixel = opaque_source(background, foreground, Fraction(2, 255), 8, "encoded")
        source = self.source("inputs/source.png", [[source_pixel]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        alpha = self.alpha_map("inputs/alpha.png", [0], 1, 1)
        parameters = {"background": {"kind": "solid", "samples": list(background)}, "alpha": alpha,
                      "alpha_origin": "geometry-prior", "alpha_uncertainty_radius": 0.04}
        denied = self.spec(source, trimap, 1, 1, "supplied-alpha", parameters)
        with self.assertRaises(StudioError) as caught:
            self.run_extract(denied)
        self.assertEqual(caught.exception.code, "inference-not-authorized")
        self.assertFalse((self.root / "out/extract").exists())

        parameters.update({"allow_inferred_alpha": True, "allow_inferred_color": True})
        spec = self.spec(source, trimap, 1, 1, "supplied-alpha", parameters)
        result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer, bytes(4))
        _, intervals, _ = self.read_output("out/extract", "alpha-interval.png")
        self.assertEqual(intervals[:3], bytes((0, 0, 11)))
        _, alpha_provenance, _ = self.read_output("out/extract", "alpha-provenance.png")
        self.assertEqual(alpha_provenance, bytes((85, 85, 85)))
        _, color_provenance, _ = self.read_output("out/extract", "color-provenance.png")
        self.assertEqual(color_provenance, bytes(3))
        _, applicability, _ = self.read_output("out/extract", "applicability.png")
        self.assertEqual(applicability, bytes((7, 7, 7)))
        report = self.report()
        self.assertEqual(report["counts"]["alpha_only_pixels"], 1)
        self.assertEqual(report["uncertainty_summary"]["maximum_alpha_radius"], 11 / 255)

    def test_supplied_alpha_accepts_partially_intersecting_gamut_and_rejects_impossible_background(self):
        background = (179, 179, 179)
        foreground = (255, 255, 255)
        source_pixel = opaque_source(background, foreground, Fraction(65, 100), 8, "encoded")
        source = self.source("inputs/source.png", [[source_pixel]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        alpha = self.alpha_map("inputs/alpha.png", [round_half_up(Fraction(58, 100) * 255)], 1, 1)
        parameters = {"background": {"kind": "solid", "samples": list(background)}, "alpha": alpha,
                      "alpha_origin": "geometry-prior", "alpha_uncertainty_radius": 0.08,
                      "allow_inferred_alpha": True, "allow_inferred_color": True}
        spec = self.spec(source, trimap, 1, 1, "supplied-alpha", parameters)

        result = self.run_extract(spec, "out/partial-gamut")

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/partial-gamut", "layer.png")
        self.assertGreater(layer[3], 0)
        self.assertLessEqual(layer[0], 255)
        _, provenance, _ = self.read_output("out/partial-gamut", "color-provenance.png")
        self.assertEqual(provenance[:3], bytes((85, 85, 85)))

        impossible_source = self.source("inputs/impossible-source.png", [[(10, 10, 10)]])
        impossible_alpha = self.alpha_map("inputs/impossible-alpha.png", [26], 1, 1)
        impossible = self.spec(impossible_source, trimap, 1, 1, "supplied-alpha", {
            "background": {"kind": "solid", "samples": [200, 200, 200]}, "alpha": impossible_alpha,
            "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0,
        })
        impossible_result = self.run_extract(impossible, "out/impossible-background")
        self.assertEqual(impossible_result["status"], "partial")
        _, impossible_layer, _ = self.read_output("out/impossible-background", "layer.png")
        self.assertEqual(impossible_layer, bytes((0, 0, 0, 26)))
        _, reason, _ = self.read_output("out/impossible-background", "reason.png")
        self.assertEqual(reason, bytes((3, 3, 3)))

    def test_contradictory_model_endpoints_and_exact_zero_background_fail_without_publication(self):
        foreground, background = (230, 20, 30), (10, 180, 200)
        edge = opaque_source(background, foreground, Fraction(128, 255), 8, "encoded")
        source = self.source("inputs/source.png", [[background, foreground, edge]])
        trimap = self.trimap("inputs/trimap.png", [0, 255, 128], 3, 1)
        known = self.spec(source, trimap, 3, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(foreground)},
            "background": {"kind": "solid", "samples": [11, 180, 200]},
        })
        with self.assertRaises(StudioError) as known_error:
            self.run_extract(known, "out/conflicting-known")
        self.assertEqual(known_error.exception.code, "declaration-conflict")
        self.assertFalse((self.root / "out/conflicting-known").exists())

        local = self.spec(source, trimap, 3, 1, "local-trusted-projection", {
            "model": "constant", "radius": 1, "minimum_samples": 4, "condition_limit": 1000,
            "fallback": "abstain", "maximum_holdout_error": 0.04,
            "allow_inferred_alpha": True, "allow_inferred_color": True,
            "foreground": {"kind": "solid", "samples": [229, 20, 30]},
        })
        with self.assertRaises(StudioError) as local_error:
            self.run_extract(local, "out/conflicting-local")
        self.assertEqual(local_error.exception.code, "declaration-conflict")
        self.assertFalse((self.root / "out/conflicting-local").exists())

        alpha = self.alpha_map("inputs/alpha.png", [0], 1, 1)
        zero_source = self.source("inputs/zero-source.png", [[(90, 90, 90)]])
        zero_trimap = self.trimap("inputs/zero-trimap.png", [128], 1, 1)
        exact_zero = self.spec(zero_source, zero_trimap, 1, 1, "supplied-alpha", {
            "background": {"kind": "solid", "samples": [10, 10, 10]}, "alpha": alpha,
            "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0,
        })
        with self.assertRaises(StudioError) as zero_error:
            self.run_extract(exact_zero, "out/conflicting-zero")
        self.assertEqual(zero_error.exception.code, "declaration-conflict")
        self.assertFalse((self.root / "out/conflicting-zero").exists())

    def test_supplied_alpha_known_background_preserves_coverage_and_n_a_color(self):
        foreground, background = (230, 20, 30), (10, 180, 200)
        alphas = [0, 128, 200, 255]
        source_pixels = [opaque_source(background, foreground, Fraction(value, 255), 8, "encoded") for value in alphas]
        source = self.source("inputs/source.png", [source_pixels])
        trimap = self.trimap("inputs/trimap.png", [128, 128, 128, 255], 4, 1)
        alpha = self.alpha_map("inputs/alpha.png", alphas, 4, 1)
        spec = self.spec(source, trimap, 4, 1, "supplied-alpha", {
            "background": {"kind": "solid", "samples": list(background)},
            "alpha": alpha, "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0,
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "succeeded")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual([layer[index * 4 + 3] for index in range(4)], alphas)
        self.assertEqual(layer[:4], bytes(4))
        _, intervals, _ = self.read_output("out/extract", "alpha-interval.png")
        self.assertEqual([intervals[index * 3 + 1] for index in range(4)], alphas)
        _, applicability, _ = self.read_output("out/extract", "applicability.png")
        self.assertEqual(applicability[:3], bytes((3, 3, 3)))
        _, alpha_provenance, _ = self.read_output("out/extract", "alpha-provenance.png")
        self.assertEqual(alpha_provenance[3:6], bytes((255, 255, 255)))

    def test_alpha_only_positive_alpha_marks_color_uncertainty_unknown_at_both_depths(self):
        background, foreground = (128, 96, 72), (250, 10, 20)
        for depth in (8, 16):
            with self.subTest(depth=depth):
                maximum = (1 << depth) - 1
                alpha_code = 2
                source_pixel = opaque_source(background, foreground, Fraction(alpha_code, maximum), depth, "encoded")
                source = self.source(f"inputs/source-{depth}.png", [[source_pixel]], depth)
                trimap = self.trimap(f"inputs/trimap-{depth}.png", [128], 1, 1)
                alpha = self.alpha_map(f"inputs/alpha-{depth}.png", [alpha_code], 1, 1, depth)
                spec = self.spec(source, trimap, 1, 1, "supplied-alpha", {
                    "background": {"kind": "solid", "samples": list(background)},
                    "alpha": alpha, "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0,
                }, depth=depth)

                result = self.run_extract(spec, f"out/alpha-only-{depth}")

                self.assertEqual(result["status"], "partial")
                _, uncertainty, _ = self.read_output(f"out/alpha-only-{depth}", "uncertainty.png")
                self.assertEqual(uncertainty[1:3], bytes((254, 254)))
                report = self.report(f"out/alpha-only-{depth}")
                self.assertIsNone(report["uncertainty_summary"]["maximum_premultiplied_radius"])

    def test_supplied_alpha_exact_and_uncertain_zero_have_distinct_color_applicability(self):
        background = (128, 96, 72)
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            for case, radius, expected_applicability, expected_color_uncertainty in (
                    ("exact-zero", 0.0, 3, bytes((0, 0))),
                    ("uncertain-zero", 1 / maximum, 7, bytes((254, 254)))):
                with self.subTest(depth=depth, case=case):
                    source = self.source(f"inputs/source-{depth}-{case}.png", [[background]], depth)
                    trimap = self.trimap(f"inputs/trimap-{depth}-{case}.png", [128], 1, 1)
                    alpha = self.alpha_map(f"inputs/alpha-{depth}-{case}.png", [0], 1, 1, depth)
                    parameters = {
                        "background": {"kind": "solid", "samples": list(background)},
                        "alpha": alpha,
                        "alpha_origin": "pinned-layer-data" if radius == 0 else "geometry-prior",
                        "alpha_uncertainty_radius": radius,
                    }
                    if radius:
                        parameters.update(allow_inferred_alpha=True, allow_inferred_color=True)
                    spec = self.spec(source, trimap, 1, 1, "supplied-alpha", parameters, depth=depth)

                    result = self.run_extract(spec, f"out/{depth}-{case}")

                    self.assertEqual(result["status"], "succeeded" if expected_applicability == 3 else "partial")
                    _, applicability, _ = self.read_output(f"out/{depth}-{case}", "applicability.png")
                    _, uncertainty, _ = self.read_output(f"out/{depth}-{case}", "uncertainty.png")
                    self.assertEqual(applicability, bytes((expected_applicability,) * 3))
                    self.assertEqual(uncertainty[1:3], expected_color_uncertainty)

    def test_zero_radius_supplied_alpha_preserves_native_codes_intervals_and_origin_provenance(self):
        background, foreground = (10, 180, 200), (230, 20, 30)
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            alpha_codes = [0, 1, maximum // 16, maximum // 2, maximum - 1, maximum]
            for space in ("encoded", "linear-srgb"):
                for origin in ("pinned-layer-data", "geometry-prior"):
                    with self.subTest(depth=depth, space=space, origin=origin):
                        source_pixels = [opaque_source(background, foreground, Fraction(code, maximum), depth, space)
                                         for code in alpha_codes]
                        source = self.source(f"inputs/source-{depth}-{space}-{origin}.png", [source_pixels], depth)
                        trimap = self.trimap(f"inputs/trimap-{depth}-{space}-{origin}.png", [128] * len(alpha_codes),
                                             len(alpha_codes), 1)
                        alpha = self.alpha_map(f"inputs/alpha-{depth}-{space}-{origin}.png", alpha_codes,
                                               len(alpha_codes), 1, depth)
                        parameters = {"background": {"kind": "solid", "samples": list(background)},
                                      "alpha": alpha, "alpha_origin": origin, "alpha_uncertainty_radius": 0}
                        if origin == "geometry-prior":
                            parameters.update(allow_inferred_alpha=True, allow_inferred_color=True)
                        spec = self.spec(source, trimap, len(alpha_codes), 1, "supplied-alpha", parameters,
                                         depth=depth, space=space)

                        result = self.run_extract(spec, f"out/exact-{depth}-{space}-{origin}")

                        _, layer, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "layer.png")
                        _, intervals, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "alpha-interval.png")
                        _, uncertainty, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "uncertainty.png")
                        _, applicability, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "applicability.png")
                        _, alpha_provenance, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "alpha-provenance.png")
                        _, color_provenance, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "color-provenance.png")
                        _, reason, _ = self.read_output(f"out/exact-{depth}-{space}-{origin}", "reason.png")

                        def sample(raw, index, channels, sample_depth=depth):
                            size = sample_depth // 8
                            start = index * channels * size
                            return tuple(int.from_bytes(raw[start + channel * size:start + (channel + 1) * size], "big")
                                         for channel in range(channels))

                        output_codes = [sample(layer, index, 4) for index in range(len(alpha_codes))]
                        interval_codes = [sample(intervals, index, 3) for index in range(len(alpha_codes))]
                        self.assertEqual([pixel[3] for pixel in output_codes], alpha_codes)
                        self.assertEqual(interval_codes, [(code, code, code) for code in alpha_codes])
                        expected_alpha_origin = 255 if origin == "pinned-layer-data" else 85
                        self.assertEqual([alpha_provenance[index * 3] for index in range(len(alpha_codes))],
                                         [expected_alpha_origin] * len(alpha_codes))
                        self.assertEqual([sample(uncertainty, index, 3, 8)[0] for index in range(len(alpha_codes))],
                                         [0] * len(alpha_codes))
                        self.assertEqual(applicability[:3], bytes((3, 3, 3)))
                        self.assertEqual(reason[:3], bytes(3))
                        self.assertEqual(output_codes[0][:3], (0, 0, 0))
                        self.assertEqual(sample(uncertainty, 0, 3, 8)[1:], (0, 0))
                        for index, code in enumerate(alpha_codes[1:], 1):
                            self.assertEqual(applicability[index * 3:index * 3 + 3], bytes((7, 7, 7)))
                            if color_provenance[index * 3] == 0:
                                self.assertEqual(output_codes[index][:3], (0, 0, 0))
                                self.assertEqual(sample(uncertainty, index, 3, 8)[1:], (254, 254))
                                self.assertNotEqual(reason[index * 3], 0)
                            else:
                                self.assertEqual(reason[index * 3], 0)
                                self.assertEqual(color_provenance[index * 3],
                                                 170 if origin == "pinned-layer-data" else 85)
                        report = self.report(f"out/exact-{depth}-{space}-{origin}")
                        counts = report["counts"]
                        self.assertEqual(counts["resolved_alpha_pixels"], len(alpha_codes))
                        self.assertEqual(counts["zero_alpha_color_not_applicable_pixels"], 1)
                        self.assertEqual(counts["measured_alpha_pixels"], len(alpha_codes) if origin == "pinned-layer-data" else 0)
                        self.assertEqual(counts["inferred_alpha_pixels"], len(alpha_codes) if origin == "geometry-prior" else 0)
                        self.assertEqual(counts["inferred_color_pixels"],
                                         sum(color_provenance[index * 3] == 85 for index in range(1, len(alpha_codes))))
                        self.assertEqual(report["uncertainty_summary"]["maximum_alpha_radius"], 0.0)
                        self.assertEqual(result["status"], report["status"])
                        self.assertEqual(report["delivery_state"], "review-only-partial" if origin == "geometry-prior" or counts["alpha_only_pixels"] else "engineering-derived-not-accepted")

    def test_geometry_prior_premultiplied_bound_covers_uncertain_alpha_on_unused_backgrounds(self):
        background, foreground = (185, 165, 155), (205, 177, 164)
        true_alpha = Fraction(13, 25)
        radius = 0.025
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            alpha_code = round_half_up(Fraction(1, 2) * maximum)
            alpha_input = self.alpha_map(f"inputs/prior-alpha-{depth}.png", [alpha_code], 1, 1, depth)
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space):
                    source_pixel = opaque_source(background, foreground, true_alpha, depth, space)
                    source = self.source(f"inputs/prior-source-{depth}-{space}.png", [[source_pixel]], depth)
                    trimap = self.trimap(f"inputs/prior-trimap-{depth}-{space}.png", [128], 1, 1)
                    spec = self.spec(source, trimap, 1, 1, "supplied-alpha", {
                        "background": {"kind": "solid", "samples": list(background)}, "alpha": alpha_input,
                        "alpha_origin": "geometry-prior", "alpha_uncertainty_radius": radius,
                        "allow_inferred_alpha": True, "allow_inferred_color": True,
                    }, depth=depth, space=space)

                    result = self.run_extract(spec, f"out/prior-bound-{depth}-{space}")

                    _, layer, _ = self.read_output(f"out/prior-bound-{depth}-{space}", "layer.png")
                    _, intervals, _ = self.read_output(f"out/prior-bound-{depth}-{space}", "alpha-interval.png")
                    _, uncertainty, _ = self.read_output(f"out/prior-bound-{depth}-{space}", "uncertainty.png")
                    _, alpha_provenance, _ = self.read_output(f"out/prior-bound-{depth}-{space}", "alpha-provenance.png")
                    _, color_provenance, _ = self.read_output(f"out/prior-bound-{depth}-{space}", "color-provenance.png")
                    report = self.report(f"out/prior-bound-{depth}-{space}")
                    self.assertEqual(result["status"], "partial")
                    self.assertEqual(report["delivery_state"], "review-only-partial")
                    self.assertEqual(alpha_provenance, bytes((85, 85, 85)))
                    self.assertEqual(color_provenance, bytes((85, 85, 85)))
                    self.assertEqual(report["counts"]["inferred_alpha_pixels"], 1)
                    self.assertEqual(report["counts"]["inferred_color_pixels"], 1)
                    self.assertEqual(report["counts"]["derived_color_pixels"], 0)

                    def native_sample(raw, channels):
                        size = depth // 8
                        return tuple(int.from_bytes(raw[channel * size:(channel + 1) * size], "big")
                                     for channel in range(channels))

                    output = native_sample(layer, 4)
                    lo, center, hi = native_sample(intervals, 3)
                    alpha_out = output[3] / maximum
                    self.assertEqual(center, alpha_code)
                    self.assertLessEqual(lo / maximum, float(true_alpha))
                    self.assertGreaterEqual(hi / maximum, float(true_alpha))
                    self.assertEqual(alpha_out, alpha_code / maximum)

                    uncertainty_values = tuple(uncertainty[:3])
                    alpha_radius_code, premultiplied_code, straight_code = uncertainty_values
                    self.assertNotEqual(premultiplied_code, 254)
                    self.assertNotEqual(straight_code, 254)
                    straight_radius = (straight_code / 1000 if straight_code <= 253
                                       else report["uncertainty_summary"]["maximum_straight_color_radius"])
                    premultiplied_radius = (premultiplied_code / 1000 if premultiplied_code <= 253
                                            else report["uncertainty_summary"]["maximum_premultiplied_radius"])
                    report_premultiplied_radius = report["uncertainty_summary"]["maximum_premultiplied_radius"]
                    serialized_alpha_radius = max(center - lo, hi - center) / maximum
                    self.assertGreaterEqual(premultiplied_radius + 1e-12, serialized_alpha_radius + alpha_out * straight_radius - 0.002)

                    decode = srgb_decode if space == "linear-srgb" else lambda value: value
                    true_foreground = tuple(decode(code / maximum) for code in foreground)
                    output_foreground = tuple(decode(code / maximum) for code in output[:3])
                    unused_background_codes = ((0, 0, 0), (maximum, maximum, maximum),
                                                (round_half_up(Fraction(17, 100) * maximum),
                                                 round_half_up(Fraction(63, 100) * maximum),
                                                 round_half_up(Fraction(89, 100) * maximum)))
                    counterfactual_errors = []
                    exact_alpha_only_violations = 0
                    for background_codes in unused_background_codes:
                        test_background = tuple(decode(code / maximum) for code in background_codes)
                        for channel in range(3):
                            actual = alpha_out * output_foreground[channel] + (1 - alpha_out) * test_background[channel]
                            expected = float(true_alpha) * true_foreground[channel] + (1 - float(true_alpha)) * test_background[channel]
                            error = abs(actual - expected)
                            counterfactual_errors.append(error)
                            exact_alpha_only_violations += int(error > alpha_out * straight_radius + 1e-12)
                            self.assertLessEqual(error, premultiplied_radius + 1e-12)
                            self.assertLessEqual(error, report_premultiplied_radius + 1e-12)
                    self.assertGreater(exact_alpha_only_violations, 0)
                    self.assertGreater(max(counterfactual_errors), 0)

    def test_supplied_alpha_constraint_scan_checks_deadline_cooperatively(self):
        trimap = bytearray([64]) * 65537
        source = {"facts": {"width": 1}}
        with mock.patch.object(extract_module, "_check_time") as check_time:
            extract_module._validate_supplied_alpha_constraints(
                source, trimap, [0] * len(trimap), None, 0.0, 8, "encoded", 1.0)
        self.assertEqual(check_time.call_count, 2)

    def test_uncertainty_codes_separate_finite_saturation_from_unknown(self):
        self.assertEqual(extract_module._uncertainty_code(0.253), 253)
        self.assertEqual(extract_module._uncertainty_code(0.254), 255)
        self.assertEqual(extract_module._uncertainty_code(None), 254)
        self.assertFalse(extract_module._serialized_alpha_within_limit(0, 0, 21, 8, 0.08))
        self.assertTrue(extract_module._serialized_alpha_within_limit(0, 0, 20, 8, 0.08))

    def test_local_emitted_zero_alpha_obeys_outward_serialized_radius_gate(self):
        foreground, background = (230, 20, 30), (20, 120, 220)
        source = self.source("inputs/source.png", [[background]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "local-trusted-projection", {
            "model": "constant", "radius": 2, "minimum_samples": 6, "condition_limit": 1000,
            "fallback": "abstain", "maximum_holdout_error": 0.04,
            "allow_inferred_alpha": True, "allow_inferred_color": True,
        })
        local_models = {
            "foreground": {"predictions": tuple(code / 255 for code in foreground), "uncertainty": (0, 0, 0), "sample_count": 6},
            "background": {"predictions": tuple(code / 255 for code in background), "uncertainty": (0, 0, 0), "sample_count": 6},
            "fallback_used": False,
        }

        with mock.patch.object(extract_module, "_local_models", return_value=local_models), \
                mock.patch.object(extract_module, "_local_alpha_interval", return_value=(0.0, 20.1 / 255)):
            result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer, bytes(4))
        _, alpha_provenance, _ = self.read_output("out/extract", "alpha-provenance.png")
        self.assertEqual(alpha_provenance, bytes(3))
        _, reason, _ = self.read_output("out/extract", "reason.png")
        self.assertEqual(reason, bytes((4, 4, 4)))
        self.assertEqual(self.report()["counts"]["alpha_only_pixels"], 0)

    def test_supplied_alpha_endpoint_consistency_ignores_out_of_scope_pixels(self):
        source = self.source("inputs/source.png", [[(200, 20, 30), (128, 96, 72)]])
        trimap = self.trimap("inputs/trimap.png", [64, 128], 2, 1)
        alpha = self.alpha_map("inputs/alpha.png", [0, 128], 2, 1)
        spec = self.spec(source, trimap, 2, 1, "supplied-alpha", {
            "background": {"kind": "solid", "samples": [128, 96, 72]},
            "alpha": alpha, "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0,
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "succeeded")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer[:4], bytes(4))
        _, applicability, _ = self.read_output("out/extract", "applicability.png")
        self.assertEqual(applicability[:3], bytes(3))
        report = self.report()
        self.assertEqual(report["counts"]["outside_scope_pixels"], 1)

    def test_supplied_alpha_is_preserved_when_low_alpha_color_must_abstain(self):
        foreground, background = (250, 10, 20), (10, 200, 220)
        alpha_code = 1
        source_pixel = opaque_source(background, foreground, Fraction(alpha_code, 255), 8, "encoded")
        source = self.source("inputs/source.png", [[source_pixel]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        alpha = self.alpha_map("inputs/alpha.png", [alpha_code], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "supplied-alpha", {
            "background": {"kind": "solid", "samples": list(background)},
            "alpha": alpha, "alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0,
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer, bytes((0, 0, 0, alpha_code)))
        _, alpha_provenance, _ = self.read_output("out/extract", "alpha-provenance.png")
        self.assertEqual(alpha_provenance, bytes((255, 255, 255)))
        _, color_provenance, _ = self.read_output("out/extract", "color-provenance.png")
        self.assertEqual(color_provenance, bytes(3))
        _, applicability, _ = self.read_output("out/extract", "applicability.png")
        self.assertEqual(applicability, bytes((7, 7, 7)))
        report = self.report()
        self.assertEqual(report["counts"]["resolved_alpha_pixels"], 1)
        self.assertEqual(report["counts"]["resolved_color_pixels"], 0)
        self.assertEqual(report["counts"]["alpha_only_pixels"], 1)
        self.assertEqual(report["counts"]["unknown_alpha_pixels"], 0)
        self.assertEqual(report["counts"]["unknown_color_pixels"], 1)

    def test_local_constant_projection_is_inferred_review_only_and_reproducible(self):
        width = height = 9
        foreground, background = (230, 20, 30), (10, 180, 200)
        alpha = Fraction(128, 255)
        values, trimap_values = [], []
        for y in range(height):
            for x in range(width):
                if 3 <= x <= 5 and 3 <= y <= 5 and (x, y) != (4, 4):
                    trimap_values.append(255)
                    values.append(foreground)
                elif (x, y) == (4, 4):
                    trimap_values.append(128)
                    values.append(opaque_source(background, foreground, alpha, 8, "encoded"))
                else:
                    trimap_values.append(0)
                    values.append(background)
        source = self.source("inputs/source.png", [values[y * width:(y + 1) * width] for y in range(height)])
        trimap = self.trimap("inputs/trimap.png", trimap_values, width, height)
        spec = self.spec(source, trimap, width, height, "local-trusted-projection", {
            "model": "constant", "radius": 3, "minimum_samples": 4, "condition_limit": 1000,
            "fallback": "abstain", "maximum_holdout_error": 0.04,
            "allow_inferred_alpha": True, "allow_inferred_color": True,
        })

        first = self.run_extract(spec, "out/local-first")
        first_bytes = {name: (self.root / "out/local-first" / name).read_bytes()
                       for name in ("layer.png", "alpha-interval.png", "alpha-provenance.png", "color-provenance.png", "applicability.png", "uncertainty.png", "reason.png")}
        second = self.run_extract(spec, "out/local-second")

        self.assertEqual(first["status"], "partial")
        self.assertEqual(second["status"], "partial")
        for name, data in first_bytes.items():
            self.assertEqual(data, (self.root / "out/local-second" / name).read_bytes(), name)
        first_report, second_report = self.report("out/local-first"), self.report("out/local-second")
        first_report["runtime"].pop("elapsed_seconds")
        second_report["runtime"].pop("elapsed_seconds")
        self.assertEqual(first_report, second_report)
        _, layer, _ = self.read_output("out/local-first", "layer.png")
        self.assertEqual(layer[4 * (4 * width + 4) + 3], 128)
        _, alpha_provenance, _ = self.read_output("out/local-first", "alpha-provenance.png")
        self.assertEqual(alpha_provenance[3 * (4 * width + 4):3 * (4 * width + 4) + 3], bytes((85, 85, 85)))
        _, color_provenance, _ = self.read_output("out/local-first", "color-provenance.png")
        self.assertEqual(color_provenance[3 * (4 * width + 4):3 * (4 * width + 4) + 3], bytes((85, 85, 85)))
        report = self.report("out/local-first")
        self.assertEqual(report["delivery_state"], "review-only-partial")
        self.assertEqual(report["counts"]["resolved_unknown_pixels"], 1)
        self.assertEqual(report["counts"]["inferred_alpha_pixels"], 1)

    def test_equal_known_colors_abstain_without_fabricating_alpha_or_color(self):
        color = (100, 100, 100)
        source = self.source("inputs/source.png", [[color]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(color)},
            "background": {"kind": "solid", "samples": list(color)},
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer, bytes(4))
        _, reason, _ = self.read_output("out/extract", "reason.png")
        self.assertEqual(reason, bytes((2, 2, 2)))
        self.assertEqual(self.report()["counts"]["resolved_unknown_pixels"], 0)

    def test_background_only_and_impossible_models_remain_unknown_with_typed_reasons(self):
        background = (30, 80, 140)
        source = self.source("inputs/source.png", [[background]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        underdetermined = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": None, "background": {"kind": "solid", "samples": list(background)},
        })

        result = self.run_extract(underdetermined, "out/background-only")

        self.assertEqual(result["status"], "partial")
        _, layer, _ = self.read_output("out/background-only", "layer.png")
        self.assertEqual(layer, bytes(4))
        _, reason, _ = self.read_output("out/background-only", "reason.png")
        self.assertEqual(reason, bytes((9, 9, 9)))

        impossible_source = self.source("inputs/impossible-source.png", [[(120, 20, 240)]])
        impossible = self.spec(impossible_source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [0, 0, 0]},
            "background": {"kind": "solid", "samples": [10, 10, 10]},
        })
        impossible_result = self.run_extract(impossible, "out/impossible")
        self.assertEqual(impossible_result["status"], "partial")
        _, impossible_reason, _ = self.read_output("out/impossible", "reason.png")
        self.assertEqual(impossible_reason, bytes((3, 3, 3)))

    def test_local_affine_fit_uses_only_trusted_samples_and_reports_empirical_bounds(self):
        width = height = 7
        trimap_values = []
        foreground, background, composite = [], [], []
        alpha = Fraction(117, 255)
        for y in range(height):
            for x in range(width):
                b = (20 + 2 * x, 40 + 2 * y, 100 + x)
                f = (220 - x, 20 + y, 30 + x + y)
                background.append(b)
                foreground.append(f)
                if 2 <= x <= 4 and 2 <= y <= 4 and (x, y) != (3, 3):
                    trimap_values.append(255)
                    composite.append(f)
                elif (x, y) == (3, 3):
                    trimap_values.append(128)
                    composite.append(opaque_source(b, f, alpha, 8, "encoded"))
                else:
                    trimap_values.append(0)
                    composite.append(b)
        source = self.source("inputs/affine-source.png", [composite[y * width:(y + 1) * width] for y in range(height)])
        trimap = self.trimap("inputs/affine-trimap.png", trimap_values, width, height)
        spec = self.spec(source, trimap, width, height, "local-trusted-projection", {
            "model": "affine", "radius": 3, "minimum_samples": 4, "condition_limit": 1000,
            "fallback": "abstain", "maximum_holdout_error": 0.04,
            "allow_inferred_alpha": True, "allow_inferred_color": True,
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "partial")
        report = self.report()
        self.assertEqual(report["counts"]["resolved_unknown_pixels"], 1)
        self.assertEqual(report["uncertainty_summary"]["conditional_bound"], False)
        self.assertEqual(report["uncertainty_summary"]["local_empirical"]["fitted_pixels"], 1)
        _, layer, _ = self.read_output("out/extract", "layer.png")
        actual_alpha = layer[4 * (3 * width + 3) + 3] / 255
        self.assertLessEqual(abs(actual_alpha - float(alpha)), 0.04)
        expected_foreground = foreground[(3 * width + 3)]
        actual_foreground = layer[(3 * width + 3) * 4:(3 * width + 3) * 4 + 3]
        emitted_color_error = max(abs(actual_foreground[channel] / 255 - expected_foreground[channel] / 255) for channel in range(3))
        self.assertLessEqual(emitted_color_error, report["uncertainty_summary"]["maximum_straight_color_radius"] + 1e-12)
        self.assertIsNotNone(report["uncertainty_summary"]["maximum_premultiplied_radius"])

    def test_local_affine_uncertainty_uses_design_leverage_and_fit_residual_scale(self):
        depth = 16
        maximum = (1 << depth) - 1
        residual_codes = {(1, 0): 100, (-1, 0): 100, (0, 1): -100, (0, -1): -100,
                          (1, 1): 0, (-1, -1): 0, (2, 0): 0, (0, 2): 0}
        affine_samples = []
        for (x, y), residual_code in residual_codes.items():
            heldout = (x, y) in ((2, 0), (0, 2))
            code = 20000 + 900 * x + 450 * y + residual_code
            affine_samples.append((x / 8, y / 8, (code, code, code), heldout))
        positive = extract_module._fit_local(affine_samples, 0, 0, 8, depth, "encoded", "affine", 6, 1000.0, 0.04)
        self.assertIsNone(positive["reason"])
        self.assertEqual(positive["model"], "affine")
        self.assertEqual(positive["uncertainty_model"], "v2-empirical")
        self.assertEqual(positive["fit_bin_witness"]["status"], "not-attempted")
        self.assertAlmostEqual(positive["prediction_leverage"], 1 / 6, delta=1e-12)
        residual_rms = math.sqrt((4 * (100 / maximum) ** 2) / (6 - 3))
        expected_prediction_uncertainty = math.sqrt(20) * residual_rms * math.sqrt(1 / 6)
        self.assertAlmostEqual(positive["prediction_uncertainty"][0], expected_prediction_uncertainty, delta=1e-12)
        for channel in range(3):
            self.assertAlmostEqual(positive["uncertainty"][channel],
                                   positive["holdout_residual_maximum_by_channel"][channel] +
                                   positive["fit_residual_maximum_by_channel"][channel] +
                                   positive["fit_residual_range_by_channel"][channel] +
                                   positive["quantization_uncertainty"][channel] +
                                   positive["prediction_uncertainty"][channel], delta=1e-12)
        self.assertLess(max(positive["uncertainty"]), 0.04)

        def shifted_support(offset):
            samples = []
            for x in (-3, -1, 1, 3):
                for y in (-3, -1, 1, 3):
                    heldout = (x + y) % 4 == 0
                    residual = 200 if (x * 7 + y * 11) % 3 == 0 else -100
                    code = round_half_up(Fraction(30000 + 300 * x + 200 * y + residual, 1))
                    samples.append(((x + offset) / 8, y / 8, (code, code, code), heldout))
            return extract_module._fit_local(samples, 0, 0, 8, depth, "encoded", "affine", 10, 1000.0, 0.04)

        centered = shifted_support(0)
        extrapolated = shifted_support(3)
        self.assertIsNone(centered["reason"])
        self.assertIsNone(extrapolated["reason"])
        self.assertGreater(extrapolated["prediction_leverage"], centered["prediction_leverage"])
        self.assertGreater(extrapolated["prediction_uncertainty"][0], centered["prediction_uncertainty"][0])

        self.assertGreater(max(positive["local_fit_residual_range_by_channel"]), 0.0)

        inadequate_support = []
        for x in (-3, -1, 1, 3):
            for y in (-3, -1, 1, 3):
                heldout = (x + y) % 4 == 0
                residual = 1400 if (x, y) == (3, 3) else 0
                code = 30000 + 150 * x + 100 * y + residual
                inadequate_support.append((x / 8, y / 8, (code, code, code), heldout))
        rejected = extract_module._fit_local(inadequate_support, 0, 0, 8, depth, "encoded", "affine", 10,
                                             1000.0, 0.04)
        self.assertEqual(rejected["reason"], "uncertainty-exceeded")
        self.assertLess(rejected["holdout_maximum_residual"], 0.04)
        self.assertGreater(rejected["fit_residual_maximum"], rejected["holdout_maximum_residual"])
        self.assertGreater(rejected["fit_residual_maximum"], rejected["local_fit_residual_maximum"])

    def test_local_projection_uses_explicit_known_colors_instead_of_fitting_them(self):
        width = height = 7
        foreground, background = (230, 20, 30), (10, 180, 200)
        alpha = Fraction(128, 255)
        model_parameters = {"model": "constant", "radius": 3, "minimum_samples": 4, "condition_limit": 1000,
                            "fallback": "abstain", "maximum_holdout_error": 0.04,
                            "allow_inferred_alpha": True, "allow_inferred_color": True}
        for name, trusted_code, explicit_side, explicit_color in (
                ("known-foreground", 0, "foreground", foreground),
                ("known-background", 255, "background", background)):
            values, tri_values = [], []
            for index in range(width * height):
                if index == (height // 2) * width + width // 2:
                    values.append(opaque_source(background, foreground, alpha, 8, "encoded"))
                    tri_values.append(128)
                else:
                    is_foreground = trusted_code == 255
                    values.append(foreground if is_foreground else background)
                    tri_values.append(trusted_code)
            source = self.source(f"inputs/{name}-source.png", [values[y * width:(y + 1) * width] for y in range(height)])
            trimap = self.trimap(f"inputs/{name}-trimap.png", tri_values, width, height)
            parameters = dict(model_parameters)
            parameters[explicit_side] = {"kind": "solid", "samples": list(explicit_color)}
            spec = self.spec(source, trimap, width, height, "local-trusted-projection", parameters)
            if importlib.util.find_spec("jsonschema"):
                from jsonschema import Draft202012Validator
                schema = json.loads((SKILL / "references/layer-extraction-spec-v1.schema.json").read_text(encoding="utf-8"))
                validator = Draft202012Validator(schema)
                self.assertTrue(validator.is_valid(json.loads((self.root / "inputs/extraction-spec.json").read_text())))
                invalid_parameters = dict(parameters, foreground={"kind": "solid", "samples": list(foreground)},
                                          background={"kind": "solid", "samples": list(background)})
                invalid = json.loads((self.root / "inputs/extraction-spec.json").read_text())
                invalid["parameters"] = invalid_parameters
                self.assertFalse(validator.is_valid(invalid))

            result = self.run_extract(spec, f"out/{name}")

            self.assertEqual(result["status"], "partial")
            _, layer, _ = self.read_output(f"out/{name}", "layer.png")
            center = (height // 2) * width + width // 2
            self.assertGreater(layer[center * 4 + 3], 0)
            if explicit_side == "foreground":
                self.assertEqual(layer[center * 4:center * 4 + 3], bytes(foreground))
                _, color_provenance, _ = self.read_output(f"out/{name}", "color-provenance.png")
                self.assertEqual(color_provenance[center * 3:center * 3 + 3], bytes((170, 170, 170)))
            else:
                _, color_provenance, _ = self.read_output(f"out/{name}", "color-provenance.png")
                self.assertEqual(color_provenance[center * 3:center * 3 + 3], bytes((85, 85, 85)))
                self.assertLessEqual(max(abs(layer[center * 4 + channel] - foreground[channel]) for channel in range(3)), 8)
            _, alpha_provenance, _ = self.read_output(f"out/{name}", "alpha-provenance.png")
            self.assertEqual(alpha_provenance[center * 3:center * 3 + 3], bytes((85, 85, 85)))
            report = self.report(f"out/{name}")
            self.assertEqual(report["resource_bounds"]["local_work_units"], (2 * 3 + 1) ** 2)
            self.assertLessEqual(report["resource_bounds"]["combined_local_work_units"],
                                 report["resource_bounds"]["maximum_combined_local_work_units"])
            self.assertEqual(report["resource_bounds"]["local_fit_witness_work_units"],
                             report["uncertainty_summary"]["local_empirical"]["fit_bin_witness_work_units"])
            self.assertEqual(report["algorithm"]["version"], "1.1.0")

    def test_linear_srgb_projection_uses_linear_alpha_and_srgb_storage(self):
        foreground, background = (210, 70, 30), (20, 110, 220)
        alpha = Fraction(93, 255)
        source_pixel = opaque_source(background, foreground, alpha, 8, "linear-srgb")
        source = self.source("inputs/linear-source.png", [[source_pixel]])
        trimap = self.trimap("inputs/linear-trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(foreground)},
            "background": {"kind": "solid", "samples": list(background)},
        }, space="linear-srgb")

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "succeeded")
        header, layer, chunks = self.read_output("out/extract", "layer.png")
        self.assertEqual((header["depth"], header["color_type"]), (8, 6))
        self.assertEqual(layer[:3], bytes(foreground))
        self.assertIn((b"sRGB", b"\x00"), chunks)
        _, interval, _ = self.read_output("out/extract", "alpha-interval.png")
        self.assertLessEqual(interval[0] / 255, float(alpha) + 1e-6)
        self.assertGreaterEqual(interval[2] / 255, float(alpha) - 1e-6)

    def test_aligned_opaque_known_color_images_are_hash_pinned_and_registered(self):
        width = 3
        foreground = [(220, 30, 40), (210, 40, 50), (200, 50, 60)]
        background = [(10, 100, 200), (20, 110, 190), (30, 120, 180)]
        alpha = Fraction(101, 255)
        source = self.source("inputs/source.png", [[background[0], opaque_source(background[1], foreground[1], alpha, 8, "encoded"), foreground[2]]])
        fg_ref = self.aligned_color("inputs/foreground.png", foreground, width, 1)
        bg_ref = self.aligned_color("inputs/background.png", background, width, 1)
        trimap = self.trimap("inputs/trimap.png", [0, 128, 255], width, 1)
        spec = self.spec(source, trimap, width, 1, "known-fb-projection", {
            "foreground": {"kind": "aligned-image", "source": fg_ref},
            "background": {"kind": "aligned-image", "source": bg_ref},
        })

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "succeeded")
        _, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(layer[4:8], bytes((*foreground[1], 101)))
        report = self.report()
        self.assertIn("foreground", report["inputs"])
        self.assertIn("background", report["inputs"])

    def test_untagged_source_profile_is_rejected_without_publication(self):
        source = write_bytes(self.root, "inputs/untagged-source.png",
                             png_bytes(1, 1, 8, 2, bytes((80, 100, 120))))
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [220, 40, 30]},
            "background": {"kind": "solid", "samples": [20, 120, 200]},
        })

        with self.assertRaises(StudioError) as caught:
            self.run_extract(spec, "out/untagged")

        self.assertEqual(caught.exception.code, "profile-unknown")
        self.assertFalse((self.root / "out/untagged").exists())

    def test_encoded_channel_permutation_and_integer_translation_are_exact(self):
        foreground, background = (230, 30, 70), (10, 150, 220)
        alpha = Fraction(117, 255)
        source_pixels = [opaque_source(background, foreground, alpha, 8, "encoded"), foreground]

        def extract_variant(name: str, pixels: list[tuple[int, int, int]], trimap_values: list[int],
                            fore: tuple[int, int, int], back: tuple[int, int, int]) -> bytes:
            width = len(pixels)
            source = self.source(f"inputs/{name}-source.png", [pixels])
            trimap = self.trimap(f"inputs/{name}-trimap.png", trimap_values, width, 1)
            spec = self.spec(source, trimap, width, 1, "known-fb-projection", {
                "foreground": {"kind": "solid", "samples": list(fore)},
                "background": {"kind": "solid", "samples": list(back)},
            })
            self.run_extract(spec, f"out/{name}")
            return self.read_output(f"out/{name}", "layer.png")[1]

        original = extract_variant("metamorphic-original", source_pixels, [128, 255], foreground, background)
        order = (2, 0, 1)
        permuted = extract_variant(
            "metamorphic-permuted",
            [tuple(pixel[channel] for channel in order) for pixel in source_pixels], [128, 255],
            tuple(foreground[channel] for channel in order), tuple(background[channel] for channel in order))
        expected_permutation = bytes(value for offset in range(0, len(original), 4)
                                     for value in (original[offset + 2], original[offset], original[offset + 1], original[offset + 3]))
        self.assertEqual(permuted, expected_permutation)

        translated = extract_variant("metamorphic-translated", [background, *source_pixels], [0, 128, 255], foreground, background)
        self.assertEqual(translated[4:], original)

    def test_cross_depth_projection_uses_independent_quantized_truth(self):
        true_alpha = Fraction(501, 1000)
        normalized_foreground = (Fraction(9, 10), Fraction(1, 10), Fraction(1, 5))
        normalized_background = (Fraction(1, 10), Fraction(1, 2), Fraction(4, 5))
        outputs = {}
        truths = {}
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            foreground = tuple(round_half_up(value * maximum) for value in normalized_foreground)
            background = tuple(round_half_up(value * maximum) for value in normalized_background)
            alpha_code = round_half_up(true_alpha * maximum)
            source_pixel = opaque_source(background, foreground, Fraction(alpha_code, maximum), depth, "encoded")
            source = self.source(f"inputs/depth-{depth}-source.png", [[source_pixel]], depth)
            trimap = self.trimap(f"inputs/depth-{depth}-trimap.png", [128], 1, 1)
            spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
                "foreground": {"kind": "solid", "samples": list(foreground)},
                "background": {"kind": "solid", "samples": list(background)},
            }, depth=depth)
            directory = f"out/depth-{depth}"
            self.run_extract(spec, directory)
            _, layer, _ = self.read_output(directory, "layer.png")
            outputs[depth] = int.from_bytes(layer[6:8], "big") if depth == 16 else layer[3]
            truths[depth] = alpha_code
            _, interval, _ = self.read_output(directory, "alpha-interval.png")
            low = int.from_bytes(interval[0:2], "big") if depth == 16 else interval[0]
            high_offset = 4 if depth == 16 else 2
            high = int.from_bytes(interval[high_offset:high_offset + 2], "big") if depth == 16 else interval[high_offset]
            self.assertLessEqual(low / maximum, alpha_code / maximum + 1e-6)
            self.assertGreaterEqual(high / maximum, alpha_code / maximum - 1e-6)
        error8 = Fraction(outputs[8] - truths[8], 255)
        error16 = Fraction(outputs[16] - truths[16], 65535)
        quantization_allowance = Fraction(1, 2 * 255) + Fraction(1, 2 * 65535)
        self.assertLessEqual(abs(error8 - error16), quantization_allowance)

    def test_native_16_bit_alpha_steps_remain_distinct(self):
        depth, maximum = 16, 65535
        foreground, background = (60000, 10000, 50000), (10000, 50000, 5000)
        alphas = (1, 2, 3)
        pixels = [opaque_source(background, foreground, Fraction(alpha, maximum), depth, "encoded") for alpha in alphas]
        source = self.source("inputs/depth16-source.png", [pixels], depth)
        trimap = self.trimap("inputs/depth16-trimap.png", [128, 128, 128], 3, 1)
        spec = self.spec(source, trimap, 3, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(foreground)},
            "background": {"kind": "solid", "samples": list(background)},
        }, depth=16)

        result = self.run_extract(spec)

        self.assertEqual(result["status"], "succeeded")
        header, layer, _ = self.read_output("out/extract", "layer.png")
        self.assertEqual(header["depth"], 16)
        stored = [int.from_bytes(layer[index * 8 + 6:index * 8 + 8], "big") for index in range(3)]
        self.assertEqual(stored, list(alphas))

    def test_input_hash_mismatch_and_unsafe_destination_publish_nothing(self):
        foreground, background = (240, 30, 10), (20, 120, 220)
        source = self.source("inputs/source.png", [[background]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(foreground)},
            "background": {"kind": "solid", "samples": list(background)},
        })
        wrong = dict(spec, sha256="0" * 64)
        with self.assertRaises(StudioError) as caught:
            self.run_extract(wrong, "out/hash-failure")
        self.assertEqual(caught.exception.code, "source-hash-mismatch")
        self.assertFalse((self.root / "out/hash-failure").exists())
        with self.assertRaises(StudioError) as caught:
            self.run_extract(spec, "../escape")
        self.assertEqual(caught.exception.code, "unsafe-path")

    def test_existing_output_is_never_clobbered(self):
        foreground, background = (240, 30, 10), (20, 120, 220)
        source = self.source("inputs/source.png", [[opaque_source(background, foreground, Fraction(128, 255), 8, "encoded")]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": list(foreground)},
            "background": {"kind": "solid", "samples": list(background)},
        })
        self.run_extract(spec)
        existing = (self.root / "out/extract/layer.png").read_bytes()

        with self.assertRaises(StudioError) as caught:
            self.run_extract(spec)

        self.assertEqual(caught.exception.code, "destination-exists")
        self.assertEqual((self.root / "out/extract/layer.png").read_bytes(), existing)

    def test_expired_cooperative_deadline_fails_before_png_decode_or_publication(self):
        source = self.source("inputs/source.png", [[(100, 90, 80)]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [200, 200, 200]},
            "background": {"kind": "solid", "samples": [0, 0, 0]},
        })

        with mock.patch.object(extract_module.time, "monotonic", side_effect=(10.0, 191.0)), \
                mock.patch.object(extract_module, "_png", side_effect=AssertionError("decode must not start")):
            with self.assertRaises(StudioError) as caught:
                self.run_extract(spec, "out/expired")

        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertFalse((self.root / "out/expired").exists())

    def test_memory_preflight_rejects_before_png_decode(self):
        source = self.source("inputs/source.png", [[(100, 90, 80)]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [200, 200, 200]},
            "background": {"kind": "solid", "samples": [0, 0, 0]},
        })

        with mock.patch.object(extract_module, "MAX_WORKING_BYTES", 12), \
                mock.patch.object(extract_module, "_png", side_effect=AssertionError("decode must not start")):
            with self.assertRaises(StudioError) as caught:
                self.run_extract(spec, "out/memory-overage")

        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertFalse((self.root / "out/memory-overage").exists())

    def test_invalid_trimap_code_is_typed_and_does_not_publish(self):
        source = self.source("inputs/source.png", [[(100, 90, 80)]])
        trimap = self.trimap("inputs/trimap.png", [127], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [200, 200, 200]},
            "background": {"kind": "solid", "samples": [0, 0, 0]},
        })

        with self.assertRaises(StudioError) as caught:
            self.run_extract(spec, "out/invalid-trimap")

        self.assertEqual(caught.exception.code, "invalid-trimap")
        self.assertFalse((self.root / "out/invalid-trimap").exists())

    def test_malformed_extraction_spec_is_typed_and_does_not_publish(self):
        source = self.source("inputs/source.png", [[(100, 90, 80)]])
        trimap = self.trimap("inputs/trimap.png", [128], 1, 1)
        spec = self.spec(source, trimap, 1, 1, "known-fb-projection", {
            "foreground": {"kind": "solid", "samples": [200, 200, 200]},
            "background": {"kind": "solid", "samples": [0, 0, 0]},
        })
        malformed = json.loads((self.root / "inputs/extraction-spec.json").read_text(encoding="utf-8"))
        malformed.pop("space_authority")
        malformed_ref = write_json(self.root, "inputs/malformed-spec.json", malformed)

        with self.assertRaises(StudioError) as caught:
            self.run_extract(malformed_ref, "out/malformed")

        self.assertEqual(caught.exception.code, "invalid-extraction-spec")
        self.assertFalse((self.root / "out/malformed").exists())

    def test_dense_local_work_is_rejected_before_publication(self):
        width = height = 256
        source = self.source("inputs/source.png", [[(100, 90, 80)] * width for _ in range(height)])
        trimap = self.trimap("inputs/trimap.png", [128] * (width * height), width, height)
        spec = self.spec(source, trimap, width, height, "local-trusted-projection", {
            "model": "affine", "radius": 16, "minimum_samples": 6, "condition_limit": 1000,
            "fallback": "abstain", "maximum_holdout_error": 0.04,
            "allow_inferred_alpha": True, "allow_inferred_color": True,
        })

        with self.assertRaises(StudioError) as caught:
            self.run_extract(spec, "out/work-overage")

        self.assertEqual(caught.exception.code, "limit-exceeded")
        self.assertFalse((self.root / "out/work-overage").exists())


if __name__ == "__main__":
    unittest.main()
