from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import plistlib
import struct
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

from test_runtime import ROOT, delivery, image_ops, inspect_png, minimal_icc, png
from icon_studio.image_ops import _all_chunks
from icon_studio.safeio import StudioError
from manifest_fixtures import build_fixtures


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_file(root: Path, path: str, data: bytes) -> None:
    output = root / path
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)


def _reindex_file(package: Path, manifest: dict, path: str, *, role: str | None = None, appearance: str | None = None) -> dict:
    record = next(item for item in manifest["files"] if item["path"] == path)
    data = (package / path).read_bytes()
    record["sha256"] = sha256(data)
    record["size_bytes"] = len(data)
    if role is not None:
        record["role"] = role
    if appearance is not None:
        record["appearance"] = appearance
    return record


def _refresh_runtime(package: Path, manifest: dict, candidate: dict, evidence: dict) -> None:
    path = candidate["runtime_evidence"]["path"]
    data = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
    _write_file(package, path, data)
    record = _reindex_file(package, manifest, path)
    candidate["runtime_evidence"]["sha256"] = record["sha256"]
    (package / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _record(path: str, role: str, candidate_id: str, revision: str, data: bytes, *, appearance: str | None = None, facts: dict | None = None, derivation: str) -> dict:
    return {
        "path": path,
        "role": role,
        "candidate_id": candidate_id,
        "appearance": appearance,
        "sha256": sha256(data),
        "size_bytes": len(data),
        "facts": facts,
        "provenance": {"source_revision_ids": [revision], "derivation": derivation},
    }


def _refresh_package_manifest(package: Path, manifest: dict) -> None:
    (package / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def materialize_scope_fixture(root: Path, manifest: dict) -> Path:
    package = root / "package"
    package.mkdir()
    manifest["example_only"] = False
    manifest["package_id"] = "f2-f1-s1-scope-regression"
    manifest["created_at"] = "2026-11-28T00:00:00Z"
    for record in manifest["files"]:
        path = record["path"]
        role = record["role"]
        suffix = Path(path).suffix.casefold()
        if suffix == ".png":
            size = 1024 if role in {"native-preview", "conventional-square-png"} else 16
            data = png(size, size, 3, bytes([18, 67, 108]) * (size * size))
        elif suffix == ".json":
            data = b'{"offline_fixture":true}\n'
        elif suffix == ".plist":
            data = plistlib.dumps({"offline_fixture": True})
        elif suffix == ".car":
            data = b"BOMStore" + b"synthetic catalog fixture"
        else:
            data = b"Deterministic offline package-scope fixture.\n"
        _write_file(package, path, data)
        record["sha256"] = sha256(data)
        record["size_bytes"] = len(data)
        if suffix == ".png":
            facts = inspect_png(data)
            record["facts"] = {**(record.get("facts") or {}), "width": facts["width"], "height": facts["height"],
                                "bit_depth": facts["bit_depth"], "alpha_channel": facts["alpha_channel"],
                                "trns_chunk": facts["trns_chunk"],
                                "color_profile": "known" if facts["color_profile"] == "sRGB-chunk" and facts["srgb_metadata_consistent"] else "unknown",
                                "profile_interpretation": "Synthetic fixture profile facts from decoded PNG bytes."}
        record.setdefault("provenance", {})["derivation"] = "Offline deterministic S1 scope compatibility fixture; no rendering or compilation claim."

    by_path = {record["path"]: record for record in manifest["files"]}
    for candidate in manifest["candidates"]:
        source = candidate["source"]
        source_path = source.get("original_path")
        if source_path in by_path:
            source_record = by_path[source_path]
            source["original_sha256"] = source_record["sha256"]
            source["profile"] = {"knowledge": "known", "interpretation": "Synthetic fixture bytes carry an explicit sRGB PNG chunk."}
            owner = candidate.get("owner_decision", {}).get("source_selection", {})
            if owner.get("path") == source_path:
                owner["sha256"] = source_record["sha256"]
    (package / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return package


def refresh_inline_scope_package(package: Path, manifest: dict) -> None:
    (package / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_export_package(root: Path, source_bytes: bytes, *, assumption: dict | None = None) -> tuple[Path, dict, dict]:
    matrix = json.loads((ROOT / "evals" / "manifest-contract-cases.json").read_text())
    manifest = copy.deepcopy(build_fixtures(matrix, ROOT)["conventional-png-only"])
    package = materialize_scope_fixture(root, manifest)
    source_path = "inputs/source.png"
    _write_file(root, source_path, source_bytes)
    candidate = manifest["candidates"][0]
    output_path = candidate["artifacts"][0]["paths"][0]
    (package / output_path).unlink()
    (package / output_path).parent.mkdir(parents=True, exist_ok=True)
    interpretation = assumption["interpretation"] if assumption else "Preserve the original profile knowledge; this 1024-square no-resample route performs no color conversion."
    if assumption:
        interpretation = assumption["interpretation"]
    operation = image_ops.square_export_operation(root, {
        "source": source_path,
        "output": f"{package.name}/{output_path}",
        "source_profile_assumption": assumption,
        "profile_interpretation": interpretation,
        "visual_review": {"result": "passed", "reviewer": "agent-self-review", "unmasked": True, "full_bleed": True, "baked_system_mask": False, "evidence": "Temporary synthetic regression input; no owner acceptance or arbitrary artwork claim."},
    })
    output_path_abs = package / output_path
    output_facts = inspect_png(output_path_abs.read_bytes())
    output_record = next(item for item in manifest["files"] if item["path"] == output_path)
    output_record.update({"sha256": sha256(output_path_abs.read_bytes()), "size_bytes": output_path_abs.stat().st_size,
                          "facts": {"width": 1024, "height": 1024, "bit_depth": output_facts["bit_depth"], "alpha_channel": False,
                                    "trns_chunk": False, "color_profile": "assumed" if assumption else ("known" if output_facts["color_profile"] == "sRGB-chunk" and output_facts["srgb_metadata_consistent"] else "unknown"),
                                    "profile_interpretation": operation["profile_interpretation"], "full_bleed_visual_review": True}})
    candidate["source"].update({"original_path": source_path, "original_sha256": operation["source"]["sha256"],
                                 "profile": {"knowledge": operation["source"]["profile_knowledge"], "interpretation": operation["profile_interpretation"], **({"assumption": assumption} if assumption else {})}})
    runtime = {"contract_version": delivery.RUNTIME_EVIDENCE_VERSION, "candidate_id": candidate["candidate_id"],
               "source_revision_id": candidate["source"]["revision_id"], "evidence_origin": "operation-result",
               "operations": {"conventional_export": {
                   "operation": "image.square-export.v1", "status": "succeeded", "source_revision_id": candidate["source"]["revision_id"],
                   "source": {"path": source_path, "sha256": operation["source"]["sha256"]},
                   "output": {"path": output_path, "sha256": operation["output"]["sha256"]},
                   "source_facts": operation["source"]["facts"], "source_metadata_chunks": operation["source"]["metadata_chunks"],
                   "source_profile_knowledge": operation["source"]["profile_knowledge"], "profile_interpretation": operation["profile_interpretation"],
                   "route": operation["scope"]["resampling"], "source_profile_assumption": assumption,
               }}}
    runtime["operations"]["conventional_export"]["route"] = {
        "none": "copy-rgb" if operation["source"]["facts"]["color_type"] == 2 else "drop-opaque-rgba",
        "separable linear-light area downsampling": "resample-assumed-srgb" if assumption else "resample-tagged-srgb",
    }[operation["scope"]["resampling"]]
    candidate["runtime_evidence"] = {"inline": runtime}
    refresh_inline_scope_package(package, manifest)
    return package, manifest, operation


def write_independent_package_zip(package: Path, manifest: dict, archive_path: Path) -> None:
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n")
        for record in manifest["files"]:
            archive.write(package / record["path"], record["path"])


class MultiCandidatePackageTests(unittest.TestCase):


    def test_actual_s1_scopes_and_render_only_runtime_evidence_roundtrip(self):
        matrix = json.loads((ROOT / "evals" / "manifest-contract-cases.json").read_text())
        fixtures = build_fixtures(matrix, ROOT)
        for fixture_id in ("source-art-only-authorized", "repair-scoped"):
            with self.subTest(scope=fixture_id), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                manifest = copy.deepcopy(fixtures[fixture_id])
                package = materialize_scope_fixture(root, manifest)
                result = delivery.package_operation(root, {"directory": package.name, "archive": "scope.zip"})
                verified = delivery.verify_existing_archive_operation(root, {"archive": "scope.zip"})
                self.assertEqual(result["status"], "succeeded")
                self.assertEqual(verified["independent_readback"]["manifest_validation"], "passed")

        optimization = copy.deepcopy(fixtures["repair-scoped"])
        optimization["package_id"] = "offline-optimization-scope"
        optimization["delivery_mode"] = "optimize"
        candidate = optimization["candidates"][0]
        candidate["engineering_status"] = "scoped-delivery-complete"
        candidate["requested_roles"] = ["source-original", "optimized-output", "validation-record"]
        next(item for item in candidate["artifacts"] if item["role"] == "repair-output")["role"] = "optimized-output"
        output_record = next(item for item in optimization["files"] if item["role"] == "repair-output")
        output_record["role"] = "optimized-output"
        repair_check = next(item for item in candidate["checks"] if item["gate"] == "repair")
        repair_check.update({"gate": "optimization", "id": candidate["candidate_id"] + "-optimization"})
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = materialize_scope_fixture(root, optimization)
            result = delivery.package_operation(root, {"directory": package.name, "archive": "optimization.zip"})
            verified = delivery.verify_existing_archive_operation(root, {"archive": "optimization.zip"})
            self.assertEqual(result["status"], "succeeded")
            self.assertEqual(verified["independent_readback"]["manifest_validation"], "passed")

        render_only = copy.deepcopy(fixtures["render-only"])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = materialize_scope_fixture(root, render_only)
            candidate = render_only["candidates"][0]
            preview = next(item for item in render_only["files"] if item["role"] == "native-preview")
            result = candidate["appearance_results"][0]
            runtime = {
                "contract_version": delivery.RUNTIME_EVIDENCE_VERSION,
                "candidate_id": candidate["candidate_id"],
                "source_revision_id": candidate["source"]["revision_id"],
                "evidence_origin": "derived-regression-fixture",
                "operations": {"native_render": {
                    "operation": "icon.native-render.v1", "status": "succeeded",
                    "input_bundle": {"path": "inputs/existing.icon", "sha256": candidate["source"]["original_sha256"], "source_revision_id": candidate["source"]["revision_id"], "packaged": False},
                    "requested_appearances": candidate["appearance_request"]["ids"],
                    "results": [{"appearance": result["appearance"], "status": "rendered", "output": {"path": preview["path"], "sha256": preview["sha256"]}, "reason": None}],
                }},
            }
            candidate["runtime_evidence"] = {"inline": runtime}
            refresh_inline_scope_package(package, render_only)
            packaged = delivery.package_operation(root, {"directory": package.name, "archive": "render-only.zip"})
            verified = delivery.verify_existing_archive_operation(root, {"archive": "render-only.zip"})
            self.assertEqual(packaged["status"], "succeeded")
            self.assertEqual(verified["independent_readback"]["content_validation"]["candidate_runtime_evidence"]["candidate_runtime_records_validated"], 1)

    def test_no_tool_unattempted_partial_without_native_input_roundtrips_honestly(self):
        matrix = json.loads((ROOT / "evals" / "manifest-contract-cases.json").read_text())
        manifest = copy.deepcopy(build_fixtures(matrix, ROOT)["no-backend-partial"])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = materialize_scope_fixture(root, manifest)
            candidate = manifest["candidates"][0]
            revision = candidate["source"]["revision_id"]
            appearances = candidate["appearance_request"]["ids"]
            operations = {
                "native_assembly": {"operation": "icon.native-assemble.v1", "status": "unavailable", "source_map": None, "bundle": None, "assets": [], "reason": "Native assembly capability is unavailable."},
                "native_render": {"operation": "icon.native-render.v1", "status": "unavailable", "input_bundle": None, "requested_appearances": appearances, "results": [{"appearance": item["appearance"], "status": item["status"], "output": None, "reason": item["reason"]} for item in candidate["appearance_results"]], "reason": "No native input bundle or renderer is available."},
                "catalog_compile": {"operation": "icon.catalog-compile.v1", "status": "not-attempted", "input_bundle": None, "target": None, "app_icon_name": None, "report": None, "assets_car": None, "partial_info_plist": None, "reason": "Compilation was not attempted because no native input bundle or selected compile target exists."},
                "conventional_export": {"operation": "image.square-export.v1", "status": "unavailable", "source_revision_id": revision, "output": None, "reason": "No separate conventional export capability is available."},
            }
            evidence = {"contract_version": delivery.RUNTIME_EVIDENCE_VERSION, "candidate_id": candidate["candidate_id"], "source_revision_id": revision, "evidence_origin": "derived-regression-fixture", "operations": operations}
            validation_path = next(item["path"] for item in manifest["files"] if item["candidate_id"] == candidate["candidate_id"] and item["role"] == "validation-record")
            evidence_bytes = json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            _write_file(package, validation_path, evidence_bytes)
            record = _reindex_file(package, manifest, validation_path)
            candidate["runtime_evidence"] = {"path": validation_path, "sha256": record["sha256"]}
            artifact = next(item for item in candidate["artifacts"] if item["role"] == "validation-record")
            artifact["paths"] = [validation_path]
            refresh_inline_scope_package(package, manifest)
            packaged = delivery.package_operation(root, {"directory": package.name, "archive": "no-tool-partial.zip"})
            verified = delivery.verify_existing_archive_operation(root, {"archive": "no-tool-partial.zip"})
            self.assertEqual(packaged["status"], "succeeded")
            self.assertEqual(candidate["appearance_request"]["ids"], appearances)
            self.assertTrue(all(item["output"] is None for item in operations["native_render"]["results"]))
            self.assertIsNone(operations["catalog_compile"]["input_bundle"])
            self.assertEqual(verified["independent_readback"]["content_validation"]["candidate_runtime_evidence"]["candidate_runtime_records_validated"], 1)

    def test_actual_square_export_routes_package_and_zip_readback(self):
        profile = minimal_icc(b"F2F1")
        iccp = b"Opaque fixture profile\x00\x00" + zlib.compress(profile)
        cases = (
            ("copy-unprofiled-rgb", png(1024, 1024, 3, bytes([31, 79, 123]) * (1024 * 1024), srgb=False), None, "copy-rgb"),
            ("drop-alpha-icc", png(1024, 1024, 4, bytes([12, 61, 99, 255]) * (1024 * 1024), srgb=False, extra_chunks=((b"iCCP", iccp),)), None, "drop-opaque-rgba"),
            ("drop-alpha-16bit", png(1024, 1024, 4, bytes([0, 42, 0, 88, 0, 142, 255, 255]) * (1024 * 1024), depth=16, srgb=False), None, "drop-opaque-rgba"),
            ("assumed-srgb-downsample", png(1025, 1025, 3, bytes([44, 92, 141]) * (1025 * 1025), srgb=False),
             {"profile": "sRGB", "authorization_reference": "offline-test-only-explicit-authorization", "interpretation": "Test-only assumed sRGB for this resampled synthetic derivative; source stays unknown."}, "resample-assumed-srgb"),
        )
        for label, source_bytes, assumption, expected_route in cases:
            with self.subTest(route=label), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                package, manifest, operation = run_export_package(root, source_bytes, assumption=assumption)
                self.assertEqual(operation["status"], "succeeded")
                self.assertEqual(manifest["candidates"][0]["runtime_evidence"]["inline"]["operations"]["conventional_export"]["route"], expected_route)
                output_fact_record = next(item for item in manifest["files"] if item["role"] == "conventional-square-png")
                if label == "copy-unprofiled-rgb":
                    self.assertEqual(operation["source"]["sha256"], operation["output"]["sha256"])
                    self.assertEqual(output_fact_record["facts"]["color_profile"], "unknown")
                if label == "drop-alpha-icc":
                    self.assertIn("iCCP", [name.decode("ascii") for name, _ in _all_chunks((package / output_fact_record["path"]).read_bytes())])
                if label == "drop-alpha-16bit":
                    self.assertEqual(output_fact_record["facts"]["bit_depth"], 16)
                delivered = delivery.package_operation(root, {"directory": package.name, "archive": "export.zip"})
                readback = delivery.verify_existing_archive_operation(root, {"archive": "export.zip"})
                self.assertEqual(delivered["status"], "succeeded")
                self.assertEqual(readback["independent_readback"]["full_manifest_identity"], "passed")
                if label == "assumed-srgb-downsample":
                    candidate = manifest["candidates"][0]
                    candidate["runtime_evidence"]["inline"]["operations"]["conventional_export"]["source_profile_assumption"] = None
                    refresh_inline_scope_package(package, manifest)
                    with self.assertRaises(StudioError):
                        delivery.package_operation(root, {"directory": package.name, "archive": "assumption-rejected.zip"})
                    self.assertFalse((root / "assumption-rejected.zip").exists())

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "JSON Schema development validator is optional")


    def test_appiconset_files_require_one_owned_valid_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            valid_root = "icons/candidate-a/AppIcon.appiconset"
            contents = json.dumps({"images": [{"filename": "icon.png", "idiom": "universal", "platform": "ios", "size": "1024x1024"}], "info": {"author": "xcode", "version": 1}}).encode()
            image = png(1024, 1024, 3, bytes([8, 16, 24]) * (1024 * 1024))
            payloads = {f"{valid_root}/Contents.json": contents, f"{valid_root}/icon.png": image}
            files = []
            for path, data in payloads.items():
                _write_file(root, path, data)
                files.append({"path": path, "role": "appiconset-file", "candidate_id": "candidate-a", "sha256": sha256(data), "size_bytes": len(data)})
            def reader(path, limit=64 * 1024 * 1024, *, prefix=False):
                data = (root / path).read_bytes()
                return data[:limit] if prefix else data
            manifest = {"files": files}
            self.assertEqual(delivery._validate_content_contract(manifest, reader)["json_evidence_parsed"], 0)

            rogue = {"path": "catalog/Assets.car", "role": "appiconset-file", "candidate_id": "candidate-a", "sha256": sha256(b"not-an-appiconset"), "size_bytes": len(b"not-an-appiconset")}
            files.append(rogue)
            with self.assertRaises(StudioError) as caught:
                delivery._validate_content_contract(manifest, reader)
            self.assertEqual(caught.exception.code, "appiconset-invalid")

            files.pop()
            foreign_path = f"{valid_root}/foreign.txt"
            foreign = b"candidate B cannot add a file to candidate A's appiconset"
            _write_file(root, foreign_path, foreign)
            files.append({"path": foreign_path, "role": "appiconset-file", "candidate_id": "candidate-b", "sha256": sha256(foreign), "size_bytes": len(foreign)})
            with self.assertRaises(StudioError) as caught:
                delivery._validate_content_contract(manifest, reader)
            self.assertEqual(caught.exception.code, "appiconset-invalid")

            files.pop()
            nested_path = f"{valid_root}/nested/Other.appiconset/fake.txt"
            nested = b"nested root ambiguity"
            _write_file(root, nested_path, nested)
            files.append({"path": nested_path, "role": "appiconset-file", "candidate_id": "candidate-a", "sha256": sha256(nested), "size_bytes": len(nested)})
            with self.assertRaises(StudioError) as caught:
                delivery._validate_content_contract(manifest, reader)
            self.assertEqual(caught.exception.code, "appiconset-invalid")


if __name__ == "__main__":
    unittest.main()
