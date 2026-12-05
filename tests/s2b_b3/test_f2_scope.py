"""Public B2 CLI scope controls for every B3 operation."""

import json
from pathlib import Path
import tempfile
import unittest

from f1_supplement import WIDTH, _build_case, _build_repair, _run
from fixture_builder import _write, _write_json, png_bytes


class B2ScopeTests(unittest.TestCase):
    def test_mixed_scope_requests_are_rejected_at_both_depths_and_spaces(self):
        for depth in (8, 16):
            for space in ("encoded", "linear-srgb"):
                with self.subTest(depth=depth, space=space), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    maximum = (1 << depth) - 1
                    native = lambda value: value.to_bytes(depth // 8, "big")
                    case, object_ref = _build_case(root, "outside-scope", depth, space)
                    objects = json.loads((root / object_ref["path"]).read_bytes())
                    objects["objects"][0]["opaque_union"] = "scope-union"
                    top = dict(objects["objects"][0], id="top", occludes=["target"])
                    top["support_mask"] = _write(root, "inputs/top-support.png",
                        png_bytes(WIDTH, 1, 8, 2, bytes([255] * WIDTH * 3)))
                    objects["objects"].append(top)
                    object_ref = _write_json(root, object_ref["path"], objects)
                    extraction = json.loads((root / "inputs/extraction-spec.json").read_bytes())
                    extraction["object_map"] = object_ref
                    case["request"]["inputs"]["spec"] = _write_json(
                        root, "inputs/extraction-spec.json", extraction)
                    envelope = _run(root, case["request"], "extract", root / "logs")
                    self.assertIn(envelope["status"], {"partial", "succeeded"})
                    request = _build_repair(root, case, object_ref)
                    spec = json.loads((root / request["inputs"]["spec"]["path"]).read_bytes())
                    layers = json.loads((root / spec["layer_set"]["path"]).read_bytes())
                    rgba = (native(maximum // 2) * 3 + native(maximum)) * WIDTH
                    image = _write(root, "inputs/top.png",
                        png_bytes(WIDTH, 1, depth, 6, rgba, ((b"sRGB", b"\x00"),)))
                    layers["layers"].append(dict(layers["layers"][0], id="top-layer",
                                                  object_id="top", source=image))
                    spec["layer_set"] = _write_json(root, spec["layer_set"]["path"], layers)
                    mask = _write(root, "inputs/mixed.png", png_bytes(
                        WIDTH, 1, 8, 2, bytes([0] * 3 + [255] * 6 + [0] * 6)))
                    spec.update(edit_mask=mask, max_edit_pixels=2)
                    geometry = spec["operation"]["geometry"]
                    geometry["support_mask"] = mask
                    union = {"id": "scope-union", "target_object_id": "target", "members": ["target", "top"]}
                    width_model = {"kernel_radius": 1, "source_to_destination_scale": 1,
                                   "maximum_relative_displacement": 0, "authorized_width": 2,
                                   "maximum_width": 2, "seams": [
                                       {"axis": "x", "direction": 1, "position": 1,
                                        "start": 0, "end": 1, "upper_members": ["top"]}]}
                    for kind in ("opaque-underlap", "hidden-region-extension", "targeted-color-repair"):
                        with self.subTest(kind=kind):
                            spec["operation"].update(
                                kind=kind, geometry=geometry if kind == "hidden-region-extension" else None,
                                opaque_union=union if kind == "opaque-underlap" else None,
                                width_model=width_model if kind == "opaque-underlap" else None)
                            spec["authorization"]["allow_alpha"] = kind != "targeted-color-repair"
                            request["inputs"]["spec"] = _write_json(root, f"inputs/{kind}.json", spec)
                            envelope = _run(root, request, kind, root / "logs")
                            self.assertEqual(envelope["error"]["code"], "edit-outside-scope")
                            self.assertIsNone(envelope["outputs"])
                            self.assertFalse((root / "out/repair").exists())
