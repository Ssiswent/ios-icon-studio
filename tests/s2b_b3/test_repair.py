from __future__ import annotations

import hashlib
import json
import math
import sys
import tempfile
import time
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills" / "ios-icon-studio"
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixture_builder import HEIGHT, WIDTH, _mask, _write, _write_json, build_case, png_bytes
from oracle import decode_filter0, fit_affine_exact, polygon_coverage_8x8, round_half_up, solve_dirichlet_exact
import icon_studio.repair as repair
import icon_studio.layer_ops as layer_ops
from icon_studio.repair import region_repair_operation
from icon_studio.extract import layer_extract_operation
from icon_studio.safeio import StudioError


def _read_png(root: Path, directory: str, name: str) -> tuple[tuple[int, int, int, int], bytes]:
    header, samples, _ = decode_filter0((root / directory / name).read_bytes())
    return header, samples


def _native(samples: bytes, index: int, depth: int, channels: int, channel: int) -> int:
    step = depth // 8
    offset = (index * channels + channel) * step
    return int.from_bytes(samples[offset:offset + step], "big")


def _replace_spec(root: Path, case: dict, spec: dict) -> None:
    path = root / case["spec"]["path"]
    data = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    path.write_bytes(data)
    case["spec"]["sha256"] = hashlib.sha256(data).hexdigest()


def _replace_json_reference(root: Path, reference: dict, document: dict) -> dict:
    path = root / reference["path"]
    data = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    path.write_bytes(data)
    return {"path": reference["path"], "sha256": hashlib.sha256(data).hexdigest()}


class RepairHelperTests(unittest.TestCase):
    def test_affine_linear_fixture_profile_covers_all_native_strata(self):
        with tempfile.TemporaryDirectory(prefix="b3-affine-linear-profile-") as temporary:
            root = Path(temporary)
            for depth in (8, 16):
                for space in ("encoded", "linear-srgb"):
                    with self.subTest(depth=depth, space=space):
                        case = build_case(root / f"{depth}-{space}", "F14", depth, space, 1,
                                          color_profile="affine-linear")
                        self.assertEqual(case["depth"], depth)

    def test_exact_affine_oracle_recovers_native_code_plane(self):
        points = [(0, 0, Fraction(20)), (4, 0, Fraction(28)),
                  (0, 4, Fraction(32)), (4, 4, Fraction(40))]
        coefficients = fit_affine_exact(points)
        self.assertEqual(coefficients, (Fraction(20), Fraction(2), Fraction(3)))

    def test_supported_seam_width_uses_thinnest_component_and_rejects_non_rectangles(self):
        deadline = time.monotonic() + 5
        mask = bytearray(12 * 8)
        for y in range(1, 5):
            for x in range(1, 5):
                mask[y * 12 + x] = 1
        mask[6 * 12 + 9] = 1
        self.assertEqual(repair._maximum_cross_thickness(mask, 12, 8, deadline), 4)
        seam_budget = repair._SharedWorkBudget()
        with self.assertRaises(StudioError) as thin:
            repair._measure_supported_seam_widths(mask, 12, 8, deadline, 2,
                                                  work_budget=seam_budget)
        self.assertEqual(thin.exception.code, "geometry-mismatch")
        self.assertEqual(seam_budget.geometry_work_units, 10 * len(mask))

        unsupported_shapes = (
            ({(x, y) for y in range(2, 6) for x in range(2, 6) if x <= 5 - (y - 2)}, 2),
            ({(2, 2), (3, 3), (4, 4), (5, 5)}, 1),
        )
        for points, required_width in unsupported_shapes:
            unsupported = bytearray(12 * 8)
            for x, y in points:
                unsupported[y * 12 + x] = 1
            with self.subTest(points=points):
                with self.assertRaises(StudioError) as raised:
                    repair._measure_supported_seam_widths(unsupported, 12, 8, deadline, required_width)
                self.assertEqual(raised.exception.code, "geometry-mismatch")

    def test_underlap_counts_existing_overlap_and_rejects_opaque_padding(self):
        width, height = 6, 2
        seams = [{"axis": "x", "direction": 1, "position": 0,
                  "start": 0, "end": 2, "upper_members": ["top"]}]
        edit = bytearray([0, 0, 0, 1, 0, 0] * height)
        alpha = [255, 255, 255, 0, 255, 255] * height
        support = {"top": bytearray([1, 1, 1, 1, 0, 0] * height)}
        args = (seams, edit, alpha.__getitem__, support, width, height, 255, 4, 5)
        metrics = repair._effective_underlap(*args, time.monotonic() + 5,
                                            repair._SharedWorkBudget())
        self.assertEqual(metrics["minimum_width"], 4)
        self.assertEqual(metrics["existing_pixels"], 6)
        self.assertEqual(metrics["new_pixels"], 2)
        support["top"][:] = bytearray([1, 0, 0, 1, 0, 0] * height)
        with self.assertRaises(StudioError) as failure:
            repair._effective_underlap(*args, time.monotonic() + 5,
                                       repair._SharedWorkBudget())
        self.assertEqual(failure.exception.code, "geometry-mismatch")

    def test_predecode_png_estimate_reserves_decoder_limit_for_unbounded_dimensions(self):
        header = (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" +
                  (16384).to_bytes(4, "big") + (1024).to_bytes(4, "big") +
                  bytes((8, 6, 0, 0, 0)) + b"\x00\x00\x00\x00")
        with tempfile.TemporaryDirectory(prefix="b3-predecode-header-") as temp:
            path = Path(temp) / "reason.png"
            path.write_bytes(header)
            self.assertEqual(repair._preflight_png_sample_bytes(
                Path(temp), {"path": "reason.png"}), 64 * 1024 * 1024)

    def test_opaque_union_transmission_charges_all_pixel_and_member_passes(self):
        facts = {"width": 1, "height": 1, "channels": 4, "bit_depth": 8}
        layer = {"facts": facts, "samples": bytes((20, 30, 40, 255))}
        budget = repair._SharedWorkBudget()
        repair._union_transmission_stats(
            "union", bytearray((1,)), bytearray((1,)), [layer, layer], [layer, layer],
            1, 1, 8, time.monotonic() + 5, budget)
        self.assertEqual(budget.geometry_work_units, 10)

    def test_scale_ratio_bounds_are_finite_and_do_not_change_pixel_registration(self):
        with tempfile.TemporaryDirectory(prefix="b3-scale-ratio-") as temp:
            root = Path(temp)
            for ratio in (0.5, 1, 2):
                case = build_case(root, "F12", 8, "encoded", 0)
                spec = json.loads((root / case["spec"]["path"]).read_bytes())
                spec["operation"]["width_model"]["source_to_destination_scale"] = ratio
                repair._validate_shape(spec, 8)
            spec["operation"]["width_model"]["source_to_destination_scale"] = 0.124
            with self.assertRaises(StudioError) as raised:
                repair._validate_shape(spec, 8)
            self.assertEqual(raised.exception.code, "invalid-repair-spec")

            case = build_case(root, "F12", 8, "encoded", 1)
            spec = json.loads((root / case["spec"]["path"]).read_bytes())
            for ratio, required in ((2, 3), (0.5, 2)):
                spec["operation"]["width_model"]["source_to_destination_scale"] = ratio
                _replace_spec(root, case, spec)
                directory = f"out/scale-{ratio}"
                region_repair_operation(root, {"spec": case["spec"], "directory": directory})
                report = json.loads((root / directory / "report.json").read_bytes())
                self.assertEqual(report["algorithm"]["parameters"]["required_width"], required)
                self.assertFalse(report["algorithm"]["parameters"]["pixel_transform_applied"])

    def test_newly_visible_source_error_ignores_hidden_rgb_and_requires_scoped_budget(self):
        source = {"samples": bytes((20, 30, 40, 255)), "facts": {"width": 1, "height": 1,
                                                                  "channels": 4, "bit_depth": 8}}
        upper = []
        before = bytes((250, 240, 230, 0))
        after = bytes((20, 30, 40, 255))
        result = repair._compare_source_error(
            before, after, source, upper, 1, 1, 8, 255, time.monotonic() + 5,
            bytearray((1,)), None, None)
        self.assertEqual(result["newly_visible_pixels"], 1)
        self.assertEqual(tuple(result["before_error"][:4]), (0, 0, 0, 255))
        self.assertEqual(tuple(result["after_error"][:4]), (0, 0, 0, 0))

        transparent_source = {"samples": bytes((0, 0, 0, 0)), "facts": source["facts"]}
        with self.assertRaises(StudioError) as unverifiable:
            repair._compare_source_error(
                before, after, transparent_source, upper, 1, 1, 8, 255,
                time.monotonic() + 5, bytearray((1,)), None, None)
        self.assertEqual(unverifiable.exception.code, "visible-source-unverifiable")

        opaque = [{"facts": {"width": 1, "height": 1, "channels": 4, "bit_depth": 8},
                   "samples": bytes((0, 0, 0, 255))}]
        hidden = repair._compare_source_error(
            bytes((250, 240, 230, 0)), bytes((1, 2, 3, 0)), source, opaque,
            1, 1, 8, 255, time.monotonic() + 5, bytearray((1,)), None, None)
        self.assertEqual(hidden["compared_pixels"], 0)
        self.assertEqual(hidden["per_channel"][0]["compared_samples"], 0)

        off_source = {"samples": bytes((20, 30, 40, 255)), "facts": source["facts"]}
        changed = bytes((22, 30, 40, 255))
        with self.assertRaises(StudioError) as denied:
            repair._compare_source_error(
                before, changed, off_source, upper, 1, 1, 8, 255,
                time.monotonic() + 5, bytearray((1,)), None, None)
        self.assertEqual(denied.exception.code, "visible-source-error-increased")
        scoped = repair._compare_source_error(
            before, changed, off_source, upper, 1, 1, 8, 255,
            time.monotonic() + 5, bytearray((1,)), bytearray((1,)), (2, 0, 0, 0))
        self.assertEqual(scoped["authorized_increase_pixels"], 1)
        with self.assertRaises(StudioError) as over_budget:
            repair._compare_source_error(
                before, changed, off_source, upper, 1, 1, 8, 255,
                time.monotonic() + 5, bytearray((1,)), bytearray((1,)), (1, 0, 0, 0))
        self.assertEqual(over_budget.exception.code, "visible-source-error-increased")
        with self.assertRaises(StudioError) as out_of_scope:
            repair._compare_source_error(
                before, changed, off_source, upper, 1, 1, 8, 255,
                time.monotonic() + 5, bytearray((0,)), bytearray((1,)), (2, 0, 0, 0))
        self.assertEqual(out_of_scope.exception.code, "invalid-repair-spec")

    def test_scenario_transmission_keeps_unchanged_upper_occluders(self):
        maximum = 255
        target_index = 0

        def layer(object_id, alpha):
            return {"object_id": object_id, "index": 1, "samples": bytes((0, 0, 0, alpha)),
                    "facts": {"width": 1, "height": 1, "channels": 4, "bit_depth": 8}}

        upper = [layer("listed-a", 200), layer("unchanged-opaque", 255), layer("listed-b", 100)]
        actual = repair._scenario_upper_transmission(upper, {"listed-a", "listed-b"},
                                                      target_index, 0, 1, maximum, maximum // 2)
        self.assertEqual(actual, (0, 1))

        upper = [layer("listed-a", 200), layer("listed-b", 100)]
        actual = repair._scenario_upper_transmission(upper, {"listed-a", "listed-b"},
                                                      target_index, 0, 1, maximum, maximum // 2)
        self.assertEqual(actual, (127 * 127, 255 * 255))

    def test_supplied_extension_visibility_uses_declared_upper_authority(self):
        def layer(alpha):
            return {"object_id": "top", "index": 1, "samples": bytes((0, 0, 0, alpha)),
                    "facts": {"width": 1, "height": 1, "channels": 4, "bit_depth": 8}}

        objects = {"top": {"id": "top", "authority": "user-confirmed", "occludes": ["target"]}}
        self.assertEqual(repair._classify_upper_visibility([layer(255)], objects, "target", 0,
                                                            0, 1, 255)[0], "hidden")
        self.assertEqual(repair._classify_upper_visibility([layer(127)], objects, "target", 0,
                                                            0, 1, 255)[0], "partial")
        self.assertEqual(repair._classify_upper_visibility([], objects, "target", 0,
                                                            0, 1, 255)[0], "visible")
        with self.assertRaises(StudioError) as undeclared:
            repair._classify_upper_visibility([layer(255)],
                                              {"top": {"id": "top", "authority": "user-confirmed",
                                                       "occludes": []}},
                                              "target", 0, 0, 1, 255)
        self.assertEqual(undeclared.exception.code, "unsupported-occlusion-authority")

    def test_exposure_scenarios_require_declared_actual_upper_occluders(self):
        scenario = {"occluder_object_ids": ["front"]}
        objects = {"front": {"id": "front", "authority": "user-confirmed", "occludes": ["target"]}}
        self.assertEqual(repair._validate_scenario_occluders(
            scenario, objects, "target", 1, {"target": 1, "front": 2}), {"front"})
        with self.assertRaises(StudioError) as undeclared:
            repair._validate_scenario_occluders(
                scenario, {"front": {"id": "front", "authority": "user-confirmed", "occludes": []}},
                "target", 1, {"target": 1, "front": 2})
        self.assertEqual(undeclared.exception.code, "unsupported-occlusion-authority")
        with self.assertRaises(StudioError) as lower:
            repair._validate_scenario_occluders(
                {"occluder_object_ids": ["target"]},
                {**objects, "target": {"id": "target", "authority": "user-confirmed", "occludes": []}},
                "target", 1,
                {"target": 1, "front": 2})
        self.assertEqual(lower.exception.code, "geometry-mismatch")

    def test_unknown_b2_zero_alpha_placeholder_ignores_alpha_interval_authority(self):
        maps = {
            "alpha_provenance": {"samples": bytes((0, 0, 0))},
            "color_provenance": {"samples": bytes((0, 0, 0))},
            "applicability": {"samples": bytes((7, 7, 7))},
            "uncertainty": {"samples": bytes((254, 254, 254))},
            "alpha_interval": {"samples": bytes((0, 0, 0, 0, 0, 0))},
        }
        layer = {"facts": {"width": 1, "height": 1, "channels": 4, "bit_depth": 8},
                 "samples": bytes((0, 0, 0, 0))}

        repair._validate_provenance_maps(maps, layer, 8, 1)

        self.assertEqual(maps["alpha_interval"]["samples"], bytes((0, 0, 0, 0, 0, 0)))

    def test_hidden_or_inferred_alpha_donor_is_rejected(self):
        target = {
            "alpha_provenance": {"samples": bytes((170, 170, 170))},
            "color_provenance": {"samples": bytes((255, 255, 255))},
            "applicability": {"samples": bytes((7, 7, 7))},
            "uncertainty": {"samples": bytes((0, 0, 0))},
        }
        layer = {"facts": {"width": 1, "height": 1, "channels": 4, "bit_depth": 8},
                 "samples": bytes((20, 30, 40, 255))}
        opaque_upper = {"facts": {"width": 1, "height": 1, "channels": 4, "bit_depth": 8},
                        "samples": bytes((0, 0, 0, 255))}
        with self.assertRaises(StudioError) as hidden:
            repair._trusted_donors(target, layer, bytearray((1,)),
                                   {"values": bytearray((1,))}, 8, "encoded", 1,
                                   time.monotonic() + 5, upper_layers=[opaque_upper])
        self.assertEqual(hidden.exception.code, "insufficient-trusted-support")

        target["alpha_provenance"]["samples"] = bytes((85, 85, 85))
        transparent_upper = dict(opaque_upper, samples=bytes((0, 0, 0, 0)))
        with self.assertRaises(StudioError) as inferred:
            repair._trusted_donors(target, layer, bytearray((1,)),
                                   {"values": bytearray((1,))}, 8, "encoded", 1,
                                   time.monotonic() + 5, upper_layers=[transparent_upper])
        self.assertEqual(inferred.exception.code, "insufficient-trusted-support")

    def test_polygon_rasterization_matches_fraction_oracle_at_native_depth(self):
        rings = [[[3, 3], [27, 3], [27, 27], [3, 27]]]
        spec = {"operation": {"geometry": {"kind": "polygon-rings", "rings": rings}}}
        with tempfile.TemporaryDirectory(prefix="b3-geometry-") as temp:
            coverage, used = repair._read_geometry(spec, Path(temp), 2, 2, 16,
                                                   time.monotonic() + 5, {})
        self.assertEqual(used, 2 * 2 * 64)
        for y in range(2):
            for x in range(2):
                expected = round_half_up(polygon_coverage_8x8(
                    [[(px, py) for px, py in rings[0]]], x, y) * 65535)
                self.assertEqual(coverage[y * 2 + x], expected)

    def test_subpixel_even_odd_hole_matches_fraction_oracle(self):
        rings = [
            [[20, 20], [60, 20], [60, 60], [20, 60]],
            [[28, 28], [52, 28], [52, 52], [28, 52]],
        ]
        spec = {"operation": {"geometry": {"kind": "polygon-rings", "rings": rings}}}
        with tempfile.TemporaryDirectory(prefix="b3-geometry-hole-") as temp:
            coverage, used = repair._read_geometry(spec, Path(temp), 5, 5, 16,
                                                   time.monotonic() + 5, {})
        self.assertEqual(used, 5 * 5 * 64)
        values = []
        for y in range(5):
            for x in range(5):
                expected = round_half_up(polygon_coverage_8x8(
                    [[(px, py) for px, py in ring] for ring in rings], x, y) * 65535)
                self.assertEqual(coverage[y * 5 + x], expected)
                values.append(expected)
        self.assertIn(0, values)
        self.assertTrue(any(0 < value < 65535 for value in values))
        self.assertEqual(coverage[2 * 5 + 2], 0)

    def test_polygon_translation_by_one_pixel_translates_native_coverage(self):
        rings = [[[17, 18], [58, 21], [54, 57], [20, 55]]]
        translated = [[(x + 16, y + 16) for x, y in rings[0]]]
        base_spec = {"operation": {"geometry": {"kind": "polygon-rings", "rings": rings}}}
        shift_spec = {"operation": {"geometry": {"kind": "polygon-rings", "rings": translated}}}
        with tempfile.TemporaryDirectory(prefix="b3-geometry-translation-") as temp:
            base, _ = repair._read_geometry(base_spec, Path(temp), 8, 8, 8,
                                            time.monotonic() + 5, {})
            shifted, _ = repair._read_geometry(shift_spec, Path(temp), 8, 8, 8,
                                               time.monotonic() + 5, {})
        for y in range(1, 8):
            for x in range(1, 8):
                self.assertEqual(shifted[y * 8 + x], base[(y - 1) * 8 + x - 1])

    def test_harmonic_linear_boundary_converges_and_charges_residual_visits(self):
        values = {}
        for x, y in ((0, 1), (2, 1), (1, 0), (1, 2)):
            value = 0.1 + 0.1 * x + 0.1 * y
            values[y * 3 + x] = (value, value / 2, 1 - value)
        result, iterations, visits, residual = repair._harmonic_values(
            [4], values, 3, 3, 10, 500, 255, time.monotonic() + 5)
        self.assertEqual(iterations, 1)
        self.assertEqual(visits, 16)
        self.assertLess(residual, 0.1 / 255)
        self.assertAlmostEqual(result[4][0], 0.3, places=14)

    def test_harmonic_result_matches_independent_exact_dirichlet_oracle(self):
        domain = [4]
        boundary = {
            3: (Fraction(0), Fraction(1, 4), Fraction(1)),
            5: (Fraction(1), Fraction(3, 4), Fraction(0)),
            1: (Fraction(1, 4), Fraction(1, 2), Fraction(1, 2)),
            7: (Fraction(3, 4), Fraction(1, 2), Fraction(1, 4)),
        }
        oracle = solve_dirichlet_exact(domain, boundary, 3, 3)
        result, _, _, residual = repair._harmonic_values(
            domain, {index: tuple(float(code) for code in color)
                     for index, color in boundary.items()},
            3, 3, 20, 100, 255, time.monotonic() + 5)

        self.assertEqual(oracle[4], (Fraction(1, 2), Fraction(1, 2), Fraction(7, 16)))
        for channel, value in enumerate(oracle[4]):
            boundary_values = [sample[channel] for sample in boundary.values()]
            self.assertLessEqual(min(boundary_values), value)
            self.assertLessEqual(value, max(boundary_values))
            self.assertEqual(abs(4 * value - sum(boundary_values)), 0)
        self.assertLess(residual, 0.1 / 255)
        for actual, expected in zip(result[4], oracle[4]):
            self.assertAlmostEqual(actual, float(expected), places=14)
        stored = repair._stored_color(result[4], 255, "encoded")
        self.assertEqual(stored, (128, 128, 112))
        post_storage_residual = max(
            abs(4 * Fraction(stored[channel], 255) - sum(
                value[channel] for value in boundary.values())) for channel in range(3))
        self.assertEqual(post_storage_residual, Fraction(2, 255))

    def test_harmonic_components_ignore_remote_donors_and_keep_native_constants(self):
        width = height = 64
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            for space in ("encoded", "linear-srgb"):
                for size in (8, 14, 24):
                    with self.subTest(depth=depth, space=space, size=size):
                        expected = {}
                        donors = {0: (1.0, 1.0, 1.0)}
                        for left, code in ((2, 13), (34, 53)):
                            native = (code, code + 3, code + 7)
                            for y in range(2, 2 + size):
                                for x in range(left, left + size):
                                    expected[y * width + x] = native
                            boundary = (
                                [y * width + x for y in (1, size + 2)
                                 for x in range(left, left + size)] +
                                [y * width + x for x in (left - 1, left + size)
                                 for y in range(2, size + 2)])
                            def working(value):
                                encoded = value / maximum
                                if space == "encoded":
                                    return encoded
                                return encoded / 12.92 if encoded <= 0.04045 else (
                                    (encoded + 0.055) / 1.055) ** 2.4
                            donors.update({index: tuple(map(working, native)) for index in boundary})
                        actual, _, _, residual = repair._harmonic_values(
                            list(expected), donors, width, height, 10000, 50_000_000,
                            maximum, time.monotonic() + 30)
                        self.assertLess(residual, 0.1 / maximum)
                        self.assertEqual({i: repair._stored_color(c, maximum, space)
                                          for i, c in actual.items()}, expected)

    def test_harmonic_nonconvergence_fails_without_a_value(self):
        domain = [5, 6, 9, 10]
        domain_set = set(domain)
        boundary = {}
        for index in domain:
            for neighbor in repair._neighbor_indices(index, 4, 4):
                if neighbor not in domain_set:
                    x, y = neighbor % 4, neighbor // 4
                    value = float(x >= 2)
                    boundary[neighbor] = (value, 1 - value, value)
        with self.assertRaises(StudioError) as raised:
            repair._harmonic_values(domain, boundary, 4, 4, 1, 1000, 255,
                                    time.monotonic() + 5)
        self.assertEqual(raised.exception.code, "not-converged")

    def test_affine_fit_recovers_exact_native_plane(self):
        width = height = 9
        donors = []
        points = ((0, 0), (8, 0), (0, 8), (8, 8), (4, 0), (0, 4), (8, 4), (4, 8))
        for x, y in points:
            donors.append((x, y, (0.25 + 0.2 * x / 8 + 0.1 * y / 8,
                                  0.6 - 0.1 * x / 8 + 0.15 * y / 8,
                                  0.2 + 0.05 * x / 8 + 0.1 * y / 8)))
        coefficients, origin, scale, residual, condition = repair._fit_affine(
            donors, width, height, 16,
            {"min_samples": 6, "max_condition": 1_000_000, "max_fit_residual": 4 / 255})
        self.assertLess(residual, 1e-12)
        self.assertTrue(math.isfinite(condition))
        x, y = 5, 3
        row = (1.0, (x - origin[0]) / scale, (y - origin[1]) / scale)
        expected = (0.25 + 0.2 * x / 8 + 0.1 * y / 8,
                    0.6 - 0.1 * x / 8 + 0.15 * y / 8,
                    0.2 + 0.05 * x / 8 + 0.1 * y / 8)
        actual = tuple(sum(coefficients[c][i] * row[i] for i in range(3)) for c in range(3))
        for observed, wanted in zip(actual, expected):
            self.assertAlmostEqual(observed, wanted, places=12)
        permutation = (2, 0, 1)
        permuted = [(x, y, tuple(color[index] for index in permutation))
                    for x, y, color in donors]
        permuted_coefficients, _, _, _, _ = repair._fit_affine(
            permuted, width, height, 16,
            {"min_samples": 6, "max_condition": 1_000_000, "max_fit_residual": 4 / 255})
        for channel, source_channel in enumerate(permutation):
            for coefficient, source_coefficient in zip(permuted_coefficients[channel], coefficients[source_channel]):
                self.assertAlmostEqual(coefficient, source_coefficient, places=12)

    def test_out_of_gamut_prediction_is_rejected_without_clamping(self):
        with self.assertRaises(StudioError) as raised:
            repair._stored_color((-0.001, 0.5, 1.001), 255, "encoded")
        self.assertEqual(raised.exception.code, "gamut-violation")


class RepairRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ios-icon-studio-b3-")
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def run_case(self, family: str, depth: int = 8, space: str = "encoded", instance: int = 0):
        case = build_case(self.root, family, depth, space, instance)
        result = region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        report = json.loads((self.root / case["directory"] / "report.json").read_bytes())
        return case, result, report

    def test_affine_oracle_matches_runtime_at_both_depths_and_numeric_spaces(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space):
                    case_root = self.root / f"affine-{depth}-{space}"
                    case = build_case(case_root, "F14", depth, space, 1,
                                      color_profile="affine-linear")
                    spec = json.loads((case_root / case["spec"]["path"]).read_bytes())
                    spec["color_fill"]["method"] = "affine"
                    _replace_spec(case_root, case, spec)
                    output_directory = case["directory"] + "-affine-oracle"
                    region_repair_operation(case_root, {"spec": case["spec"],
                                                        "directory": output_directory})
                    _, actual_samples = _read_png(case_root, output_directory, "layer.png")
                    coefficients = []
                    for channel in range(3):
                        donors = [(index % WIDTH, index // WIDTH,
                                   Fraction(_native(case["input_rgba"], index, depth, 4, channel)))
                                  for index, selected in enumerate(case["donor_mask"]) if selected]
                        coefficients.append(fit_affine_exact(donors))
                    for index, selected in enumerate(case["edit_mask"]):
                        if not selected:
                            continue
                        x, y = index % WIDTH, index // WIDTH
                        for channel in range(3):
                            intercept, slope_x, slope_y = coefficients[channel]
                            expected = round_half_up(intercept + slope_x * x + slope_y * y)
                            self.assertEqual(_native(actual_samples, index, depth, 4, channel), expected)

    def test_explicit_constant_oracle_matches_native_codes_at_both_depths_and_spaces(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space):
                    case_root = self.root / f"constant-{depth}-{space}"
                    case = build_case(case_root, "F14", depth, space, 0)
                    edit_indices = [index for index, selected in enumerate(case["edit_mask"]) if selected]
                    expected = tuple(_native(case["truth_rgba"], edit_indices[0], depth, 4, channel)
                                    for channel in range(3))
                    self.assertTrue(all(tuple(_native(case["truth_rgba"], index, depth, 4, channel)
                                              for channel in range(3)) == expected
                                        for index in edit_indices))
                    spec = json.loads((case_root / case["spec"]["path"]).read_bytes())
                    spec["color_fill"]["method"] = "constant"
                    spec["color_fill"]["donor_mask"] = None
                    spec["color_fill"]["explicit_rgb"] = list(expected)
                    _replace_spec(case_root, case, spec)
                    output_directory = case["directory"] + "-constant-oracle"
                    region_repair_operation(case_root, {"spec": case["spec"],
                                                        "directory": output_directory})
                    _, actual = _read_png(case_root, output_directory, "layer.png")
                    for index in edit_indices:
                        self.assertEqual(tuple(_native(actual, index, depth, 4, channel)
                                               for channel in range(3)), expected)

    def test_authored_origin_requires_and_accepts_pinned_channel_manifest(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        manifest = {
            "schema": "ios-icon-studio-region-repair-authority-1.0",
            "authority": "user-confirmed",
            "reference": "public synthetic authored-layer authority",
            "layer": spec["target"]["rgba"],
            "maps": {name: spec["target"][name] for name in (
                "alpha_provenance", "color_provenance", "applicability", "uncertainty", "alpha_interval")},
            "channel_declarations": {
                "alpha": {"provenance_map": "alpha_provenance", "applicability_bit": 2,
                          "uncertainty_channel": 0, "interval_map": "alpha_interval"},
                "straight_color": {"provenance_map": "color_provenance", "applicability_bit": 4,
                                   "uncertainty_channel": 2, "interval_map": None},
            },
        }
        manifest_ref = _replace_json_reference(self.root, {"path": "inputs/authority.json"}, manifest)
        spec["input_origin"] = {"mode": "authored-layer", "authority_manifest": manifest_ref}
        _replace_spec(self.root, case, spec)

        region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})

        report = json.loads((self.root / case["directory"] / "report.json").read_bytes())
        self.assertEqual(report["provenance"]["input_origin_mode"], "authored-layer")
        manifest["channel_declarations"]["alpha"]["applicability_bit"] = 4
        spec["input_origin"]["authority_manifest"] = _replace_json_reference(
            self.root, manifest_ref, manifest)
        bad_spec_ref = _replace_json_reference(self.root, case["spec"], spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": bad_spec_ref, "directory": "out/manifest-bad"})
        self.assertEqual(raised.exception.code, "invalid-repair-spec")
        self.assertFalse((self.root / "out/manifest-bad").exists())

    def test_authorized_same_code_color_provenance_update_is_separate_from_native_diff(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        rgba_ref = spec["target"]["rgba"]
        header, samples, chunks = decode_filter0((self.root / rgba_ref["path"]).read_bytes())
        donor_index = next(index for index, value in enumerate(case["donor_mask"]) if value)
        donor_rgb = tuple(samples[donor_index * 4:donor_index * 4 + 3])
        target = bytearray(samples)
        for index, selected in enumerate(case["edit_mask"]):
            if selected:
                target[index * 4:index * 4 + 3] = bytes(donor_rgb)
        target_ref = _write(self.root, rgba_ref["path"], png_bytes(
            WIDTH, HEIGHT, 8, 6, bytes(target), tuple(chunks)))
        layer_set = json.loads((self.root / spec["layer_set"]["path"]).read_bytes())
        layer_set["layers"][0]["source"] = target_ref
        spec["layer_set"] = _replace_json_reference(self.root, spec["layer_set"], layer_set)
        spec["target"]["rgba"] = target_ref
        manifest_path = self.root / spec["input_origin"]["authority_manifest"]["path"]
        manifest = json.loads(manifest_path.read_bytes())
        manifest["layer"] = target_ref
        manifest_ref = _replace_json_reference(self.root, spec["input_origin"]["authority_manifest"], manifest)
        spec["input_origin"]["authority_manifest"] = manifest_ref
        spec["authorization"]["allow_provenance_only"] = False
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as denied:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"] + "-denied"})
        self.assertEqual(denied.exception.code, "unauthorized-provenance-change")
        self.assertFalse((self.root / (case["directory"] + "-denied")).exists())

        spec["authorization"]["allow_provenance_only"] = True
        _replace_spec(self.root, case, spec)

        region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})

        report = json.loads((self.root / case["directory"] / "report.json").read_bytes())
        self.assertEqual(report["counts"]["changed_pixels"], 0)
        self.assertEqual(report["counts"]["changed_samples"], 0)
        self.assertEqual(report["counts"]["provenance_only_color_pixels"], sum(case["edit_mask"]))
        _, provenance_only = _read_png(self.root, case["directory"], "provenance-only-changes.png")
        self.assertEqual(sum(provenance_only[index * 3] == 255 for index in range(WIDTH * HEIGHT)),
                         sum(case["edit_mask"]))
        _, reasons = _read_png(self.root, case["directory"], "repair-reason.png")
        self.assertEqual(sum(reasons[index * 3] == 255 for index in range(WIDTH * HEIGHT)),
                         report["reason_map"]["counts"]["targeted-color-repair"])

    def test_unknown_alpha_denominator_excludes_out_of_scope_pixels(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        target_map_names = ("alpha_provenance", "color_provenance", "applicability")
        outside_index = next(index for index, selected in enumerate(case["edit_mask"])
                             if not selected and _native(case["input_rgba"], index, 8, 4, 3) == 0)
        updated_refs = {}
        for name in target_map_names:
            ref = spec["target"][name]
            header, samples, chunks = decode_filter0((self.root / ref["path"]).read_bytes())
            values = bytearray(samples)
            values[outside_index * 3:outside_index * 3 + 3] = bytes((0, 0, 0))
            if name == "applicability":
                values[outside_index * 3:outside_index * 3 + 3] = bytes((0, 0, 0))
            updated_refs[name] = _write(self.root, ref["path"], png_bytes(
                WIDTH, HEIGHT, 8, 2, bytes(values), tuple(chunks)))
            spec["target"][name] = updated_refs[name]
        manifest_ref = spec["input_origin"]["authority_manifest"]
        manifest = json.loads((self.root / manifest_ref["path"]).read_bytes())
        for name, ref in updated_refs.items():
            manifest["maps"][name] = ref
        spec["input_origin"]["authority_manifest"] = _replace_json_reference(
            self.root, manifest_ref, manifest)
        _replace_spec(self.root, case, spec)

        region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})

        report = json.loads((self.root / case["directory"] / "report.json").read_bytes())
        self.assertEqual(report["counts"]["out_of_scope_pixels"], 1)
        self.assertEqual(report["counts"]["unknown_alpha_pixels"], 0)
        self.assertEqual(report["counts"]["in_scope_unresolved_alpha_pixels"], 0)

    def test_mixed_scope_edit_is_rejected_by_all_operations(self):
        for family in ("F12", "F13", "F14"):
            with self.subTest(family=family):
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    case = build_case(root, family, 8, "encoded", 0)
                    spec = json.loads((root / case["spec"]["path"]).read_bytes())
                    outside = next(index for index, selected in enumerate(case["edit_mask"])
                                   if not selected and _native(case["input_rgba"], index, 8, 4, 3) == 0)
                    manifest_ref = spec["input_origin"]["authority_manifest"]
                    manifest = json.loads((root / manifest_ref["path"]).read_bytes())
                    for name in ("alpha_provenance", "color_provenance", "applicability",
                                 "uncertainty", "alpha_interval"):
                        ref = spec["target"][name]
                        _, samples, chunks = decode_filter0((root / ref["path"]).read_bytes())
                        values = bytearray(samples)
                        values[outside * 3:outside * 3 + 3] = bytes(3)
                        ref = _write(root, ref["path"], png_bytes(
                            WIDTH, HEIGHT, 8, 2, bytes(values), tuple(chunks)))
                        spec["target"][name] = ref
                        manifest["maps"][name] = ref
                    spec["input_origin"]["authority_manifest"] = _replace_json_reference(
                        root, manifest_ref, manifest)
                    ref = spec["edit_mask"]
                    header, samples, chunks = decode_filter0((root / ref["path"]).read_bytes())
                    channels = 3 if header[3] == 2 else 1
                    values = bytearray(samples)
                    values[outside * channels:(outside + 1) * channels] = bytes([255] * channels)
                    spec["edit_mask"] = _write(root, ref["path"], png_bytes(
                        WIDTH, HEIGHT, 8, header[3], bytes(values), tuple(chunks)))
                    _replace_spec(root, case, spec)
                    with self.assertRaises(StudioError) as failure:
                        region_repair_operation(root, {"spec": case["spec"], "directory": case["directory"]})
                    self.assertEqual(failure.exception.code, "edit-outside-scope")
                    self.assertFalse((root / case["directory"]).exists())

    def test_b2_extraction_report_and_maps_interoperate_at_both_depths_and_spaces(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space):
                    root = self.root / f"b2-{depth}-{space}"
                    root.mkdir()
                    (root / "out").mkdir()
                    maximum = (1 << depth) - 1
                    step = depth // 8
                    gray = maximum // 2
                    source_samples = b"".join(gray.to_bytes(step, "big") * 3 for _ in range(4))
                    tagged_srgb = ((b"sRGB", b"\x00"),)
                    source_ref = _write(root, "inputs/source.png",
                                        png_bytes(4, 1, depth, 2, source_samples, tagged_srgb))
                    trimap_samples = b"".join(bytes((value, value, value)) for value in (255, 128, 64, 0))
                    trimap_ref = _write(root, "inputs/trimap.png", png_bytes(4, 1, 8, 2, trimap_samples))
                    support_samples = bytes((255, 255, 255, 0, 0, 0, 0, 0, 0, 0, 0, 0))
                    support_ref = _write(root, "inputs/support.png", png_bytes(4, 1, 8, 2, support_samples))
                    object_map = {
                        "schema": "ios-icon-studio-object-map-1.0", "canvas": {"width": 4, "height": 1},
                        "source": source_ref, "registration": {"kind": "integer-translation", "dx": 0, "dy": 0},
                        "comparison": {"kind": "sample-codes", "max_channel_delta": 0},
                        "objects": [{"id": "target", "semantic_role": "synthetic opaque target",
                                     "authority": "user-confirmed", "authority_reference": "fixed B2-B3 interop",
                                     "alpha_class": "antialiased-opaque", "occludes": [],
                                     "support_mask": support_ref, "expected_components": None,
                                     "expected_holes": None, "expected_features": [], "opaque_union": None,
                                     "contamination_reference": None}],
                        "protected_regions": [],
                    }
                    object_map_ref = _write_json(root, "inputs/object-map.json", object_map)
                    extraction_spec = {
                        "schema": "ios-icon-studio-layer-extraction-spec-1.0", "object_map": object_map_ref,
                        "object_id": "target", "trimap": trimap_ref, "numeric_space": space,
                        "space_authority": "user-confirmed", "method": "known-fb-projection",
                        "parameters": {"foreground": {"kind": "solid", "samples": [gray] * 3},
                                       "background": {"kind": "solid", "samples": [gray] * 3}},
                    }
                    extraction_ref = _write_json(root, "inputs/extraction-spec.json", extraction_spec)
                    layer_extract_operation(root, {"spec": extraction_ref, "directory": "out/extract"})
                    extraction_report = json.loads((root / "out/extract/report.json").read_bytes())
                    outputs = {record["path"]: record for record in extraction_report["outputs"]}
                    target_refs = {"rgba": {"path": "out/extract/layer.png", "sha256": outputs["layer.png"]["sha256"]}}
                    for name, filename in (("alpha_provenance", "alpha-provenance.png"),
                                           ("color_provenance", "color-provenance.png"),
                                           ("applicability", "applicability.png"),
                                           ("uncertainty", "uncertainty.png"),
                                           ("alpha_interval", "alpha-interval.png")):
                        target_refs[name] = {"path": f"out/extract/{filename}", "sha256": outputs[filename]["sha256"]}
                    layer_set = {"schema": "ios-icon-studio-layer-set-1.0",
                                 "canvas": {"width": 4, "height": 1}, "compositing_space": space,
                                 "space_authority": "user-confirmed",
                                 "layers": [{"id": "target-layer", "object_id": "target",
                                             "source": target_refs["rgba"], "offset": {"x": 0, "y": 0},
                                             "alpha_semantics": "straight"}]}
                    layer_set_ref = _write_json(root, "inputs/layer-set.json", layer_set)
                    edit_ref = _write(root, "inputs/edit.png", png_bytes(4, 1, 8, 2,
                                                                          bytes((0, 0, 0, 255, 255, 255, 0, 0, 0, 0, 0, 0))))
                    geometry_ref = edit_ref
                    b3_spec = {
                        "schema": "ios-icon-studio-region-repair-spec-1.0",
                        "input_origin": {"mode": "b2-extraction-report",
                                         "report": {"path": "out/extract/report.json",
                                                    "sha256": hashlib.sha256((root / "out/extract/report.json").read_bytes()).hexdigest()}},
                        "layer_set": layer_set_ref, "object_map": object_map_ref,
                        "numeric_space": space, "target": {"layer_id": "target-layer", "object_id": "target", **target_refs},
                        "source": source_ref, "edit_mask": edit_ref,
                        "authorization": {"authority": "user-confirmed", "reference": "fixed public interop authorization",
                                          "allow_alpha": True, "allow_color": True, "allow_provenance_only": False},
                        "operation": {"kind": "hidden-region-extension", "reference": "fixed supplied one-pixel geometry",
                                      "opaque_union": None, "width_model": None,
                                      "geometry": {"kind": "support-mask", "authority": "fixed public geometry",
                                                   "support_mask": geometry_ref, "fill_rule": "even-odd", "rings": [],
                                                   "visibility_policy": "registered-source"}},
                        "protection": {"layer_samples": [], "composite": [], "forbidden_supports": []},
                        "color_fill": {"method": "constant", "donor_mask": None, "explicit_rgb": [gray] * 3,
                                       "min_samples": 1, "max_condition": 1000000, "max_donor_distance": 32,
                                       "max_fit_residual": 4 / 255, "max_iterations": 10000,
                                       "max_neighbor_visits": 50000000},
                        "exposure_scenarios": [], "max_edit_pixels": 1,
                        "source_error_authorization": None,
                    }
                    b3_spec_ref = _write_json(root, "inputs/repair-spec.json", b3_spec)

                    region_repair_operation(root, {"spec": b3_spec_ref, "directory": "out/repair"})

                    report = json.loads((root / "out/repair/report.json").read_bytes())
                    self.assertEqual(report["provenance"]["input_origin_mode"], "b2-extraction-report")
                    self.assertEqual(report["visibility"]["visible"], 1)
                    self.assertEqual(report["source_error"]["newly_visible_pixels"], 1)
                    self.assertEqual(report["counts"]["out_of_scope_pixels"], 1)
                    self.assertEqual(report["counts"]["color_not_applicable_pixels"], 1)
                    ref = target_refs["uncertainty"]
                    original = (root / ref["path"]).read_bytes()
                    _, samples, chunks = decode_filter0(original)
                    forged = _write(root, ref["path"], png_bytes(
                        4, 1, 8, 2, bytes((1, 1, 1)) + samples[3:], tuple(chunks)))
                    modified_report = json.loads(json.dumps(extraction_report))
                    entry = next(item for item in modified_report["outputs"] if item["path"] == "uncertainty.png")
                    entry.update(sha256=forged["sha256"], bytes=(root / forged["path"]).stat().st_size)
                    forged_spec = json.loads(json.dumps(b3_spec))
                    forged_spec["target"]["uncertainty"] = forged
                    report_ref = b3_spec["input_origin"]["report"]
                    original_report = (root / report_ref["path"]).read_bytes()
                    forged_spec["input_origin"]["report"] = _replace_json_reference(root, report_ref, modified_report)
                    forged_ref = _write_json(root, "inputs/repair-forged-foreground.json", forged_spec)
                    try:
                        with self.assertRaises(StudioError) as failure:
                            region_repair_operation(root, {"spec": forged_ref, "directory": "out/forged"})
                        self.assertEqual(failure.exception.code, "invalid-repair-map")
                        self.assertFalse((root / "out/forged").exists())
                    finally:
                        (root / ref["path"]).write_bytes(original)
                        (root / report_ref["path"]).write_bytes(original_report)
                    reason_name = next(name for name, count in extraction_report["reason_counts"].items()
                                       if name != "outside-scope" and count > 0)
                    corruptions = (
                        ("reason-underreported", lambda value: value["reason_counts"].__setitem__(
                            reason_name, value["reason_counts"][reason_name] - 1)),
                        ("scope-count", lambda value: value["counts"].__setitem__(
                            "scope_pixels", value["counts"]["scope_pixels"] + 1)),
                        ("derived-alpha-count", lambda value: value["counts"].__setitem__(
                            "derived_alpha_pixels", value["counts"]["derived_alpha_pixels"] + 1)),
                        ("resolved-unknown-count", lambda value: value["counts"].__setitem__(
                            "resolved_unknown_pixels", value["counts"]["resolved_unknown_pixels"] + 1)),
                        ("unknown-alpha-count", lambda value: value["counts"].__setitem__(
                            "unknown_alpha_pixels", value["counts"]["unknown_alpha_pixels"] + 1)),
                    )
                    for label, corrupt in corruptions:
                        corrupted_b2 = json.loads(json.dumps(extraction_report))
                        corrupt(corrupted_b2)
                        b3_spec["input_origin"]["report"] = _replace_json_reference(
                            root, b3_spec["input_origin"]["report"], corrupted_b2)
                        bad_spec_ref = _write_json(root, f"inputs/repair-spec-{label}.json", b3_spec)
                        bad_directory = f"out/repair-bad-{label}"
                        with self.assertRaises(StudioError) as raised:
                            region_repair_operation(root, {"spec": bad_spec_ref, "directory": bad_directory})
                        self.assertEqual(raised.exception.code, "invalid-repair-map")
                        self.assertFalse((root / bad_directory).exists())

    def test_all_three_operations_preserve_hard_gates_and_publish_readback(self):
        for family, depth, space in (("F12", 16, "encoded"),
                                     ("F13", 16, "linear-srgb"),
                                     ("F14", 8, "linear-srgb")):
            with self.subTest(family=family):
                case, result, report = self.run_case(family, depth, space, 3)
                self.assertEqual(result["status"], "partial")
                self.assertEqual(report["status"], "partial")
                self.assertEqual(report["delivery_status"], "review-only-partial")
                self.assertEqual(report["native_compile"], "not-run")
                self.assertEqual(report["owner_visual_acceptance"], "not-evaluated")
                self.assertEqual(report["protection"]["outside_edit_changed_samples"], 0)
                self.assertEqual(report["protection"]["protected_layer_changed_samples"], 0)
                self.assertEqual(report["protection"]["protected_composite_changed_samples"], 0)
                self.assertEqual(report["protection"]["zero_transmission_composite_changed_samples"], 0)
                resources = report["resources"]
                self.assertLessEqual(resources["estimated_peak_bytes"],
                                     repair.MAX_WORKING_BYTES + repair.MAX_PUBLISHED_BYTES)
                self.assertEqual(resources["shared_work_units"],
                                 resources["geometry_work_units"] + resources["harmonic_work_units"])
                self.assertLessEqual(resources["shared_work_units"], resources["shared_work_limit"])
                self.assertEqual(resources["shared_work_limit"], 50_000_000)
                self.assertEqual(resources["harmonic_neighbor_visits"], resources["harmonic_work_units"])
                header, after = _read_png(self.root, case["directory"], "layer.png")
                self.assertEqual((header[0], header[1], header[2], header[3]), (64, 64, depth, 6))
                step = depth // 8
                channels = 4
                for index, selected in enumerate(case["edit_mask"]):
                    before_pixel = case["input_rgba"][index * channels * step:(index + 1) * channels * step]
                    after_pixel = after[index * channels * step:(index + 1) * channels * step]
                    if not selected:
                        self.assertEqual(after_pixel, before_pixel)
                output_layer_set = json.loads((self.root / case["directory"] / "layer-set.json").read_bytes())
                target_entry = next(item for item in output_layer_set["layers"] if item["id"] == "target-layer")
                self.assertEqual(target_entry["source"]["path"], f"{case['directory']}/layer.png")
                self.assertEqual(target_entry["source"]["sha256"], hashlib.sha256(
                    (self.root / case["directory"] / "layer.png").read_bytes()).hexdigest())
                if family == "F12":
                    transmission = report["transmission"][0]
                    self.assertEqual(transmission["component_widths"], [transmission["actual_width"]])
                    self.assertGreaterEqual(transmission["actual_width"], transmission["maximum_required_width"])
                    self.assertFalse(report["algorithm"]["parameters"]["pixel_transform_applied"])
                    self.assertEqual(report["algorithm"]["parameters"]["scale_bounds"], [0.125, 8])
                    self.assertEqual(transmission["repaired_after_nonzero_pixels"], 0)
                    self.assertGreater(transmission["outside_repair_after_nonzero_pixels"], 0)
                    self.assertEqual(transmission["after_nonzero_pixels"],
                                     transmission["outside_repair_after_nonzero_pixels"])
                    self.assertIn({"object_id": "target", "field": "support_mask"},
                                  report["constraints"]["invalidated"])
                    self.assertIn({"object_id": "target", "field": "opaque_union"},
                                  report["constraints"]["invalidated"])
                    self.assertTrue(report["constraints"]["reaudit_required"])
                if family == "F13":
                    self.assertEqual(report["provenance"]["changed_alpha_code"], 85)
                    self.assertEqual(report["provenance"]["changed_color_code"], 85)
                    self.assertEqual(len(report["exposure"]["scenarios"]), 3)
                    self.assertEqual(report["visibility"], {"hidden": sum(case["edit_mask"]),
                                                              "partial": 0, "visible": 0})
                    self.assertIn({"object_id": "top", "field": "occludes", "status": "consumed"},
                                  report["constraints"]["field_status"])
                    translucent = next(item for item in report["exposure"]["scenarios"]
                                       if item["kind"] == "translucent")
                    self.assertGreater(translucent["hypothetical"]["alpha"]["partial_pixels"], 0)
                    self.assertEqual(translucent["affected_alpha_pixels"],
                                     translucent["hypothetical"]["alpha"]["inferred_pixels"])
                    self.assertIn({"object_id": "target", "field": "support_mask"},
                                  report["constraints"]["invalidated"])
                    self.assertTrue(report["constraints"]["reaudit_required"])
                self.assertEqual(set(report["source_error"]["error_maps"]),
                                 {"depth", "before", "after", "comparable_mask", "newly_visible_mask",
                                  "authorized_mask", "authorized_increase_mask"})

    def test_schema_accepts_actual_report(self):
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            self.skipTest("jsonschema is optional in the runtime environment")
        _, _, report = self.run_case("F13", 16, "linear-srgb", 2)
        schema = json.loads((SKILL / "references" / "region-repair-report-v1.schema.json").read_text())
        Draft202012Validator(schema).validate(report)
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec_doc = json.loads((self.root / case["spec"]["path"]).read_bytes())
        spec_schema = json.loads((SKILL / "references" / "region-repair-spec-v1.schema.json").read_text())
        authority_schema = json.loads((SKILL / "references" / "region-repair-authority-v1.schema.json").read_text())
        Draft202012Validator.check_schema(spec_schema)
        Draft202012Validator.check_schema(authority_schema)
        Draft202012Validator(spec_schema).validate(spec_doc)
        manifest_doc = json.loads((self.root / spec_doc["input_origin"]["authority_manifest"]["path"]).read_bytes())
        Draft202012Validator(authority_schema).validate(manifest_doc)

    def test_affine_and_harmonic_methods_run_without_implicit_fallback(self):
        for method in ("affine", "harmonic"):
            with self.subTest(method=method):
                case = build_case(self.root, "F14", 16, "linear-srgb", 1)
                spec_path = self.root / case["spec"]["path"]
                spec = json.loads(spec_path.read_bytes())
                spec["color_fill"]["method"] = method
                spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n")
                case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
                result = region_repair_operation(self.root, {"spec": case["spec"],
                                                              "directory": case["directory"] + "-" + method})
                report = json.loads((self.root / result["directory"] / "report.json").read_bytes())
                parameters = report["algorithm"]["parameters"]
                self.assertEqual(parameters["fill_method"], method)
                self.assertGreaterEqual(parameters["donor_samples"], 6)
                if method == "affine":
                    self.assertIsNotNone(parameters["condition_estimate"])
                    self.assertLessEqual(parameters["observed_fit_residual"], 4 / case["maximum"])
                else:
                    self.assertGreater(report["resources"]["harmonic_iterations"], 0)
                    self.assertLess(report["resources"]["harmonic_residual"], 0.1 / case["maximum"])
                    self.assertGreater(report["resources"]["harmonic_work_units"], 0)

    def test_affine_and_harmonic_recover_the_independent_linear_field(self):
        for method in ("affine", "harmonic"):
            with self.subTest(method=method):
                case = build_case(self.root, "F14", 16, "encoded", 1,
                                  color_profile="affine")
                spec_path = self.root / case["spec"]["path"]
                spec = json.loads(spec_path.read_bytes())
                spec["color_fill"]["method"] = method
                spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n")
                case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
                output_directory = case["directory"] + "-plane-" + method
                region_repair_operation(self.root, {"spec": case["spec"], "directory": output_directory})
                _, output = _read_png(self.root, output_directory, "layer.png")
                maximum_error = 0
                for index, selected in enumerate(case["edit_mask"]):
                    if not selected:
                        continue
                    for channel in range(3):
                        actual = _native(output, index, 16, 4, channel)
                        expected = _native(case["truth_rgba"], index, 16, 4, channel)
                        maximum_error = max(maximum_error, abs(actual - expected))
                self.assertLessEqual(maximum_error, 1)
                if method == "harmonic":
                    domain = [index for index, selected in enumerate(case["edit_mask"]) if selected]
                    domain_set = set(domain)
                    boundary = {}
                    neighbors_by_index = {}
                    for index in domain:
                        x, y = index % WIDTH, index // WIDTH
                        neighbors = ([index - WIDTH] if y else []) + ([index - 1] if x else [])
                        neighbors += ([index + 1] if x + 1 < WIDTH else [])
                        neighbors += ([index + WIDTH] if y + 1 < HEIGHT else [])
                        self.assertEqual(len(neighbors), 4)
                        neighbors_by_index[index] = neighbors
                        for neighbor in neighbors:
                            if neighbor not in domain_set:
                                self.assertTrue(case["donor_mask"][neighbor])
                                boundary[neighbor] = tuple(
                                    Fraction(_native(case["input_rgba"], neighbor, 16, 4, channel), 65535)
                                    for channel in range(3))
                    exact_solution = solve_dirichlet_exact(domain, boundary, WIDTH, HEIGHT)
                    _, actual = _read_png(self.root, output_directory, "layer.png")
                    for index in domain:
                        for channel in range(3):
                            expected = round_half_up(exact_solution[index][channel] * 65535)
                            self.assertEqual(_native(actual, index, 16, 4, channel), expected)
                    post_storage_residual = Fraction(0)
                    for index in domain:
                        for channel in range(3):
                            center = Fraction(_native(actual, index, 16, 4, channel), 65535)
                            total = Fraction(0)
                            for neighbor in neighbors_by_index[index]:
                                if neighbor in domain_set:
                                    value = Fraction(_native(actual, neighbor, 16, 4, channel), 65535)
                                else:
                                    value = boundary[neighbor][channel]
                                total += value
                            post_storage_residual = max(post_storage_residual, abs(4 * center - total))
                    harmonic_report = json.loads((self.root / output_directory / "report.json").read_bytes())
                    self.assertLess(harmonic_report["resources"]["harmonic_residual"], 0.1 / 65535)
                    self.assertAlmostEqual(harmonic_report["resources"]["harmonic_residual_post_storage"],
                                           float(post_storage_residual), places=14)

    def test_unknown_b2_placeholder_cannot_become_a_donor(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        donor_path = self.root / spec["color_fill"]["donor_mask"]["path"]
        _, donor_samples, _ = decode_filter0(donor_path.read_bytes())
        values = bytearray(len(case["edit_mask"]))
        for index in range(len(values)):
            values[index] = int(donor_samples[index * 3] > 0 or case["edit_mask"][index] > 0)
        spec["color_fill"]["donor_mask"] = _mask(self.root, "inputs/invalid-donors.png", values)
        spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n")
        case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "insufficient-trusted-support")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_f13_twins_have_identical_visible_inputs_and_outputs(self):
        with tempfile.TemporaryDirectory(prefix="b3-twin-a-") as temp_a, tempfile.TemporaryDirectory(prefix="b3-twin-b-") as temp_b:
            root_a, root_b = Path(temp_a), Path(temp_b)
            case_a = build_case(root_a, "F13", 16, "linear-srgb", 2, twin_truth=0)
            case_b = build_case(root_b, "F13", 16, "linear-srgb", 2, twin_truth=1)
            inventory_a = {path.relative_to(root_a / "inputs").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in (root_a / "inputs").rglob("*") if path.is_file()}
            inventory_b = {path.relative_to(root_b / "inputs").as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in (root_b / "inputs").rglob("*") if path.is_file()}
            self.assertEqual(inventory_a, inventory_b)
            region_repair_operation(root_a, {"spec": case_a["spec"], "directory": case_a["directory"]})
            region_repair_operation(root_b, {"spec": case_b["spec"], "directory": case_b["directory"]})
            outputs_a = root_a / case_a["directory"]
            outputs_b = root_b / case_b["directory"]
            artifacts_a = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in outputs_a.iterdir() if path.is_file() and path.name != "report.json"}
            artifacts_b = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                           for path in outputs_b.iterdir() if path.is_file() and path.name != "report.json"}
            self.assertEqual(artifacts_a, artifacts_b)
            report_a = json.loads((outputs_a / "report.json").read_bytes())
            report_b = json.loads((outputs_b / "report.json").read_bytes())
            report_a["resources"]["elapsed_seconds"] = 0
            report_b["resources"]["elapsed_seconds"] = 0
            self.assertEqual(report_a, report_b)
            self.assertNotEqual(case_a["truth_rgba"], case_b["truth_rgba"])

    def test_protection_conflict_is_typed_and_publishes_nothing(self):
        case = build_case(self.root, "F14", 8, "encoded", 1)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        spec["protection"]["layer_samples"] = [spec["edit_mask"]]
        spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n")
        case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "protected-region-conflict")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_publication_failure_removes_staging_and_destination(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        with mock.patch.object(repair, "publish_directory_exclusive",
                               side_effect=StudioError("atomic-directory-publish-failed", "injected test failure")):
            with self.assertRaises(StudioError) as raised:
                region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "atomic-directory-publish-failed")
        self.assertFalse((self.root / case["directory"]).exists())
        self.assertEqual(list(self.root.glob("out/.ios-icon-studio-b3-*")), [])

    def test_width_and_donor_authority_fail_closed(self):
        case = build_case(self.root, "F12", 8, "encoded", 0)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        spec["operation"]["width_model"]["authorized_width"] = 1
        spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n")
        case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "geometry-mismatch")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_source_error_increase_requires_user_confirmed_mask_scoped_budget(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        spec["color_fill"]["donor_mask"] = None
        spec["color_fill"]["explicit_rgb"] = [case["maximum"]] * 3
        _replace_spec(self.root, case, spec)
        denied_directory = case["directory"] + "-error-denied"
        with self.assertRaises(StudioError) as denied:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": denied_directory})
        self.assertEqual(denied.exception.code, "visible-source-error-increased")
        self.assertFalse((self.root / denied_directory).exists())

        spec["source_error_authorization"] = {
            "authority": "user-confirmed", "reference": "fixed test-only scoped error budget",
            "mask": spec["edit_mask"], "channel_budgets": [case["maximum"]] * 4,
        }
        _replace_spec(self.root, case, spec)
        authorized_directory = case["directory"] + "-error-authorized"
        result = region_repair_operation(self.root, {"spec": case["spec"], "directory": authorized_directory})
        report = json.loads((self.root / authorized_directory / "report.json").read_bytes())
        self.assertGreater(report["source_error"]["increased_pixel_channels"], 0)
        self.assertTrue(report["source_error"]["authorized_increase"])
        self.assertEqual(report["source_error"]["authorization"]["reference"],
                         "fixed test-only scoped error budget")
        self.assertEqual(report["source_error"]["authorization"]["mask"], spec["edit_mask"])
        artifact_names = {Path(item["path"]).name for item in result["artifacts"]}
        self.assertIn("source-error-before.png", artifact_names)
        self.assertIn("source-error-after.png", artifact_names)
        self.assertIn("source-error-authorized-increases.png", artifact_names)
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            pass
        else:
            report_schema = json.loads((SKILL / "references" / "region-repair-report-v1.schema.json").read_text())
            spec_schema = json.loads((SKILL / "references" / "region-repair-spec-v1.schema.json").read_text())
            Draft202012Validator(report_schema).validate(report)
            Draft202012Validator(spec_schema).validate(spec)

    def test_harmonic_neighbor_budget_preflight_fails_without_publication(self):
        case = build_case(self.root, "F14", 8, "encoded", 1)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        spec["color_fill"]["method"] = "harmonic"
        spec["color_fill"]["max_neighbor_visits"] = 1
        spec_path.write_text(json.dumps(spec, sort_keys=True, separators=(",", ":")) + "\n")
        case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "limit-exceeded")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_encoded_reference_budget_precedes_layer_image_decode(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        oversized_path = self.root / "inputs" / "oversized-source.png"
        with oversized_path.open("wb") as stream:
            stream.truncate(repair.MAX_AGGREGATE_INPUT_BYTES + 1)
        oversized_ref = {"path": "inputs/oversized-source.png", "sha256": "0" * 64}
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        object_map = json.loads((self.root / spec["object_map"]["path"]).read_bytes())
        object_map["source"] = oversized_ref
        spec["object_map"] = _replace_json_reference(self.root, spec["object_map"], object_map)
        spec["source"] = oversized_ref
        _replace_spec(self.root, case, spec)

        with mock.patch.object(layer_ops, "decode_png", side_effect=AssertionError("layer image decoded before encoded-reference preflight")):
            with self.assertRaises(StudioError) as raised:
                region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})

        self.assertEqual(raised.exception.code, "limit-exceeded")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_polygon_geometry_and_harmonic_work_share_one_atomic_budget(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        object_map = json.loads((self.root / spec["object_map"]["path"]).read_bytes())
        target_object = next(item for item in object_map["objects"] if item["id"] == "target")
        hole_ref = target_object["expected_features"][0]["mask"]
        _, hole_samples, _ = decode_filter0((self.root / hole_ref["path"]).read_bytes())
        hole_index = next(index for index in range(WIDTH * HEIGHT) if hole_samples[index * 3])
        x, y = hole_index % WIDTH, hole_index // WIDTH
        donor_rgb = tuple(_native(case["input_rgba"], hole_index - 1, 8, 4, channel) for channel in range(3))
        source_samples = bytearray(decode_filter0((self.root / spec["source"]["path"]).read_bytes())[1])
        source_samples[hole_index * 4:hole_index * 4 + 4] = bytes((*donor_rgb, case["maximum"]))
        source_ref = _write(self.root, "inputs/source-with-visible-hole.png",
                            png_bytes(WIDTH, HEIGHT, 8, 6, bytes(source_samples), ((b"sRGB", b"\x00"),)))
        spec["source"] = source_ref
        object_map["source"] = source_ref
        target_object["expected_features"] = []
        spec["object_map"] = _replace_json_reference(self.root, spec["object_map"], object_map)
        edit_values = bytearray(WIDTH * HEIGHT)
        edit_values[hole_index] = 1
        spec["edit_mask"] = _mask(self.root, "inputs/harmonic-hidden-edit.png", edit_values)
        spec["authorization"]["allow_alpha"] = True
        spec["operation"] = {
            "kind": "hidden-region-extension", "reference": "fixed polygon plus harmonic work control",
            "opaque_union": None, "width_model": None,
            "geometry": {"kind": "polygon-rings", "authority": "fixed test geometry",
                         "support_mask": None, "fill_rule": "even-odd",
                         "rings": [[[16 * x, 16 * y], [16 * (x + 1), 16 * y],
                                    [16 * (x + 1), 16 * (y + 1)], [16 * x, 16 * (y + 1)]]],
                         "visibility_policy": "registered-source"},
        }
        spec["color_fill"]["method"] = "harmonic"
        _replace_spec(self.root, case, spec)
        geometry_work = WIDTH * HEIGHT * 64 * 4 + 2 * WIDTH * HEIGHT
        with mock.patch.object(repair, "MAX_SHARED_WORK", geometry_work + 19, create=True):
            with self.assertRaises(StudioError) as raised:
                region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})

        self.assertEqual(raised.exception.code, "limit-exceeded")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_hidden_extension_preserves_subpixel_even_odd_hole(self):
        case = build_case(self.root, "F13", 16, "encoded", 3)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        outer = spec["operation"]["geometry"]["rings"][0]
        x0, y0 = outer[0]
        x1, y1 = outer[2]
        inner = [[x0 + 16, y0 + 16], [x1 - 16, y0 + 16],
                 [x1 - 16, y1 - 16], [x0 + 16, y1 - 16]]
        spec["operation"]["geometry"]["rings"].append(inner)
        _replace_spec(self.root, case, spec)
        region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        _, output = _read_png(self.root, case["directory"], "layer.png")
        for y in range(HEIGHT):
            for x in range(WIDTH):
                coverage = round_half_up(polygon_coverage_8x8(
                    [[(px, py) for px, py in ring]
                     for ring in spec["operation"]["geometry"]["rings"]], x, y) * 65535)
                if case["edit_mask"][y * WIDTH + x] and coverage == 0:
                    self.assertEqual(_native(output, y * WIDTH + x, 16, 4, 3), 0)

    def test_translucent_union_member_is_rejected(self):
        case = build_case(self.root, "F12", 8, "encoded", 0)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        object_map = json.loads((self.root / spec["object_map"]["path"]).read_bytes())
        next(item for item in object_map["objects"] if item["id"] == "top")["alpha_class"] = "translucent"
        spec["object_map"] = _replace_json_reference(self.root, spec["object_map"], object_map)
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertIn(raised.exception.code, {"invalid-object-map", "unsupported-opaque-union"})
        self.assertFalse((self.root / case["directory"]).exists())

    def test_hidden_extension_requires_upper_occlusion_declaration(self):
        case = build_case(self.root, "F13", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        object_map = json.loads((self.root / spec["object_map"]["path"]).read_bytes())
        next(item for item in object_map["objects"] if item["id"] == "top")["occludes"] = []
        spec["object_map"] = _replace_json_reference(self.root, spec["object_map"], object_map)
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "unsupported-occlusion-authority")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_edit_intersecting_declared_hole_is_rejected(self):
        case = build_case(self.root, "F14", 8, "encoded", 1)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        object_map = json.loads((self.root / spec["object_map"]["path"]).read_bytes())
        hole_ref = next(item for item in object_map["objects"][0]["expected_features"]
                        if item["kind"] == "hole")["mask"]
        _, hole_samples, _ = decode_filter0((self.root / hole_ref["path"]).read_bytes())
        values = bytearray(case["edit_mask"])
        hole_index = next(index for index in range(WIDTH * HEIGHT) if hole_samples[index * 3] == 255)
        values[hole_index] = 1
        spec["edit_mask"] = _mask(self.root, "inputs/edit-includes-hole.png", values)
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "protected-region-conflict")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_insufficient_support_and_rank_deficient_affine_fail_closed(self):
        case = build_case(self.root, "F14", 8, "encoded", 1)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        spec["color_fill"]["min_samples"] = sum(case["donor_mask"]) + 1
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "insufficient-trusted-support")
        self.assertFalse((self.root / case["directory"]).exists())

        case = build_case(self.root, "F14", 8, "encoded", 1)
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        spec["color_fill"]["method"] = "affine"
        row_y = next(y for y in range(HEIGHT)
                     if sum(case["donor_mask"][y * WIDTH:(y + 1) * WIDTH]) >= 6)
        donors = bytearray(WIDTH * HEIGHT)
        for x in range(WIDTH):
            donors[row_y * WIDTH + x] = case["donor_mask"][row_y * WIDTH + x]
        spec["color_fill"]["donor_mask"] = _mask(self.root, "inputs/collinear-donors.png", donors)
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "affine-ill-conditioned")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_bad_hash_unknown_space_cycle_and_nonbinary_mask_fail_closed(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        spec["numeric_space"] = "unknown"
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "unsupported-compositing-space")
        self.assertFalse((self.root / case["directory"]).exists())

        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        spec["source"]["sha256"] = "0" * 64
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "source-hash-mismatch")
        self.assertFalse((self.root / case["directory"]).exists())

        case = build_case(self.root, "F13", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        object_map = json.loads((self.root / spec["object_map"]["path"]).read_bytes())
        next(item for item in object_map["objects"] if item["id"] == "target")["occludes"] = ["top"]
        spec["object_map"] = _replace_json_reference(self.root, spec["object_map"], object_map)
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "unsupported-occlusion-cycle")
        self.assertFalse((self.root / case["directory"]).exists())

        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        raw = bytearray(WIDTH * HEIGHT * 3)
        raw[0:3] = bytes((128, 128, 128))
        invalid_mask = _write(self.root, "inputs/nonbinary-mask.png",
                              png_bytes(WIDTH, HEIGHT, 8, 2, bytes(raw)))
        spec["edit_mask"] = invalid_mask
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "invalid-mask")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_target_without_explicit_srgb_metadata_is_rejected(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        spec = json.loads((self.root / case["spec"]["path"]).read_bytes())
        untagged = _write(self.root, "inputs/untagged-target.png",
                          png_bytes(WIDTH, HEIGHT, 8, 6, case["input_rgba"]))
        layer_set = json.loads((self.root / spec["layer_set"]["path"]).read_bytes())
        layer_set["layers"][0]["source"] = untagged
        spec["layer_set"] = _replace_json_reference(self.root, spec["layer_set"], layer_set)
        spec["target"]["rgba"] = untagged
        manifest_ref = spec["input_origin"]["authority_manifest"]
        manifest = json.loads((self.root / manifest_ref["path"]).read_bytes())
        manifest["layer"] = untagged
        spec["input_origin"]["authority_manifest"] = _replace_json_reference(
            self.root, manifest_ref, manifest)
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertIn(raised.exception.code, {"profile-unknown", "unsupported-compositing-space"})
        self.assertFalse((self.root / case["directory"]).exists())

    def test_harmonic_runtime_nonconvergence_publishes_nothing(self):
        case = build_case(self.root, "F14", 16, "encoded", 1, color_profile="affine")
        spec_path = self.root / case["spec"]["path"]
        spec = json.loads(spec_path.read_bytes())
        spec["color_fill"]["method"] = "harmonic"
        spec["color_fill"]["max_iterations"] = 1
        _replace_spec(self.root, case, spec)
        with self.assertRaises(StudioError) as raised:
            region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "not-converged")
        self.assertFalse((self.root / case["directory"]).exists())

    def test_memory_preflight_runs_before_map_decode(self):
        case = build_case(self.root, "F14", 8, "encoded", 0)
        with mock.patch.object(repair, "MAX_WORKING_BYTES", -(96 * 1024 * 1024)):
            with mock.patch.object(layer_ops, "decode_png", side_effect=AssertionError("layer PNG decoded before resource gate")):
                with mock.patch.object(repair, "_load_target_maps", side_effect=AssertionError("maps decoded before resource gate")):
                    with self.assertRaises(StudioError) as raised:
                        region_repair_operation(self.root, {"spec": case["spec"], "directory": case["directory"]})
        self.assertEqual(raised.exception.code, "limit-exceeded")
        self.assertFalse((self.root / case["directory"]).exists())


if __name__ == "__main__":
    unittest.main()
