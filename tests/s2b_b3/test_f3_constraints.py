"""Actual upper participation through the real repair CLI."""

import json
from pathlib import Path
import tempfile
import unittest

from f1_supplement import _run
from fixture_builder import HEIGHT, WIDTH, _write, _write_json, build_case, png_bytes


class F3ConstraintTests(unittest.TestCase):
    def test_actual_partial_upper_and_transparent_upper(self):
        for family in ("F12", "F13", "F14"):
            for depth in (8, 16):
                for space in ("encoded", "linear-srgb"):
                    with self.subTest(family=family, depth=depth, space=space), tempfile.TemporaryDirectory() as directory:
                        root = Path(directory)
                        case = build_case(root, family, depth, space, 0)
                        spec = json.loads((root / case["spec"]["path"]).read_bytes())
                        obj_map = json.loads((root / spec["object_map"]["path"]).read_bytes())
                        layers = json.loads((root / spec["layer_set"]["path"]).read_bytes())
                        native = (1 << depth) - 1
                        step = depth // 8
                        edited = next(i for i, selected in enumerate(case["edit_mask"]) if selected)
                        for object_id, alpha in (("partial", native // 2), ("opaque", native), ("transparent", 0)):
                            obj = dict(obj_map["objects"][0], id=object_id, support_mask=None,
                                       expected_features=[], opaque_union=None, occludes=["target"])
                            obj_map["objects"].append(obj)
                            rgba = bytearray(WIDTH * HEIGHT * step * 4)
                            offset = (edited * 4 + 3) * step
                            rgba[offset:offset + step] = alpha.to_bytes(step, "big")
                            ref = _write(root, f"inputs/{object_id}.png", png_bytes(
                                WIDTH, HEIGHT, depth, 6, rgba, ((b"sRGB", b"\x00"),)))
                            layers["layers"].insert(1, dict(layers["layers"][0], id=object_id + "-layer",
                                                           object_id=object_id, source=ref))
                        # Opaque overlay at the edited sample leaves the protected composite
                        # unchanged there while the partial layer still participates.
                        spec["layer_set"] = _write_json(root, "inputs/added-layers.json", layers)
                        request = {"contract_version": "1.0", "request_id": "f3-occlusion",
                                   "operation": "image.region-repair.v1", "inputs": {},
                                   "outputs": {"directory": "out/clean"},
                                   "capabilities": {"required": [], "available": []},
                                   "provenance": {"source_hashes": [], "tool_version": "public-f3"}}
                        def run(label):
                            spec["object_map"] = _write_json(root, "inputs/" + label + "-objects.json", obj_map)
                            request["inputs"]["spec"] = _write_json(root, "inputs/" + label + ".json", spec)
                            return _run(root, request, label, root / "logs")
                        result = run("clean")
                        self.assertEqual(result["status"], "partial", result.get("error"))
                        constraints = json.loads((root / "out/clean/report.json").read_bytes())["constraints"]
                        self.assertIn("actual-upper", constraints["participation"]["partial"])
                        self.assertIn("actual-upper", constraints["participation"]["opaque"])
                        self.assertNotIn("transparent", constraints["participation"])
                        rows = {(item["object_id"], item["field"]): item["status"]
                                for item in constraints["field_status"]}
                        self.assertEqual(rows["partial", "alpha_class"], "unevaluated")
                        partial = next(obj for obj in obj_map["objects"] if obj["id"] == "partial")
                        partial["contamination_reference"] = {"foreground_rgb": [0] * 3,
                                                               "background_rgb": [native] * 3}
                        request["outputs"]["directory"] = "out/contaminated"
                        result = run("contaminated")
                        self.assertEqual((result.get("error") or {}).get("code"), "unsupported-relevant-constraint")
                        self.assertFalse((root / "out/contaminated").exists())
