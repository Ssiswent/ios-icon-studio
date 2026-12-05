"""Validate genuine B2 extraction states through the registered B3 CLI."""

import copy
import json
from pathlib import Path
import tempfile
import unittest

from f1_supplement import WIDTH, _build_case, _build_repair, _run
from fixture_builder import _write, _write_json, png_bytes
from oracle import decode_filter0


class B2OriginTests(unittest.TestCase):
    def test_six_extraction_modes_preserve_unedited_native_states(self):
        modes = {
            "aligned": (170, 170, 7),
            "known": (170, 170, 7),
            "pinned": (255, 170, 7),
            "prior-exact": (85, 0, 3),
            "prior-uncertain": (85, 0, 7),
            "alpha-only": (255, 0, 7),
            "local": (85, 170, 7),
        }
        for mode, expected in modes.items():
            for depth in (8, 16):
                for space in ("encoded", "linear-srgb"):
                    with self.subTest(mode=mode, depth=depth, space=space), tempfile.TemporaryDirectory() as temp:
                        root = Path(temp)
                        maximum = (1 << depth) - 1
                        step = depth // 8
                        gray = maximum // 2
                        case, object_ref = _build_case(root, "alpha-applicable-color-not-applicable", depth, space)
                        objects = json.loads((root / object_ref["path"]).read_bytes())
                        width = 12 if mode == "local" else WIDTH
                        objects["canvas"]["width"] = width
                        positive = mode not in {"prior-exact", "prior-uncertain"}
                        value = gray if not positive else (gray + maximum) // 2
                        if mode == "alpha-only":
                            value = maximum
                        foreground = {"kind": "solid", "samples": [maximum] * 3}
                        background = {"kind": "solid", "samples": [gray] * 3}
                        source = b"".join(code.to_bytes(step, "big") * 3
                                          for code in [maximum, value] + [gray] * (width - 2))
                        objects["source"] = _write(root, "inputs/source.png", png_bytes(
                            width, 1, depth, 2, source, ((b"sRGB", b"\0"),)))
                        objects["objects"][0]["support_mask"] = _write(root, "inputs/support.png",
                            png_bytes(width, 1, 8, 2, bytes([255] * 3 + [255 if positive else 0] * 3 + [0] * (3 * (width - 2)))))
                        object_ref = _write_json(root, object_ref["path"], objects)
                        spec = json.loads((root / "inputs/extraction-spec.json").read_bytes())
                        spec["object_map"] = object_ref
                        spec["trimap"] = _write(root, "inputs/trimap.png", png_bytes(
                            width, 1, 8, 2, bytes([255] * 3 + [128] * 3 + [0] * (3 * (width - 2)))))
                        if mode in {"known", "aligned", "local"}:
                            if mode == "aligned":
                                image = png_bytes(width, 1, depth, 2, maximum.to_bytes(step, "big") * (3 * width),
                                                  ((b"sRGB", b"\0"),))
                                foreground = {"kind": "aligned-image", "source": _write(root, "inputs/foreground.png", image)}
                            spec["parameters"] = {"foreground": foreground, "background": background}
                            if mode == "local":
                                spec["method"] = "local-trusted-projection"
                                del spec["parameters"]["background"]
                                spec["parameters"].update(model="constant", radius=12, minimum_samples=4,
                                    condition_limit=1000, fallback="abstain", maximum_holdout_error=0.04,
                                    allow_inferred_alpha=True, allow_inferred_color=True)
                        else:
                            spec["method"] = "supplied-alpha"
                            alpha = 0 if mode.startswith("prior") else 1 if mode == "alpha-only" else maximum
                            data = b"".join(code.to_bytes(step, "big") * 3 for code in (maximum, alpha, 0, 0, 0))
                            spec["parameters"] = {"background": background,
                                "alpha": _write(root, "inputs/alpha.png", png_bytes(WIDTH, 1, depth, 2, data)),
                                "alpha_origin": "geometry-prior" if mode.startswith("prior") else "pinned-layer-data",
                                "alpha_uncertainty_radius": 0.01 if mode == "prior-uncertain" else 0}
                            if mode.startswith("prior"):
                                spec["parameters"].update(allow_inferred_alpha=True, allow_inferred_color=True)
                        case["request"]["inputs"]["spec"] = _write_json(root, "inputs/extraction-spec.json", spec)
                        result = _run(root, case["request"], "extract", root / "logs")
                        self.assertIn(result["status"], {"partial", "succeeded"}, result.get("error"))
                        filenames = ("alpha-provenance.png", "color-provenance.png", "applicability.png",
                                     "alpha-interval.png", "uncertainty.png", "layer.png")
                        original = {name: (root / "out/extract" / name).read_bytes() for name in filenames}
                        actual = tuple(decode_filter0(original[name])[1][3] for name in filenames[:3])
                        self.assertEqual(actual, expected)
                        repair = _build_repair(root, case, object_ref)
                        result = _run(root, repair, "repair", root / "logs")
                        self.assertEqual(result["status"], "partial", result.get("error"))
                        mutations = ([(0, 80), (255, 1), (1, 80), (254, 1)] if mode == "pinned" else
                                     [None] if mode in {"known", "aligned", "local"} else [])
                        for mutation in mutations:
                            payload = (root / "out/extract/report.json").read_bytes()
                            report = json.loads(payload)
                            repair_spec = json.loads((root / repair["inputs"]["spec"]["path"]).read_bytes())
                            filename = "uncertainty.png" if mode == "pinned" else "layer.png"
                            header, samples, chunks = decode_filter0(original[filename])
                            changed = bytearray(samples)
                            if mode == "pinned":
                                changed[4:6] = bytes(mutation)
                            else:
                                changed[4 * step:5 * step] = bytes(step)
                            ref = _write(root, "out/extract/" + filename,
                                png_bytes(*header[:4], bytes(changed), tuple(chunks)))
                            member = next(row for row in report["outputs"] if row["path"] == filename)
                            member.update(sha256=ref["sha256"], bytes=(root / ref["path"]).stat().st_size)
                            field = "uncertainty" if mode == "pinned" else "rgba"
                            repair_spec["target"][field] = ref
                            if field == "rgba":
                                layers = json.loads((root / repair_spec["layer_set"]["path"]).read_bytes())
                                layers["layers"][0]["source"] = ref
                                repair_spec["layer_set"] = _write_json(root, "inputs/forged-layers.json", layers)
                            repair_spec["input_origin"]["report"] = _write_json(root, "out/extract/report.json", report)
                            forged = copy.deepcopy(repair)
                            forged["inputs"]["spec"] = _write_json(root, "inputs/forged.json", repair_spec)
                            forged["outputs"]["directory"] = "out/forged"
                            try:
                                failure = _run(root, forged, f"forged-{mutation}", root / "logs")
                                self.assertEqual((failure.get("error") or {}).get("code"), "invalid-repair-map")
                                self.assertFalse((root / "out/forged").exists())
                            finally:
                                (root / "out/extract" / filename).write_bytes(original[filename])
                                (root / "out/extract/report.json").write_bytes(payload)
                        for name in filenames:
                            before = decode_filter0(original[name])[1]
                            after = decode_filter0((root / "out/repair" / name).read_bytes())[1]
                            self.assertEqual(after[:4 * len(before) // width], before[:4 * len(before) // width])
                            self.assertEqual((root / "out/extract" / name).read_bytes(), original[name])
