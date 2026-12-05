"""Focused deterministic controls with independently specified expectations."""

import json
import math
import tempfile
import time
import unittest
from pathlib import Path

from test_repair import (
    HEIGHT, WIDTH, StudioError, _mask, _replace_json_reference, _replace_spec,
    _write, build_case, decode_filter0, png_bytes, region_repair_operation, repair,
)


class F2ContractTests(unittest.TestCase):
    def test_contradictory_b2_pixel_tuples(self):
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            source = {"facts": {"channels": 3, "bit_depth": depth, "width": 1, "trns_rgb_key": None},
                      "samples": b"".join(c.to_bytes(depth // 8, "big") for c in (13, 24, 37))}
            outside = (64, (0, 0, 0, 0), (0, 0, 0), (0, 0, 0), 1, (0, 0, 0))
            background = (0, (0, 0, 0, 0), (0, 0, 0), (0, 0, 0), 0, (3, 170, 0))
            foreground = (255, (13, 24, 37, maximum), (maximum,) * 3,
                          (0, 0, 0), 0, (7, 170, 255))
            unknown = (128, (0, 0, 0, 0), (0, 0, 0), (254,) * 3, 2, (7, 0, 0))
            alterations = (
                (outside, 0, 0), (background, 0, 64),
                (outside, 3, (0, 1, 0)), (background, 3, (254, 0, 0)),
                (foreground, 1, (13, 24, 37, maximum - 1)),
                (foreground, 1, (13, 25, 37, maximum)),
                (foreground, 2, (maximum - 1, maximum, maximum)),
                (unknown, 5, (7, 0, 255)), (unknown, 3, (254, 0, 254)),
                (unknown, 3, (254, 254, 0)), (unknown, 4, 0),
                (unknown, 1, (1, 0, 0, 0)), (background, 1, (0, 0, 1, 0)),
            )
            for space in ("encoded", "linear-srgb"):
                context = ("known-fb-projection", {}, maximum, depth, None, source, 0, 0)
                for accepted in (outside, background, foreground, unknown):
                    self.assertTrue(repair._valid_b2_pixel(*accepted, *context))
                for number, (original, field, value) in enumerate(alterations):
                    with self.subTest(depth=depth, space=space, mutation=number):
                        forged = list(original)
                        forged[field] = value
                        self.assertFalse(repair._valid_b2_pixel(*forged, *context))
                supplied = (128, (0, 0, 0, 13), (13,) * 3, (0, 254, 254), 3, (7, 255, 0))
                parameters = {"alpha_origin": "pinned-layer-data", "alpha_uncertainty_radius": 0}
                args = ("supplied-alpha", parameters, maximum, depth)
                self.assertTrue(repair._valid_b2_pixel(*supplied, *args, 13, source, 0, 0))
                self.assertFalse(repair._valid_b2_pixel(*supplied, *args, 14, source, 0, 0))

    def test_underlap_two_normals_existing_overlap_and_gaps(self):
        width = height = 12
        seams = [
            {"axis": "x", "direction": 1, "position": 1, "start": 1, "end": 3, "upper_members": ["a"]},
            {"axis": "y", "direction": -1, "position": 10, "start": 7, "end": 10, "upper_members": ["b"]},
        ]
        for maximum in (255, 65535):
            edit, support_a, support_b = (bytearray(width * height) for _ in range(3))
            before, after = ([0] * (width * height) for _ in range(2))
            for rows, support in (
                ([[y * width + x for x in (1, 2, 3, 4)] for y in (1, 2)], support_a),
                ([[y * width + x for y in (10, 9, 8, 7)] for x in (7, 8, 9)], support_b),
            ):
                for row in rows:
                    for index in row:
                        support[index] = 1
                        after[index] = maximum
                    for index in row[:-1]:
                        before[index] = maximum
                    edit[row[-1]] = 1
            def measure():
                return repair._effective_underlap(seams, edit, before.__getitem__,
                    {"a": support_a, "b": support_b}, width, height, maximum, 4, 5,
                    time.monotonic() + 5, repair._SharedWorkBudget(), after.__getitem__)
            self.assertEqual(measure(), {"minimum_width": 4, "maximum_width": 4,
                "component_widths": [4, 4], "component_count": 2, "existing_pixels": 15,
                "new_pixels": 5, "section_count": 5, "maximum_edit_width": 1})
            for plane, index in ((support_a, 14), (after, 9 * width + 8)):
                original = plane[index]
                plane[index] = 0
                with self.assertRaises(StudioError) as failure:
                    measure()
                self.assertEqual(failure.exception.code, "geometry-mismatch")
                plane[index] = original

    def test_member_hole_and_explicit_forbidden_hole(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    case = build_case(root, "F13", depth, space, 0)
                    spec = json.loads((root / case["spec"]["path"]).read_bytes())
                    objects = json.loads((root / spec["object_map"]["path"]).read_bytes())
                    top = next(obj for obj in objects["objects"] if obj["id"] == "top")
                    hole = bytearray(WIDTH * HEIGHT)
                    index = next(i for i, bit in enumerate(case["edit_mask"]) if bit)
                    hole[index] = 1
                    layers = json.loads((root / spec["layer_set"]["path"]).read_bytes())
                    top_layer = next(layer for layer in layers["layers"] if layer["object_id"] == "top")
                    layers["layers"].insert(1, dict(top_layer, id="backing-layer", object_id="backing"))
                    objects["objects"].append(dict(top, id="backing"))
                    _, rgba, chunks = decode_filter0((root / top_layer["source"]["path"]).read_bytes())
                    step = depth // 8
                    alpha = (4 * index + 3) * step
                    modified = rgba[:alpha] + bytes(step) + rgba[alpha + step:]
                    top_layer["source"] = _write(root, "inputs/top-with-hole.png",
                                                 png_bytes(WIDTH, HEIGHT, depth, 6, modified, tuple(chunks)))
                    _, support, _ = decode_filter0((root / top["support_mask"]["path"]).read_bytes())
                    support_bits = bytearray(bool(support[i]) for i in range(0, len(support), 3))
                    support_bits[index] = 0
                    top["support_mask"] = _mask(root, "inputs/top-support-with-hole.png", support_bits)
                    spec["layer_set"] = _replace_json_reference(root, spec["layer_set"], layers)
                    hole_ref = _mask(root, "inputs/declared-hole.png", hole)
                    top["expected_features"] = [{"id": "member-hole", "kind": "hole", "mask": hole_ref}]
                    spec["object_map"] = _replace_json_reference(root, spec["object_map"], objects)
                    _replace_spec(root, case, spec)
                    region_repair_operation(root, {"spec": case["spec"], "directory": "out/member-hole"})
                    report = json.loads((root / "out/member-hole/report.json").read_bytes())
                    self.assertIn({"object_id": "top", "field": "expected_features[member-hole]",
                                   "status": "unevaluated"}, report["constraints"]["field_status"])
                    repaired_layers = json.loads((root / "out/member-hole/layer-set.json").read_bytes())
                    repaired_top = next(layer for layer in repaired_layers["layers"] if layer["object_id"] == "top")
                    self.assertEqual(repaired_top["source"], top_layer["source"])
                    spec["protection"]["forbidden_supports"] = [hole_ref]
                    _replace_spec(root, case, spec)
                    with self.assertRaises(StudioError) as failure:
                        region_repair_operation(root, {"spec": case["spec"], "directory": "out/forbidden-hole"})
                    self.assertEqual(failure.exception.code, "protected-region-conflict")
                    self.assertFalse((root / "out/forbidden-hole").exists())

    def test_harmonic_nonconstant_analytic_working_space_field(self):
        width = height = 12
        domain = [y * width + x for y in range(2, 10) for x in range(2, 10)]
        boundary = [(x, y) for x in range(2, 10) for y in (1, 10)]
        boundary += [(x, y) for y in range(2, 10) for x in (1, 10)]
        def expected(index):
            x, y = index % width, index // width
            return (0.15 + x / 64 + y / 128, 0.28, 0.71 - x / 128 + y / 128)
        donors = {y * width + x: expected(y * width + x) for x, y in boundary}
        donors[0] = (1.0, 0.0, 0.0)
        for depth in (8, 16):
            maximum = (1 << depth) - 1
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space):
                    result, _, _, residual = repair._harmonic_values(domain, donors, width, height,
                        10000, 50_000_000, maximum, time.monotonic() + 10)
                    self.assertLess(residual, 0.1 / maximum)
                    def native(value):
                        if space == "linear-srgb":
                            value = 1.055 * value ** (1 / 2.4) - 0.055
                        return math.floor(value * maximum + 0.5)
                    for index in domain:
                        self.assertEqual(result[index][1], 0.28)
                        actual = repair._stored_color(result[index], maximum, space)
                        self.assertTrue(all(abs(a - native(b)) <= 1 for a, b in zip(actual, expected(index))))
