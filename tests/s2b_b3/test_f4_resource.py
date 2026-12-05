"""Focused F4 resource admission controls."""

import json
from unittest.mock import patch
import tempfile
import unittest
from pathlib import Path

from fixture_builder import build_case, _write_json, _write, png_bytes
from f1_supplement import _build_case as build_b2_case, _build_repair, _run
from test_repair import region_repair_operation, repair, StudioError


class F4ResourceTests(unittest.TestCase):
    def test_b2_origin_reports_validated_trimap_reservation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            case, object_ref = build_b2_case(root, "unknown-zero-placeholder", 8, "encoded")
            _run(root, case["request"], "extract", root / "logs")
            request = _build_repair(root, case, object_ref)
            region_repair_operation(root, {"spec": request["inputs"]["spec"], "directory": "out/resource"})
            report = json.loads((root / "out/resource/report.json").read_bytes())
            accounting = report["algorithm"]["resource_accounting"]
            self.assertGreater(accounting["trimap_validation_work"], 0)
            self.assertEqual(
                accounting["reserved_witness_work"],
                accounting["eligible_unknown_pixels"] *
                accounting["witness_work_upper_bound_per_pixel"],
            )
            self.assertEqual(accounting["planned_work"], report["algorithm"]["work_units"])
            self.assertLessEqual(accounting["planned_work"], accounting["work_limit"])

    def test_forged_eligibility_and_invalid_trimap_fail_atomically(self):
        for mutation in ("low-count", "bad-code", "wrong-hash", "deadline", "low-budget"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                case, objects = build_b2_case(root, "unknown-zero-placeholder", 8, "encoded")
                _run(root, case["request"], "extract", root / "logs")
                request = _build_repair(root, case, objects)
                ref = request["inputs"]["spec"]
                spec = json.loads((root / ref["path"]).read_bytes())
                report_path = spec["input_origin"]["report"]["path"]
                report = json.loads((root / report_path).read_bytes())
                if mutation == "low-count":
                    report["counts"]["eligible_unknown_pixels"] = 0
                if mutation == "bad-code":
                    ref_bad = _write(root, "inputs/invalid-trimap.png",
                                     png_bytes(5, 1, 8, 2, bytes([3] * 15)))
                    report["inputs"]["trimap"] = dict(ref_bad, bytes=(root / ref_bad["path"]).stat().st_size)
                if mutation == "wrong-hash":
                    report["inputs"]["trimap"]["sha256"] = "0" * 64
                spec["input_origin"]["report"] = _write_json(root, report_path, report)
                ref = _write_json(root, ref["path"], spec)
                if mutation in {"deadline", "low-budget"}:
                    key = "MAX_OPERATION_SECONDS" if mutation == "deadline" else "MAX_AUDIT_WORK"
                    with patch.object(repair, key, 0), patch.object(
                            repair, "_verify_b2_map_counts", side_effect=AssertionError("late validation ran")):
                        with self.assertRaises(StudioError) as raised:
                            region_repair_operation(root, {"spec": ref, "directory": "out/rejected"})
                    self.assertIn(raised.exception.code, {"limit-exceeded", "deadline-exceeded"})
                else:
                    request["inputs"]["spec"] = ref
                    request["outputs"]["directory"] = "out/rejected"
                    result = _run(root, request, mutation, root / "logs")
                    self.assertEqual(result["error"]["code"], {"low-count": "invalid-repair-map",
                        "bad-code": "invalid-trimap", "wrong-hash": "source-hash-mismatch"}[mutation])
                self.assertFalse((root / "out/rejected").exists())

    def test_authored_layer_does_not_reserve_b2_witness_work(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            case = build_case(root, "F14", 8, "encoded", 0)
            spec_path = root / case["spec"]["path"]
            spec = json.loads(spec_path.read_bytes())
            spec["input_origin"]["mode"] = "authored-layer"
            spec["input_origin"].pop("report", None)
            manifest = {
                "schema": "ios-icon-studio-region-repair-authority-1.0",
                "authority": "user-confirmed",
                "reference": "public authored resource control",
                "layer": spec["target"]["rgba"],
                "maps": {name: spec["target"][name] for name in (
                    "alpha_provenance", "color_provenance", "applicability",
                    "uncertainty", "alpha_interval")},
                "channel_declarations": {
                    "alpha": {"provenance_map": "alpha_provenance", "applicability_bit": 2,
                              "uncertainty_channel": 0, "interval_map": "alpha_interval"},
                    "straight_color": {"provenance_map": "color_provenance", "applicability_bit": 4,
                                      "uncertainty_channel": 2, "interval_map": None},
                },
            }
            manifest_path = root / "inputs/resource-authority.json"
            manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n")
            import hashlib
            spec["input_origin"]["authority_manifest"] = {
                "path": manifest_path.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            }
            spec_path.write_text(json.dumps(spec, sort_keys=True) + "\n")
            case["spec"]["sha256"] = hashlib.sha256(spec_path.read_bytes()).hexdigest()
            region_repair_operation(root, {"spec": case["spec"], "directory": "out/authored"})
            report = json.loads((root / "out/authored/report.json").read_bytes())
            self.assertEqual(report["algorithm"]["resource_accounting"]["reserved_witness_work"], 0)
